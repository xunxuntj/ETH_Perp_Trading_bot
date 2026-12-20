"""
Unit tests for Post-Only Maker limit entry with timeout cancel, partial fills,
and optional market fallback.
"""

import os
import sys
import json
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from gate_client import GateClient
from trading_executor import TradeExecutor


def _make_live_executor(monkeypatch, order_type="maker", timeout=1, poll=0.1, fallback=True):
    monkeypatch.setenv("ENTRY_ORDER_TYPE", order_type)
    monkeypatch.setenv("MAKER_TIMEOUT_SECONDS", str(timeout))
    monkeypatch.setenv("MAKER_POLL_INTERVAL", str(poll))
    monkeypatch.setenv("MAKER_FALLBACK_TO_MARKET", "true" if fallback else "false")

    client = MagicMock()
    client.get_futures_contract.return_value = {"order_price_round": "0.01"}
    client.get_position_detail.return_value = {
        "pos_margin_mode": "cross",
        "leverage": 0,
        "cross_leverage_limit": 10,
    }
    client.get_order_book_top.return_value = {"bid": 2000.0, "ask": 2000.5}
    client.create_price_stop_order.return_value = {"id": "sl_1"}
    client.cancel_price_orders.return_value = None
    client.cancel_orders.return_value = None

    executor = TradeExecutor(client, contract="ETH_USDT")
    executor.dry_run = False
    return executor, client


def test_maker_immediate_full_fill_long(monkeypatch):
    executor, client = _make_live_executor(monkeypatch, order_type="maker", fallback=True)
    client.create_order.side_effect = [
        {"id": "m_1", "status": "finished", "finish_as": "filled", "size": 10, "left": 0},
        {"id": "tp_1", "status": "open"},
    ]

    res = executor.open_long(entry_price=2001.0, stop_loss=1980.0, qty=10, tp_price=2100.0)
    assert res["success"] is True
    assert res["details"]["entry_mode"] == "maker_filled"
    assert res["details"]["qty"] == 10
    first_call = client.create_order.call_args_list[0].kwargs
    assert first_call["price"] == 2000.0  # Best bid
    assert first_call["tif"] == "poc"
    client.get_order.assert_not_called()


def test_maker_delayed_fill_via_polling_short(monkeypatch):
    executor, client = _make_live_executor(monkeypatch, order_type="maker", timeout=5, poll=0.1, fallback=True)
    client.create_order.side_effect = [
        {"id": "m_2", "status": "open", "size": -8, "left": -8},
        {"id": "tp_2", "status": "open"},
    ]
    client.get_order.side_effect = [
        {"id": "m_2", "status": "open", "size": -8, "left": -4},
        {"id": "m_2", "status": "finished", "finish_as": "filled", "size": -8, "left": 0},
    ]

    with patch("trading_executor.time.sleep"):
        res = executor.open_short(entry_price=2000.0, stop_loss=2020.0, qty=8, tp_price=1900.0)

    assert res["success"] is True
    assert res["details"]["entry_mode"] == "maker_filled"
    assert res["details"]["qty"] == 8
    first_call = client.create_order.call_args_list[0].kwargs
    assert first_call["price"] == 2000.5  # Best ask
    assert first_call["tif"] == "poc"
    client.cancel_order.assert_not_called()


def test_maker_timeout_cancels_and_falls_back_to_market(monkeypatch):
    executor, client = _make_live_executor(monkeypatch, order_type="maker", timeout=0, poll=0.1, fallback=True)
    client.create_order.side_effect = [
        {"id": "m_3", "status": "open", "size": 10, "left": 10},   # Post-only limit
        {"id": "fb_3", "status": "finished", "size": 10, "left": 0},  # Market fallback
        {"id": "tp_3", "status": "open"},
    ]
    client.cancel_order.return_value = {"id": "m_3", "status": "finished", "finish_as": "cancelled", "size": 10, "left": 10}

    res = executor.open_long(entry_price=2000.0, stop_loss=1980.0, qty=10, tp_price=2100.0)
    assert res["success"] is True
    assert res["details"]["entry_mode"] == "market_fallback"
    assert res["details"]["qty"] == 10
    client.cancel_order.assert_called_once_with("m_3")
    fb_call = client.create_order.call_args_list[1].kwargs
    assert fb_call["price"] is None
    assert fb_call["size"] == 10


