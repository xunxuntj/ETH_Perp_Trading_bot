import os
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock

import numpy as np
import pandas as pd
import pytest

import config
from execution_flow import ExecutionFlow
from gate_client import GateClient
from strategy_v2_post_etf import (
    DualPodContext,
    PodN1CarryXSecStrategy,
    PodN2SafeFundStrategy,
    load_v2_pod_state,
    save_v2_pod_state,
)
from trading_executor import TradeExecutor


def _make_ohlcv(start_dt: datetime, periods: int, step_sec: int, start_price: float, drift_pct: float) -> pd.DataFrame:
    """Build deterministic monotonic OHLCV candlesticks ending before or at decision time."""
    rows = []
    p = float(start_price)
    for i in range(periods):
        ts = int((start_dt + timedelta(seconds=i * step_sec)).timestamp())
        # Add small deterministic oscillation so vol_14d and ATR are strictly positive and smooth
        wobble = 0.004 * ((-1) ** i)
        next_p = max(0.01, p * (1.0 + drift_pct + wobble))
        hi = max(p, next_p) * 1.008
        lo = min(p, next_p) * 0.992
        rows.append(
            {
                "timestamp": ts,
                "open": p,
                "high": hi,
                "low": lo,
                "close": next_p,
                "volume": 1000.0,
            }
        )
        p = next_p
    df = pd.DataFrame(rows)
    df["timestamp"] = pd.to_datetime(df["timestamp"], unit="s")
    df.set_index("timestamp", inplace=True)
    return df


def _build_mock_universe_client(
    decision_dt: datetime,
    equity: float = 928.66,
    used_margin: float = 0.0,
    funding_24h_by_sym: dict = None,
) -> MagicMock:
    """Build a mock GateClient serving 5-coin 1D + 1H candlesticks with controllable cross-sectional dispersion."""
    client = MagicMock()
    client.get_account.return_value = {
        "total": equity,
        "available": max(0.0, equity - used_margin),
        "initial_margin": used_margin,
        "unrealised_pnl": 0.0,
    }
    client.get_positions.return_value = None
    client.get_price_orders.return_value = []
    client.get_position_closes.return_value = []

    # Daily drifts scaled so terminal prices stay realistic (BTC ~88k, ETH ~3k, SOL ~185, DOGE ~0.25, LINK ~18)
    drifts_1d = {
        "SOL_USDT": +0.0045,
        "BTC_USDT": +0.0030,
        "ETH_USDT": +0.0010,
        "LINK_USDT": -0.0020,
        "DOGE_USDT": -0.0045,
    }
    target_end_prices = {
        "BTC_USDT": 88000.0,
        "ETH_USDT": 3000.0,
        "SOL_USDT": 185.0,
        "DOGE_USDT": 0.25,
        "LINK_USDT": 18.0,
    }
    funding_map = funding_24h_by_sym or {}

    d1_frames = {}
    h1_frames = {}
    last_prices = {}

    day_floor = decision_dt.replace(hour=0, minute=0, second=0, microsecond=0)
    start_1d = day_floor - timedelta(days=200)
    hour_floor = decision_dt.replace(minute=0, second=0, microsecond=0)
    start_1h = hour_floor - timedelta(hours=400)

    for sym, dr in drifts_1d.items():
        end_p = target_end_prices[sym]
        start_p_1d = end_p / ((1.0 + dr) ** 200)
        df_1d = _make_ohlcv(start_1d, 201, 86400, start_p_1d, dr)
        last_p = float(df_1d["close"].iloc[-2])
        intra_dr = +0.0004 if dr > 0 else -0.0004
        start_p_1h = last_p / ((1.0 + intra_dr) ** 400)
        df_1h = _make_ohlcv(start_1h, 401, 3600, start_p_1h, intra_dr)
        d1_frames[sym] = df_1d
        h1_frames[sym] = df_1h
        last_prices[sym] = float(df_1h["close"].iloc[-2])

    def _get_candlesticks(contract: str, interval: str = "1h", limit: int = 300):
        if interval == "1d":
            return d1_frames[contract].copy()
        return h1_frames[contract].copy()

    def _get_ticker(contract: str):
        p = last_prices[contract]
        return {"last": p, "mark_price": p}

    def _get_contract_info(settle: str = "usdt", contract: str = "BTC_USDT"):
        return {"order_price_round": str(config.get_default_tick_size(contract))}

    def _get_prior_24h_funding(contract: str, before_ts=None):
        return float(funding_map.get(contract, 0.0001))

    client.get_candlesticks.side_effect = _get_candlesticks
    client.get_ticker.side_effect = _get_ticker
    client.get_futures_contract.side_effect = _get_contract_info
    client.get_prior_24h_funding.side_effect = _get_prior_24h_funding
    client.get_order_book_top.return_value = None
    client.update_position_leverage.return_value = {"leverage": "0", "cross_leverage_limit": "10"}
    client.get_position_detail.return_value = {"pos_margin_mode": "cross", "leverage": 0, "cross_leverage_limit": 10}
    client.create_order.return_value = {"id": "ord_1", "status": "finished", "finish_as": "filled", "left": 0, "size": 10}
    client.create_price_stop_order.return_value = {"id": "sl_1"}
    return client


