"""
Post-ETF V2 Dual-Pod Quantitative Strategy Engine (Pure Non-A1 Architecture).

Architecture:
  - Pod 1 (Main Account): N1_CarryXSec
      Carry-adjusted daily cross-sectional dispersion engine across V2_N1_BASKET.
      Evaluates rebalance & entries within the 00:00 UTC daily close window; trails tighten-only
      4H ATR stop on 4H closes + 1H ATR_Z flash-crash guard; uncapped TP (tp_price=0).
  - Pod 2 (Sub-Account): N2_SafeFund
      Macro-aligned funding microstructure engine across V2_N2_BASKET.
      Evaluates on 1H bar closes; dynamic 1H ATR SL, Limit TP, 1H funding normalization exit,
      configurable max-hold time stop, and per-symbol consecutive-loss cooldown.

Safety & Efficiency Design:
  - Zero hard-coding & zero PII: all thresholds, weights, baskets, and labels resolve dynamically via config/env.
  - Concurrent multi-symbol market-data prefetch via ThreadPoolExecutor (connection-pooled HTTP keep-alive).
  - Flash-wick anti-slippage entry guard (blocks entries when last vs mark price diverges > MAX_MARK_LAST_DEVIATION_PCT).
  - Active circuit-breaker emergency flatten (closes open positions when CIRCUIT_BREAKER_FORCE_CLOSE is enabled).
  - Real-time account equity & initial-margin refresh between multi-symbol trades (eliminates TOCTOU margin overshoot).
"""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import math
import os
import threading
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


def _env_float(name: str, default_val: float) -> float:
    raw = os.environ.get(name)
    return float(raw) if (raw is not None and raw != "") else float(default_val)


def _env_int(name: str, default_val: int) -> int:
    raw = os.environ.get(name)
    return int(raw) if (raw is not None and raw != "") else int(default_val)


