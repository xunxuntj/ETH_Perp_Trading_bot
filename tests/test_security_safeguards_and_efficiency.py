"""
Comprehensive Financial Safety, Fallback Rollback, Efficiency, Configurability,
and Public-Repo Privacy Redaction Test Suite.
"""

from datetime import datetime, timezone
import os
import subprocess
from unittest.mock import MagicMock, patch

import pytest

import config
from gate_client import GateClient
from strategy_v2_post_etf import (
    DualPodContext,
    PodN1CarryXSecStrategy,
    PodN2SafeFundStrategy,
)
from telegram_notifier import TelegramNotifier
from tests.test_strategy_v2_post_etf import _build_mock_universe_client
from trading_executor import TradeExecutor


@pytest.fixture(autouse=True)
def isolated_env(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("STOP_LOSS_RETRY_DELAY_SEC", "0")
    yield tmp_path


def test_naked_position_zero_tolerance_emergency_close_on_sl_failure(monkeypatch):
    """If server-side stop-loss fails all retries after entry fill, executor MUST immediately market-close."""
    monkeypatch.setenv("ENABLE_AUTO_TRADING", "true")
    monkeypatch.setenv("ENTRY_ORDER_TYPE", "market")
    monkeypatch.setenv("STOP_LOSS_MAX_RETRIES", "3")
    monkeypatch.setenv("EMERGENCY_CLOSE_ON_SL_FAILURE", "true")

    client = MagicMock()
    client.get_positions.return_value = None
    client.get_futures_contract.return_value = {"order_price_round": "0.01"}
    client.get_position_detail.return_value = {"pos_margin_mode": "cross", "leverage": 0, "cross_leverage_limit": 10}
    client.get_ticker.return_value = {"last": 2000.0, "mark_price": 2000.0}
    client.create_order.side_effect = [
        {"id": "open_1", "status": "finished", "finish_as": "filled"},
        {"id": "em_close_1", "status": "finished", "finish_as": "filled"},
    ]
    client.create_price_stop_order.side_effect = Exception("EXCHANGE_TRIGGER_ENGINE_DOWN")

    executor = TradeExecutor(client, "ETH_USDT")
    executor.dry_run = False
    res = executor.open_long(entry_price=2000.0, stop_loss=1950.0, qty=12, tp_price=0.0)

    assert res["success"] is False
    assert res["details"]["error"] == "stop_loss_failed_rolled_back"
    assert "零裸奔兜底紧急平仓回滚" in res["message"]
    assert client.create_price_stop_order.call_count == 3
    # Second create_order call must be reduce_only=True market close for -12 contracts!
    assert client.create_order.call_count == 2
    rb_kwargs = client.create_order.call_args_list[1].kwargs
    assert rb_kwargs["size"] == -12
    assert rb_kwargs["price"] is None
    assert rb_kwargs["reduce_only"] is True


def test_sl_transient_failure_recovers_on_retry_with_live_price_clamp(monkeypatch):
    """If stop-loss fails on attempt 1 due to adverse price drift onto trigger, retry 2 clamps and succeeds."""
    monkeypatch.setenv("ENABLE_AUTO_TRADING", "true")
    monkeypatch.setenv("ENTRY_ORDER_TYPE", "market")
    monkeypatch.setenv("STOP_LOSS_MAX_RETRIES", "3")

    client = MagicMock()
    client.get_positions.return_value = None
    client.get_futures_contract.return_value = {"order_price_round": "0.01"}
    client.get_position_detail.return_value = {"pos_margin_mode": "cross", "leverage": 0, "cross_leverage_limit": 10}
    # Market dipped to 1980.0 right as entry filled, making initial stop 1980.0 invalid (>= live_p)
    client.get_ticker.return_value = {"last": 1980.0, "mark_price": 1980.0}
    client.create_order.return_value = {"id": "open_2", "status": "finished", "finish_as": "filled"}
    client.create_price_stop_order.side_effect = [
        Exception("Trigger price invalid"),
        {"id": "sl_recovered"},
    ]

    executor = TradeExecutor(client, "ETH_USDT")
    executor.dry_run = False
    res = executor.open_long(entry_price=2000.0, stop_loss=1980.0, qty=5, tp_price=0.0)

    assert res["success"] is True
    assert res["details"]["stop_order_id"] == "sl_recovered"
    # Clamped 2 ticks (0.02) below 1980.0 -> 1979.98
    assert res["details"]["stop_loss"] == pytest.approx(1979.98)
    assert client.create_order.call_count == 1  # No rollback close needed!


def test_maker_unconfirmed_cancel_aborts_market_fallback_to_prevent_double_fill(monkeypatch):
    """If cancel_order fails to confirm status=='finished', executor must NOT send a blind market fallback."""
    monkeypatch.setenv("ENABLE_AUTO_TRADING", "true")
    monkeypatch.setenv("ENTRY_ORDER_TYPE", "maker")
    monkeypatch.setenv("MAKER_TIMEOUT_SECONDS", "0")
    monkeypatch.setenv("MAKER_FALLBACK_TO_MARKET", "true")

    client = MagicMock()
    client.get_positions.return_value = None
    client.get_futures_contract.return_value = {"order_price_round": "0.01"}
    client.get_position_detail.return_value = {"pos_margin_mode": "cross", "leverage": 0, "cross_leverage_limit": 10}
    client.get_order_book_top.return_value = {"bid": 2000.0, "ask": 2000.5}

    # Case A: 0 filled, cancel_order & get_order both report still 'open' (network/exchange hang)
    client.create_order.return_value = {"id": "m_open", "status": "open", "size": 10, "left": 10}
    client.cancel_order.return_value = None
    client.get_order.return_value = {"id": "m_open", "status": "open", "size": 10, "left": 10}

    executor = TradeExecutor(client, "ETH_USDT")
    executor.dry_run = False
    res_zero = executor.open_long(entry_price=2000.0, stop_loss=1970.0, qty=10, tp_price=0.0)
    assert res_zero["success"] is False
    assert res_zero["details"]["entry_mode"] == "maker_cancel_unconfirmed_aborted"
    assert client.create_order.call_count == 1  # Strictly NO market fallback order!

    # Case B: Partial 4/10 filled when cancel fails to confirm -> protects the 4 filled contracts with SL, no market fallback!
    client.create_order.reset_mock()
    client.create_order.return_value = {"id": "m_part", "status": "open", "size": 10, "left": 6}
    client.get_order.return_value = {"id": "m_part", "status": "open", "size": 10, "left": 6}
    client.create_price_stop_order.return_value = {"id": "sl_part"}

    res_part = executor.open_long(entry_price=2000.0, stop_loss=1970.0, qty=10, tp_price=0.0)
    assert res_part["success"] is True
    assert res_part["details"]["qty"] == 4
    assert res_part["details"]["entry_mode"] == "maker_partial_cancel_unconfirmed"
    assert client.create_order.call_count == 1  # No market fallback!
    assert client.create_price_stop_order.call_count == 1  # Partial fill is protected!


def test_duplicate_live_position_guard_blocks_accidental_stacking(monkeypatch):
    monkeypatch.setenv("ENABLE_AUTO_TRADING", "true")
    client = MagicMock()
    client.get_futures_contract.return_value = {"order_price_round": "0.01"}
    client.get_position_detail.return_value = {"pos_margin_mode": "cross", "leverage": 0, "cross_leverage_limit": 10}
    client.get_positions.return_value = {"size": -8, "entry_price": 60.0, "mark_price": 59.5}

    executor = TradeExecutor(client, "SOL_USDT")
    executor.dry_run = False
    res = executor.open_short(entry_price=59.5, stop_loss=62.0, qty=8, tp_price=0.0)

    assert res["success"] is False
    assert res["details"]["error"] == "position_already_exists"
    client.create_order.assert_not_called()


def test_adjust_stop_loss_falls_back_to_create_when_update_fails(monkeypatch):
    monkeypatch.setenv("ENABLE_AUTO_TRADING", "true")
    client = MagicMock()
    client.get_futures_contract.return_value = {"order_price_round": "0.01"}
    client.get_price_orders.return_value = [
        {"id": "stale_sl", "initial": {"reduce_only": True, "auto_size": "close"}, "trigger": {"rule": 2}}
    ]
    client.update_price_order.return_value = {"success": False, "message": "Order stale_sl not found"}
    client.create_price_stop_order.return_value = {"id": "fresh_sl_99"}

    executor = TradeExecutor(client, "ETH_USDT")
    executor.dry_run = False
    res = executor.adjust_stop_loss(direction="long", new_stop=2050.0, qty=5, old_stop=2010.0)

    assert res["success"] is True
    assert res["details"]["method"] == "fallback_create"
    assert res["details"]["order_id"] == "fresh_sl_99"
    client.create_price_stop_order.assert_called_once()


def test_flash_wick_mark_last_deviation_blocks_bad_entry_and_allows_retry(monkeypatch):
    monkeypatch.setenv("MAX_MARK_LAST_DEVIATION_PCT", "0.015")
    decision_dt = datetime(2026, 12, 21, 0, 5, tzinfo=timezone.utc)
    main_client = _build_mock_universe_client(decision_dt, equity=930.0)
    sub_client = _build_mock_universe_client(decision_dt, equity=300.0)

    orig_ticker = main_client.get_ticker.side_effect

    def _wicked_ticker(contract: str):
        base = orig_ticker(contract)
        if contract == "SOL_USDT":
            # Simulate +3.5% illiquid upward flash wick on SOL last price vs mark price
            return {"last": base["mark_price"] * 1.035, "mark_price": base["mark_price"]}
        return base

    main_client.get_ticker.side_effect = _wicked_ticker
    ctx_wick = DualPodContext(main_client=main_client, sub_client=sub_client, now_utc=decision_dt)
    res_wick = PodN1CarryXSecStrategy(main_client, "SOL_USDT", ctx_wick).analyze()
    assert res_wick.action == "none"
    assert res_wick.details["reason"] == "mark_last_deviation_guard"

    # Next 5m tick once wick subsides -> must still enter cleanly because 1D bar was NOT prematurely consumed!
    main_client.get_ticker.side_effect = orig_ticker
    ctx_clean = DualPodContext(main_client=main_client, sub_client=sub_client, now_utc=decision_dt)
    res_clean = PodN1CarryXSecStrategy(main_client, "SOL_USDT", ctx_clean).analyze()
    assert res_clean.action == "open_long"


def test_active_circuit_breaker_force_closes_existing_open_positions(monkeypatch):
    monkeypatch.setenv("GLOBAL_CIRCUIT_BREAKER_EQUITY", "880")
    monkeypatch.setenv("CIRCUIT_BREAKER_FORCE_CLOSE", "true")
    decision_dt = datetime(2026, 12, 21, 2, 10, tzinfo=timezone.utc)

    # Combined equity = 620 + 230 = 850 <= 880 -> Circuit breaker tripped!
    main_client = _build_mock_universe_client(decision_dt, equity=620.0, used_margin=45.0)
    sub_client = _build_mock_universe_client(decision_dt, equity=230.0, used_margin=30.0)
    main_client.get_positions.return_value = {"size": -8, "entry_price": 60.0, "mark_price": 64.0, "unrealised_pnl": -32.0}
    sub_client.get_positions.return_value = {"size": 20, "entry_price": 88000.0, "mark_price": 85000.0, "unrealised_pnl": -6.0}

    ctx = DualPodContext(main_client=main_client, sub_client=sub_client, now_utc=decision_dt)
    assert ctx.cb_locked is True

    r1 = PodN1CarryXSecStrategy(main_client, "SOL_USDT", ctx).analyze()
    r2 = PodN2SafeFundStrategy(sub_client, "BTC_USDT", ctx).analyze()
    assert r1.action == "close"
    assert r1.details["reason"] == "circuit_breaker_emergency_flatten"
    assert r2.action == "close"
    assert r2.details["reason"] == "circuit_breaker_emergency_flatten"


def test_concurrent_prefetch_and_account_refresh_efficiency():
    decision_dt = datetime(2026, 12, 21, 0, 5, tzinfo=timezone.utc)
    main_client = _build_mock_universe_client(decision_dt, equity=930.0, used_margin=0.0)
    sub_client = _build_mock_universe_client(decision_dt, equity=300.0, used_margin=0.0)
    main_client.get_funding_rates.return_value = [
        {"t": int(decision_dt.timestamp()) - 86400, "r": 0.0001},
        {"t": int(decision_dt.timestamp()) - 57600, "r": 0.0001},
        {"t": int(decision_dt.timestamp()) - 28800, "r": 0.0001},
    ]

    ctx = DualPodContext(main_client=main_client, sub_client=sub_client, now_utc=decision_dt)
    ctx.prefetch_symbols(config.V2_N1_BASKET)

    # All 5 symbols cached in parallel: get_funding_rates called once per symbol (5 total, not 10!)
    assert len(ctx._feature_cache) == 5
    assert main_client.get_funding_rates.call_count == 5

    # Simulate margin consumption after a trade and verify refresh_accounts updates live margin
    main_client.get_account.return_value = {
        "total": 929.5,
        "available": 880.0,
        "initial_margin": 49.5,
        "unrealised_pnl": 0.0,
    }
    ctx.refresh_accounts()
    assert ctx.main_used_margin == pytest.approx(49.5)


def test_credential_redaction_and_public_repo_zero_pii_leak(capsys):
    # 1. TelegramNotifier must scrub bot_token & chat_id even from urllib3 exception URLs
    fake_token = "123456789:AAH_SecretBotTokenValue_XYZ987654"
    fake_chat = "-1009876543210"
    notifier = TelegramNotifier(bot_token=fake_token, chat_id=fake_chat)

    with patch(
        "telegram_notifier.requests.post",
        side_effect= RuntimeError(f"Max retries exceeded with url: /bot{fake_token}/sendMessage (chat={fake_chat})"),
    ):
        ok = notifier.send("hello")
        assert ok is False

    captured = capsys.readouterr().out
    assert fake_token not in captured
    assert fake_chat not in captured
    assert "***" in captured

    # 2. GateClient._redact must scrub api_key, api_secret, and exchange user_id
    gc = GateClient(api_key="my_super_secret_gate_key", api_secret="my_super_secret_gate_hmac")
    redacted = gc._redact('{"user_id": 99887766, "key": "my_super_secret_gate_key", "sig": "my_super_secret_gate_hmac"}')
    assert "99887766" not in redacted
    assert "my_super_secret_gate_key" not in redacted
    assert "my_super_secret_gate_hmac" not in redacted

    # 3. Static regex scan of all tracked non-asset files for hardcoded local user paths or raw tokens
    import re
    repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    tracked = subprocess.check_output(["git", "ls-files"], cwd=repo_root, text=True).splitlines()
    forbidden_regexes = [
        re.compile(r"[A-Za-z]:\\Users\\[^\\]+\\OneDrive", re.I),
        re.compile(r"(?:ghp_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})"),
    ]
    for rel_path in tracked:
        if rel_path.startswith("tests/") or rel_path.endswith((".csv", ".jpg", ".png", ".html")):
            continue
        full_p = os.path.join(repo_root, rel_path)
        if not os.path.exists(full_p):
            continue
        with open(full_p, "r", encoding="utf-8", errors="ignore") as fp:
            content = fp.read()
        for rx in forbidden_regexes:
            assert not rx.search(content), f"Forbidden local path or secret pattern '{rx.pattern}' found in {rel_path}"
