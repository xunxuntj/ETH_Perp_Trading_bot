import datetime
import json
import os
import sys
import time
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
import pandas as pd
import requests

# Load project libraries
from gate_client import GateClient
from telegram_notifier import TelegramNotifier, send_telegram_document

# Load centralized config defaults (zero hard-coded duplication)
from config import (
    CIRCUIT_BREAKER_EQUITY,
    GATE_API_BASE_URL,
    GLOBAL_CIRCUIT_BREAKER_EQUITY,
    MAX_CONSECUTIVE_LOSSES,
    PORTFOLIO_BASKET,
    PORTFOLIO_WEIGHTS,
    REPORT_FALLBACK_INITIAL_CAPITAL,
    RISK_FIXED_AMOUNT as DEFAULT_RISK_FIXED_AMOUNT,
    RISK_MODE as DEFAULT_RISK_MODE,
    RISK_PERCENT as DEFAULT_RISK_PERCENT,
    V2_N1_BASE_RISK_PCT,
    V2_N1_BASKET,
    V2_N2_BASE_RISK_PCT,
    V2_N2_BASKET,
    V2_N2_WEIGHTS,
    V2_RISK_SCALE,
    V2_SUB_MIN_FUNDED_USDT,
    get_default_tick_size,
    get_face_value,
)

# Global Candlestick cache to avoid duplicate API requests
kline_cache: Dict[str, float] = {}


def get_tick_size(contract: str) -> float:
    """Delegate contract tick size lookup to centralized config."""
    return get_default_tick_size(contract)


