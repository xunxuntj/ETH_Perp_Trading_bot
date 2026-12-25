"""
Unit tests for critical execution, portfolio report, and Telegram delivery modules:
- execution_flow.py (signal-only mode, open, close, close-and-reverse, partial failure)
- generate_portfolio_report.py (single asset stats, PositionClose price/size extraction, V2 metadata & CI fail-fast)
- telegram_notifier.py (UTF-16 >1024 caption auto-split, reactive caption overflow fallback, HTML entity fallback)
"""

from unittest.mock import MagicMock, patch
import pandas as pd
import pytest

from execution_flow import ExecutionFlow
from strategy import TradeResult
from telegram_notifier import TelegramNotifier, utf16_len
import generate_portfolio_report as gpr
from generate_portfolio_report import (
    build_strategy_metadata,
    calculate_single_asset_stats,
    compute_trade_one_r,
    extract_close_prices_and_size,
)


def test_execution_flow_signal_only_never_executes_orders(monkeypatch):
    monkeypatch.setenv("ENABLE_AUTO_TRADING", "false")
    client = MagicMock()
    flow = ExecutionFlow(client, contract="ETH_USDT")
    flow.strategy.analyze = MagicMock(return_value=TradeResult(
        action="open_long", message="Long signal",
        details={"entry": 2000.0, "stop_loss": 1980.0, "qty": 10, "tp_price": 2100.0}
    ))
    flow.executor.open_long = MagicMock()

    res = flow.execute_strategy_and_trade()
    assert res["strategy_action"] == "open_long"
    assert res["trade_executed"] is False
    flow.executor.open_long.assert_not_called()


def test_execution_flow_close_and_reverse_validates_and_handles_partial_failure(monkeypatch):
    monkeypatch.setenv("ENABLE_AUTO_TRADING", "true")
    client = MagicMock()
    client.get_positions.return_value = {"size": 10, "entry_price": 2000.0}
    client.get_ticker.return_value = {"last": 1990.0}

    flow = ExecutionFlow(client, contract="ETH_USDT")
    flow.executor.close_position = MagicMock(return_value={"success": True, "message": "Closed long"})

    # 1. Invalid reverse qty (0) -> aborts reverse cleanly with partial_failure flag
    res_invalid = flow._execute_close_and_reverse(
        TradeResult(action="close_and_reverse_short", message="rev", details={"pnl": -1.0, "reverse_stop": 2010.0, "reverse_qty": 0}),
        "short"
    )
    assert res_invalid["trade_details"]["partial_failure"] is True

    # 2. Valid reverse params but open_short fails -> alerts partial_failure and passes tp_price
    flow.executor.open_short = MagicMock(return_value={"success": False, "message": "Margin insufficient"})
    res_partial = flow._execute_close_and_reverse(
        TradeResult(action="close_and_reverse_short", message="rev", details={"pnl": -1.0, "reverse_stop": 2010.0, "reverse_qty": 5}),
        "short"
    )
    assert res_partial["trade_executed"] is False
    assert res_partial["trade_details"]["partial_failure"] is True
    assert "半成交告警" in res_partial["message"]
    _, kwargs = flow.executor.open_short.call_args
    assert kwargs["tp_price"] == pytest.approx(1890.0)


def test_portfolio_report_single_asset_stats_and_annualized_math():
    df = pd.DataFrame([
        {"pnl": 50.0, "pnl_pnl": 52.0, "pnl_fee": -1.5, "funding_fee": -0.5, "total_slippage": 0.1, "size": 10, "duration_sec": 3600, "side": "long"},
        {"pnl": -10.0, "pnl_pnl": -9.0, "pnl_fee": -0.8, "funding_fee": -0.2, "total_slippage": 0.1, "size": 10, "duration_sec": 1800, "side": "short"},
    ])
    stats = calculate_single_asset_stats(df, "ETH_USDT", initial_capital=700.0)
    assert stats["total_pnl"] == pytest.approx(40.0)
    assert stats["total_trades"] == 2
    assert stats["win_rate"] == pytest.approx(0.5)
    assert stats["profit_factor"] == pytest.approx(5.0)
    assert stats["long_count"] == 1 and stats["short_count"] == 1

    initial_capital = 700.0
    days = 100
    return_rate = stats["total_pnl"] / initial_capital
    annualized_return = return_rate * (365.0 / days)
    assert return_rate == pytest.approx(40.0 / 700.0)
    assert annualized_return == pytest.approx((40.0 / 700.0) * 3.65)


def test_extract_close_prices_and_size_handles_gate_short_and_long_records():
    # Short position closed: short_price is entry, long_price is close, accum_size/max_size is negative
    short_item = {
        "side": "short",
        "short_price": "60.50",
        "long_price": "61.20",
        "accum_size": "-18",
    }
    side_s, entry_s, close_s, size_s = extract_close_prices_and_size(short_item)
    assert side_s == "short"
    assert entry_s == pytest.approx(60.50)
    assert close_s == pytest.approx(61.20)
    assert size_s == pytest.approx(18.0)

    # Long position closed: long_price is entry, short_price is close, max_size is positive
    long_item = {
        "side": "long",
        "long_price": "88000.0",
        "short_price": "91250.5",
        "max_size": "25",
    }
    side_l, entry_l, close_l, size_l = extract_close_prices_and_size(long_item)
    assert side_l == "long"
    assert entry_l == pytest.approx(88000.0)
    assert close_l == pytest.approx(91250.5)
    assert size_l == pytest.approx(25.0)


