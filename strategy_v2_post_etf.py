"""
Post-ETF V2 Dual-Pod Quantitative Strategy Engine (Pure Non-A1 Architecture).

Architecture:
  - Pod 1 (Main Account): N1_CarryXSec
      5-asset daily carry-adjusted cross-sectional dispersion engine across
      [BTC_USDT, ETH_USDT, SOL_USDT, DOGE_USDT, LINK_USDT] (equal 20% risk share).
      Evaluates rebalance & entries at 00:00 UTC daily close; trails 3.0x 4H ATR
      tighten-only stop on 4H closes + 1H ATR_Z > 3.0 flash-crash guard; uncapped TP (tp_price=0).
  - Pod 2 (Sub-Account xunxuntj1): N2_SafeFund
      3-major macro-aligned funding microstructure engine across
      [BTC_USDT (40%), ETH_USDT (30%), SOL_USDT (30%)].
      Evaluates on 1H bar closes; initial SL = max(2.2x 1H ATR, 0.5% price), 4.0R Limit TP,
      1H funding normalization exit, 48h time stop, and 3-loss 24h per-symbol cooldown.

Risk & Safety Invariants:
  - Zero lookahead: all 1D, 4H, 1H indicators and 8H funding sums use strictly closed bars < decision_time.
  - Combined portfolio risk sizing (E_main + E_sub) with strict per-account local margin caps
    (30% single-trade margin, 60% total account margin) so neither account can over-leverage.
  - Global permanent circuit breaker (GLOBAL_CIRCUIT_BREAKER_EQUITY, default 1000 USDT) evaluated on
    combined equity when both futures wallets are funded, falling back to CIRCUIT_BREAKER_EQUITY on
    Main Account if Sub-Account futures wallet is not yet funded.
"""

import json
import math
import os
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
import pandas as pd

import config
from cooldown import activate_circuit_breaker_lock, load_circuit_breaker_lock
from daily_ema_validator import validate_and_extract_daily_ema50
from gate_client import GateClient
from indicators import (
    calculate_atr,
    calculate_atr_zscore,
    calculate_ema,
    calculate_supertrend,
)
from strategy import TradeResult


def _round_to_tick(price: float, tick_size: float) -> float:
    """Round price to exchange contract tick precision."""
    if tick_size <= 0:
        tick_size = 0.01
    rounded = round(price / tick_size) * tick_size
    tick_str = f"{tick_size:.10f}".rstrip("0")
    decimals = len(tick_str.split(".")[1]) if "." in tick_str else 0
    return round(rounded, decimals)


def _resolve_tick_size(client: GateClient, contract: str) -> float:
    """Fetch contract order_price_round with safe fallback."""
    try:
        info = client.get_futures_contract(settle="usdt", contract=contract)
        val = float(info.get("order_price_round", 0) or 0)
        if val > 0:
            return val
    except Exception:
        pass
    return config.get_default_tick_size(contract)


def _normalize_utc_df(df_raw: pd.DataFrame) -> pd.DataFrame:
    """Return a copy of candlestick DataFrame indexed by monotonic UTC DatetimeIndex."""
    if df_raw is None or df_raw.empty:
        return pd.DataFrame()
    df = df_raw.copy()
    if "timestamp" in df.columns:
        if pd.api.types.is_datetime64_any_dtype(df["timestamp"]):
            idx = pd.to_datetime(df["timestamp"], utc=True)
        else:
            idx = pd.to_datetime(df["timestamp"].astype(int), unit="s", utc=True)
        df.index = idx
    elif isinstance(df.index, pd.DatetimeIndex):
        if df.index.tz is None:
            df.index = df.index.tz_localize(timezone.utc)
        else:
            df.index = df.index.tz_convert(timezone.utc)
    else:
        return pd.DataFrame()
    if df.index.duplicated().any():
        df = df[~df.index.duplicated(keep="last")]
    if not df.index.is_monotonic_increasing:
        df = df.sort_index()
    return df


def get_v2_state_filename(pod_tag: str, contract: str) -> str:
    """Return isolated JSON state path for a V2 pod and symbol (covered by trading_state_*.json artifact glob)."""
    c_lower = (contract or "btc_usdt").lower()
    p_lower = (pod_tag or "n1").lower()
    return f"trading_state_v2_{p_lower}_{c_lower}.json"


