#!/usr/bin/env python3
"""
Post-ETF Multi-Asset Quantitative Trading Executor (Supports V1 Classic & V2 Dual-Pod).

Modes (controlled via STRATEGY_MODE env var):
  - v2_post_etf (Production Active):
      * Pod 1 (Main Account): N1_CarryXSec across V2_N1_BASKET
      * Pod 2 (Sub-Account) : N2_SafeFund across V2_N2_BASKET
  - v1_supertrend (Instant Hot-Standby Fallback):
      * Classic V1 30m/1H SuperTrend across PORTFOLIO_BASKET
"""

from datetime import datetime, timezone
import json
import os
import sys

from config import (
    ENABLE_AUTO_TRADING,
    GATE_API_KEY,
    GATE_API_SECRET,
    GATE_SUB_API_KEY,
    GATE_SUB_API_SECRET,
    GLOBAL_CIRCUIT_BREAKER_EQUITY,
    PORTFOLIO_BASKET,
    PORTFOLIO_WEIGHTS,
    SIGNAL_NOTIFY_MODE,
    STRATEGY_MODE,
    V2_N1_BASKET,
    V2_N2_BASKET,
    V2_N2_WEIGHTS,
    V2_POD1_LABEL,
    V2_POD2_LABEL,
    V2_RISK_SCALE,
)
from execution_flow import ExecutionFlow
from gate_client import GateClient
from position_state import clear_all_position_state
from strategy_v2_post_etf import (
    DualPodContext,
    PodN1CarryXSecStrategy,
    PodN2SafeFundStrategy,
    load_v2_pod_state,
    save_v2_pod_state,
)
from telegram_notifier import send_telegram_message
from trading_executor import TradeExecutor

NOTIFY_ACTIONS = {
    "open_long",
    "open_short",
    "close",
    "close_and_reverse_long",
    "close_and_reverse_short",
    "reverse_to_long",
    "reverse_to_short",
    "stop_updated",
    "enter_locked",
    "switch_1h",
    "circuit_breaker",
    "cooldown",
}


def _print_and_notify_result(tag: str, result: dict) -> None:
    strategy_action = result.get("strategy_action")
    trade_executed = result.get("trade_executed")
    message = result.get("message", "")

    print(f"📋 [{tag}] 策略动作: {strategy_action}")
    if trade_executed:
        print("✅ 交易已在 Gate.io 执行")
    else:
        print("⚠️ 未产生新交易操作")

    print(f"\n{message}")

    trade_details = result.get("trade_details", {})
    if trade_details:
        print(f"\n📊 详情: {json.dumps(trade_details, indent=2, ensure_ascii=False)}")

    notify_mode = os.environ.get("SIGNAL_NOTIFY_MODE", SIGNAL_NOTIFY_MODE).strip().lower()
    should_notify = (notify_mode == "all") or (
        notify_mode == "operation" and strategy_action in NOTIFY_ACTIONS
    )
    if should_notify:
        send_telegram_message(f"[{tag}] {message}")


def _run_v1_classic(main_client: GateClient, env_symbol: str) -> None:
    print("=" * 65)
    print("🚀 V1 POST-ETF MULTI-ASSET PORTFOLIO EXECUTOR (FALLBACK MODE)")
    print(f"📦 Active Basket: {', '.join(PORTFOLIO_BASKET)}")
    print("=" * 65)

    if env_symbol:
        if env_symbol not in PORTFOLIO_BASKET:
            print(f"⏭️ V1 模式跳过非 V1 标的: {env_symbol}")
            return
        target_basket = [env_symbol]
    else:
        target_basket = list(PORTFOLIO_BASKET)

    default_w = 1.0 / max(1, len(PORTFOLIO_BASKET))
    for contract in target_basket:
        # Ensure per-symbol V1 state file isolation when iterating multiple symbols in one process
        os.environ["STATE_FILE"] = f"trading_state_{contract.lower()}.json"
        print("\n" + "-" * 50)
        print(f"🔍 [V1 CONTRACT: {contract}] (Weight: {PORTFOLIO_WEIGHTS.get(contract, default_w)*100:.0f}%)")
        print("-" * 50)
        flow = ExecutionFlow(main_client, contract)
        result = flow.execute_strategy_and_trade()
        _print_and_notify_result(contract, result)