def test_v2_report_metadata_and_r_multiple_denominators(monkeypatch):
    monkeypatch.setenv("V2_RISK_SCALE", "2.0")
    basket = ["BTC_USDT", "ETH_USDT", "SOL_USDT", "DOGE_USDT", "LINK_USDT"]
    sub_set = {"BTC_USDT", "ETH_USDT", "SOL_USDT"}
    meta = build_strategy_metadata(is_v2=True, active_basket=basket, sub_basket_set=sub_set)

    assert "V2 Post-ETF" in meta["strategy_title"]
    assert meta["weight_labels"]["BTC_USDT"] == "N1:20%+N2:40%"
    assert meta["weight_labels"]["LINK_USDT"] == "N1:20%"

    # N1 1R on 1,000U at 2.0x scale: 0.065 * 2.0 / 5 * 1000 = 26.0U
    r_n1 = compute_trade_one_r(1000.0, "LINK_USDT", "t-n1_entry", is_v2=True, n1_count=5, risk_scale=2.0)
    assert r_n1 == pytest.approx(26.0)

    # N2 1R on 1,000U for BTC (40% weight) at 2.0x scale: 0.025 * 2.0 * 0.40 * 1000 = 20.0U
    r_n2 = compute_trade_one_r(1000.0, "BTC_USDT", "[Sub-N2] ao-123", is_v2=True, n1_count=5, risk_scale=2.0)
    assert r_n2 == pytest.approx(20.0)


def test_telegram_notifier_missing_credentials_and_success():
    notifier_empty = TelegramNotifier(bot_token="", chat_id="")
    assert notifier_empty.send("hello") is False

    notifier = TelegramNotifier(bot_token="123:abc", chat_id="999")
    mock_resp = MagicMock(status_code=200)
    with patch("telegram_notifier.requests.post", return_value=mock_resp) as mock_post:
        assert notifier.send("Test alert") is True
        mock_post.assert_called_once()


def test_telegram_send_document_auto_splits_long_5coin_caption(tmp_path):
    report_file = tmp_path / "portfolio_report_test.html"
    report_file.write_text("<html><body>V2 Report</body></html>", encoding="utf-8")

    # Build a 5-coin HTML caption exceeding 1,024 UTF-16 code units (exact regression case)
    long_caption = "📊 <b>[Gate.io 实盘 V2 Post-ETF 双核组合战报]</b>\n" + (
        "• <b>LINK_USDT (N1:20%)</b>: 净利 <b>+12.34 U</b> | 3笔 (胜率 67%, PF 2.10, 滑点 0.12U/1.2T)\n" * 16
    )
    assert utf16_len(long_caption) > 1024

    notifier = TelegramNotifier(bot_token="123456:ABCDEF", chat_id="-10012345")
    mock_ok = MagicMock(status_code=200, text='{"ok":true}')

    with patch("telegram_notifier.requests.post", return_value=mock_ok) as mock_post:
        assert notifier.send_document(str(report_file), caption=long_caption) is True
        assert mock_post.call_count == 2

        first_call = mock_post.call_args_list[0]
        second_call = mock_post.call_args_list[1]
        assert first_call.args[0].endswith("/sendMessage")
        assert first_call.kwargs["json"]["text"] == long_caption
        assert second_call.args[0].endswith("/sendDocument")
        assert utf16_len(second_call.kwargs["data"]["caption"]) < 150


def test_telegram_reactive_fallbacks_for_caption_overflow_and_entity_errors(tmp_path):
    report_file = tmp_path / "report.html"
    report_file.write_text("<html></html>", encoding="utf-8")
    notifier = TelegramNotifier(bot_token="123456:ABCDEF", chat_id="987654")

    # 1. Reactive fallback when sendDocument unexpectedly returns 400 "message caption is too long"
    resp_too_long = MagicMock(
        status_code=400,
        text='{"ok":false,"error_code":400,"description":"Bad Request: message caption is too long"}',
    )
    resp_ok = MagicMock(status_code=200, text='{"ok":true}')
    with patch("telegram_notifier.requests.post", side_effect=[resp_too_long, resp_ok, resp_ok]) as mock_post:
        assert notifier.send_document(str(report_file), caption="<b>Borderline caption</b>") is True
        assert mock_post.call_count == 3
        assert mock_post.call_args_list[1].args[0].endswith("/sendMessage")
        assert mock_post.call_args_list[2].args[0].endswith("/sendDocument")

    # 2. Reactive plain-text fallback when sendMessage returns 400 "can't parse entities"
    resp_bad_html = MagicMock(
        status_code=400,
        text='{"ok":false,"error_code":400,"description":"Bad Request: can\'t parse entities"}',
    )
    with patch("telegram_notifier.requests.post", side_effect=[resp_bad_html, resp_ok]) as mock_post2:
        assert notifier.send("<b>Broken <unclosed tag", parse_mode="HTML") is True
        assert mock_post2.call_count == 2
        retry_payload = mock_post2.call_args_list[1].kwargs["json"]
        assert "parse_mode" not in retry_payload
        assert "Broken " in retry_payload["text"]


def test_report_main_exits_nonzero_when_telegram_delivery_fails(tmp_path, monkeypatch):
    monkeypatch.setenv("GATE_API_KEY", "dummy_key")
    monkeypatch.setenv("GATE_API_SECRET", "dummy_secret")
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123456:ABCDEF")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "999999")
    monkeypatch.setenv("STRATEGY_MODE", "v2_post_etf")

    mock_client = MagicMock()
    mock_client.get_account.return_value = {"total": "1150.0", "unrealised_pnl": "0.0"}
    mock_client.get_positions.return_value = None

    with patch.object(gpr, "GateClient", return_value=mock_client), \
         patch.object(gpr, "fetch_all_position_closes", return_value=pd.DataFrame()), \
         patch.object(gpr, "send_telegram_document", return_value=False):
        with pytest.raises(SystemExit) as exc_info:
            gpr.main()
        assert exc_info.value.code == 1