def load_v2_pod_state(pod_tag: str, contract: str) -> Dict[str, Any]:
    """Load per-pod per-symbol auxiliary state."""
    default_state = {
        "pod": pod_tag,
        "contract": contract,
        "was_in_position": False,
        "position_side": None,
        "entry_price": 0.0,
        "entry_ts": 0,
        "stop_loss": 0.0,
        "tp_price": 0.0,
        "last_processed_1d_close_ts": 0,
        "last_processed_4h_close_ts": 0,
        "last_processed_1h_close_ts": 0,
        "consecutive_losses": 0,
        "cooldown_until_ts": 0,
        "last_reconciled_close_ts": 0,
        "peak_combined_equity": 0.0,
        "sub_unfunded_notified": False,
    }
    path = get_v2_state_filename(pod_tag, contract)
    if os.path.exists(path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                loaded = json.load(f)
                if isinstance(loaded, dict):
                    default_state.update(loaded)
        except Exception as exc:
            print(f"⚠️ 加载 V2 状态文件失败 ({path}): {exc}")
    return default_state


def save_v2_pod_state(pod_tag: str, contract: str, state: Dict[str, Any]) -> None:
    """Persist per-pod per-symbol auxiliary state atomically."""
    path = get_v2_state_filename(pod_tag, contract)
    tmp_path = f"{path}.tmp"
    try:
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(state, f, indent=2, ensure_ascii=False)
        os.replace(tmp_path, path)
    except Exception as exc:
        print(f"⚠️ 保存 V2 状态文件失败 ({path}): {exc}")


def extract_active_server_stop(client: GateClient, contract: str, side: str) -> Optional[float]:
    """Read active Gate.io server-side price stop-loss trigger price for the open position."""
    expected_rule = 2 if side == "long" else 1
    try:
        orders = client.get_price_orders(contract=contract, status="open", limit=50)
    except Exception:
        return None
    for order in orders or []:
        initial = order.get("initial", {}) or {}
        trigger = order.get("trigger", {}) or {}
        is_ro = initial.get("reduce_only")
        if is_ro is None:
            is_ro = initial.get("is_reduce_only")
        rule = int(trigger.get("rule", 0) or 0)
        if is_ro and str(initial.get("auto_size", "")).lower() == "close" and rule == expected_rule:
            try:
                p = float(trigger.get("price", 0) or 0)
                if p > 0:
                    return p
            except (TypeError, ValueError):
                continue
    return None


@dataclass
class SymbolFeatureSnapshot:
    """Strictly closed multi-timeframe indicators and funding metrics for one symbol."""
    symbol: str
    valid_1d: bool
    valid_intraday: bool
    diag_msg: str
    current_price: float = 0.0
    mark_price: float = 0.0
    tick_size: float = 0.01
    face_value: float = 1.0
    # 1D closed metrics
    closed_1d_close_ts: int = 0
    close_1d: float = 0.0
    ema50_1d: float = 0.0
    macro_1d: int = 0
    ret_14d: float = 0.0
    blend_sharpe_1d: float = 0.0
    sig_funding_24h_1d: float = 0.0003
    carry_score_1d: float = float("nan")
    # 4H closed metrics
    closed_4h_close_ts: int = 0
    close_4h: float = 0.0
    ema20_4h: float = 0.0
    atr_4h: float = 0.0
    # 1H closed metrics
    closed_1h_close_ts: int = 0
    close_1h: float = 0.0
    st_1h_val: float = 0.0
    st_1h_dir: int = 0
    atr_1h: float = 0.0
    atr_z_1h: float = 0.0
    sig_funding_24h_1h: float = 0.0003


class DualPodContext:
    """
    Shared per-invocation context across Pod 1 (Main Account) and Pod 2 (Sub-Account).
    Caches account equities, global circuit breaker checks, and 5-symbol feature snapshots.
    """

    def __init__(
        self,
        main_client: GateClient,
        sub_client: Optional[GateClient] = None,
        now_utc: Optional[datetime] = None,
    ):
        self.main_client = main_client
        self.sub_client = sub_client
        self.now_utc = now_utc or datetime.now(timezone.utc)
        if self.now_utc.tzinfo is None:
            self.now_utc = self.now_utc.replace(tzinfo=timezone.utc)
        self.now_ts = int(self.now_utc.timestamp())

        self._feature_cache: Dict[str, SymbolFeatureSnapshot] = {}
        self._n1_rank_cache: Optional[Dict[str, Any]] = None

        # Query Main & Sub account equities
        self.main_account = self._safe_get_account(self.main_client, "Main")
        self.sub_account = self._safe_get_account(self.sub_client, "Sub") if self.sub_client else None

        self.main_equity = float(self.main_account.get("total", 0.0) or 0.0) if self.main_account else 0.0
        self.main_used_margin = float(self.main_account.get("initial_margin", 0.0) or 0.0) if self.main_account else 0.0

        self.sub_equity = float(self.sub_account.get("total", 0.0) or 0.0) if self.sub_account else 0.0
        self.sub_used_margin = float(self.sub_account.get("initial_margin", 0.0) or 0.0) if self.sub_account else 0.0
        # Sub-account futures wallet is considered active/funded once total >= 20 USDT
        self.sub_funded = self.sub_client is not None and self.sub_account is not None and self.sub_equity >= 20.0

        self.combined_equity = self.main_equity + (self.sub_equity if self.sub_equity > 0 else 0.0)
        self.sizing_equity = self.combined_equity if self.sub_funded else self.main_equity

        self.cb_locked, self.cb_reason = self._evaluate_global_circuit_breaker()

    @staticmethod
    def _safe_get_account(client: Optional[GateClient], label: str) -> Optional[Dict[str, Any]]:
        if client is None:
            return None
        try:
            acct = client.get_account()
            return acct if isinstance(acct, dict) else None
        except Exception as exc:
            print(f"⚠️ [{label}] 获取合约账户权益异常: {exc}")
            return None

    def _evaluate_global_circuit_breaker(self) -> Tuple[bool, str]:
        """
        Evaluate permanent circuit breaker lock safely:
          - If lock file is already locked (and RESET_CIRCUIT_BREAKER != true), block new opens.
          - When both Main & Sub futures wallets are funded, check combined_equity <= GLOBAL_CIRCUIT_BREAKER_EQUITY.
          - When Sub futures wallet is not yet funded (e.g. 0U before internal transfer), fallback to checking
            Main equity <= CIRCUIT_BREAKER_EQUITY so an unfunded sub wallet never false-trips the 1000U lock.
        """
        cb_lock = load_circuit_breaker_lock()
        if cb_lock.get("locked"):
            return True, (
                f"🚨 永久熔断锁生效中！{cb_lock.get('reason', '')}\n"
                f"触发时间: {cb_lock.get('triggered_at', '未知')}\n"
                f"如需解除，请人工确认后设置 RESET_CIRCUIT_BREAKER=true"
            )

        global_floor = float(os.environ.get("GLOBAL_CIRCUIT_BREAKER_EQUITY", str(config.GLOBAL_CIRCUIT_BREAKER_EQUITY)))
        local_main_floor = float(os.environ.get("CIRCUIT_BREAKER_EQUITY", str(config.CIRCUIT_BREAKER_EQUITY)))

        if self.sub_funded and self.main_equity > 0:
            if self.combined_equity <= global_floor:
                reason = (
                    f"主子合并总权益 {self.combined_equity:.2f}U "
                    f"(主 {self.main_equity:.2f}U + 子 {self.sub_equity:.2f}U) "
                    f"≤ 全局熔断线 {global_floor:.2f}U，触发永久熔断锁"
                )
                activate_circuit_breaker_lock(equity=self.combined_equity, reason=reason)
                return True, f"🚨 {reason}"
        elif self.main_equity > 0:
            if self.main_equity <= local_main_floor:
                reason = f"主账号权益 {self.main_equity:.2f}U ≤ 主账号熔断线 {local_main_floor:.2f}U，触发永久熔断锁"
                activate_circuit_breaker_lock(equity=self.main_equity, reason=reason)
                return True, f"🚨 {reason}"

        return False, ""

    def get_symbol_features(self, symbol: str) -> SymbolFeatureSnapshot:
        """Compute and cache strictly closed 1D, 4H, 1H, and 8H funding features for a symbol."""
        sym = symbol.upper()
        if sym in self._feature_cache:
            return self._feature_cache[sym]

        tick_size = _resolve_tick_size(self.main_client, sym)
        face_value = config.get_face_value(sym)

        try:
            ticker = self.main_client.get_ticker(sym)
            current_price = float(ticker.get("last", 0) or 0)
            mark_price = float(ticker.get("mark_price", current_price) or current_price)
        except Exception as exc:
            snap = SymbolFeatureSnapshot(
                symbol=sym,
                valid_1d=False,
                valid_intraday=False,
                diag_msg=f"Ticker fetch failed: {exc}",
                tick_size=tick_size,
                face_value=face_value,
            )
            self._feature_cache[sym] = snap
            return snap

        # 1. Validate & compute strictly closed 1D metrics
        try:
            df_1d_raw = self.main_client.get_candlesticks(sym, "1d", limit=260)
        except Exception as exc:
            df_1d_raw = pd.DataFrame()
            d1_err = str(exc)
        else:
            d1_err = ""

        is_valid_1d, close_1d_val, ema50_1d_val, d1_msg = validate_and_extract_daily_ema50(
            df_1d_raw, pd.Timestamp(self.now_utc), min_warmup_bars=150
        )
        if not is_valid_1d and d1_err:
            d1_msg = f"{d1_msg} ({d1_err})"

        closed_1d_close_ts = 0
        macro_1d = 0
        ret_14d_last = float("nan")
        blend_sharpe_1d = float("nan")
        sig_fund_1d = 0.0003
        carry_score_1d = float("nan")

        if is_valid_1d:
            df_1d = _normalize_utc_df(df_1d_raw)
            df_1d_closed = df_1d.loc[(df_1d.index + pd.Timedelta(days=1)) <= self.now_utc].copy()
            last_1d_open_ts = int(df_1d_closed.index[-1].timestamp())
            closed_1d_close_ts = last_1d_open_ts + 86400
            macro_1d = 1 if float(close_1d_val) >= float(ema50_1d_val) else -1

            ret_7 = df_1d_closed["close"].pct_change(7)
            ret_14 = df_1d_closed["close"].pct_change(14)
            vol_14 = df_1d_closed["close"].pct_change().rolling(14).std() * np.sqrt(365.0)
            vol_safe = vol_14.replace(0, np.nan)
            sh7 = (ret_7 * np.sqrt(365.0 / 7.0)) / vol_safe
            sh14 = (ret_14 * np.sqrt(365.0 / 14.0)) / vol_safe
            blend_series = 0.45 * sh7 + 0.55 * sh14

            ret_14d_last = float(ret_14.iloc[-1])
            blend_sharpe_1d = float(blend_series.iloc[-1])
            try:
                sig_fund_1d = float(self.main_client.get_prior_24h_funding(sym, before_ts=closed_1d_close_ts))
            except Exception:
                sig_fund_1d = 0.0003
            if not math.isnan(blend_sharpe_1d):
                carry_score_1d = blend_sharpe_1d - 0.5 * sig_fund_1d * 365.0

        # 2. Fetch 1H candlesticks (1000 bars = ~41.6 days -> ~250 closed 4H bars when resampled)
        valid_intraday = False
        closed_4h_close_ts = 0
        close_4h = 0.0
        ema20_4h = 0.0
        atr_4h = 0.0
        closed_1h_close_ts = 0
        close_1h = 0.0
        st_1h_val = 0.0
        st_1h_dir = 0
        atr_1h = 0.0
        atr_z_1h = 0.0
        sig_fund_1h = 0.0003
        intra_msg = ""

        try:
            df_1h_raw = self.main_client.get_candlesticks(sym, "1h", limit=1000)
            df_1h = _normalize_utc_df(df_1h_raw)
            df_1h_closed = df_1h.loc[(df_1h.index + pd.Timedelta(hours=1)) <= self.now_utc].copy()

            current_4h_open_ts = (self.now_ts // 14400) * 14400
            cutoff_4h_dt = pd.Timestamp(current_4h_open_ts, unit="s", tz="UTC")
            df_1h_for_4h = df_1h.loc[df_1h.index < cutoff_4h_dt].copy()

            if len(df_1h_for_4h) >= 80:
                df_4h_closed = (
                    df_1h_for_4h.resample("4h")
                    .agg({"open": "first", "high": "max", "low": "min", "close": "last", "volume": "sum"})
                    .dropna()
                )
            else:
                df_4h_raw = self.main_client.get_candlesticks(sym, "4h", limit=240)
                df_4h_norm = _normalize_utc_df(df_4h_raw)
                df_4h_closed = df_4h_norm.loc[(df_4h_norm.index + pd.Timedelta(hours=4)) <= self.now_utc].copy()

            if len(df_1h_closed) >= 110 and len(df_4h_closed) >= 25:
                st_1h_df = calculate_supertrend(df_1h_closed, 10, 3.0)
                atr_1h_s = calculate_atr(df_1h_closed, 14)
                atr_z_1h_s = calculate_atr_zscore(df_1h_closed, 14, 100)

                closed_1h_close_ts = int(df_1h_closed.index[-1].timestamp()) + 3600
                close_1h = float(df_1h_closed["close"].iloc[-1])
                st_1h_val = float(st_1h_df["supertrend"].iloc[-1])
                st_1h_dir = int(st_1h_df["direction"].iloc[-1])
                atr_1h = float(atr_1h_s.iloc[-1])
                atr_z_1h = float(atr_z_1h_s.iloc[-1])

                ema20_4h_s = calculate_ema(df_4h_closed["close"], 20)
                atr_4h_s = calculate_atr(df_4h_closed, 14)
                closed_4h_close_ts = int(df_4h_closed.index[-1].timestamp()) + 14400
                close_4h = float(df_4h_closed["close"].iloc[-1])
                ema20_4h = float(ema20_4h_s.iloc[-1])
                atr_4h = float(atr_4h_s.iloc[-1])

                try:
                    sig_fund_1h = float(self.main_client.get_prior_24h_funding(sym, before_ts=closed_1h_close_ts))
                except Exception:
                    sig_fund_1h = sig_fund_1d

                if current_price <= 0:
                    current_price = close_1h
                if atr_1h > 0 and atr_4h > 0 and not math.isnan(atr_1h) and not math.isnan(atr_4h):
                    valid_intraday = True
                else:
                    intra_msg = f"Invalid ATR values (atr_1h={atr_1h}, atr_4h={atr_4h})"
            else:
                intra_msg = f"Insufficient closed intraday warmup (1h={len(df_1h_closed)}, 4h={len(df_4h_closed)})"
        except Exception as exc:
            intra_msg = f"Intraday candlestick error: {exc}"

        diag = d1_msg if not intra_msg else f"{d1_msg} | {intra_msg}"
        snap = SymbolFeatureSnapshot(
            symbol=sym,
            valid_1d=is_valid_1d,
            valid_intraday=valid_intraday,
            diag_msg=diag,
            current_price=current_price,
            mark_price=mark_price if mark_price > 0 else current_price,
            tick_size=tick_size,
            face_value=face_value,
            closed_1d_close_ts=closed_1d_close_ts,
            close_1d=float(close_1d_val or 0.0),
            ema50_1d=float(ema50_1d_val or 0.0),
            macro_1d=macro_1d,
            ret_14d=ret_14d_last,
            blend_sharpe_1d=blend_sharpe_1d,
            sig_funding_24h_1d=sig_fund_1d,
            carry_score_1d=carry_score_1d,
            closed_4h_close_ts=closed_4h_close_ts,
            close_4h=close_4h,
            ema20_4h=ema20_4h,
            atr_4h=atr_4h,
            closed_1h_close_ts=closed_1h_close_ts,
            close_1h=close_1h,
            st_1h_val=st_1h_val,
            st_1h_dir=st_1h_dir,
            atr_1h=atr_1h,
            atr_z_1h=atr_z_1h,
            sig_funding_24h_1h=sig_fund_1h,
        )
        self._feature_cache[sym] = snap
        return snap

    def get_n1_cross_sectional_targets(self) -> Dict[str, Any]:
        """
        Compute 5-asset carry-adjusted daily cross-sectional dispersion rankings for Pod 1 (N1_CarryXSec).
        Fails closed (valid=False) if any basket coin lacks valid 1D data so partial outages never corrupt ranks.
        """
        if self._n1_rank_cache is not None:
            return self._n1_rank_cache

        basket = list(config.V2_N1_BASKET)
        snaps: Dict[str, SymbolFeatureSnapshot] = {}
        scores: List[Tuple[float, float, str]] = []

        for sym in basket:
            sn = self.get_symbol_features(sym)
            snaps[sym] = sn
            if (
                not sn.valid_1d
                or not sn.valid_intraday
                or math.isnan(sn.carry_score_1d)
                or math.isnan(sn.ret_14d)
            ):
                res = {
                    "valid": False,
                    "reason": f"{sym} 数据未就绪: {sn.diag_msg}",
                    "closed_1d_close_ts": 0,
                    "scores": [],
                    "keep_long": set(),
                    "keep_short": set(),
                    "long_entries": set(),
                    "short_entries": set(),
                }
                self._n1_rank_cache = res
                return res
            scores.append((sn.carry_score_1d, sn.ret_14d, sym))

        # Ensure all 5 assets aligned on the exact same closed 1D bar timestamp
        close_ts_set = {snaps[s].closed_1d_close_ts for s in basket}
        if len(close_ts_set) != 1:
            res = {
                "valid": False,
                "reason": f"5币种最新日线收盘时间不一致: {close_ts_set}",
                "closed_1d_close_ts": 0,
                "scores": [],
                "keep_long": set(),
                "keep_short": set(),
                "long_entries": set(),
                "short_entries": set(),
            }
            self._n1_rank_cache = res
            return res

        scores.sort(reverse=True)
        top_2 = scores[:2]
        bot_2 = scores[-2:]

        keep_long = {sym for _, _, sym in top_2}
        keep_short = {sym for _, _, sym in bot_2}
        long_entries = set()
        short_entries = set()

        for _, r14, sym in top_2:
            sn = snaps[sym]
            if r14 > 0 and sn.macro_1d == 1 and sn.atr_z_1h <= 3.0:
                long_entries.add(sym)

        for _, r14, sym in bot_2:
            sn = snaps[sym]
            if r14 < 0 and sn.macro_1d == -1 and sn.atr_z_1h <= 3.0 and sn.sig_funding_24h_1d >= -0.0003:
                short_entries.add(sym)

        res = {
            "valid": True,
            "reason": "ok",
            "closed_1d_close_ts": next(iter(close_ts_set)),
            "scores": scores,
            "keep_long": keep_long,
            "keep_short": keep_short,
            "long_entries": long_entries,
            "short_entries": short_entries,
        }
        self._n1_rank_cache = res
        return res


def compute_pod_order_qty(
    sizing_equity: float,
    pod_local_equity: float,
    pod_local_used_margin: float,
    risk_pct_for_symbol: float,
    entry_price: float,
    stop_loss: float,
    face_value: float,
    tick_size: float,
    peak_combined_equity: float = 0.0,
    max_single_margin_ratio: Optional[float] = None,
    max_total_margin_ratio: Optional[float] = None,
) -> Tuple[int, float, str]:
    """
    Calculate position contract quantity with:
      1. Minimum stop distance guard (max(2 * tick_size, MIN_SL_DISTANCE_PCT * price)).
      2. Drawdown linear de-risking when portfolio drawdown > 3% (matches paper/backtest dd_scaling).
      3. Strict per-account local single-trade margin cap (30%) and total-account margin cap (60%).
    """
    sl_dist = abs(entry_price - stop_loss)
    min_sl_pct = float(os.environ.get("MIN_SL_DISTANCE_PCT", str(config.MIN_SL_DISTANCE_PCT)))
    min_dist = max(tick_size * 2.0, entry_price * min_sl_pct)
    if sl_dist < min_dist or entry_price <= 0 or face_value <= 0:
        return 0, 0.0, f"止损距离过窄 ({sl_dist:.6f} < {min_dist:.6f})"

    if sizing_equity <= 0 or pod_local_equity <= 0:
        return 0, 0.0, "账户可用权益不足"

    risk_u = sizing_equity * risk_pct_for_symbol
    if peak_combined_equity > 0 and sizing_equity < peak_combined_equity:
        dd_ratio = (peak_combined_equity - sizing_equity) / peak_combined_equity
        if dd_ratio > 0.03:
            risk_u *= max(0.20, 1.0 - dd_ratio * 1.5)

    max_single_ratio = (
        float(max_single_margin_ratio)
        if max_single_margin_ratio is not None
        else float(os.environ.get("MAX_SINGLE_MARGIN_RATIO", str(config.MAX_SINGLE_MARGIN_RATIO)))
    )
    max_total_ratio = (
        float(max_total_margin_ratio)
        if max_total_margin_ratio is not None
        else float(os.environ.get("MAX_TOTAL_MARGIN_RATIO", str(config.MAX_TOTAL_MARGIN_RATIO)))
    )
    leverage = float(config.LEVERAGE or 10)

    rem_margin = max(0.0, pod_local_equity * max_total_ratio - pod_local_used_margin)
    eff_margin_cap = min(pod_local_equity * max_single_ratio, rem_margin)
    if eff_margin_cap <= 0:
        return 0, risk_u, (
            f"当前子仓账户保证金占用已达上限 (权益 {pod_local_equity:.2f}U, 已用保证金 {pod_local_used_margin:.2f}U)"
        )

    qty_by_risk = int(risk_u / (sl_dist * face_value))
    qty_by_margin = int((eff_margin_cap * leverage) / (entry_price * face_value))
    qty = min(qty_by_risk, qty_by_margin)
    if qty <= 0:
        return 0, risk_u, f"计算张数为 0 (风险预算 {risk_u:.2f}U, 单张面值 {entry_price * face_value:.2f}U)"

    return qty, risk_u, "ok"


class PodN1CarryXSecStrategy:
    """
    Pod 1 (Main Account): N1_CarryXSec
    5-Asset Daily Carry-Adjusted Cross-Sectional Dispersion Engine.
    """

    POD_TAG = "n1"
    ATR_TRAIL_MULT = 3.0

    def __init__(self, client: GateClient, contract: str, ctx: DualPodContext):
        self.client = client
        self.contract = contract.upper()
        self.ctx = ctx

    def _risk_pct_per_coin(self) -> float:
        base = float(os.environ.get("V2_N1_BASE_RISK_PCT", str(config.V2_N1_BASE_RISK_PCT)))
        scale = float(os.environ.get("V2_RISK_SCALE", str(config.V2_RISK_SCALE)))
        n_coins = max(1, len(config.V2_N1_BASKET))
        return (base * scale) / float(n_coins)

    def _cleanup_after_external_close(self, state: Dict[str, Any]) -> None:
        if bool(config.ENABLE_AUTO_TRADING):
            try:
                self.client.cancel_orders(contract=self.contract)
                self.client.cancel_price_orders(contract=self.contract)
            except Exception:
                pass
        state["was_in_position"] = False
        state["position_side"] = None
        state["stop_loss"] = 0.0
        state["tp_price"] = 0.0

    def analyze(self) -> TradeResult:
        state = load_v2_pod_state(self.POD_TAG, self.contract)
        if self.ctx.sizing_equity > float(state.get("peak_combined_equity", 0.0) or 0.0):
            state["peak_combined_equity"] = self.ctx.sizing_equity

        snap = self.ctx.get_symbol_features(self.contract)
        position = self.client.get_positions(self.contract)

        if position is None and state.get("was_in_position"):
            self._cleanup_after_external_close(state)

        rank_info = self.ctx.get_n1_cross_sectional_targets()
        latest_1d_close_ts = snap.closed_1d_close_ts
        max_1d_age = int(os.environ.get("V2_MAX_1D_SIGNAL_AGE_SEC", str(config.V2_MAX_1D_SIGNAL_AGE_SEC)))
        is_fresh_1d_window = (
            latest_1d_close_ts > 0
            and latest_1d_close_ts > int(state.get("last_processed_1d_close_ts", 0) or 0)
            and 0 <= (self.ctx.now_ts - latest_1d_close_ts) <= max_1d_age
        )

        # If booted mid-day outside the 00:00 UTC daily window, advance anchor so we don't chase a stale daily bar
        if (
            latest_1d_close_ts > 0
            and int(state.get("last_processed_1d_close_ts", 0) or 0) == 0
            and (self.ctx.now_ts - latest_1d_close_ts) > max_1d_age
        ):
            state["last_processed_1d_close_ts"] = latest_1d_close_ts

        # ==================== 1. Manage Existing Open Position ====================
        if position is not None:
            side = "long" if int(position["size"]) > 0 else "short"
            qty = abs(int(position["size"]))
            entry_price = float(position["entry_price"])
            curr_p = snap.current_price if snap.current_price > 0 else float(position["mark_price"])
            tick = snap.tick_size

            server_sl = extract_active_server_stop(self.client, self.contract, side)
            old_sl = server_sl if server_sl is not None else (float(state.get("stop_loss", 0) or 0) or None)

            state["was_in_position"] = True
            state["position_side"] = side
            state["entry_price"] = entry_price
            if not state.get("entry_ts"):
                state["entry_ts"] = self.ctx.now_ts

            # 1A. Daily 00:00 UTC Cross-Sectional Rebalance Exit / Flip
            if is_fresh_1d_window and rank_info["valid"]:
                should_exit_rebal = (
                    (side == "long" and (self.contract not in rank_info["keep_long"] or snap.macro_1d != 1))
                    or (side == "short" and (self.contract not in rank_info["keep_short"] or snap.macro_1d != -1))
                )
                if should_exit_rebal:
                    state["last_processed_1d_close_ts"] = latest_1d_close_ts
                    # Check if flipping directly to opposite side
                    opp_side = "short" if side == "long" else "long"
                    opp_set = rank_info["short_entries"] if opp_side == "short" else rank_info["long_entries"]
                    if opp_side and self.contract in opp_set and not self.ctx.cb_locked and snap.valid_intraday:
                        rev_sl = _round_to_tick(
                            (curr_p - self.ATR_TRAIL_MULT * snap.atr_4h)
                            if opp_side == "long"
                            else (curr_p + self.ATR_TRAIL_MULT * snap.atr_4h),
                            tick,
                        )
                        rev_qty, rev_risk_u, _ = compute_pod_order_qty(
                            sizing_equity=self.ctx.sizing_equity,
                            pod_local_equity=self.ctx.main_equity,
                            pod_local_used_margin=max(0.0, self.ctx.main_used_margin - float(position.get("margin", 0.0))),
                            risk_pct_for_symbol=self._risk_pct_per_coin(),
                            entry_price=curr_p,
                            stop_loss=rev_sl,
                            face_value=snap.face_value,
                            tick_size=tick,
                            peak_combined_equity=float(state.get("peak_combined_equity", 0.0)),
                        )
                        if rev_qty > 0:
                            state["position_side"] = opp_side
                            state["entry_price"] = curr_p
                            state["entry_ts"] = self.ctx.now_ts
                            state["stop_loss"] = rev_sl
                            save_v2_pod_state(self.POD_TAG, self.contract, state)
                            return TradeResult(
                                action=f"close_and_reverse_{opp_side}",
                                message=(
                                    f"🔄 [Pod1-N1 主账号] {self.contract} 00:00 UTC 日频截面调仓反手 → {opp_side.upper()}\n"
                                    f"截面得分: {snap.carry_score_1d:.2f} | 新止损: {rev_sl} | 风险预算: {rev_risk_u:.2f}U"
                                ),
                                details={
                                    "pod": "Pod1_Main_N1",
                                    "reason": "xsec_rebal_reverse",
                                    "pnl": float(position.get("unrealised_pnl", 0.0)),
                                    "reverse_stop": rev_sl,
                                    "reverse_qty": rev_qty,
                                    "reverse_tp_price": 0.0,
                                },
                            )

                    state["was_in_position"] = False
                    state["position_side"] = None
                    state["stop_loss"] = 0.0
                    save_v2_pod_state(self.POD_TAG, self.contract, state)
                    return TradeResult(
                        action="close",
                        message=(
                            f"📤 [Pod1-N1 主账号] {self.contract} 00:00 UTC 日频截面调仓平仓 "
                            f"(跌出截面强势组或日线 EMA50 转向, 得分={snap.carry_score_1d:.2f})"
                        ),
                        details={
                            "pod": "Pod1_Main_N1",
                            "reason": "xsec_rebal_out",
                            "pnl": float(position.get("unrealised_pnl", 0.0)),
                        },
                    )
                else:
                    state["last_processed_1d_close_ts"] = latest_1d_close_ts

            # 1B. Trailing Stop (3.0x 4H ATR on new 4H close + 1H ATR_Z > 3.0 Emergency Tighten + Missing SL Self-Heal)
            if snap.valid_intraday:
                candidates: List[float] = []
                is_new_4h = snap.closed_4h_close_ts > int(state.get("last_processed_4h_close_ts", 0) or 0)
                if is_new_4h or server_sl is None:
                    base_ref = snap.close_4h if is_new_4h else entry_price
                    cand_4h = (
                        base_ref - self.ATR_TRAIL_MULT * snap.atr_4h
                        if side == "long"
                        else base_ref + self.ATR_TRAIL_MULT * snap.atr_4h
                    )
                    candidates.append(_round_to_tick(cand_4h, tick))
                    state["last_processed_4h_close_ts"] = snap.closed_4h_close_ts

                if snap.atr_z_1h > 3.0 and snap.atr_1h > 0:
                    em_sl = curr_p - 0.5 * snap.atr_1h if side == "long" else curr_p + 0.5 * snap.atr_1h
                    candidates.append(_round_to_tick(em_sl, tick))

                if candidates:
                    best_cand = max(candidates) if side == "long" else min(candidates)
                    if old_sl is not None:
                        best_cand = max(old_sl, best_cand) if side == "long" else min(old_sl, best_cand)

                    # Clamp safely away from current market price to prevent invalid trigger order rejection
                    if side == "long":
                        safe_max_sl = _round_to_tick(curr_p - 2.0 * tick, tick)
                        if best_cand >= curr_p and old_sl is not None and curr_p <= old_sl:
                            state["was_in_position"] = False
                            save_v2_pod_state(self.POD_TAG, self.contract, state)
                            return TradeResult(
                                action="close",
                                message=f"🛡️ [Pod1-N1 主账号] {self.contract} 现价 {curr_p} 已击穿跟踪止损 {old_sl}，执行市价保护平仓",
                                details={"pod": "Pod1_Main_N1", "reason": "stop_breach_guard", "pnl": float(position.get("unrealised_pnl", 0.0))},
                            )
                        best_cand = min(best_cand, safe_max_sl)
                        need_update = (server_sl is None) or (old_sl is not None and (best_cand - old_sl) >= tick - 1e-12)
                    else:
                        safe_min_sl = _round_to_tick(curr_p + 2.0 * tick, tick)
                        if best_cand <= curr_p and old_sl is not None and curr_p >= old_sl:
                            state["was_in_position"] = False
                            save_v2_pod_state(self.POD_TAG, self.contract, state)
                            return TradeResult(
                                action="close",
                                message=f"🛡️ [Pod1-N1 主账号] {self.contract} 现价 {curr_p} 已击穿跟踪止损 {old_sl}，执行市价保护平仓",
                                details={"pod": "Pod1_Main_N1", "reason": "stop_breach_guard", "pnl": float(position.get("unrealised_pnl", 0.0))},
                            )
                        best_cand = max(best_cand, safe_min_sl)
                        need_update = (server_sl is None) or (old_sl is not None and (old_sl - best_cand) >= tick - 1e-12)

                    if need_update and best_cand > 0:
                        state["stop_loss"] = best_cand
                        save_v2_pod_state(self.POD_TAG, self.contract, state)
                        reason_tag = "自愈补挂服务端止损" if server_sl is None else ("极端波动收紧" if snap.atr_z_1h > 3.0 else "4H ATR 跟踪收紧")
                        return TradeResult(
                            action="stop_updated",
                            message=(
                                f"🔒 [Pod1-N1 主账号] {self.contract} {side.upper()} {reason_tag}: "
                                f"{old_sl if old_sl else '无'} → {best_cand}"
                            ),
                            details={
                                "pod": "Pod1_Main_N1",
                                "old_stop": old_sl,
                                "stop_loss": best_cand,
                                "qty": qty,
                            },
                        )

            save_v2_pod_state(self.POD_TAG, self.contract, state)
            return TradeResult(
                action="hold",
                message=(
                    f"📊 [Pod1-N1 主账号] 持有 {self.contract} {side.upper()} {qty}张 @ {entry_price} "
                    f"(现价 {curr_p}, 止损 {old_sl}, 浮盈 {float(position.get('unrealised_pnl', 0.0)):+.2f}U)"
                ),
                details={"pod": "Pod1_Main_N1", "side": side, "qty": qty, "stop_loss": old_sl},
            )

        # ==================== 2. Flat Position: Check Circuit Breaker & Daily Entry ====================
        if self.ctx.cb_locked:
            save_v2_pod_state(self.POD_TAG, self.contract, state)
            return TradeResult(
                action="circuit_breaker",
                message=f"[Pod1-N1 主账号] {self.ctx.cb_reason}",
                details={"pod": "Pod1_Main_N1", "combined_equity": self.ctx.combined_equity},
            )

        if not rank_info["valid"]:
            save_v2_pod_state(self.POD_TAG, self.contract, state)
            return TradeResult(
                action="none",
                message=f"⏸️ [Pod1-N1 主账号] {self.contract} 截面数据校验未通过，暂停新开仓: {rank_info['reason']}",
                details={"pod": "Pod1_Main_N1", "reason": rank_info["reason"]},
            )

        if not is_fresh_1d_window:
            save_v2_pod_state(self.POD_TAG, self.contract, state)
            score_str = f"{snap.carry_score_1d:.2f}" if not math.isnan(snap.carry_score_1d) else "N/A"
            return TradeResult(
                action="none",
                message=(
                    f"⏳ [Pod1-N1 主账号] {self.contract} 空仓待命 (当前截面分 {score_str}, "
                    f"等待下一个 00:00 UTC 日线收盘调仓窗口)"
                ),
                details={"pod": "Pod1_Main_N1", "carry_score_1d": snap.carry_score_1d},
            )

        # Mark this 00:00 UTC daily bar evaluated for this symbol
        state["last_processed_1d_close_ts"] = latest_1d_close_ts
        state["last_processed_4h_close_ts"] = snap.closed_4h_close_ts

        target_side = None
        if self.contract in rank_info["long_entries"]:
            target_side = "long"
        elif self.contract in rank_info["short_entries"]:
            target_side = "short"

        if target_side is None:
            save_v2_pod_state(self.POD_TAG, self.contract, state)
            return TradeResult(
                action="none",
                message=(
                    f"🔍 [Pod1-N1 主账号] {self.contract} 00:00 UTC 日频截面未入选 "
                    f"(得分={snap.carry_score_1d:.2f}, 14D收益={snap.ret_14d*100:+.2f}%, Macro={snap.macro_1d})"
                ),
                details={"pod": "Pod1_Main_N1", "carry_score_1d": snap.carry_score_1d},
            )

        curr_p = snap.current_price
        tick = snap.tick_size
        init_sl = _round_to_tick(
            (curr_p - self.ATR_TRAIL_MULT * snap.atr_4h)
            if target_side == "long"
            else (curr_p + self.ATR_TRAIL_MULT * snap.atr_4h),
            tick,
        )
        qty, risk_u, size_msg = compute_pod_order_qty(
            sizing_equity=self.ctx.sizing_equity,
            pod_local_equity=self.ctx.main_equity,
            pod_local_used_margin=self.ctx.main_used_margin,
            risk_pct_for_symbol=self._risk_pct_per_coin(),
            entry_price=curr_p,
            stop_loss=init_sl,
            face_value=snap.face_value,
            tick_size=tick,
            peak_combined_equity=float(state.get("peak_combined_equity", 0.0)),
        )
        if qty <= 0:
            save_v2_pod_state(self.POD_TAG, self.contract, state)
            return TradeResult(
                action="none",
                message=f"⚠️ [Pod1-N1 主账号] {self.contract} 入选 {target_side.upper()} 但风控拒单: {size_msg}",
                details={"pod": "Pod1_Main_N1", "reason": size_msg},
            )

        state["was_in_position"] = True
        state["position_side"] = target_side
        state["entry_price"] = curr_p
        state["entry_ts"] = self.ctx.now_ts
        state["stop_loss"] = init_sl
        state["tp_price"] = 0.0
        save_v2_pod_state(self.POD_TAG, self.contract, state)

        rank_summary = ", ".join(f"{s.split('_')[0]}:{sc:.2f}" for sc, _, s in rank_info["scores"])
        return TradeResult(
            action=f"open_{target_side}",
            message=(
                f"🚀 [Pod1-N1 主账号] {self.contract} 00:00 UTC 截面分化开{'多' if target_side == 'long' else '空'}\n"
                f"• 截面排名: [{rank_summary}]\n"
                f"• 入场参考价: {curr_p} | 初始止损 (3x 4H ATR): {init_sl} | 无固定止盈\n"
                f"• 组合总权益: {self.ctx.sizing_equity:.2f}U (主 {self.ctx.main_equity:.2f}U) | 单笔风险预算: {risk_u:.2f}U"
            ),
            details={
                "pod": "Pod1_Main_N1",
                "entry": curr_p,
                "stop_loss": init_sl,
                "qty": qty,
                "tp_price": 0.0,
                "risk_usdt": round(risk_u, 2),
                "carry_score_1d": round(snap.carry_score_1d, 4),
            },
        )


class PodN2SafeFundStrategy:
    """
    Pod 2 (Sub-Account xunxuntj1): N2_SafeFund
    3-Major Macro-Aligned Funding Microstructure Engine (BTC 40% / ETH 30% / SOL 30%).
    """

    POD_TAG = "n2"
    NEG_FUND_24H = -0.00005
    POS_FUND_24H = 0.00030
    TP_RATIO = 4.0
    MAX_HOLD_SECONDS = 48 * 3600
    COOLDOWN_SECONDS = 24 * 3600
    MAX_LOSS_STREAK = 3

    def __init__(self, client: GateClient, contract: str, ctx: DualPodContext):
        self.client = client
        self.contract = contract.upper()
        self.ctx = ctx

    def _risk_pct_for_coin(self) -> float:
        base = float(os.environ.get("V2_N2_BASE_RISK_PCT", str(config.V2_N2_BASE_RISK_PCT)))
        scale = float(os.environ.get("V2_RISK_SCALE", str(config.V2_RISK_SCALE)))
        weight = float(config.V2_N2_WEIGHTS.get(self.contract, 0.30))
        return base * scale * weight

    def _reconcile_closed_trades_and_cooldown(self, state: Dict[str, Any]) -> None:
        """Reconcile external SL/TP closes on Sub-Account to update 3-loss 24h per-symbol cooldown."""
        if bool(config.ENABLE_AUTO_TRADING):
            try:
                self.client.cancel_orders(contract=self.contract)
                self.client.cancel_price_orders(contract=self.contract)
            except Exception:
                pass

        try:
            closes = self.client.get_position_closes(self.contract, limit=5)
        except Exception:
            closes = []

        last_seen_ts = int(state.get("last_reconciled_close_ts", 0) or 0)
        new_closes = [c for c in (closes or []) if int(c.get("time", 0) or 0) > last_seen_ts]
        new_closes.sort(key=lambda x: int(x.get("time", 0) or 0))

        for item in new_closes:
            c_ts = int(item.get("time", 0) or 0)
            pnl = float(item.get("pnl", 0.0) or 0.0)
            if c_ts <= int(state.get("cooldown_until_ts", 0) or 0):
                state["last_reconciled_close_ts"] = c_ts
                continue
            if pnl < 0:
                state["consecutive_losses"] = int(state.get("consecutive_losses", 0) or 0) + 1
                if state["consecutive_losses"] >= self.MAX_LOSS_STREAK:
                    state["cooldown_until_ts"] = c_ts + self.COOLDOWN_SECONDS
                    state["consecutive_losses"] = 0
            else:
                state["consecutive_losses"] = 0
            state["last_reconciled_close_ts"] = c_ts

        state["was_in_position"] = False
        state["position_side"] = None
        state["entry_ts"] = 0
        state["stop_loss"] = 0.0
        state["tp_price"] = 0.0

    def _resolve_entry_ts(self, state: Dict[str, Any]) -> int:
        saved = int(state.get("entry_ts", 0) or 0)
        if saved > 0:
            return saved
        try:
            trades = self.client.get_my_trades(self.contract, limit=5)
            if trades:
                t0 = int(trades[0].get("time", 0) or 0)
                if t0 > 0:
                    return t0
        except Exception:
            pass
        return self.ctx.now_ts

    def analyze(self) -> TradeResult:
        state = load_v2_pod_state(self.POD_TAG, self.contract)
        if self.ctx.sizing_equity > float(state.get("peak_combined_equity", 0.0) or 0.0):
            state["peak_combined_equity"] = self.ctx.sizing_equity

        # Check whether Sub-Account USDT perpetual futures wallet is funded
        if not self.ctx.sub_funded:
            already_warned = bool(state.get("sub_unfunded_notified", False))
            state["sub_unfunded_notified"] = True
            save_v2_pod_state(self.POD_TAG, self.contract, state)
            action = "cooldown" if (not already_warned and self.contract == "BTC_USDT") else "none"
            return TradeResult(
                action=action,
                message=(
                    f"⚠️ [Pod2-N2 子账号 xunxuntj1] USDT 永续合约账户当前权益为 {self.ctx.sub_equity:.2f}U (< 20U)。\n"
                    f"若 300U 仍在子账号现货账户，请在 Gate.io 将子账号资金划转至【子账号 USDT 永续合约】后自动激活 Pod 2！"
                ),
                details={"pod": "Pod2_Sub_N2", "sub_equity": self.ctx.sub_equity},
            )
        elif state.get("sub_unfunded_notified"):
            state["sub_unfunded_notified"] = False

        snap = self.ctx.get_symbol_features(self.contract)
        position = self.client.get_positions(self.contract)

        if position is None and state.get("was_in_position"):
            self._reconcile_closed_trades_and_cooldown(state)

        latest_1h_close_ts = snap.closed_1h_close_ts
        is_fresh_1h_bar = (
            latest_1h_close_ts > 0
            and latest_1h_close_ts > int(state.get("last_processed_1h_close_ts", 0) or 0)
            and 0 <= (self.ctx.now_ts - latest_1h_close_ts) < 3600
        )

        # ==================== 1. Manage Existing Open Position ====================
        if position is not None:
            side = "long" if int(position["size"]) > 0 else "short"
            qty = abs(int(position["size"]))
            entry_price = float(position["entry_price"])
            curr_p = snap.current_price if snap.current_price > 0 else float(position["mark_price"])
            tick = snap.tick_size

            entry_ts = self._resolve_entry_ts(state)
            state["was_in_position"] = True
            state["position_side"] = side
            state["entry_price"] = entry_price
            state["entry_ts"] = entry_ts

            held_sec = max(0, self.ctx.now_ts - entry_ts)

            # 1A. 48-Hour Time Stop
            if held_sec >= self.MAX_HOLD_SECONDS:
                state["last_processed_1h_close_ts"] = max(int(state.get("last_processed_1h_close_ts", 0)), latest_1h_close_ts)
                save_v2_pod_state(self.POD_TAG, self.contract, state)
                return TradeResult(
                    action="close",
                    message=(
                        f"⏱️ [Pod2-N2 子账号] {self.contract} {side.upper()} 持仓已满 {held_sec/3600:.1f}h (≥48h 时间止损)，执行平仓"
                    ),
                    details={
                        "pod": "Pod2_Sub_N2",
                        "reason": "time_stop_48h",
                        "pnl": float(position.get("unrealised_pnl", 0.0)),
                    },
                )

            # 1B. 1H Funding Normalization / SuperTrend Flip Exit
            if is_fresh_1h_bar and snap.valid_intraday:
                state["last_processed_1h_close_ts"] = latest_1h_close_ts
                f24 = snap.sig_funding_24h_1h
                norm_exit = (
                    (side == "long" and snap.st_1h_dir == -1 and f24 > 0.0002)
                    or (side == "short" and (snap.st_1h_dir == 1 or f24 < -0.0001))
                )
                if norm_exit:
                    save_v2_pod_state(self.POD_TAG, self.contract, state)
                    return TradeResult(
                        action="close",
                        message=(
                            f"📤 [Pod2-N2 子账号] {self.contract} {side.upper()} 1H 资金费率回归/微观反转平仓 "
                            f"(24h资金费={f24*100:+.4f}%, 1H_ST={snap.st_1h_dir})"
                        ),
                        details={
                            "pod": "Pod2_Sub_N2",
                            "reason": "funding_norm_exit",
                            "pnl": float(position.get("unrealised_pnl", 0.0)),
                        },
                    )

            # 1C. Server-Side Stop Self-Healing + 1H ATR_Z > 3.0 Emergency Stop Tighten
            server_sl = extract_active_server_stop(self.client, self.contract, side)
            old_sl = server_sl if server_sl is not None else (float(state.get("stop_loss", 0) or 0) or None)

            if snap.valid_intraday:
                candidates: List[float] = []
                if server_sl is None:
                    d_sl = max(2.2 * snap.atr_1h, entry_price * 0.005)
                    init_fallback = (entry_price - d_sl) if side == "long" else (entry_price + d_sl)
                    candidates.append(_round_to_tick(init_fallback, tick))

                if snap.atr_z_1h > 3.0 and snap.atr_1h > 0:
                    em_sl = (curr_p - 0.5 * snap.atr_1h) if side == "long" else (curr_p + 0.5 * snap.atr_1h)
                    candidates.append(_round_to_tick(em_sl, tick))

                if candidates:
                    best_cand = max(candidates) if side == "long" else min(candidates)
                    if old_sl is not None:
                        best_cand = max(old_sl, best_cand) if side == "long" else min(old_sl, best_cand)
                    if side == "long":
                        best_cand = min(best_cand, _round_to_tick(curr_p - 2.0 * tick, tick))
                        need_upd = (server_sl is None) or (old_sl is not None and (best_cand - old_sl) >= tick - 1e-12)
                    else:
                        best_cand = max(best_cand, _round_to_tick(curr_p + 2.0 * tick, tick))
                        need_upd = (server_sl is None) or (old_sl is not None and (old_sl - best_cand) >= tick - 1e-12)

                    if need_upd and best_cand > 0:
                        state["stop_loss"] = best_cand
                        save_v2_pod_state(self.POD_TAG, self.contract, state)
                        return TradeResult(
                            action="stop_updated",
                            message=f"🔒 [Pod2-N2 子账号] {self.contract} {side.upper()} 止损保护更新: {old_sl if old_sl else '无'} → {best_cand}",
                            details={"pod": "Pod2_Sub_N2", "old_stop": old_sl, "stop_loss": best_cand, "qty": qty},
                        )

            save_v2_pod_state(self.POD_TAG, self.contract, state)
            return TradeResult(
                action="hold",
                message=(
                    f"📊 [Pod2-N2 子账号] 持有 {self.contract} {side.upper()} {qty}张 @ {entry_price} "
                    f"(已持仓 {held_sec/3600:.1f}h/48h, 止损 {old_sl}, 浮盈 {float(position.get('unrealised_pnl', 0.0)):+.2f}U)"
                ),
                details={"pod": "Pod2_Sub_N2", "side": side, "qty": qty, "stop_loss": old_sl},
            )

        # ==================== 2. Flat Position: Circuit Breaker, Cooldown & 1H Signal ====================
        if self.ctx.cb_locked:
            save_v2_pod_state(self.POD_TAG, self.contract, state)
            return TradeResult(
                action="circuit_breaker",
                message=f"[Pod2-N2 子账号] {self.ctx.cb_reason}",
                details={"pod": "Pod2_Sub_N2", "combined_equity": self.ctx.combined_equity},
            )

        cd_until = int(state.get("cooldown_until_ts", 0) or 0)
        if self.ctx.now_ts < cd_until:
            rem_h = (cd_until - self.ctx.now_ts) / 3600.0
            save_v2_pod_state(self.POD_TAG, self.contract, state)
            return TradeResult(
                action="none",
                message=f"❄️ [Pod2-N2 子账号] {self.contract} 处于 3 连亏 24h 冷静期 (剩余 {rem_h:.1f}h)",
                details={"pod": "Pod2_Sub_N2", "cooldown_remaining_hours": round(rem_h, 2)},
            )

        if not snap.valid_1d or not snap.valid_intraday:
            save_v2_pod_state(self.POD_TAG, self.contract, state)
            return TradeResult(
                action="none",
                message=f"⏸️ [Pod2-N2 子账号] {self.contract} 数据校验未通过，暂停开仓: {snap.diag_msg}",
                details={"pod": "Pod2_Sub_N2", "reason": snap.diag_msg},
            )

        if not is_fresh_1h_bar:
            save_v2_pod_state(self.POD_TAG, self.contract, state)
            return TradeResult(
                action="none",
                message=(
                    f"⏳ [Pod2-N2 子账号] {self.contract} 空仓监控中 "
                    f"(24h资金费={snap.sig_funding_24h_1h*100:+.4f}%, Macro={snap.macro_1d}, 1H_ST={snap.st_1h_dir})"
                ),
                details={"pod": "Pod2_Sub_N2", "sig_funding_24h": snap.sig_funding_24h_1h},
            )

        state["last_processed_1h_close_ts"] = latest_1h_close_ts

        # Evaluate N2_SafeFund 1H Close Entry Conditions
        target_side = None
        f24 = snap.sig_funding_24h_1h
        c1h = snap.close_1h

        if snap.atr_z_1h <= 2.8 and snap.atr_1h > 0:
            if (
                f24 <= self.NEG_FUND_24H
                and snap.st_1h_dir == 1
                and c1h >= snap.ema20_4h
                and snap.macro_1d == 1
            ):
                target_side = "long"
            elif (
                f24 >= self.POS_FUND_24H
                and snap.st_1h_dir == -1
                and c1h <= snap.ema20_4h
                and snap.macro_1d == -1
            ):
                target_side = "short"

        if target_side is None:
            save_v2_pod_state(self.POD_TAG, self.contract, state)
            return TradeResult(
                action="none",
                message=(
                    f"🔍 [Pod2-N2 子账号] {self.contract} 1H 收盘未触发资金费错位信号 "
                    f"(24h资金费={f24*100:+.4f}%, Macro={snap.macro_1d}, 1H_ST={snap.st_1h_dir})"
                ),
                details={"pod": "Pod2_Sub_N2", "sig_funding_24h": f24},
            )

        curr_p = snap.current_price
        tick = snap.tick_size
        d_sl = max(2.2 * snap.atr_1h, curr_p * 0.005)
        if target_side == "long":
            init_sl = _round_to_tick(curr_p - d_sl, tick)
            tp_price = _round_to_tick(curr_p + self.TP_RATIO * abs(curr_p - init_sl), tick)
        else:
            init_sl = _round_to_tick(curr_p + d_sl, tick)
            tp_price = _round_to_tick(curr_p - self.TP_RATIO * abs(init_sl - curr_p), tick)

        sub_single_cap = float(
            os.environ.get("V2_SUB_MAX_SINGLE_MARGIN_RATIO", str(config.V2_SUB_MAX_SINGLE_MARGIN_RATIO))
        )
        sub_total_cap = float(
            os.environ.get("V2_SUB_MAX_TOTAL_MARGIN_RATIO", str(config.V2_SUB_MAX_TOTAL_MARGIN_RATIO))
        )
        qty, risk_u, size_msg = compute_pod_order_qty(
            sizing_equity=self.ctx.sizing_equity,
            pod_local_equity=self.ctx.sub_equity,
            pod_local_used_margin=self.ctx.sub_used_margin,
            risk_pct_for_symbol=self._risk_pct_for_coin(),
            entry_price=curr_p,
            stop_loss=init_sl,
            face_value=snap.face_value,
            tick_size=tick,
            peak_combined_equity=float(state.get("peak_combined_equity", 0.0)),
            max_single_margin_ratio=sub_single_cap,
            max_total_margin_ratio=sub_total_cap,
        )
        if qty <= 0:
            save_v2_pod_state(self.POD_TAG, self.contract, state)
            return TradeResult(
                action="none",
                message=f"⚠️ [Pod2-N2 子账号] {self.contract} 触发 {target_side.upper()} 但风控拒单: {size_msg}",
                details={"pod": "Pod2_Sub_N2", "reason": size_msg},
            )

        state["was_in_position"] = True
        state["position_side"] = target_side
        state["entry_price"] = curr_p
        state["entry_ts"] = self.ctx.now_ts
        state["stop_loss"] = init_sl
        state["tp_price"] = tp_price
        save_v2_pod_state(self.POD_TAG, self.contract, state)

        return TradeResult(
            action=f"open_{target_side}",
            message=(
                f"⚡ [Pod2-N2 子账号 xunxuntj1] {self.contract} 资金费错位开{'多(现货溢价轧空)' if target_side == 'long' else '空(拥挤费率均值回归)'}\n"
                f"• 24h累计资金费: {f24*100:+.4f}% | 1D宏观: {snap.macro_1d} | 1H_ST: {snap.st_1h_dir}\n"
                f"• 入场参考价: {curr_p} | 初始止损: {init_sl} | 4.0R 限价止盈: {tp_price}\n"
                f"• 子账号权益: {self.ctx.sub_equity:.2f}U (合并总权益 {self.ctx.sizing_equity:.2f}U) | 单笔风险预算: {risk_u:.2f}U"
            ),
            details={
                "pod": "Pod2_Sub_N2",
                "entry": curr_p,
                "stop_loss": init_sl,
                "qty": qty,
                "tp_price": tp_price,
                "risk_usdt": round(risk_u, 2),
                "sig_funding_24h": round(f24, 6),
            },
        )