def _run_v2_dual_pod(main_client: GateClient, env_symbol: str) -> None:
    sub_key = os.environ.get("GATE_SUB_API_KEY", GATE_SUB_API_KEY).strip()
    sub_secret = os.environ.get("GATE_SUB_API_SECRET", GATE_SUB_API_SECRET).strip()
    sub_client = GateClient(sub_key, sub_secret) if (sub_key and sub_secret) else None

    risk_scale = float(os.environ.get("V2_RISK_SCALE", str(V2_RISK_SCALE)))
    global_cb = float(os.environ.get("GLOBAL_CIRCUIT_BREAKER_EQUITY", str(GLOBAL_CIRCUIT_BREAKER_EQUITY)))
    pod1_label = os.environ.get("V2_POD1_LABEL", V2_POD1_LABEL)
    pod2_label = os.environ.get("V2_POD2_LABEL", V2_POD2_LABEL)

    print("=" * 70)
    print("🚀 V2 POST-ETF DUAL-POD PORTFOLIO EXECUTOR (PURE NON-A1 ARCHITECTURE)")
    print(f"📦 Pod 1 (Main - N1_CarryXSec): {', '.join(V2_N1_BASKET)}")
    print(f"📦 Pod 2 (Sub  - N2_SafeFund) : {', '.join(V2_N2_BASKET)}")
    print(f"⚖️ Risk Scale: {risk_scale:.2f}x | Global Circuit Breaker: {global_cb:.2f} USDT")
    print("=" * 70)

    ctx = DualPodContext(main_client=main_client, sub_client=sub_client)
    print(
        f"💰 Account Telemetry: Main={ctx.main_equity:.2f}U (IM={ctx.main_used_margin:.2f}U) | "
        f"Sub={ctx.sub_equity:.2f}U (IM={ctx.sub_used_margin:.2f}U, Active={ctx.sub_funded}) | "
        f"Combined={ctx.combined_equity:.2f}U"
    )

    if env_symbol:
        if env_symbol not in V2_N1_BASKET:
            print(f"⚠️ 未知 V2 标的 {env_symbol}，不在 V2_N1_BASKET 中，跳过")
            return
        target_basket = [env_symbol]
    else:
        target_basket = list(V2_N1_BASKET)

    flatten_once = os.environ.get("FLATTEN_LEGACY_ONCE", "false").strip().lower() == "true"
    if flatten_once:
        print("🧹 [收尾清仓模式] 正在检查并主动平掉遗留仓位及全部挂单...")
        for contract in target_basket:
            pos = main_client.get_positions(contract)
            if pos is not None and abs(int(pos.get("size", 0))) > 0:
                qty = abs(int(pos["size"]))
                direction = "long" if int(pos["size"]) > 0 else "short"
                unr_pnl = float(pos.get("unrealised_pnl", 0.0))
                executor = TradeExecutor(main_client, contract)
                close_res = executor.close_position(
                    direction=direction,
                    qty=qty,
                    pnl=unr_pnl,
                    reason="legacy_settlement",
                )
                st = load_v2_pod_state("n1", contract)
                st["was_in_position"] = False
                st["position_side"] = None
                st["stop_loss"] = 0.0
                st["tp_price"] = 0.0
                save_v2_pod_state("n1", contract, st)
                clear_all_position_state(contract)
                msg = (
                    f"🧹 [收尾主动平仓] {pod1_label} {contract} {direction.upper()} {qty}张 已平仓清零\n"
                    f"平仓前浮盈亏: {unr_pnl:+.2f}U | 执行结果: {close_res.get('message', '')}"
                )
                print(msg)
                send_telegram_message(msg)
            else:
                if bool(ENABLE_AUTO_TRADING):
                    try:
                        main_client.cancel_orders(contract=contract)
                        main_client.cancel_price_orders(contract=contract)
                    except Exception:
                        pass
                print(f"✅ [收尾检查] {pod1_label} {contract} 当前无持仓")
        return

    # Prefetch all 5 symbols' candlesticks & funding rates concurrently in one burst (~1.2s)
    ctx.prefetch_symbols( list(V2_N1_BASKET) )

    n1_eq_w_pct = 100.0 / max(1, len(V2_N1_BASKET))
    default_n2_w = 1.0 / max(1, len(V2_N2_BASKET))

    for contract in target_basket:
        # 1. Execute Pod 1 (Main Account: N1_CarryXSec)
        print("\n" + "-" * 58)
        print(f"🧭 [POD 1 | {pod1_label} | N1_CarryXSec] {contract} (Weight: {n1_eq_w_pct:.0f}%)")
        print("-" * 58)
        n1_strategy = PodN1CarryXSecStrategy(main_client, contract, ctx)
        n1_flow = ExecutionFlow(
            main_client,
            contract,
            strategy=n1_strategy,
            state_contract=contract,
        )
        n1_result = n1_flow.execute_strategy_and_trade()
        _print_and_notify_result(f"{pod1_label} {contract}", n1_result)

        # Immediately refresh live account margin & equity after any executed trade
        if n1_result.get("trade_executed"):
            ctx.refresh_accounts()

        # 2. Execute Pod 2 (Sub-Account: N2_SafeFund) on configured Majors
        if contract in V2_N2_BASKET:
            w_pct = V2_N2_WEIGHTS.get(contract, default_n2_w) * 100.0
            print("\n" + "-" * 58)
            print(f"⚡ [POD 2 | {pod2_label} | N2_SafeFund] {contract} (Weight: {w_pct:.0f}%)")
            print("-" * 58)
            if sub_client is None:
                print("⚠️ 未检测到 GATE_SUB_API_KEY / GATE_SUB_API_SECRET，跳过 Pod 2 巡检")
            else:
                n2_strategy = PodN2SafeFundStrategy(sub_client, contract, ctx)
                n2_flow = ExecutionFlow(
                    sub_client,
                    contract,
                    strategy=n2_strategy,
                    state_contract=f"sub_{contract}",
                )
                n2_result = n2_flow.execute_strategy_and_trade()
                _print_and_notify_result(f"{pod2_label} {contract}", n2_result)
                if n2_result.get("trade_executed"):
                    ctx.refresh_accounts()