def get_kline_close(client: GateClient, contract: str, timestamp: int) -> float:
    """Fetch the close price of the 30m candle that aligns with the given timestamp."""
    if timestamp <= 0:
        return 0.0

    aligned_t = (timestamp // 1800) * 1800
    cache_key = f"{contract}_{aligned_t}"
    if cache_key in kline_cache:
        return kline_cache[cache_key]

    target_open_t = aligned_t - 1800
    from_t = aligned_t - 3600
    to_t = aligned_t + 3600

    url = f"{GATE_API_BASE_URL}/futures/usdt/candlesticks"
    params = {
        "contract": contract,
        "interval": "30m",
        "from": from_t,
        "to": to_t,
        "limit": 10,
    }

    try:
        resp = client.session.get(url, params=params, timeout=10)
        if resp.status_code == 200:
            data = resp.json()
            if isinstance(data, list) and len(data) > 0:
                best_item = None
                min_diff = 999999
                for item in data:
                    item_t = int(item.get("t", 0))
                    diff = abs(item_t - target_open_t)
                    if diff < min_diff:
                        min_diff = diff
                        best_item = item
                if best_item and min_diff < 1800:
                    c_val = float(best_item.get("c", 0))
                    kline_cache[cache_key] = c_val
                    return c_val
    except Exception as e:
        print(f"⚠️ Query KLine Close exception ({contract}, time={timestamp}): {e}")

    return 0.0


def get_report_time_window() -> Tuple[datetime.datetime, datetime.datetime, int]:
    """Resolve evaluation time window (start_dt, end_dt, days) from REPORT_DAYS or REPORT_START_TIME."""
    tz_utc8 = datetime.timezone(datetime.timedelta(hours=8))
    report_start_str = os.environ.get("REPORT_START_TIME", "").strip()
    if not report_start_str:
        try:
            from config import REPORT_START_TIME as CFG_START
            report_start_str = CFG_START
        except ImportError:
            report_start_str = "2026-07-28 21:30"

    end_dt = datetime.datetime.now(datetime.timezone.utc)

    days_str = os.environ.get("REPORT_DAYS")
    if days_str and days_str.strip() != "":
        try:
            days = int(days_str)
            if days > 0:
                start_dt = end_dt - datetime.timedelta(days=days)
                return start_dt, end_dt, days
        except ValueError:
            print(f"⚠️ REPORT_DAYS '{days_str}' is invalid, falling back to REPORT_START_TIME.")

    try:
        clean_time_str = report_start_str.strip()
        if len(clean_time_str) == 13:  # YYYY-MM-DD HH
            dt_naive = datetime.datetime.strptime(clean_time_str, "%Y-%m-%d %H")
        else:
            dt_naive = datetime.datetime.strptime(clean_time_str, "%Y-%m-%d %H:%M")
        start_dt = dt_naive.replace(tzinfo=tz_utc8)
    except Exception as e:
        print(f"⚠️ 解析 REPORT_START_TIME '{report_start_str}' 失败: {e}，使用默认值 2026-07-28 21:30")
        dt_naive = datetime.datetime.strptime("2026-07-28 21:30", "%Y-%m-%d %H:%M")
        start_dt = dt_naive.replace(tzinfo=tz_utc8)

    diff_seconds = (end_dt - start_dt).total_seconds()
    days = max(1, int(diff_seconds // 86400))
    return start_dt, end_dt, days


def extract_close_prices_and_size(item: Dict[str, Any]) -> Tuple[str, float, float, float]:
    """
    Extract (side, entry_price, close_price, abs_size) accurately from Gate.io PositionClose record.
    In Gate.io API v4 PositionClose:
    - long_price = average buy fill price, short_price = average sell fill price.
    - When side == 'long': entry is long_price, exit is short_price.
    - When side == 'short': entry is short_price, exit is long_price.
    - Position size is exposed via accum_size / max_size (or legacy accumulated_size / size).
    """
    raw_side = str(item.get("side", "") or "").strip().lower()
    long_px = float(item.get("long_price", 0) or 0.0)
    short_px = float(item.get("short_price", 0) or 0.0)
    explicit_px = float(item.get("price", 0) or item.get("close_price", 0) or 0.0)

    raw_sz = None
    for key in ("accum_size", "max_size", "accumulated_size", "size"):
        val = item.get(key)
        if val not in (None, "", 0, "0", 0.0, "0.0"):
            raw_sz = val
            break
    size_signed = float(raw_sz or 0.0)
    abs_size = abs(size_signed)

    if raw_side in ("long", "short"):
        side = raw_side
    elif size_signed != 0:
        side = "long" if size_signed > 0 else "short"
    else:
        side = "long" if long_px > 0 else "short"

    if side == "long":
        entry_price = long_px or float(item.get("entry_price", 0) or 0.0) or short_px
        close_price = short_px or explicit_px
    else:
        entry_price = short_px or float(item.get("entry_price", 0) or 0.0) or long_px
        close_price = long_px or explicit_px

    return side, entry_price, close_price, abs_size


def fetch_all_position_closes(
    client: GateClient,
    contract: str,
    start_dt: datetime.datetime,
    end_dt: datetime.datetime,
) -> pd.DataFrame:
    """Paginate through Gate.io API to retrieve closed positions for a specific contract."""
    all_closes = []
    limit = 100

    to_timestamp = int(end_dt.timestamp())
    start_timestamp = int(start_dt.timestamp())

    url_path = "/api/v4/futures/usdt/position_close"
    full_url = f"{GATE_API_BASE_URL}/futures/usdt/position_close"

    max_pages = 50
    page = 0

    print(f"🔍 Fetching position closes for {contract}...")

    last_timestamp = to_timestamp
    while to_timestamp > start_timestamp and page < max_pages:
        page += 1
        query_string = f"contract={contract}&limit={limit}&to={to_timestamp}"

        headers = client._sign("GET", url_path, query_string, "")
        params = {"contract": contract, "limit": limit, "to": to_timestamp}

        try:
            resp = client.session.get(full_url, params=params, headers=headers, timeout=15)
            if resp.status_code != 200:
                print(f"❌ API Request failed for {contract} status={resp.status_code}: {client._redact(resp.text)}")
                break

            data = resp.json()
            if not data or not isinstance(data, list):
                break

            page_closes = []
            min_time_in_page = to_timestamp

            for item in data:
                item_contract = item.get("contract", "")
                if item_contract and item_contract != contract:
                    continue

                t = int(item.get("time", 0))
                if t < min_time_in_page:
                    min_time_in_page = t

                if t < start_timestamp:
                    continue

                first_open_time = int(item.get("first_open_time", 0))
                side, entry_price, close_price, abs_size = extract_close_prices_and_size(item)

                # Slippage calculations
                sig_open_price = get_kline_close(client, contract, first_open_time) if first_open_time > 0 else 0.0
                sig_close_price = get_kline_close(client, contract, t)

                open_slippage = 0.0
                close_slippage = 0.0
                if sig_open_price > 0 and entry_price > 0:
                    open_slippage = (entry_price - sig_open_price) if side == "long" else (sig_open_price - entry_price)
                if sig_close_price > 0 and close_price > 0:
                    close_slippage = (sig_close_price - close_price) if side == "long" else (close_price - sig_close_price)

                total_slippage = max(0.0, open_slippage) + max(0.0, close_slippage)

                pnl = float(item.get("pnl", 0))
                pnl_pnl = float(item.get("pnl_pnl", 0))
                pnl_fee = float(item.get("pnl_fee", 0))
                funding_fee = pnl - pnl_pnl - pnl_fee

                duration_sec = (t - first_open_time) if first_open_time > 0 else 0

                page_closes.append(
                    {
                        "time": t,
                        "datetime": datetime.datetime.fromtimestamp(t, tz=datetime.timezone.utc).strftime("%Y-%m-%d %H:%M"),
                        "side": side,
                        "pnl": pnl,
                        "pnl_pnl": pnl_pnl,
                        "pnl_fee": pnl_fee,
                        "funding_fee": funding_fee,
                        "text": item.get("text", ""),
                        "entry_price": entry_price,
                        "close_price": close_price,
                        "duration_sec": duration_sec,
                        "open_slippage": open_slippage,
                        "close_slippage": close_slippage,
                        "total_slippage": total_slippage,
                        "size": abs_size,
                        "symbol": contract,
                    }
                )

            if not page_closes:
                break

            all_closes.extend(page_closes)

            if min_time_in_page >= to_timestamp:
                to_timestamp -= 1
            else:
                to_timestamp = min_time_in_page - 1

            if to_timestamp >= last_timestamp:
                to_timestamp = last_timestamp - 1
            last_timestamp = to_timestamp

            time.sleep(0.05)

        except Exception as e:
            print(f"❌ Exception fetching {contract} page: {str(e)}")
            break

    if not all_closes:
        return pd.DataFrame()

    df = pd.DataFrame(all_closes)
    df = df.sort_values("time").reset_index(drop=True)
    return df


def fetch_live_open_positions(
    main_client: GateClient,
    sub_client: Optional[GateClient],
    active_basket: List[str],
    sub_basket_set: set,
    is_v2: bool,
) -> List[Dict[str, Any]]:
    """Fetch currently open positions across Main (Pod 1) and optional Sub-Account (Pod 2)."""
    open_positions: List[Dict[str, Any]] = []
    targets: List[Tuple[str, GateClient, List[str]]] = [
        ("主-N1" if is_v2 else "主账号", main_client, active_basket),
    ]
    if sub_client is not None:
        sub_symbols = [s for s in active_basket if s in sub_basket_set]
        targets.append(("子-N2", sub_client, sub_symbols))

    for pod_label, cli, symbols in targets:
        for sym in symbols:
            try:
                pos = cli.get_positions(sym)
                if not pos or not isinstance(pos, dict):
                    continue
                sz = int(float(pos.get("size", 0) or 0))
                if sz == 0:
                    continue
                entry_px = float(pos.get("entry_price", 0) or 0.0)
                mark_px = float(pos.get("mark_price", 0) or 0.0)
                upnl = float(pos.get("unrealised_pnl", 0) or 0.0)
                margin = float(pos.get("margin", 0) or pos.get("initial_margin", 0) or 0.0)
                open_positions.append(
                    {
                        "pod": pod_label,
                        "symbol": sym,
                        "side": "long" if sz > 0 else "short",
                        "size": abs(sz),
                        "entry_price": entry_px,
                        "mark_price": mark_px,
                        "unrealised_pnl": upnl,
                        "margin": margin,
                    }
                )
            except Exception as exc:
                print(f"⚠️ Open position query skipped for [{pod_label}] {sym}: {exc}")

    return open_positions


def format_duration(seconds: float) -> str:
    """Format hold duration from seconds to human-readable string."""
    if seconds <= 0:
        return "N/A"
    h = int(seconds // 3600)
    m = int((seconds % 3600) // 60)
    if h > 0:
        return f"{h}h {m}m"
    return f"{m}m"


def calculate_single_asset_stats(df: pd.DataFrame, symbol: str, initial_capital: float) -> Dict[str, Any]:
    """Calculate realized performance and friction statistics for a single contract."""
    if df.empty:
        return {
            "total_pnl": 0.0,
            "total_trades": 0,
            "win_count": 0,
            "loss_count": 0,
            "win_rate": 0.0,
            "ratio_avg_win_loss": 0.0,
            "profit_factor": 0.0,
            "max_win": 0.0,
            "max_loss": 0.0,
            "max_losing_streak": 0,
            "total_slippage_tax": 0.0,
            "avg_slippage_ticks": 0.0,
            "total_funding_fee": 0.0,
            "avg_win_hold_str": "N/A",
            "avg_loss_hold_str": "N/A",
            "long_count": 0,
            "short_count": 0,
        }

    total_trades = len(df)
    profitable_trades = df[df["pnl"] > 0]
    losing_trades = df[df["pnl"] <= 0]

    win_count = len(profitable_trades)
    loss_count = len(losing_trades)
    win_rate = win_count / total_trades if total_trades > 0 else 0.0

    avg_win = profitable_trades["pnl"].mean() if win_count > 0 else 0.0
    avg_loss = abs(losing_trades["pnl"].mean()) if loss_count > 0 else 0.0

    total_gains = profitable_trades["pnl"].sum()
    total_losses = abs(losing_trades["pnl"].sum())
    profit_factor = total_gains / total_losses if total_losses > 0 else (float("inf") if total_gains > 0 else 0.0)
    ratio_avg_win_loss = avg_win / avg_loss if avg_loss > 0 else (float("inf") if avg_win > 0 else 0.0)

    total_pnl = df["pnl"].sum()

    face_value = get_face_value(symbol)
    tick_size = get_tick_size(symbol)

    total_slippage_tax = 0.0
    total_slippage_ticks = 0.0
    for _, row in df.iterrows():
        tax = row["total_slippage"] * row["size"] * face_value
        total_slippage_tax += tax
        total_slippage_ticks += row["total_slippage"] / tick_size if tick_size > 0 else 0.0

    avg_slippage_ticks = total_slippage_ticks / total_trades if total_trades > 0 else 0.0
    total_funding_fee = df["funding_fee"].sum()

    is_loss = df["pnl"] <= 0
    max_losing_streak = is_loss.groupby((~is_loss).cumsum()).cumsum().max()
    if pd.isna(max_losing_streak):
        max_losing_streak = 0

    win_durations = df[df["pnl"] > 0]["duration_sec"]
    loss_durations = df[df["pnl"] <= 0]["duration_sec"]

    avg_win_hold = win_durations.mean() if len(win_durations) > 0 else 0
    avg_loss_hold = loss_durations.mean() if len(loss_durations) > 0 else 0

    long_count = len(df[df["side"] == "long"])
    short_count = len(df[df["side"] == "short"])

    pf_val = None if np.isinf(profit_factor) else profit_factor
    wl_val = None if np.isinf(ratio_avg_win_loss) else ratio_avg_win_loss

    return {
        "total_pnl": float(total_pnl),
        "total_trades": int(total_trades),
        "win_count": int(win_count),
        "loss_count": int(loss_count),
        "win_rate": float(win_rate),
        "ratio_avg_win_loss": wl_val,
        "profit_factor": pf_val,
        "max_win": float(df["pnl"].max() if win_count > 0 else 0.0),
        "max_loss": float(df["pnl"].min() if loss_count > 0 else 0.0),
        "max_losing_streak": int(max_losing_streak),
        "total_slippage_tax": float(total_slippage_tax),
        "avg_slippage_ticks": float(avg_slippage_ticks),
        "total_funding_fee": float(total_funding_fee),
        "avg_win_hold_str": format_duration(avg_win_hold),
        "avg_loss_hold_str": format_duration(avg_loss_hold),
        "long_count": int(long_count),
        "short_count": int(short_count),
    }


def generate_portfolio_rules(
    total_pnl: float,
    win_rate: float,
    wl_ratio: float,
    max_dd: float,
    current_losing_streak: int,
    asset_stats: dict,
    pf: float,
    total_trades: int,
    is_v2: bool = False,
    current_equity: float = 0.0,
    cb_floor: float = 0.0,
) -> Tuple[str, list]:
    """Portfolio Rules Diagnostics Engine (supports both V2 Dual-Pod and V1 SuperTrend)."""
    win_rate_pct = win_rate * 100
    is_circuit_broken = False

    if is_v2:
        if cb_floor > 0 and current_equity > 0 and current_equity <= cb_floor:
            rule_text = (
                f"<span class='text-brand-danger font-bold text-lg'>"
                f"🚨 触发主子合并总权益全局熔断线 ({current_equity:.2f}U ≤ {cb_floor:.2f}U)！请检查系统状态！</span><br>"
            )
            is_circuit_broken = True
        elif total_pnl >= 0:
            rule_text = f"🟢 <b>组合表现</b>: V2 双核组合在评估期内实现 <b>已平仓净利 (+{total_pnl:.2f} USDT)</b>。 "
        else:
            rule_text = f"🔴 <b>组合表现</b>: V2 双核组合在评估期内处于 <b>已平仓回撤 ({total_pnl:.2f} USDT)</b>。 "
        rule_text += (
            "当前运行 <b>N1 日频截面动量 (5×20%) + N2 1H 资金费极值反转 (40/30/30%)</b> 纯非 A1 双账户隔离架构，"
            "通过低相关双引擎互补获取趋势与拥挤度均值回归收益。"
        )
    else:
        if current_losing_streak >= MAX_CONSECUTIVE_LOSSES:
            rule_text = "<span class='text-brand-danger font-bold text-lg'>🚨 触发账户连亏熔断阈值！请检查系统运行状态！</span><br>"
            is_circuit_broken = True
        elif total_pnl > 0:
            rule_text = f"🟢 <b>组合表现</b>: 投资组合在评估期内实现 <b>盈利 (+{total_pnl:.2f} USDT)</b>。 "
        else:
            rule_text = f"🔴 <b>组合表现</b>: 投资组合在评估期内处于 <b>亏损 ({total_pnl:.2f} USDT)</b>。 "

        if win_rate_pct < 45 and wl_ratio > 1.8:
            rule_text += "本组合体现典型的 <b>趋势跟踪特性</b> (SuperTrend+ADX)，通过高盈亏比弥补低胜率。在长周期内表现稳定。"
        else:
            rule_text += "多资产分散化配置降低了整体波动，资金调配平稳。"

    risk_advice = []

    for symbol, stats in asset_stats.items():
        name = symbol.split("_")[0]
        if stats.get("total_trades", 0) > 0:
            avg_slip_ticks = stats.get("avg_slippage_ticks", 0.0)
            if avg_slip_ticks > 15.0:
                risk_advice.append(
                    f"<span class='text-brand-danger font-bold'>⚠️ {name} 异常执行滑点！</span> "
                    f"平均每单滑点 {avg_slip_ticks:.1f} Ticks，滑点税偏高，建议关注流动性与挂单成交比例。"
                )
            else:
                risk_advice.append(
                    f"✅ <b>{name} 滑点损耗</b>: 平均每单滑点 {avg_slip_ticks:.1f} Ticks，在正常流动性范围内。"
                )

    if pf is None or pf == float("inf"):
        risk_advice.append("👑 <b>组合获利因子评估</b>: 卓越/无回撤 (PF: ∞) — 期间无任何亏损笔数。")
    elif total_trades < 8:
        risk_advice.append(
            f"ℹ️ <b>样本量提示</b>: 当前统计窗口仅 {total_trades} 笔已平仓交易 (PF: {pf:.2f})，样本尚处冷启动积累阶段，建议观察完整月度周期。"
        )
    elif pf < 1.0:
        risk_advice.append(
            f"<span class='text-brand-danger font-bold'>💀 组合获利因子评估: 期望值为负 (PF: {pf:.2f})</span> "
            "— 策略总盈利暂未覆盖总亏损，建议结合回撤缩仓系数与市场震荡度复盘。"
        )
    elif pf < 1.25:
        risk_advice.append(
            f"<span class='text-brand-warning font-bold'>⚠️ 组合获利因子评估: 边际生存 (PF: {pf:.2f})</span> "
            "— 扣除手续费及亏损后利润较薄，需关注摩擦损耗。"
        )
    elif pf < 1.5:
        risk_advice.append(f"🟡 <b>组合获利因子评估</b>: 合格/基本盈利 (PF: {pf:.2f}) — 策略实现基本盈亏覆盖。")
    elif pf < 2.0:
        risk_advice.append(f"🟢 <b>组合获利因子评估</b>: 良好/稳健特征 (PF: {pf:.2f}) — 收益稳健覆盖风险。")
    else:
        risk_advice.append(f"🚀 <b>组合获利因子评估</b>: 优秀/高效盈利 (PF: {pf:.2f}) — 多资产双核风险对冲机制高效运作。")

    if cb_floor > 0 and current_equity > cb_floor:
        risk_advice.append(
            f"🛡️ <b>全局熔断安全缓冲</b>: 当前权益 {current_equity:.2f} U，高于熔断线 ({cb_floor:.0f} U) <b>+{current_equity - cb_floor:.2f} U</b>。"
        )
    if current_losing_streak > 0 and not is_circuit_broken:
        risk_advice.append(f"⚠️ <b>近期连亏提示</b>: 组合当前连续 {current_losing_streak} 笔平仓为负，请留意风控水位与回撤缩仓保护。")

    return rule_text, risk_advice


def fetch_ai_portfolio_report(
    df_comb: pd.DataFrame,
    total_trades: int,
    win_rate: float,
    total_pnl: float,
    total_fee: float,
    wl_ratio: float,
    pf: float,
    max_dd: float,
    asset_stats: dict,
    strategy_title: str,
    active_basket: List[str],
) -> str:
    """Optional LLM-powered portfolio diagnostic summary."""
    api_key = os.environ.get("AI_API_KEY") or os.environ.get("OPENAI_API_KEY")
    if not api_key:
        return ""

    api_url = os.environ.get("AI_API_URL", "https://api.openai.com/v1/chat/completions")
    model = os.environ.get("AI_MODEL", "gpt-4o-mini")

    recent_summary = (
        df_comb[["datetime", "symbol", "side", "pnl", "text"]].tail(12).to_string()
        if not df_comb.empty
        else "无"
    )

    asset_lines = []
    for sym, st in asset_stats.items():
        pf_val = st.get("profit_factor")
        pf_str = f"{pf_val:.2f}" if pf_val is not None else "N/A"
        asset_lines.append(
            f"    - {sym}: 净盈亏 {st.get('total_pnl', 0.0):.2f} USDT, 交易数 {st.get('total_trades', 0)}, "
            f"胜率 {st.get('win_rate', 0.0)*100:.2f}%, 获利因子 {pf_str}, 滑点 {st.get('avg_slippage_ticks', 0.0):.1f} Ticks"
        )
    asset_summary_str = "\n".join(asset_lines)

    prompt = f"""
    你是一个资深的数字货币量化交易策略投资经理。下面是自动化交易机器人在 {strategy_title} ({', '.join(active_basket)}) 的实盘交易评估指标。

    评估指标:
    - 组合交易笔数: {total_trades} 笔
    - 组合整体胜率: {win_rate*100:.2f}%
    - 组合累计净盈亏: {total_pnl:.2f} USDT
    - 手续费总额: {total_fee:.2f} USDT
    - 组合获利因子 (Profit Factor): {pf if pf is not None else 'N/A'}
    - 组合最大回撤: {max_dd*100:.2f}%

    分币种表现:
{asset_summary_str}

    最近12笔交易历史:
    {recent_summary}

    请结合上述真实实盘数据，生成一份简明直击痛点的组合诊断报告：
    1. 指出当前策略在多资产表现上的优劣异同；
    2. 评估摩擦损耗占比和胜率盈亏比组合是否合理；
    3. 给出观察重点或风控建议。
    字数限制 350 字以内，语气客观、简练、专业。
    """

    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }
    body = {
        "model": model,
        "messages": [{"role": "user", "content": prompt}],
        "temperature": 0.3,
    }

    try:
        resp = requests.post(api_url, headers=headers, json=body, timeout=20)
        if resp.status_code == 200:
            return resp.json()["choices"][0]["message"]["content"].strip()
        print(f"⚠️ AI Server error status={resp.status_code}")
        return f"AI 诊断暂时不可用 (API 返回错误 {resp.status_code})"
    except Exception as e:
        print(f"⚠️ Failed to get AI analysis: {str(e)}")
        return "AI 诊断暂时不可用 (连接异常)"


def build_strategy_metadata(is_v2: bool, active_basket: List[str], sub_basket_set: set) -> Dict[str, Any]:
    """Build strategy-aware display labels and per-symbol weight tags."""
    risk_scale = float(os.environ.get("V2_RISK_SCALE", str(V2_RISK_SCALE)))
    global_cb = float(os.environ.get("GLOBAL_CIRCUIT_BREAKER_EQUITY", str(GLOBAL_CIRCUIT_BREAKER_EQUITY)))
    local_cb = float(os.environ.get("CIRCUIT_BREAKER_EQUITY", str(CIRCUIT_BREAKER_EQUITY)))

    if is_v2:
        n1_pct = int(round(100.0 / max(1, len(active_basket))))
        weight_labels = {}
        weights_numeric = {}
        for sym in active_basket:
            if sym in sub_basket_set:
                n2_pct = int(round(V2_N2_WEIGHTS.get(sym, 0.0) * 100))
                weight_labels[sym] = f"N1:{n1_pct}%+N2:{n2_pct}%"
            else:
                weight_labels[sym] = f"N1:{n1_pct}%"
            weights_numeric[sym] = round(1.0 / max(1, len(active_basket)), 4)

        return {
            "mode": "v2_post_etf",
            "strategy_title": "Gate.io 实盘 V2 Post-ETF 双核组合战报",
            "strategy_subtitle": (
                f"Pod 1 主账号 N1 截面动量 ({len(active_basket)}×{n1_pct}%) + "
                f"Pod 2 子账号 N2 资金费反转 (BTC 40%/ETH 30%/SOL 30%) | 凯利缩放 {risk_scale:.1f}x"
            ),
            "header_badge": f"实盘 V2 双核 {len(active_basket)} 币数据已合并",
            "weight_labels": weight_labels,
            "weights": weights_numeric,
            "risk_scale": risk_scale,
            "cb_floor": global_cb,
        }

    weight_labels = {sym: f"{int(round(PORTFOLIO_WEIGHTS.get(sym, 0.0) * 100))}%" for sym in active_basket}
    return {
        "mode": "v1_supertrend",
        "strategy_title": "Gate.io 实盘 V1 Post-ETF 多资产战报",
        "strategy_subtitle": f"整合 {', '.join(active_basket)} 实盘平仓记录，多维度深度解析量化策略组合表现",
        "header_badge": f"实盘 {len(active_basket)} 币组合数据已合并",
        "weight_labels": weight_labels,
        "weights": dict(PORTFOLIO_WEIGHTS),
        "risk_scale": 1.0,
        "cb_floor": local_cb,
    }


def compute_trade_one_r(
    equity_at_entry: float,
    symbol: str,
    trade_text: str,
    is_v2: bool,
    n1_count: int,
    risk_scale: float,
) -> float:
    """Compute 1R risk dollar denominator for an individual closed trade."""
    if is_v2:
        if "[Sub-N2]" in str(trade_text or ""):
            sym_w = float(V2_N2_WEIGHTS.get(symbol, 1.0 / 3.0))
            one_r = equity_at_entry * V2_N2_BASE_RISK_PCT * risk_scale * sym_w
        else:
            one_r = equity_at_entry * (V2_N1_BASE_RISK_PCT * risk_scale / max(1, n1_count))
    else:
        sym_w = float(PORTFOLIO_WEIGHTS.get(symbol, 1.0))
        if DEFAULT_RISK_MODE == "percent":
            one_r = equity_at_entry * DEFAULT_RISK_PERCENT * sym_w
        else:
            one_r = DEFAULT_RISK_FIXED_AMOUNT * sym_w
    return one_r if one_r > 0 else 5.0


def main() -> None:
    api_key = os.environ.get("GATE_API_KEY")
    api_secret = os.environ.get("GATE_API_SECRET")

    if not api_key or not api_secret:
        print("❌ Error: Missing GATE_API_KEY or GATE_API_SECRET environment variables!")
        sys.exit(1)

    client = GateClient(api_key, api_secret)
    sub_key = os.environ.get("GATE_SUB_API_KEY", "").strip()
    sub_secret = os.environ.get("GATE_SUB_API_SECRET", "").strip()
    sub_client = GateClient(sub_key, sub_secret) if (sub_key and sub_secret) else None

    strategy_mode = os.environ.get("STRATEGY_MODE", "v2_post_etf").strip().lower()
    is_v2 = strategy_mode == "v2_post_etf" or sub_client is not None
    active_basket = list(V2_N1_BASKET) if is_v2 else list(PORTFOLIO_BASKET)
    sub_basket_set = set(V2_N2_BASKET)
    meta = build_strategy_metadata(is_v2, active_basket, sub_basket_set)

    start_dt, end_dt, days = get_report_time_window()
    print("=" * 60)
    print(f"🚀 Rebuilding {meta['strategy_title']} (Basket: {', '.join(active_basket)})...")
    print(f"📅 Evaluation Period: {days} days")
    print(f"⏱ Time Window: {start_dt.strftime('%Y-%m-%d %H:%M %z')} ~ {end_dt.strftime('%Y-%m-%d %H:%M %z')}")
    print("=" * 60)

    # 1. Query closed positions across Main + optional Sub-account
    asset_dfs: Dict[str, pd.DataFrame] = {}
    asset_stats: Dict[str, Dict[str, Any]] = {}
    all_empty = True

    for symbol in active_basket:
        df_main = fetch_all_position_closes(client, symbol, start_dt, end_dt)
        df_sub = pd.DataFrame()
        if sub_client is not None and symbol in sub_basket_set:
            try:
                df_sub = fetch_all_position_closes(sub_client, symbol, start_dt, end_dt)
                if not df_sub.empty:
                    df_sub["text"] = "[Sub-N2] " + df_sub["text"].astype(str)
            except Exception as sub_err:
                print(f"⚠️ Sub-account position closes fetch skipped for {symbol}: {sub_err}")
        frames = [d for d in (df_main, df_sub) if not d.empty]
        df_sym = pd.concat(frames, ignore_index=True).sort_values("time").reset_index(drop=True) if frames else pd.DataFrame()
        if not df_sym.empty:
            df_sym["symbol"] = symbol
            all_empty = False
        asset_dfs[symbol] = df_sym

    # 2. Fetch live Main + Sub account balances & active open positions
    main_equity = 0.0
    sub_equity = 0.0
    total_unrealised_pnl = 0.0
    sub_funded = False
    try:
        acct = client.get_account()
        main_equity = float(acct.get("total", REPORT_FALLBACK_INITIAL_CAPITAL) or 0.0)
        total_unrealised_pnl += float(acct.get("unrealised_pnl", 0.0) or 0.0)
        if sub_client is not None:
            try:
                sub_acct = sub_client.get_account()
                sub_equity = float(sub_acct.get("total", 0.0) or 0.0)
                total_unrealised_pnl += float(sub_acct.get("unrealised_pnl", 0.0) or 0.0)
                sub_funded = sub_equity >= V2_SUB_MIN_FUNDED_USDT
            except Exception as sub_eq_err:
                print(f"⚠️ Failed to fetch sub-account balance: {sub_eq_err}")
        live_wallet_equity = main_equity + max(0.0, sub_equity)
    except Exception as e:
        print(f"⚠️ Failed to fetch current account total balance, fallback to {REPORT_FALLBACK_INITIAL_CAPITAL:.1f} U: {e}")
        main_equity = REPORT_FALLBACK_INITIAL_CAPITAL
        live_wallet_equity = REPORT_FALLBACK_INITIAL_CAPITAL

    live_dynamic_equity = live_wallet_equity + total_unrealised_pnl
    open_positions = fetch_live_open_positions(client, sub_client, active_basket, sub_basket_set, is_v2)

    cb_floor = meta["cb_floor"] if (not is_v2 or sub_funded) else float(os.environ.get("CIRCUIT_BREAKER_EQUITY", str(CIRCUIT_BREAKER_EQUITY)))
    account_summary = {
        "is_v2": is_v2,
        "main_equity": float(main_equity),
        "sub_equity": float(sub_equity),
        "sub_funded": bool(sub_funded),
        "wallet_equity": float(live_wallet_equity),
        "unrealised_pnl": float(total_unrealised_pnl),
        "dynamic_equity": float(live_dynamic_equity),
        "cb_floor": float(cb_floor),
        "cb_buffer": float(live_dynamic_equity - cb_floor),
    }

    if all_empty:
        print("⚠️ No closed trading data found for any basket symbol in this period.")
        initial_capital = float(live_wallet_equity) if live_wallet_equity > 0 else REPORT_FALLBACK_INITIAL_CAPITAL
        for symbol in active_basket:
            asset_stats[symbol] = calculate_single_asset_stats(pd.DataFrame(), symbol, initial_capital)

        open_hint = (
            f"当前共有 {len(open_positions)} 笔在途持仓（浮动盈亏 {total_unrealised_pnl:+.2f} U），尚无已平仓结算记录。"
            if open_positions
            else "当前空仓待机中，期间尚无已平仓结算记录。"
        )
        report_dict = {
            "strategy_mode": meta["mode"],
            "strategy_title": meta["strategy_title"],
            "strategy_subtitle": meta["strategy_subtitle"],
            "header_badge": meta["header_badge"],
            "days": days,
            "start_date": start_dt.strftime("%Y-%m-%d"),
            "end_date": end_dt.strftime("%Y-%m-%d"),
            "generation_time": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC"),
            "basket": active_basket,
            "weights": meta["weights"],
            "weight_labels": meta["weight_labels"],
            "account_summary": account_summary,
            "open_positions": open_positions,
            "total_trades": 0,
            "win_count": 0,
            "loss_count": 0,
            "win_rate": 0.0,
            "total_pnl": 0.0,
            "initial_capital": float(initial_capital),
            "current_equity": float(live_dynamic_equity),
            "return_rate": 0.0,
            "annualized_return": 0.0,
            "total_fee": 0.0,
            "profit_factor": 0.0,
            "ratio_avg_win_loss": 0.0,
            "max_drawdown": 0.0,
            "sharpe_ratio": 0.0,
            "current_drawdown": 0.0,
            "current_drawdown_pct": 0.0,
            "max_losing_streak": 0,
            "current_losing_streak": 0,
            "avg_win_hold_str": "N/A",
            "avg_loss_hold_str": "N/A",
            "total_slippage_tax": 0.0,
            "total_funding_fee": 0.0,
            "friction_ratio": 0.0,
            "chart_labels": [],
            "chart_data": [],
            "asset_chart_data": {sym: [] for sym in active_basket},
            "rule_analysis": f"评估期内 {meta['strategy_title']} ({', '.join(active_basket)}) {open_hint}",
            "risk_advice": [
                f"🛡️ <b>全局熔断安全缓冲</b>: 当前总权益 {live_dynamic_equity:.2f} U，高于熔断线 ({cb_floor:.0f} U) <b>+{live_dynamic_equity - cb_floor:.2f} U</b>。"
            ],
            "ai_analysis": "",
            "asset_stats": asset_stats,
            "btc_stats": asset_stats.get("BTC_USDT", {}),
            "eth_stats": asset_stats.get("ETH_USDT", {}),
            "trades": [],
        }
    else:
        dfs_to_concat = [df for df in asset_dfs.values() if not df.empty]
        df_comb = pd.concat(dfs_to_concat, ignore_index=True).sort_values("time").reset_index(drop=True)

        total_pnl = float(df_comb["pnl"].sum())
        total_fee = float(df_comb["pnl_fee"].sum())

        initial_capital = live_wallet_equity - total_pnl
        if initial_capital <= 0:
            initial_capital = REPORT_FALLBACK_INITIAL_CAPITAL

        return_rate = total_pnl / initial_capital if initial_capital > 0 else 0.0
        annualized_return = return_rate * (365.0 / max(1, days))

        cum_pnl = df_comb["pnl"].cumsum()
        capital_curve = initial_capital + cum_pnl

        running_max = pd.concat([pd.Series([initial_capital]), capital_curve], ignore_index=True).cummax().iloc[1:]
        running_max.index = capital_curve.index
        drawdown_pct = (capital_curve - running_max) / running_max
        max_dd = float(min(0.0, drawdown_pct.min()))

        comb_returns = df_comb["pnl"] / initial_capital
        std_return = comb_returns.std()
        sharpe = (
            float(comb_returns.mean() / std_return * np.sqrt(len(df_comb)))
            if std_return > 0 and len(df_comb) > 1
            else 0.0
        )

        total_slippage_tax = 0.0
        for symbol in active_basket:
            st = calculate_single_asset_stats(asset_dfs[symbol], symbol, initial_capital)
            asset_stats[symbol] = st
            total_slippage_tax += st["total_slippage_tax"]

        total_trades = len(df_comb)
        profitable_trades = df_comb[df_comb["pnl"] > 0]
        losing_trades = df_comb[df_comb["pnl"] <= 0]

        win_count = len(profitable_trades)
        loss_count = len(losing_trades)
        win_rate = win_count / total_trades if total_trades > 0 else 0.0

        avg_win = profitable_trades["pnl"].mean() if win_count > 0 else 0.0
        avg_loss = abs(losing_trades["pnl"].mean()) if loss_count > 0 else 0.0

        total_gains = profitable_trades["pnl"].sum()
        total_losses = abs(losing_trades["pnl"].sum())
        profit_factor = total_gains / total_losses if total_losses > 0 else (float("inf") if total_gains > 0 else 0.0)
        ratio_avg_win_loss = avg_win / avg_loss if avg_loss > 0 else (float("inf") if avg_win > 0 else 0.0)

        total_funding_fee = float(df_comb["funding_fee"].sum())
        friction_ratio = abs(total_slippage_tax + total_funding_fee) / (total_gains + 1.0)

        is_loss = df_comb["pnl"] <= 0
        max_losing_streak = is_loss.groupby((~is_loss).cumsum()).cumsum().max()
        if pd.isna(max_losing_streak):
            max_losing_streak = 0

        current_losing_streak = 0
        for val in reversed(df_comb["pnl"].tolist()):
            if val <= 0:
                current_losing_streak += 1
            else:
                break

        realized_end_equity = float(capital_curve.iloc[-1])
        peak_equity = float(max(initial_capital, capital_curve.max()))
        current_drawdown = min(0.0, realized_end_equity - peak_equity)
        current_drawdown_pct = current_drawdown / peak_equity if peak_equity > 0 else 0.0

        win_durations = df_comb[df_comb["pnl"] > 0]["duration_sec"]
        loss_durations = df_comb[df_comb["pnl"] <= 0]["duration_sec"]
        avg_win_hold = win_durations.mean() if len(win_durations) > 0 else 0
        avg_loss_hold = loss_durations.mean() if len(loss_durations) > 0 else 0

        r_multiples = []
        for _, row in df_comb.iterrows():
            pnl = row["pnl"]
            duration = row.get("duration_sec", 0)
            entry_time = row["time"] - duration if duration > 0 else row["time"]
            prior_pnl_sum = df_comb[df_comb["time"] < entry_time]["pnl"].sum()
            equity_at_entry = initial_capital + prior_pnl_sum
            one_r = compute_trade_one_r(
                equity_at_entry=equity_at_entry,
                symbol=row["symbol"],
                trade_text=row.get("text", ""),
                is_v2=is_v2,
                n1_count=len(active_basket),
                risk_scale=meta["risk_scale"],
            )
            r_multiples.append(pnl / one_r)

        chart_labels = ["开始"]
        chart_data = [0.0]
        asset_cum_pnl = {sym: 0.0 for sym in active_basket}
        asset_chart_data = {sym: [0.0] for sym in active_basket}

        for _, row in df_comb.iterrows():
            pnl = row["pnl"]
            symbol = row["symbol"]
            dt_str = row["datetime"]
            if symbol in asset_cum_pnl:
                asset_cum_pnl[symbol] += pnl
            chart_labels.append(dt_str)
            chart_data.append(sum(asset_cum_pnl.values()))
            for sym in active_basket:
                asset_chart_data[sym].append(asset_cum_pnl[sym])

        trades_list = []
        for idx, row in df_comb.iterrows():
            trades_list.append(
                {
                    "datetime": row["datetime"],
                    "symbol": row["symbol"],
                    "side": row["side"],
                    "pnl": row["pnl_pnl"],
                    "fee": row["pnl_fee"],
                    "net_pnl": row["pnl"],
                    "entry_price": row["entry_price"],
                    "close_price": row["close_price"],
                    "size": row["size"],
                    "duration_str": format_duration(row["duration_sec"]),
                    "r_multiple": r_multiples[idx],
                    "text": row["text"],
                }
            )

        rule_analysis, risk_advice = generate_portfolio_rules(
            total_pnl=total_pnl,
            win_rate=win_rate,
            wl_ratio=ratio_avg_win_loss,
            max_dd=max_dd,
            current_losing_streak=current_losing_streak,
            asset_stats=asset_stats,
            pf=profit_factor,
            total_trades=total_trades,
            is_v2=is_v2,
            current_equity=live_dynamic_equity,
            cb_floor=cb_floor,
        )

        ai_analysis = fetch_ai_portfolio_report(
            df_comb=df_comb,
            total_trades=total_trades,
            win_rate=win_rate,
            total_pnl=total_pnl,
            total_fee=total_fee,
            wl_ratio=ratio_avg_win_loss,
            pf=profit_factor,
            max_dd=max_dd,
            asset_stats=asset_stats,
            strategy_title=meta["strategy_title"],
            active_basket=active_basket,
        )

        pf_val = None if np.isinf(profit_factor) else profit_factor
        wl_val = None if np.isinf(ratio_avg_win_loss) else ratio_avg_win_loss

        report_dict = {
            "strategy_mode": meta["mode"],
            "strategy_title": meta["strategy_title"],
            "strategy_subtitle": meta["strategy_subtitle"],
            "header_badge": meta["header_badge"],
            "days": days,
            "start_date": start_dt.strftime("%Y-%m-%d"),
            "end_date": end_dt.strftime("%Y-%m-%d"),
            "generation_time": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC"),
            "basket": active_basket,
            "weights": meta["weights"],
            "weight_labels": meta["weight_labels"],
            "account_summary": account_summary,
            "open_positions": open_positions,
            "total_trades": total_trades,
            "win_count": int(win_count),
            "loss_count": int(loss_count),
            "win_rate": float(win_rate),
            "total_pnl": float(total_pnl),
            "initial_capital": float(initial_capital),
            "current_equity": float(live_dynamic_equity),
            "return_rate": float(return_rate),
            "annualized_return": float(annualized_return),
            "total_fee": float(total_fee),
            "profit_factor": pf_val,
            "ratio_avg_win_loss": wl_val,
            "max_drawdown": float(max_dd),
            "sharpe_ratio": float(sharpe),
            "current_drawdown": float(current_drawdown),
            "current_drawdown_pct": float(current_drawdown_pct),
            "max_losing_streak": int(max_losing_streak),
            "current_losing_streak": int(current_losing_streak),
            "avg_win_hold_str": format_duration(avg_win_hold),
            "avg_loss_hold_str": format_duration(avg_loss_hold),
            "total_slippage_tax": float(total_slippage_tax),
            "total_funding_fee": float(total_funding_fee),
            "friction_ratio": float(friction_ratio),
            "chart_labels": chart_labels,
            "chart_data": chart_data,
            "asset_chart_data": asset_chart_data,
            "btc_chart_data": asset_chart_data.get("BTC_USDT", []),
            "eth_chart_data": asset_chart_data.get("ETH_USDT", []),
            "rule_analysis": rule_analysis,
            "risk_advice": risk_advice,
            "ai_analysis": ai_analysis,
            "asset_stats": asset_stats,
            "btc_stats": asset_stats.get("BTC_USDT", {}),
            "eth_stats": asset_stats.get("ETH_USDT", {}),
            "trades": trades_list[::-1],
        }

    # 3. Render self-contained interactive HTML report
    template_path = os.path.join(os.path.dirname(__file__), "templates", "portfolio_report_template.html")
    if not os.path.exists(template_path):
        print(f"❌ Error: Cannot find template file: {template_path}")
        sys.exit(1)

    with open(template_path, "r", encoding="utf-8") as f:
        html_content = f.read()

    report_json_str = json.dumps(report_dict, ensure_ascii=False)
    output_html_content = html_content.replace("__PORTFOLIO_REPORT_DATA_PLACEHOLDER__", report_json_str)

    start_date_str = start_dt.strftime("%Y%m%d")
    end_date_str = end_dt.strftime("%Y%m%d")
    report_filename = f"portfolio_report_{start_date_str}_to_{end_date_str}.html"
    report_filepath = os.path.join(os.path.dirname(__file__), report_filename)

    with open(report_filepath, "w", encoding="utf-8") as f:
        f.write(output_html_content)

    print(f"✅ Portfolio HTML Report rendered and saved: {report_filepath}")

    # 4. Build Telegram Summary & Deliver Report
    pnl_sign = "+" if report_dict["total_pnl"] >= 0 else ""
    pf_str = f"{report_dict['profit_factor']:.2f}" if report_dict["profit_factor"] is not None else "∞"

    if is_v2:
        if cb_floor > 0 and live_dynamic_equity <= cb_floor:
            cb_status_line = f"🔴 已触及全局熔断线 ({live_dynamic_equity:.2f}U ≤ {cb_floor:.0f}U)"
            diagnostic_summary = "🚨 警告：主子合并总权益已触及全局熔断线，请立即核查账户与熔断锁状态！"
        else:
            cb_status_line = (
                f"🟢 安全缓冲 +{live_dynamic_equity - cb_floor:.2f}U "
                f"(熔断线 {cb_floor:.0f}U | 最大连亏 {report_dict['max_losing_streak']} 笔)"
            )
            if any(st.get("avg_slippage_ticks", 0) > 15.0 for st in asset_stats.values()):
                diagnostic_summary = "⚠️ 警告：部分标的滑点偏高，建议关注盘口深度与 Maker 成交率。"
            elif report_dict["total_trades"] < 8:
                diagnostic_summary = "ℹ️ V2 双核组合运行正常，当前处于新周期冷启动样本积累阶段，双账户保证金与熔断水位健康。"
            elif report_dict["profit_factor"] is not None and report_dict["profit_factor"] < 1.15:
                diagnostic_summary = "⚠️ 近期已平仓获利因子偏低，回撤动态缩仓机制自动守护中，建议持续跟踪截面趋势切换。"
            else:
                diagnostic_summary = "✅ V2 Post-ETF 双核组合运行稳健，滑点与资金费均处于预算范围内。"
    else:
        if report_dict["max_losing_streak"] >= MAX_CONSECUTIVE_LOSSES:
            cb_status_line = f"🔴 触发过连亏熔断阈值！最大连亏: {report_dict['max_losing_streak']} 次"
            diagnostic_summary = "🚨 警告：多资产大盘曾触发过熔断阈值，请密切核实订单详情！"
        else:
            cb_status_line = f"🟢 无熔断风险 (最大连亏: {report_dict['max_losing_streak']} 次)"
            if any(st.get("avg_slippage_ticks", 0) > 15.0 for st in asset_stats.values()):
                diagnostic_summary = "⚠️ 警告：某一资产滑点偏高，流动性异常，滑点损耗加大。"
            elif report_dict["profit_factor"] is not None and report_dict["profit_factor"] < 1.15 and report_dict["total_trades"] > 10:
                diagnostic_summary = "💀 组合总体期望值为负，获利因子偏低，建议立即停机评估策略参数。"
            else:
                diagnostic_summary = "✅ 账户多资产组合运行正常，滑点与资金费均在预算空间内。"

    if is_v2 and sub_client is not None:
        acct_split_line = (
            f"• 实时合并权益： <b>{live_dynamic_equity:.2f} U</b> "
            f"(主 {main_equity:.2f} U + 子 {sub_equity:.2f} U | 浮盈亏 {total_unrealised_pnl:+.2f} U)\n"
        )
    else:
        acct_split_line = (
            f"• 实时账户权益： <b>{live_dynamic_equity:.2f} U</b> (在途浮盈亏 {total_unrealised_pnl:+.2f} U)\n"
        )

    if open_positions:
        pos_items = []
        for p in open_positions:
            dir_cn = "多" if p["side"] == "long" else "空"
            pos_items.append(
                f"  - [{p['pod']}] <b>{p['symbol']}</b> {dir_cn} {p['size']}张 @ {p['entry_price']:.4g} "
                f"(浮盈亏 <b>{p['unrealised_pnl']:+.2f} U</b>)"
            )
        open_pos_block = "📌 <b>【当前在途持仓】</b>\n" + "\n".join(pos_items) + "\n"
    else:
        open_pos_block = "📌 <b>【当前在途持仓】</b>：空仓待机 (0 笔在途)\n"

    tg_caption = (
        f"📊 <b>[{meta['strategy_title']}]</b>\n"
        f"⏱ <b>统计周期</b>：自 {start_dt.strftime('%m-%d %H:%M')} 至 {end_dt.strftime('%m-%d %H:%M')} ({days} 天)\n\n"
        f"💰 <b>【组合盈亏大盘】</b>\n"
        f"{acct_split_line}"
        f"• 已平仓净利： <b>{pnl_sign}{report_dict['total_pnl']:.2f} U</b> (已扣手续费/资金费)\n"
        f"• 收益率： <b>{pnl_sign}{report_dict['return_rate']*100:.2f}%</b> (期初本金: {report_dict['initial_capital']:.2f} U)\n"
        f"• 折算年化： <b>{pnl_sign}{report_dict['annualized_return']*100:.2f}%</b>\n"
        f"• 组合获利因子： <b>{pf_str}</b> | 综合胜率： <b>{report_dict['win_rate']*100:.1f}%</b> "
        f"(赢 {report_dict['win_count']} | 输 {report_dict['loss_count']} | 共 {report_dict['total_trades']} 笔)\n"
        f"• 最大回撤： <b>{report_dict['max_drawdown']*100:.1f}%</b> | 估算夏普： <b>{report_dict['sharpe_ratio']:.2f}</b>\n\n"
        f"{open_pos_block}\n"
        f"📈 <b>【币种已平仓拆分】</b>\n"
    )

    for sym in active_basket:
        st = asset_stats[sym]
        w_label = meta["weight_labels"].get(sym, "")
        p_sign = "+" if st.get("total_pnl", 0) >= 0 else ""
        pf_val = f"{st['profit_factor']:.2f}" if st.get("profit_factor") is not None else "∞"
        t_count = st.get("total_trades", 0)
        avg_slip = st.get("total_slippage_tax", 0.0) / max(1, t_count)
        tg_caption += (
            f"• <b>{sym} ({w_label})</b>: 净利 <b>{p_sign}{st.get('total_pnl', 0.0):.2f} U</b> | "
            f"{t_count}笔 (胜率 {st.get('win_rate', 0.0)*100:.0f}%, PF {pf_val}, 滑点 {avg_slip:.2f}U/{st.get('avg_slippage_ticks', 0.0):.1f}T)\n"
        )

    tg_caption += (
        f"\n🛡️ <b>【风控与摩擦损耗】</b>\n"
        f"• 风控水位： <b>{cb_status_line}</b>\n"
        f"• 组合滑点税： <b>{report_dict['total_slippage_tax']:.2f} U</b> | "
        f"资金费净额： <b>{report_dict['total_funding_fee']:+.2f} U</b> "
        f"(摩擦比 {report_dict['friction_ratio']*100:.1f}%)\n\n"
        f"👮‍♂️ <b>【风控官诊断】</b>\n"
        f"<i>{diagnostic_summary}</i>"
    )

    notifier = TelegramNotifier()
    success = send_telegram_document(report_filepath, caption=tg_caption)
    if success:
        print("📱 Portfolio Report Document successfully pushed to Telegram!")
    else:
        print("❌ Error: Failed to send Portfolio Report to Telegram!")
        if notifier.is_configured:
            sys.exit(1)

    print("🎉 Portfolio report workflow complete.")


if __name__ == "__main__":
    main()