@pytest.fixture(autouse=True)
def isolated_workdir(tmp_path, monkeypatch):
    """Run each V2 test in an isolated temporary directory so state files never leak."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("CIRCUIT_BREAKER_EQUITY", "700")
    monkeypatch.setenv("GLOBAL_CIRCUIT_BREAKER_EQUITY", "1000")
    monkeypatch.setenv("V2_RISK_SCALE", "1.15")
    yield tmp_path


def test_link_contract_specs_and_default_v1_mode():
    assert config.get_face_value("LINK_USDT") == 1.0
    assert config.get_default_tick_size("LINK_USDT") == 0.001
    assert config.STRATEGY_MODE == "v1_supertrend"


def test_prior_24h_funding_strictly_before_cutoff(monkeypatch):
    gc = GateClient("k", "s")
    sample_rates = [
        {"t": 1700006400, "r": "0.00010"},
        {"t": 1700035200, "r": "-0.00020"},
        {"t": 1700064000, "r": "-0.00015"},
        {"t": 1700092800, "r": "0.00090"},  # Exactly at cutoff -> must be excluded!
    ]
    mock_resp = MagicMock()
    mock_resp.raise_for_status.return_value = None
    mock_resp.json.return_value = sample_rates
    monkeypatch.setattr(gc.session, "get", lambda *a, **kw: mock_resp)

    f24 = gc.get_prior_24h_funding("BTC_USDT", before_ts=1700092800)
    assert pytest.approx(f24, abs=1e-9) == (0.00010 - 0.00020 - 0.00015)


def test_executor_uncapped_tp_zero_places_no_tp_order(monkeypatch):
    monkeypatch.setenv("ENABLE_AUTO_TRADING", "true")
    monkeypatch.setenv("ENTRY_ORDER_TYPE", "market")
    client = MagicMock()
    client.get_futures_contract.return_value = {"order_price_round": "0.001"}
    client.get_position_detail.return_value = {"pos_margin_mode": "cross", "leverage": 0, "cross_leverage_limit": 10}
    client.create_order.return_value = {"id": "main_101", "status": "finished", "finish_as": "filled"}
    client.create_price_stop_order.return_value = {"id": "stop_202"}

    executor = TradeExecutor(client, "LINK_USDT")
    res = executor.open_long(entry_price=20.0, stop_loss=18.5, qty=15, tp_price=0.0)

    assert res["success"] is True
    assert res["details"]["tp_price"] is None
    assert res["details"]["tp_order_id"] is None
    assert "无固定止盈" in res["message"]
    # Must ONLY call create_order ONCE (the entry order), NEVER a second reduce_only order with price=0!
    assert client.create_order.call_count == 1
    assert client.create_price_stop_order.call_count == 1


def test_n1_daily_dispersion_long_and_independent_short(monkeypatch):
    monkeypatch.setenv("ENABLE_AUTO_TRADING", "true")
    monkeypatch.setenv("ENTRY_ORDER_TYPE", "market")
    # 00:05 UTC inside the fresh daily rebalance window
    decision_dt = datetime(2026, 12, 21, 0, 5, tzinfo=timezone.utc)
    main_client = _build_mock_universe_client(decision_dt, equity=928.66)
    sub_client = _build_mock_universe_client(decision_dt, equity=300.00)

    ctx = DualPodContext(main_client=main_client, sub_client=sub_client, now_utc=decision_dt)
    assert pytest.approx(ctx.combined_equity, abs=0.01) == 1228.66
    assert ctx.cb_locked is False

    # Top leader SOL_USDT should open LONG with tp_price=0.0
    sol_strat = PodN1CarryXSecStrategy(main_client, "SOL_USDT", ctx)
    sol_res = sol_strat.analyze()
    assert sol_res.action == "open_long"
    assert sol_res.details["tp_price"] == 0.0
    assert sol_res.details["qty"] > 0

    # Bottom laggard DOGE_USDT (< 1D EMA50) should open SHORT independently even though BTC is > 1D EMA50!
    doge_strat = PodN1CarryXSecStrategy(main_client, "DOGE_USDT", ctx)
    doge_res = doge_strat.analyze()
    assert doge_res.action == "open_short"
    assert doge_res.details["tp_price"] == 0.0
    assert doge_res.details["qty"] > 0

    # Middle asset ETH_USDT should remain flat
    eth_strat = PodN1CarryXSecStrategy(main_client, "ETH_USDT", ctx)
    assert eth_strat.analyze().action == "none"

    # Re-running 5 minutes later (00:10 UTC) must deduplicate on the same closed 1D bar
    ctx2 = DualPodContext(main_client=main_client, sub_client=sub_client, now_utc=decision_dt + timedelta(minutes=5))
    assert PodN1CarryXSecStrategy(main_client, "SOL_USDT", ctx2).analyze().action == "none"


def test_n1_midday_boot_skips_stale_daily_signal_and_self_heals_missing_stop():
    # 16:40 UTC is > 3 hours after 00:00 UTC daily close -> flat coin must NOT chase stale daily signal
    midday_dt = datetime(2026, 12, 20, 16, 40, tzinfo=timezone.utc)
    main_client = _build_mock_universe_client(midday_dt, equity=928.66)
    ctx = DualPodContext(main_client=main_client, sub_client=None, now_utc=midday_dt)

    strat = PodN1CarryXSecStrategy(main_client, "SOL_USDT", ctx)
    res = strat.analyze()
    assert res.action == "none"
    assert "等待下一个 00:00 UTC" in res.message

    # If a position IS open and missing its server-side stop order, N1 self-heals immediately
    curr_p = main_client.get_ticker("SOL_USDT")["last"]
    main_client.get_positions.return_value = {
        "size": 5,
        "entry_price": curr_p * 0.95,
        "mark_price": curr_p,
        "unrealised_pnl": 12.5,
        "margin": 45.0,
    }
    main_client.get_price_orders.return_value = []
    res_heal = strat.analyze()
    assert res_heal.action == "stop_updated"
    assert res_heal.details["stop_loss"] > 0


def test_unfunded_sub_account_does_not_false_trip_1000u_circuit_breaker():
    decision_dt = datetime(2026, 12, 20, 17, 2, tzinfo=timezone.utc)
    main_client = _build_mock_universe_client(decision_dt, equity=928.66)
    sub_client = _build_mock_universe_client(decision_dt, equity=0.0)  # 300U still in Sub Spot, 0U in Sub Futures

    ctx = DualPodContext(main_client=main_client, sub_client=sub_client, now_utc=decision_dt)
    assert ctx.sub_funded is False
    assert ctx.cb_locked is False  # Must NOT false-trip 928.66 <= 1000!

    n2_res = PodN2SafeFundStrategy(sub_client, "BTC_USDT", ctx).analyze()
    assert n2_res.action == "cooldown"
    assert "子账号 USDT 永续合约" in n2_res.message


def test_n2_negative_funding_entry_48h_timestop_and_24h_cooldown(monkeypatch):
    monkeypatch.setenv("ENABLE_AUTO_TRADING", "true")
    monkeypatch.setenv("ENTRY_ORDER_TYPE", "market")
    decision_dt = datetime(2026, 12, 20, 17, 2, tzinfo=timezone.utc)
    # Negative 24h funding (-0.018%) on BTC_USDT while BTC is in 1D bull + 1H ST up -> N2 Long!
    fund_map = {"BTC_USDT": -0.00018}
    main_client = _build_mock_universe_client(decision_dt, equity=928.66, funding_24h_by_sym=fund_map)
    sub_client = _build_mock_universe_client(decision_dt, equity=300.00, funding_24h_by_sym=fund_map)

    ctx = DualPodContext(main_client=main_client, sub_client=sub_client, now_utc=decision_dt)
    n2_strat = PodN2SafeFundStrategy(sub_client, "BTC_USDT", ctx)
    flow = ExecutionFlow(sub_client, "BTC_USDT", strategy=n2_strat, state_contract="sub_BTC_USDT")
    exec_res = flow.execute_strategy_and_trade()

    assert exec_res["strategy_action"] == "open_long"
    assert exec_res["trade_executed"] is True
    # Sub-account position state must be isolated in position_state_sub_btc_usdt.json
    assert os.path.exists("position_state_sub_btc_usdt.json")
    assert not os.path.exists("position_state_btc_usdt.json")
    # Verify Sub-Account local margin cap safety (default 50% of 300U = 150U margin -> 1500U notional)
    strat_details = exec_res["trade_details"]["strategy_details"]
    notional = strat_details["qty"] * strat_details["entry"] * config.get_face_value("BTC_USDT")
    assert notional <= 300.0 * 0.50 * 10.0 + 1e-6

    # Simulate holding >= 48 hours -> triggers 48h time stop
    later_dt = decision_dt + timedelta(hours=48, minutes=5)
    sub_client.get_positions.return_value = {
        "size": strat_details["qty"],
        "entry_price": strat_details["entry"],
        "mark_price": strat_details["entry"] * 1.01,
        "unrealised_pnl": 6.0,
        "margin": notional / 10.0,
    }
    ctx_later = DualPodContext(main_client=main_client, sub_client=sub_client, now_utc=later_dt)
    res_ts = PodN2SafeFundStrategy(sub_client, "BTC_USDT", ctx_later).analyze()
    assert res_ts.action == "close"
    assert res_ts.details["reason"] == "time_stop_48h"

    # Simulate external close of 3 consecutive losing trades on Sub-Account -> activates 24h cooldown
    t_close = int(later_dt.timestamp())
    sub_client.get_positions.return_value = None
    sub_client.get_position_closes.return_value = [
        {"time": t_close - 200, "pnl": -4.0, "side": "long"},
        {"time": t_close - 100, "pnl": -5.0, "side": "long"},
        {"time": t_close, "pnl": -3.5, "side": "long"},
    ]
    st = load_v2_pod_state("n2", "BTC_USDT")
    st["was_in_position"] = True
    save_v2_pod_state("n2", "BTC_USDT", st)

    ctx_after_losses = DualPodContext(
        main_client=main_client,
        sub_client=sub_client,
        now_utc=later_dt + timedelta(hours=1),
    )
    res_cd = PodN2SafeFundStrategy(sub_client, "BTC_USDT", ctx_after_losses).analyze()
    assert res_cd.action == "none"
    assert "24h 冷静期" in res_cd.message


def test_combined_global_circuit_breaker_locks_both_pods():
    decision_dt = datetime(2026, 12, 21, 0, 5, tzinfo=timezone.utc)
    # Combined = 730 + 250 = 980 USDT <= 1000 USDT global threshold!
    main_client = _build_mock_universe_client(decision_dt, equity=730.0)
    sub_client = _build_mock_universe_client(decision_dt, equity=250.0)

    ctx = DualPodContext(main_client=main_client, sub_client=sub_client, now_utc=decision_dt)
    assert ctx.cb_locked is True
    assert os.path.exists("circuit_breaker_lock.json")

    assert PodN1CarryXSecStrategy(main_client, "SOL_USDT", ctx).analyze().action == "circuit_breaker"
    assert PodN2SafeFundStrategy(sub_client, "BTC_USDT", ctx).analyze().action == "circuit_breaker"


def test_gate_client_handles_400_uninitialized_position_and_dual_mode(monkeypatch):
    gc = GateClient("k", "s")

    # 1. HTTP 400 POSITION_NOT_FOUND / USER_NOT_FOUND returns None cleanly
    resp_400_not_found = MagicMock()
    resp_400_not_found.status_code = 400
    resp_400_not_found.json.return_value = {"label": "POSITION_NOT_FOUND", "message": "position not found"}
    monkeypatch.setattr(gc.session, "get", lambda *a, **kw: resp_400_not_found)
    assert gc.get_positions("LINK_USDT") is None

    # 2. HTTP 400 Dual Mode auto-switches via POST /dual_mode?dual_mode=false and retries cleanly
    calls = {"get": 0, "post": 0}

    def _fake_get(*a, **kw):
        calls["get"] += 1
        r = MagicMock()
        if calls["get"] == 1:
            r.status_code = 400
            r.json.return_value = {"label": "INVALID_PARAM_VALUE", "message": "in dual mode"}
        else:
            r.status_code = 200
            r.json.return_value = {"size": 0}
        return r

    def _fake_post(*a, **kw):
        calls["post"] += 1
        r = MagicMock()
        r.status_code = 200
        r.json.return_value = {"in_dual_mode": False}
        return r

    monkeypatch.setattr(gc.session, "get", _fake_get)
    monkeypatch.setattr(gc.session, "post", _fake_post)
    assert gc.get_positions("BTC_USDT") is None
    assert calls["post"] == 1
    assert calls["get"] == 2