def _env_bool(name: str, default_val: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None or raw == "":
        return bool(default_val)
    return raw.strip().lower() == "true"


def _round_to_tick(price: float, tick_size: float) -> float:
    """Round price to exchange contract tick precision."""
    if tick_size <= 0:
        tick_size = 0.01
    rounded = round(price / tick_size) * tick_size
    tick_str = f"{tick_size:.10f}".rstrip("0")
    decimals = len(tick_str.split(".")[1]) if "." in tick_str else 0
    return round(rounded, decimals)


def _resolve_tick_size(client: GateClient, contract: str) -> float:
    """Fetch contract order_price_round with safe centralized config fallback."""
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
    """Return isolated JSON state path for a V2 pod and symbol."""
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
    """Persist per-pod per-symbol auxiliary state atomically via temp file replacement."""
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
    """Strictly closed multi-timeframe indicators, price sanity metrics, and funding sums for one symbol."""
    symbol: str
    valid_1d: bool
    valid_intraday: bool
    diag_msg: str
    current_price: float = 0.0
    mark_price: float = 0.0
    mark_last_deviation_pct: float = 0.0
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
    Provides concurrent market-data prefetching, live margin refresh, and global circuit-breaker enforcement.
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

        self._cache_lock = threading.Lock()
        self._feature_cache: Dict[str, SymbolFeatureSnapshot] = {}
        self._n1_rank_cache: Optional[Dict[str, Any]] = None

        self.main_account: Optional[Dict[str, Any]] = None
        self.sub_account: Optional[Dict[str, Any]] = None
        self.main_equity = 0.0
        self.main_used_margin = 0.0
        self.sub_equity = 0.0
        self.sub_used_margin = 0.0
        self.sub_funded = False
        self.combined_equity = 0.0
        self.sizing_equity = 0.0
        self.cb_locked = False
        self.cb_reason = ""

        self.refresh_accounts()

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

    def refresh_accounts(self) -> None:
        """Fetch latest Main & Sub account balances and initial margins (eliminates inter-trade TOCTOU)."""
        min_sub_usdt = _env_float("V2_SUB_MIN_FUNDED_USDT", config.V2_SUB_MIN_FUNDED_USDT)
        self.main_account = self._safe_get_account(self.main_client, "Main")
        self.sub_account = self._safe_get_account(self.sub_client, "Sub") if self.sub_client else None

        self.main_equity = float(self.main_account.get("total", 0.0) or 0.0) if self.main_account else 0.0
        self.main_used_margin = float(self.main_account.get("initial_margin", 0.0) or 0.0) if self.main_account else 0.0

        self.sub_equity = float(self.sub_account.get("total", 0.0) or 0.0) if self.sub_account else 0.0
        self.sub_used_margin = float(self.sub_account.get("initial_margin", 0.0) or 0.0) if self.sub_account else 0.0
        self.sub_funded = (
            self.sub_client is not None
            and self.sub_account is not None
            and self.sub_equity >= min_sub_usdt
        )

        self.combined_equity = self.main_equity + (self.sub_equity if self.sub_equity > 0 else 0.0)
        self.sizing_equity = self.combined_equity if self.sub_funded else self.main_equity
        self.cb_locked, self.cb_reason = self._evaluate_global_circuit_breaker()

    def _evaluate_global_circuit_breaker(self) -> Tuple[bool, str]:
        """Evaluate permanent circuit breaker lock across combined or main-only funded accounts."""
        cb_lock = load_circuit_breaker_lock()
        if cb_lock.get("locked"):
            return True, (
                f"🚨 永久熔断锁生效中！{cb_lock.get('reason', '')}\n"
                f"触发时间: {cb_lock.get('triggered_at', '未知')}\n"
                f"如需解除，请人工确认后设置 RESET_CIRCUIT_BREAKER=true"
            )

        global_floor = _env_float("GLOBAL_CIRCUIT_BREAKER_EQUITY", config.GLOBAL_CIRCUIT_BREAKER_EQUITY)
        local_main_floor = _env_float("CIRCUIT_BREAKER_EQUITY", config.CIRCUIT_BREAKER_EQUITY)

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

    def prefetch_symbols(self, symbols: Optional[List[str]] = None) -> None:
        """Concurrently prefetch market data & closed indicators for all target symbols via pooled keep-alive HTTP."""
        targets = [s.upper() for s in (symbols or config.V2_N1_BASKET)]
        missing = [s for s in targets if s not in self._feature_cache]
        if len(missing) <= 1:
            for s in missing:
                self.get_symbol_features(s)
            return

        workers = max(1, min(_env_int("V2_PREFETCH_WORKERS", config.V2_PREFETCH_WORKERS), len(missing)))
        with ThreadPoolExecutor(max_workers=workers) as pool:
            list(pool.map(self.get_symbol_features, missing))

    def get_symbol_features(self, symbol: str) -> SymbolFeatureSnapshot:
        """Compute and cache strictly closed 1D, 4H, 1H, and 8H funding features for a symbol."""
        sym = symbol.upper()
        with self._cache_lock:
            if sym in self._feature_cache:
                return self._feature_cache[sym]

        tick_size = _resolve_tick_size(self.main_client, sym)
        face_value = config.get_face_value(sym)
        fallback_fund = _env_float("V2_DEFAULT_FALLBACK_FUNDING_24H", config.V2_DEFAULT_FALLBACK_FUNDING_24H)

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
            with self._cache_lock:
                self._feature_cache[sym] = snap
            return snap

        eff_mark = mark_price if mark_price > 0 else current_price
        mark_dev_pct = abs(current_price - eff_mark) / eff_mark if eff_mark > 0 else 0.0

        # 1. Validate & compute strictly closed 1D metrics
        limit_1d = _env_int("V2_KLINE_1D_LIMIT", config.V2_KLINE_1D_LIMIT)
        min_warmup_1d = _env_int("V2_MIN_1D_WARMUP_BARS", config.V2_MIN_1D_WARMUP_BARS)
        try:
            df_1d_raw = self.main_client.get_candlesticks(sym, "1d", limit=limit_1d)
            d1_err = ""
        except Exception as exc:
            df_1d_raw = pd.DataFrame()
            d1_err = str(exc)

        is_valid_1d, close_1d_val, ema50_1d_val, d1_msg = validate_and_extract_daily_ema50(
            df_1d_raw, pd.Timestamp(self.now_utc), min_warmup_bars=min_warmup_1d
        )
        if not is_valid_1d and d1_err:
            d1_msg = f"{d1_msg} ({d1_err})"

        closed_1d_close_ts = 0
        macro_1d = 0
        ret_14d_last = float("nan")
        blend_sharpe_1d = float("nan")
        sig_fund_1d = fallback_fund
        carry_score_1d = float("nan")

        # Fetch historical 8h funding rates once and compute both 1D and 1H cutoffs locally (saves 50% funding API calls!)
        raw_funding_rates: Optional[List[Dict[str, Any]]] = None
        if hasattr(self.main_client, "get_funding_rates"):
            try:
                fr_res = self.main_client.get_funding_rates(sym, limit=12)
                if isinstance(fr_res, list):
                    raw_funding_rates = fr_res
            except Exception:
                raw_funding_rates = None

        def _funding_sum_before(cutoff_ts: int) -> float:
            if raw_funding_rates is not None:
                if not raw_funding_rates:
                    return fallback_fund
                elig = [float(it["r"]) for it in raw_funding_rates if int(it["t"]) < cutoff_ts]
                if len(elig) >= 3:
                    return float(sum(elig[-3:]))
                return float(sum(elig)) if elig else fallback_fund
            try:
                return float(self.main_client.get_prior_24h_funding(sym, before_ts=cutoff_ts))
            except Exception:
                return fallback_fund

        if is_valid_1d:
            df_1d = _normalize_utc_df(df_1d_raw)
            df_1d_closed = df_1d.loc[(df_1d.index + pd.Timedelta(days=1)) <= self.now_utc].copy()
            last_1d_open_ts = int(df_1d_closed.index[-1].timestamp())
            closed_1d_close_ts = last_1d_open_ts + 86400
            macro_1d = 1 if float(close_1d_val) >= float(ema50_1d_val) else -1

            w_sh7 = _env_float("V2_N1_SH7_WEIGHT", config.V2_N1_SH7_WEIGHT)
            w_sh14 = _env_float("V2_N1_SH14_WEIGHT", config.V2_N1_SH14_WEIGHT)
            carry_pen = _env_float("V2_N1_CARRY_PENALTY_FACTOR", config.V2_N1_CARRY_PENALTY_FACTOR)

            ret_7 = df_1d_closed["close"].pct_change(7)
            ret_14 = df_1d_closed["close"].pct_change(14)
            vol_14 = df_1d_closed["close"].pct_change().rolling(14).std() * np.sqrt(365.0)
            vol_safe = vol_14.replace(0, np.nan)
            sh7 = (ret_7 * np.sqrt(365.0 / 7.0)) / vol_safe
            sh14 = (ret_14 * np.sqrt(365.0 / 14.0)) / vol_safe
            blend_series = w_sh7 * sh7 + w_sh14 * sh14

            ret_14d_last = float(ret_14.iloc[-1])
            blend_sharpe_1d = float(blend_series.iloc[-1])
            sig_fund_1d = _funding_sum_before(closed_1d_close_ts)
            if not math.isnan(blend_sharpe_1d):
                carry_score_1d = blend_sharpe_1d - carry_pen * sig_fund_1d * 365.0

        # 2. Fetch 1H candlesticks & build strictly closed 1H and resampled 4H indicators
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
        sig_fund_1h = fallback_fund
        intra_msg = ""

        limit_1h = _env_int("V2_KLINE_1H_LIMIT", config.V2_KLINE_1H_LIMIT)
        limit_4h_fb = _env_int("V2_KLINE_4H_FALLBACK_LIMIT", config.V2_KLINE_4H_FALLBACK_LIMIT)
        st_period = _env_int("SUPERTREND_PERIOD", config.SUPERTREND_PERIOD)
        st_mult = _env_float("SUPERTREND_MULTIPLIER", config.SUPERTREND_MULTIPLIER)

        try:
            df_1h_raw = self.main_client.get_candlesticks(sym, "1h", limit=limit_1h)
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
                df_4h_raw = self.main_client.get_candlesticks(sym, "4h", limit=limit_4h_fb)
                df_4h_norm = _normalize_utc_df(df_4h_raw)
                df_4h_closed = df_4h_norm.loc[(df_4h_norm.index + pd.Timedelta(hours=4)) <= self.now_utc].copy()

            if len(df_1h_closed) >= 110 and len(df_4h_closed) >= 25:
                st_1h_df = calculate_supertrend(df_1h_closed, st_period, st_mult)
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

                sig_fund_1h = _funding_sum_before(closed_1h_close_ts)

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
            mark_price=eff_mark,
            mark_last_deviation_pct=mark_dev_pct,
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
        with self._cache_lock:
            self._feature_cache[sym] = snap
        return snap

    def get_n1_cross_sectional_targets(self) -> Dict[str, Any]:
        """Compute carry-adjusted daily cross-sectional rankings across V2_N1_BASKET (prefetched concurrently)."""
        if self._n1_rank_cache is not None:
            return self._n1_rank_cache

        basket = list(config.V2_N1_BASKET)
        self.prefetch_symbols(basket)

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

        close_ts_set = {snaps[s].closed_1d_close_ts for s in basket}
        if len(close_ts_set) != 1:
            res = {
                "valid": False,
                "reason": f"多币种最新日线收盘时间不一致: {close_ts_set}",
                "closed_1d_close_ts": 0,
                "scores": [],
                "keep_long": set(),
                "keep_short": set(),
                "long_entries": set(),
                "short_entries": set(),
            }
            self._n1_rank_cache = res
            return res

        top_k = max(1, _env_int("V2_N1_TOP_K", config.V2_N1_TOP_K))
        bot_k = max(0, _env_int("V2_N1_BOT_K", config.V2_N1_BOT_K))
        max_atr_z = _env_float("V2_N1_MAX_ATR_Z", config.V2_N1_MAX_ATR_Z)
        min_short_fund = _env_float("V2_N1_SHORT_MIN_FUNDING_24H", config.V2_N1_SHORT_MIN_FUNDING_24H)

        scores.sort(reverse=True)
        top_slice = scores[:top_k]
        bot_slice = scores[-bot_k:] if bot_k > 0 else []

        keep_long = {sym for _, _, sym in top_slice}
        keep_short = {sym for _, _, sym in bot_slice}
        long_entries = set()
        short_entries = set()

        for _, r14, sym in top_slice:
            sn = snaps[sym]
            if r14 > 0 and sn.macro_1d == 1 and sn.atr_z_1h <= max_atr_z:
                long_entries.add(sym)

        for _, r14, sym in bot_slice:
            sn = snaps[sym]
            if r14 < 0 and sn.macro_1d == -1 and sn.atr_z_1h <= max_atr_z and sn.sig_funding_24h_1d >= min_short_fund:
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
    """Calculate contract quantity enforcing stop-distance floors, drawdown de-risking, and local margin caps."""
    sl_dist = abs(entry_price - stop_loss)
    min_sl_pct = _env_float("MIN_SL_DISTANCE_PCT", config.MIN_SL_DISTANCE_PCT)
    min_dist = max(tick_size * 2.0, entry_price * min_sl_pct)
    if sl_dist < min_dist or entry_price <= 0 or face_value <= 0:
        return 0, 0.0, f"止损距离过窄 ({sl_dist:.6f} < {min_dist:.6f})"

    if sizing_equity <= 0 or pod_local_equity <= 0:
        return 0, 0.0, "账户可用权益不足"

    risk_u = sizing_equity * risk_pct_for_symbol
    dd_start = _env_float("V2_DD_DERISK_START", config.V2_DD_DERISK_START)
    dd_slope = _env_float("V2_DD_DERISK_SLOPE", config.V2_DD_DERISK_SLOPE)
    dd_floor = _env_float("V2_DD_DERISK_FLOOR", config.V2_DD_DERISK_FLOOR)

    if peak_combined_equity > 0 and sizing_equity < peak_combined_equity:
        dd_ratio = (peak_combined_equity - sizing_equity) / peak_combined_equity
        if dd_ratio > dd_start:
            risk_u *= max(dd_floor, 1.0 - dd_ratio * dd_slope)

    max_single_ratio = (
        float(max_single_margin_ratio)
        if max_single_margin_ratio is not None
        else _env_float("MAX_SINGLE_MARGIN_RATIO", config.MAX_SINGLE_MARGIN_RATIO)
    )
    max_total_ratio = (
        float(max_total_margin_ratio)
        if max_total_margin_ratio is not None
        else _env_float("MAX_TOTAL_MARGIN_RATIO", config.MAX_TOTAL_MARGIN_RATIO)
    )
    leverage = float(_env_int("LEVERAGE", config.LEVERAGE) or 10)

    rem_margin = max(0.0, pod_local_equity * max_total_ratio - pod_local_used_margin)
    eff_margin_cap = min(pod_local_equity * max_single_ratio, rem_margin)
    if eff_margin_cap <= 0:
        return 0, risk_u, (
            f"当前账户保证金占用已达上限 (权益 {pod_local_equity:.2f}U, 已用保证金 {pod_local_used_margin:.2f}U)"
        )

    qty_by_risk = int(risk_u / (sl_dist * face_value))
    qty_by_margin = int((eff_margin_cap * leverage) / (entry_price * face_value))
    qty = min(qty_by_risk, qty_by_margin)
    if qty <= 0:
        return 0, risk_u, f"计算张数为 0 (风险预算 {risk_u:.2f}U, 单张面值 {entry_price * face_value:.2f}U)"

    return qty, risk_u, "ok"


class PodN1CarryXSecStrategy:
    """Pod 1 (Main Account): N1_CarryXSec Daily Carry-Adjusted Cross-Sectional Dispersion Engine."""

    POD_TAG = "n1"

    def __init__(self, client: GateClient, contract: str, ctx: DualPodContext):
        self.client = client
        self.contract = contract.upper()
        self.ctx = ctx
        self.pod_label = os.environ.get("V2_POD1_LABEL", config.V2_POD1_LABEL)

    def _atr_trail_mult(self) -> float:
        return _env_float("V2_N1_ATR_TRAIL_MULT", config.V2_N1_ATR_TRAIL_MULT)

    def _risk_pct_per_coin(self) -> float:
        base = _env_float("V2_N1_BASE_RISK_PCT", config.V2_N1_BASE_RISK_PCT)
        scale = _env_float("V2_RISK_SCALE", config.V2_RISK_SCALE)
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
        max_1d_age = _env_int("V2_MAX_1D_SIGNAL_AGE_SEC", config.V2_MAX_1D_SIGNAL_AGE_SEC)
        is_fresh_1d_window = (
            latest_1d_close_ts > 0
            and latest_1d_close_ts > int(state.get("last_processed_1d_close_ts", 0) or 0)
            and 0 <= (self.ctx.now_ts - latest_1d_close_ts) <= max_1d_age
        )

        if (
            latest_1d_close_ts > 0
            and int(state.get("last_processed_1d_close_ts", 0) or 0) == 0
            and (self.ctx.now_ts - latest_1d_close_ts) > max_1d_age
        ):
            state["last_processed_1d_close_ts"] = latest_1d_close_ts

        trail_mult = self._atr_trail_mult()
        em_atr_z = _env_float("V2_EMERGENCY_ATR_Z", config.V2_EMERGENCY_ATR_Z)
        em_atr_mult = _env_float("V2_EMERGENCY_ATR_MULT", config.V2_EMERGENCY_ATR_MULT)

        # ==================== 1. Manage Existing Open Position ====================
        if position is not None:
            side = "long" if int(position["size"]) > 0 else "short"
            qty = abs(int(position["size"]))
            entry_price = float(position["entry_price"])
            curr_p = snap.current_price if snap.current_price > 0 else float(position["mark_price"])
            tick = snap.tick_size

            # Emergency Circuit-Breaker Active Flatten Safeguard
            if self.ctx.cb_locked and _env_bool("CIRCUIT_BREAKER_FORCE_CLOSE", config.CIRCUIT_BREAKER_FORCE_CLOSE):
                state["was_in_position"] = False
                state["position_side"] = None
                save_v2_pod_state(self.POD_TAG, self.contract, state)
                return TradeResult(
                    action="close",
                    message=f"🚨 [{self.pod_label}] 触发全局资金熔断保护，紧急平仓 {self.contract} {side.upper()} {qty}张！\n{self.ctx.cb_reason}",
                    details={
                        "pod": "Pod1_Main_N1",
                        "reason": "circuit_breaker_emergency_flatten",
                        "pnl": float(position.get("unrealised_pnl", 0.0)),
                    },
                )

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
                    opp_side = "short" if side == "long" else "long"
                    opp_set = rank_info["short_entries"] if opp_side == "short" else rank_info["long_entries"]
                    max_dev = _env_float("MAX_MARK_LAST_DEVIATION_PCT", config.MAX_MARK_LAST_DEVIATION_PCT)
                    if (
                        opp_side
                        and self.contract in opp_set
                        and not self.ctx.cb_locked
                        and snap.valid_intraday
                        and snap.mark_last_deviation_pct <= max_dev
                    ):
                        rev_sl = _round_to_tick(
                            (curr_p - trail_mult * snap.atr_4h)
                            if opp_side == "long"
                            else (curr_p + trail_mult * snap.atr_4h),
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
                                    f"🔄 [{self.pod_label}] {self.contract} 00:00 UTC 日频截面调仓反手 → {opp_side.upper()}\n"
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
                            f"📤 [{self.pod_label}] {self.contract} 00:00 UTC 日频截面调仓平仓 "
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

            # 1B. Trailing Stop (4H ATR on new 4H close + 1H ATR_Z Emergency Tighten + Missing SL Self-Heal)
            if snap.valid_intraday:
                candidates: List[float] = []
                is_new_4h = snap.closed_4h_close_ts > int(state.get("last_processed_4h_close_ts", 0) or 0)
                if is_new_4h or server_sl is None:
                    base_ref = snap.close_4h if is_new_4h else entry_price
                    cand_4h = (
                        base_ref - trail_mult * snap.atr_4h
                        if side == "long"
                        else base_ref + trail_mult * snap.atr_4h
                    )
                    candidates.append(_round_to_tick(cand_4h, tick))
                    state["last_processed_4h_close_ts"] = snap.closed_4h_close_ts

                if snap.atr_z_1h > em_atr_z and snap.atr_1h > 0:
                    em_sl = curr_p - em_atr_mult * snap.atr_1h if side == "long" else curr_p + em_atr_mult * snap.atr_1h
                    candidates.append(_round_to_tick(em_sl, tick))

                if candidates:
                    best_cand = max(candidates) if side == "long" else min(candidates)
                    if old_sl is not None:
                        best_cand = max(old_sl, best_cand) if side == "long" else min(old_sl, best_cand)

                    if side == "long":
                        safe_max_sl = _round_to_tick(curr_p - 2.0 * tick, tick)
                        if best_cand >= curr_p and old_sl is not None and curr_p <= old_sl:
                            state["was_in_position"] = False
                            save_v2_pod_state(self.POD_TAG, self.contract, state)
                            return TradeResult(
                                action="close",
                                message=f"🛡️ [{self.pod_label}] {self.contract} 现价 {curr_p} 已击穿跟踪止损 {old_sl}，执行市价保护平仓",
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
                                message=f"🛡️ [{self.pod_label}] {self.contract} 现价 {curr_p} 已击穿跟踪止损 {old_sl}，执行市价保护平仓",
                                details={"pod": "Pod1_Main_N1", "reason": "stop_breach_guard", "pnl": float(position.get("unrealised_pnl", 0.0))},
                            )
                        best_cand = max(best_cand, safe_min_sl)
                        need_update = (server_sl is None) or (old_sl is not None and (old_sl - best_cand) >= tick - 1e-12)

                    if need_update and best_cand > 0:
                        state["stop_loss"] = best_cand
                        save_v2_pod_state(self.POD_TAG, self.contract, state)
                        reason_tag = "自愈补挂服务端止损" if server_sl is None else ("极端波动收紧" if snap.atr_z_1h > em_atr_z else "4H ATR 跟踪收紧")
                        return TradeResult(
                            action="stop_updated",
                            message=(
                                f"🔒 [{self.pod_label}] {self.contract} {side.upper()} {reason_tag}: "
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
                    f"📊 [{self.pod_label}] 持有 {self.contract} {side.upper()} {qty}张 @ {entry_price} "
                    f"(现价 {curr_p}, 止损 {old_sl}, 浮盈 {float(position.get('unrealised_pnl', 0.0)):+.2f}U)"
                ),
                details={"pod": "Pod1_Main_N1", "side": side, "qty": qty, "stop_loss": old_sl},
            )

        # ==================== 2. Flat Position: Check Circuit Breaker & Daily Entry ====================
        if self.ctx.cb_locked:
            save_v2_pod_state(self.POD_TAG, self.contract, state)
            return TradeResult(
                action="circuit_breaker",
                message=f"[{self.pod_label}] {self.ctx.cb_reason}",
                details={"pod": "Pod1_Main_N1", "combined_equity": self.ctx.combined_equity},
            )

        if not rank_info["valid"]:
            save_v2_pod_state(self.POD_TAG, self.contract, state)
            return TradeResult(
                action="none",
                message=f"⏸️ [{self.pod_label}] {self.contract} 截面数据校验未通过，暂停新开仓: {rank_info['reason']}",
                details={"pod": "Pod1_Main_N1", "reason": rank_info["reason"]},
            )

        if not is_fresh_1d_window:
            save_v2_pod_state(self.POD_TAG, self.contract, state)
            score_str = f"{snap.carry_score_1d:.2f}" if not math.isnan(snap.carry_score_1d) else "N/A"
            return TradeResult(
                action="none",
                message=(
                    f"⏳ [{self.pod_label}] {self.contract} 空仓待命 (当前截面分 {score_str}, "
                    f"等待下一个 00:00 UTC 日线收盘调仓窗口)"
                ),
                details={"pod": "Pod1_Main_N1", "carry_score_1d": snap.carry_score_1d},
            )

        target_side = None
        if self.contract in rank_info["long_entries"]:
            target_side = "long"
        elif self.contract in rank_info["short_entries"]:
            target_side = "short"

        if target_side is None:
            state["last_processed_1d_close_ts"] = latest_1d_close_ts
            save_v2_pod_state(self.POD_TAG, self.contract, state)
            return TradeResult(
                action="none",
                message=(
                    f"🔍 [{self.pod_label}] {self.contract} 00:00 UTC 日频截面未入选 "
                    f"(得分={snap.carry_score_1d:.2f}, 14D收益={snap.ret_14d*100:+.2f}%, Macro={snap.macro_1d})"
                ),
                details={"pod": "Pod1_Main_N1", "carry_score_1d": snap.carry_score_1d},
            )

        # Flash-wick / mark-price divergence anti-slippage guard (do NOT mark 1D bar processed so next 5m tick can enter once spread normalizes!)
        max_dev = _env_float("MAX_MARK_LAST_DEVIATION_PCT", config.MAX_MARK_LAST_DEVIATION_PCT)
        if snap.mark_last_deviation_pct > max_dev:
            save_v2_pod_state(self.POD_TAG, self.contract, state)
            return TradeResult(
                action="none",
                message=(
                    f"🛡️ [{self.pod_label}] {self.contract} 最新价 ({snap.current_price}) 与标记价 ({snap.mark_price}) "
                    f"偏离 {snap.mark_last_deviation_pct*100:.2f}% > {max_dev*100:.2f}%，防插针暂缓本轮入场"
                ),
                details={"pod": "Pod1_Main_N1", "reason": "mark_last_deviation_guard"},
            )

        state["last_processed_1d_close_ts"] = latest_1d_close_ts
        state["last_processed_4h_close_ts"] = snap.closed_4h_close_ts

        curr_p = snap.current_price
        tick = snap.tick_size
        init_sl = _round_to_tick(
            (curr_p - trail_mult * snap.atr_4h)
            if target_side == "long"
            else (curr_p + trail_mult * snap.atr_4h),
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
                message=f"⚠️ [{self.pod_label}] {self.contract} 入选 {target_side.upper()} 但风控拒单: {size_msg}",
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
                f"🚀 [{self.pod_label}] {self.contract} 00:00 UTC 截面分化开{'多' if target_side == 'long' else '空'}\n"
                f"• 截面排名: [{rank_summary}]\n"
                f"• 入场参考价: {curr_p} | 初始止损 ({trail_mult}x 4H ATR): {init_sl} | 无固定止盈\n"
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
    """Pod 2 (Sub-Account): N2_SafeFund Macro-Aligned Funding Microstructure Engine."""

    POD_TAG = "n2"

    def __init__(self, client: GateClient, contract: str, ctx: DualPodContext):
        self.client = client
        self.contract = contract.upper()
        self.ctx = ctx
        self.pod_label = os.environ.get("V2_POD2_LABEL", config.V2_POD2_LABEL)

    def _risk_pct_for_coin(self) -> float:
        base = _env_float("V2_N2_BASE_RISK_PCT", config.V2_N2_BASE_RISK_PCT)
        scale = _env_float("V2_RISK_SCALE", config.V2_RISK_SCALE)
        default_w = 1.0 / max(1, len(config.V2_N2_BASKET))
        weight = float(config.V2_N2_WEIGHTS.get(self.contract, default_w))
        return base * scale * weight

    def _reconcile_closed_trades_and_cooldown(self, state: Dict[str, Any]) -> None:
        """Reconcile external SL/TP closes on Sub-Account to update consecutive-loss per-symbol cooldown."""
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

        max_streak = max(1, _env_int("V2_N2_MAX_CONSECUTIVE_LOSSES", config.V2_N2_MAX_CONSECUTIVE_LOSSES))
        cd_sec = int(_env_float("V2_N2_COOLDOWN_HOURS", config.V2_N2_COOLDOWN_HOURS) * 3600)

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
                if state["consecutive_losses"] >= max_streak:
                    state["cooldown_until_ts"] = c_ts + cd_sec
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

        min_sub_usdt = _env_float("V2_SUB_MIN_FUNDED_USDT", config.V2_SUB_MIN_FUNDED_USDT)
        if not self.ctx.sub_funded:
            already_warned = bool(state.get("sub_unfunded_notified", False))
            state["sub_unfunded_notified"] = True
            save_v2_pod_state(self.POD_TAG, self.contract, state)
            first_sym = config.V2_N2_BASKET[0] if config.V2_N2_BASKET else "BTC_USDT"
            action = "cooldown" if (not already_warned and self.contract == first_sym) else "none"
            return TradeResult(
                action=action,
                message=(
                    f"⚠️ [{self.pod_label}] USDT 永续合约账户当前权益为 {self.ctx.sub_equity:.2f}U (< {min_sub_usdt:.0f}U)。\n"
                    f"若资金仍在子账号现货账户，请划转至【子账号 USDT 永续合约】后自动激活 Pod 2！"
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
        max_1h_age = _env_int("V2_MAX_1H_SIGNAL_AGE_SEC", config.V2_MAX_1H_SIGNAL_AGE_SEC)
        is_fresh_1h_bar = (
            latest_1h_close_ts > 0
            and latest_1h_close_ts > int(state.get("last_processed_1h_close_ts", 0) or 0)
            and 0 <= (self.ctx.now_ts - latest_1h_close_ts) < max_1h_age
        )

        max_hold_hours = _env_float("V2_N2_MAX_HOLD_HOURS", config.V2_N2_MAX_HOLD_HOURS)
        max_hold_sec = int(max_hold_hours * 3600)
        sl_atr_mult = _env_float("V2_N2_SL_ATR_MULT", config.V2_N2_SL_ATR_MULT)
        min_sl_pct = _env_float("V2_N2_MIN_SL_PCT", config.V2_N2_MIN_SL_PCT)
        em_atr_z = _env_float("V2_EMERGENCY_ATR_Z", config.V2_EMERGENCY_ATR_Z)
        em_atr_mult = _env_float("V2_EMERGENCY_ATR_MULT", config.V2_EMERGENCY_ATR_MULT)

        # ==================== 1. Manage Existing Open Position ====================
        if position is not None:
            side = "long" if int(position["size"]) > 0 else "short"
            qty = abs(int(position["size"]))
            entry_price = float(position["entry_price"])
            curr_p = snap.current_price if snap.current_price > 0 else float(position["mark_price"])
            tick = snap.tick_size

            if self.ctx.cb_locked and _env_bool("CIRCUIT_BREAKER_FORCE_CLOSE", config.CIRCUIT_BREAKER_FORCE_CLOSE):
                state["was_in_position"] = False
                state["position_side"] = None
                save_v2_pod_state(self.POD_TAG, self.contract, state)
                return TradeResult(
                    action="close",
                    message=f"🚨 [{self.pod_label}] 触发全局资金熔断保护，紧急平仓 {self.contract} {side.upper()} {qty}张！\n{self.ctx.cb_reason}",
                    details={
                        "pod": "Pod2_Sub_N2",
                        "reason": "circuit_breaker_emergency_flatten",
                        "pnl": float(position.get("unrealised_pnl", 0.0)),
                    },
                )

            entry_ts = self._resolve_entry_ts(state)
            state["was_in_position"] = True
            state["position_side"] = side
            state["entry_price"] = entry_price
            state["entry_ts"] = entry_ts

            held_sec = max(0, self.ctx.now_ts - entry_ts)

            # 1A. Configurable Time Stop
            if held_sec >= max_hold_sec:
                state["last_processed_1h_close_ts"] = max(int(state.get("last_processed_1h_close_ts", 0)), latest_1h_close_ts)
                save_v2_pod_state(self.POD_TAG, self.contract, state)
                return TradeResult(
                    action="close",
                    message=(
                        f"⏱️ [{self.pod_label}] {self.contract} {side.upper()} 持仓已满 {held_sec/3600:.1f}h "
                        f"(≥{max_hold_hours:.0f}h 时间止损)，执行平仓"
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
                norm_long_fund = _env_float("V2_N2_NORM_EXIT_LONG_FUND", config.V2_N2_NORM_EXIT_LONG_FUND)
                norm_short_fund = _env_float("V2_N2_NORM_EXIT_SHORT_FUND", config.V2_N2_NORM_EXIT_SHORT_FUND)
                norm_exit = (
                    (side == "long" and snap.st_1h_dir == -1 and f24 > norm_long_fund)
                    or (side == "short" and (snap.st_1h_dir == 1 or f24 < norm_short_fund))
                )
                if norm_exit:
                    save_v2_pod_state(self.POD_TAG, self.contract, state)
                    return TradeResult(
                        action="close",
                        message=(
                            f"📤 [{self.pod_label}] {self.contract} {side.upper()} 1H 资金费率回归/微观反转平仓 "
                            f"(24h资金费={f24*100:+.4f}%, 1H_ST={snap.st_1h_dir})"
                        ),
                        details={
                            "pod": "Pod2_Sub_N2",
                            "reason": "funding_norm_exit",
                            "pnl": float(position.get("unrealised_pnl", 0.0)),
                        },
                    )

            # 1C. Server-Side Stop Self-Healing + 1H ATR_Z Emergency Stop Tighten
            server_sl = extract_active_server_stop(self.client, self.contract, side)
            old_sl = server_sl if server_sl is not None else (float(state.get("stop_loss", 0) or 0) or None)

            if snap.valid_intraday:
                candidates: List[float] = []
                if server_sl is None:
                    d_sl = max(sl_atr_mult * snap.atr_1h, entry_price * min_sl_pct)
                    init_fallback = (entry_price - d_sl) if side == "long" else (entry_price + d_sl)
                    candidates.append(_round_to_tick(init_fallback, tick))

                if snap.atr_z_1h > em_atr_z and snap.atr_1h > 0:
                    em_sl = (curr_p - em_atr_mult * snap.atr_1h) if side == "long" else (curr_p + em_atr_mult * snap.atr_1h)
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
                            message=f"🔒 [{self.pod_label}] {self.contract} {side.upper()} 止损保护更新: {old_sl if old_sl else '无'} → {best_cand}",
                            details={"pod": "Pod2_Sub_N2", "old_stop": old_sl, "stop_loss": best_cand, "qty": qty},
                        )

            save_v2_pod_state(self.POD_TAG, self.contract, state)
            return TradeResult(
                action="hold",
                message=(
                    f"📊 [{self.pod_label}] 持有 {self.contract} {side.upper()} {qty}张 @ {entry_price} "
                    f"(已持仓 {held_sec/3600:.1f}h/{max_hold_hours:.0f}h, 止损 {old_sl}, 浮盈 {float(position.get('unrealised_pnl', 0.0)):+.2f}U)"
                ),
                details={"pod": "Pod2_Sub_N2", "side": side, "qty": qty, "stop_loss": old_sl},
            )

        # ==================== 2. Flat Position: Circuit Breaker, Cooldown & 1H Signal ====================
        if self.ctx.cb_locked:
            save_v2_pod_state(self.POD_TAG, self.contract, state)
            return TradeResult(
                action="circuit_breaker",
                message=f"[{self.pod_label}] {self.ctx.cb_reason}",
                details={"pod": "Pod2_Sub_N2", "combined_equity": self.ctx.combined_equity},
            )

        cd_until = int(state.get("cooldown_until_ts", 0) or 0)
        if self.ctx.now_ts < cd_until:
            rem_h = (cd_until - self.ctx.now_ts) / 3600.0
            cd_h_cfg = _env_float("V2_N2_COOLDOWN_HOURS", config.V2_N2_COOLDOWN_HOURS)
            save_v2_pod_state(self.POD_TAG, self.contract, state)
            return TradeResult(
                action="none",
                message=f"❄️ [{self.pod_label}] {self.contract} 处于连亏 {cd_h_cfg:.0f}h 冷静期 (剩余 {rem_h:.1f}h)",
                details={"pod": "Pod2_Sub_N2", "cooldown_remaining_hours": round(rem_h, 2)},
            )

        if not snap.valid_1d or not snap.valid_intraday:
            save_v2_pod_state(self.POD_TAG, self.contract, state)
            return TradeResult(
                action="none",
                message=f"⏸️ [{self.pod_label}] {self.contract} 数据校验未通过，暂停开仓: {snap.diag_msg}",
                details={"pod": "Pod2_Sub_N2", "reason": snap.diag_msg},
            )

        if not is_fresh_1h_bar:
            save_v2_pod_state(self.POD_TAG, self.contract, state)
            return TradeResult(
                action="none",
                message=(
                    f"⏳ [{self.pod_label}] {self.contract} 空仓监控中 "
                    f"(24h资金费={snap.sig_funding_24h_1h*100:+.4f}%, Macro={snap.macro_1d}, 1H_ST={snap.st_1h_dir})"
                ),
                details={"pod": "Pod2_Sub_N2", "sig_funding_24h": snap.sig_funding_24h_1h},
            )

        neg_fund_th = _env_float("V2_N2_NEG_FUND_24H", config.V2_N2_NEG_FUND_24H)
        pos_fund_th = _env_float("V2_N2_POS_FUND_24H", config.V2_N2_POS_FUND_24H)
        max_atr_z_n2 = _env_float("V2_N2_MAX_ATR_Z", config.V2_N2_MAX_ATR_Z)
        tp_ratio_n2 = _env_float("V2_N2_TP_RATIO", config.V2_N2_TP_RATIO)

        target_side = None
        f24 = snap.sig_funding_24h_1h
        c1h = snap.close_1h

        if snap.atr_z_1h <= max_atr_z_n2 and snap.atr_1h > 0:
            if f24 <= neg_fund_th and snap.st_1h_dir == 1 and c1h >= snap.ema20_4h and snap.macro_1d == 1:
                target_side = "long"
            elif f24 >= pos_fund_th and snap.st_1h_dir == -1 and c1h <= snap.ema20_4h and snap.macro_1d == -1:
                target_side = "short"

        if target_side is None:
            state["last_processed_1h_close_ts"] = latest_1h_close_ts
            save_v2_pod_state(self.POD_TAG, self.contract, state)
            return TradeResult(
                action="none",
                message=(
                    f"🔍 [{self.pod_label}] {self.contract} 1H 收盘未触发资金费错位信号 "
                    f"(24h资金费={f24*100:+.4f}%, Macro={snap.macro_1d}, 1H_ST={snap.st_1h_dir})"
                ),
                details={"pod": "Pod2_Sub_N2", "sig_funding_24h": f24},
            )

        max_dev = _env_float("MAX_MARK_LAST_DEVIATION_PCT", config.MAX_MARK_LAST_DEVIATION_PCT)
        if snap.mark_last_deviation_pct > max_dev:
            save_v2_pod_state(self.POD_TAG, self.contract, state)
            return TradeResult(
                action="none",
                message=(
                    f"🛡️ [{self.pod_label}] {self.contract} 最新价 ({snap.current_price}) 与标记价 ({snap.mark_price}) "
                    f"偏离 {snap.mark_last_deviation_pct*100:.2f}% > {max_dev*100:.2f}%，防插针暂缓本轮入场"
                ),
                details={"pod": "Pod2_Sub_N2", "reason": "mark_last_deviation_guard"},
            )

        state["last_processed_1h_close_ts"] = latest_1h_close_ts

        curr_p = snap.current_price
        tick = snap.tick_size
        d_sl = max(sl_atr_mult * snap.atr_1h, curr_p * min_sl_pct)
        if target_side == "long":
            init_sl = _round_to_tick(curr_p - d_sl, tick)
            tp_price = _round_to_tick(curr_p + tp_ratio_n2 * abs(curr_p - init_sl), tick)
        else:
            init_sl = _round_to_tick(curr_p + d_sl, tick)
            tp_price = _round_to_tick(curr_p - tp_ratio_n2 * abs(init_sl - curr_p), tick)

        sub_single_cap = _env_float("V2_SUB_MAX_SINGLE_MARGIN_RATIO", config.V2_SUB_MAX_SINGLE_MARGIN_RATIO)
        sub_total_cap = _env_float("V2_SUB_MAX_TOTAL_MARGIN_RATIO", config.V2_SUB_MAX_TOTAL_MARGIN_RATIO)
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
                message=f"⚠️ [{self.pod_label}] {self.contract} 触发 {target_side.upper()} 但风控拒单: {size_msg}",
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
                f"⚡ [{self.pod_label}] {self.contract} 资金费错位开{'多(现货溢价轧空)' if target_side == 'long' else '空(拥挤费率均值回归)'}\n"
                f"• 24h累计资金费: {f24*100:+.4f}% | 1D宏观: {snap.macro_1d} | 1H_ST: {snap.st_1h_dir}\n"
                f"• 入场参考价: {curr_p} | 初始止损: {init_sl} | {tp_ratio_n2:.1f}R 限价止盈: {tp_price}\n"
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