def main():
    main_key = os.environ.get("GATE_API_KEY", GATE_API_KEY).strip()
    main_secret = os.environ.get("GATE_API_SECRET", GATE_API_SECRET).strip()
    if not main_key or not main_secret:
        print("❌ 请设置 GATE_API_KEY 和 GATE_API_SECRET 环境变量")
        sys.exit(1)

    now = datetime.now(timezone.utc)
    print(f"🕐 {now.strftime('%Y-%m-%d %H:%M:%S UTC')}")
    mode_label = "✅ 自动交易模式 (Live Trading)" if ENABLE_AUTO_TRADING else "⚠️ 模拟/信号模式 (Signal Only)"
    print(f"🔧 {mode_label}\n")

    strategy_mode = os.environ.get("STRATEGY_MODE", STRATEGY_MODE).strip().lower()
    env_symbol = os.environ.get("SYMBOL", "").strip().upper()

    try:
        main_client = GateClient(main_key, main_secret)
        if strategy_mode == "v2_post_etf":
            _run_v2_dual_pod(main_client, env_symbol)
        else:
            _run_v1_classic(main_client, env_symbol)

        print("\n" + "=" * 65)
        print(f"✅ 全多资产组合周期巡检完成！(Mode: {strategy_mode})")
        print("=" * 65)
    except Exception as exc:
        error_msg = f"❌ 组合执行脚本异常 ({strategy_mode}): {str(exc)}"
        print(error_msg)
        import traceback
        traceback.print_exc()
        send_telegram_message(f"⚠️ 组合交易脚本错误\n\n{error_msg}")
        sys.exit(1)


if __name__ == "__main__":
    main()