def test_maker_timeout_without_fallback_returns_failure_no_sl_tp(monkeypatch):
    executor, client = _make_live_executor(monkeypatch, order_type="maker", timeout=0, poll=0.1, fallback=False)
    client.create_order.return_value = {"id": "m_4", "status": "open", "size": 10, "left": 10}
    client.cancel_order.return_value = {"id": "m_4", "status": "finished", "finish_as": "cancelled", "size": 10, "left": 10}

    res = executor.open_long(entry_price=2000.0, stop_loss=1980.0, qty=10, tp_price=2100.0)
    assert res["success"] is False
    assert res["details"]["entry_mode"] == "maker_timeout_unfilled"
    client.cancel_order.assert_called_once_with("m_4")
    client.create_price_stop_order.assert_not_called()
    assert client.create_order.call_count == 1


def test_maker_partial_fill_plus_market_remainder(monkeypatch):
    executor, client = _make_live_executor(monkeypatch, order_type="maker", timeout=0, poll=0.1, fallback=True)
    client.create_order.side_effect = [
        {"id": "m_5", "status": "open", "size": 10, "left": 6},
        {"id": "fb_5", "status": "finished", "size": 6, "left": 0},
        {"id": "tp_5", "status": "open"},
    ]
    client.cancel_order.return_value = {"id": "m_5", "status": "finished", "finish_as": "cancelled", "size": 10, "left": 6}

    res = executor.open_long(entry_price=2000.0, stop_loss=1980.0, qty=10, tp_price=2100.0)
    assert res["success"] is True
    assert res["details"]["entry_mode"] == "maker_partial_plus_market"
    assert res["details"]["qty"] == 10
    fb_call = client.create_order.call_args_list[1].kwargs
    assert fb_call["price"] is None
    assert fb_call["size"] == 6


def test_maker_poc_reject_falls_back_to_market(monkeypatch):
    executor, client = _make_live_executor(monkeypatch, order_type="maker", fallback=True)
    client.create_order.side_effect = [
        Exception("ORDER_POC_IMMEDIATE"),
        {"id": "fb_6", "status": "finished", "size": 10, "left": 0},
        {"id": "tp_6", "status": "open"},
    ]

    res = executor.open_long(entry_price=2000.0, stop_loss=1980.0, qty=10, tp_price=2100.0)
    assert res["success"] is True
    assert res["details"]["entry_mode"] == "market_fallback"


def test_gate_client_create_order_sends_poc_tif_and_parses_order_book():
    client = GateClient("k", "s")
    client.get_futures_contract = MagicMock(return_value={"order_price_round": "0.01"})

    mock_post_resp = MagicMock(status_code=200)
    mock_post_resp.json.return_value = {"id": "ord_1"}
    client.session.post = MagicMock(return_value=mock_post_resp)

    client.create_order(contract="ETH_USDT", size=5, price=2000.12, reduce_only=False, text="maker", tif="poc")
    sent_body = json.loads(client.session.post.call_args.kwargs["data"])
    assert sent_body["tif"] == "poc"
    assert sent_body["price"] == "2000.12"

    mock_get_resp = MagicMock(status_code=200)
    mock_get_resp.json.return_value = {"bids": [{"p": "1999.90", "s": 10}], "asks": [{"p": "2000.10", "s": 8}]}
    client.session.get = MagicMock(return_value=mock_get_resp)

    top = client.get_order_book_top("ETH_USDT")
    assert top == {"bid": 1999.90, "ask": 2000.10}
