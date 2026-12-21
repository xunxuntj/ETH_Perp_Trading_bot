"""
Gate.io API 客户端
获取 K线数据和持仓信息
"""

import time
import hashlib
import hmac
import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry
import json
from typing import Optional
import pandas as pd
import os
import re

from config import (
    GATE_API_BASE_URL,
    GATE_HTTP_CONNECT_TIMEOUT,
    GATE_HTTP_MAX_RETRIES,
    GATE_HTTP_POOL_MAXSIZE,
    GATE_HTTP_READ_TIMEOUT,
    get_default_tick_size,
)

BASE_URL = GATE_API_BASE_URL


class GateClient:
    def __init__(self, api_key: str = "", api_secret: str = "", debug: bool = False, base_url: Optional[str] = None):
        self.api_key = api_key
        self.api_secret = api_secret
        self.base_url = (base_url or os.environ.get("GATE_API_BASE_URL", BASE_URL)).rstrip("/")
        self.session = requests.Session()
        # Mount connection-pooled automatic retry adapter for idempotent GET requests (429 / 5xx)
        retry_strategy = Retry(
            total=GATE_HTTP_MAX_RETRIES,
            backoff_factor=0.5,
            status_forcelist=[429, 500, 502, 503, 504],
            allowed_methods=["GET"],
            raise_on_status=False,
        )
        adapter = HTTPAdapter(
            pool_connections=GATE_HTTP_POOL_MAXSIZE,
            pool_maxsize=GATE_HTTP_POOL_MAXSIZE,
            max_retries=retry_strategy,
        )
        self.session.mount("https://", adapter)
        self.session.mount("http://", adapter)
        self.timeout = (GATE_HTTP_CONNECT_TIMEOUT, GATE_HTTP_READ_TIMEOUT)
        # Enable debug if parameter True or environment variable GATE_DEBUG is set
        gate_debug = os.getenv('GATE_DEBUG', '').lower()
        self.debug = bool(debug or (gate_debug not in ('', '0', 'false', 'no', 'off')))
        self._contract_cache = {}
        self._in_dual_mode = False

    def _redact(self, text: object) -> str:
        """Mask API credentials and exchange user_id fields before printing to public CI logs."""
        msg = str(text or "")
        for secret in (self.api_key, self.api_secret):
            if secret and len(secret) >= 4:
                msg = msg.replace(secret, "***")
        msg = re.sub(r'("?(?:user_id|user|uid)"?\s*:\s*)[0-9]+', r"\1***", msg, flags=re.IGNORECASE)
        return msg
    
    def _clean_text(self, text: str) -> str:
        """
        格式化备注信息以符合 Gate.io API 规范：
        1. 必须以 't-' 开头。
        2. 去除 't-' 后长度不能超过 28 字节。
        3. 只允许字母、数字、下划线、连字符和点号。
        """
        if not text:
            return ""
        
        import re
        if text.startswith("t-"):
            content = text[2:]
        else:
            content = text
            
        # 仅保留合法字符 (a-zA-Z0-9_.-)
        content = re.sub(r"[^a-zA-Z0-9_\-\.]", "_", content)
        
        # 截断超出部分（28字节）
        encoded = content.encode("utf-8")
        if len(encoded) > 28:
            content = encoded[:28].decode("utf-8", errors="ignore")
            
        return "t-" + content

    def _sign(self, method: str, url: str, query_string: str = "", body: str = "") -> dict:
        """生成签名请求头"""
        t = str(int(time.time()))
        hashed_body = hashlib.sha512(body.encode()).hexdigest()
        
        s = f"{method}\n{url}\n{query_string}\n{hashed_body}\n{t}"
        sign = hmac.new(
            self.api_secret.encode(), 
            s.encode(), 
            hashlib.sha512
        ).hexdigest()
        
        return {
            "KEY": self.api_key,
            "Timestamp": t,
            "SIGN": sign,
            "Content-Type": "application/json",
            "X-Gate-Size-Decimal": "1"
        }

    
    def get_candlesticks(self, contract: str, interval: str = "30m", limit: int = 300) -> pd.DataFrame:
        """
        获取合约 K 线数据
        interval: 1m, 5m, 15m, 30m, 1h, 4h, 1d
        """
        url = f"{BASE_URL}/futures/usdt/candlesticks"
        params = {
            "contract": contract,
            "interval": interval,
            "limit": limit
        }
        
        resp = self.session.get(url, params=params, timeout=self.timeout)
        resp.raise_for_status()
        data = resp.json()
        
        # Gate.io 返回: [{t, o, h, l, c, v, sum}, ...]
        df = pd.DataFrame(data)
        df = df.rename(columns={
            't': 'timestamp',
            'o': 'open',
            'h': 'high', 
            'l': 'low',
            'c': 'close',
            'v': 'volume'
        })
        
        df['timestamp'] = pd.to_datetime(df['timestamp'].astype(int), unit='s')
        
        for col in ['open', 'high', 'low', 'close', 'volume']:
            df[col] = df[col].astype(float)
        
        df = df.sort_values('timestamp').reset_index(drop=True)
        df.set_index('timestamp', inplace=True)
        
        return df
    
    def ensure_single_position_mode(self) -> bool:
        """
        Switch Gate.io USDT perpetual account from dual (hedge) mode to single (one-way) mode
        when flat, ensuring /positions/{contract} and auto_size='close' stop orders work uniformly.
        """
        url_path = "/api/v4/futures/usdt/dual_mode"
        full_url = f"{BASE_URL}/futures/usdt/dual_mode"
        query_string = "dual_mode=false"
        try:
            headers = self._sign("POST", url_path, query_string, "")
            resp = self.session.post(
                full_url,
                params={"dual_mode": "false"},
                data="",
                headers=headers,
                timeout=self.timeout,
            )
            if resp.status_code in (200, 201):
                self._in_dual_mode = False
                print("[GATE INFO] 已自动将合约账户切换为单向持仓模式 (dual_mode=false)")
                return True
        except Exception as exc:
            print(f"[GATE WARNING] 自动切换单向持仓模式失败: {exc}")
        return False

    def _handle_position_400(self, resp, contract: str, retry_fn):
        """
        Handle Gate.io HTTP 400 on GET /futures/usdt/positions/{contract}:
          - POSITION_NOT_FOUND / USER_NOT_FOUND (uninitialized contract or brand-new futures sub-account) -> None
          - Dual-mode mismatch -> auto-switch to single mode once and retry, or query /dual_comp/positions/{contract}
        """
        label = ""
        msg = ""
        raw_body = ""
        try:
            raw_body = (resp.text or "")[:240]
        except Exception:
            raw_body = ""
        print(f"[GATE INFO] positions/{contract} HTTP 400 body: {raw_body}")
        try:
            err = resp.json()
            if isinstance(err, dict):
                label = str(err.get("label", "")).upper()
                msg = str(err.get("message", "")).lower()
        except Exception:
            msg = raw_body.lower()

        if (
            label in ("POSITION_NOT_FOUND", "USER_NOT_FOUND", "CONTRACT_NOT_FOUND", "POSITION_EMPTY")
            or "not found" in msg
            or "not exist" in msg
            or "user_not_found" in msg
            or "position_not_found" in msg
        ):
            return True, None

        if "dual" in label.lower() or "dual" in msg or self._in_dual_mode:
            if self.ensure_single_position_mode():
                return True, retry_fn()
            # Read-only fallback via /dual_comp/positions/{contract} if dual_mode switch wasn't allowed
            dual_path = f"/api/v4/futures/usdt/dual_comp/positions/{contract}"
            dual_url = f"{BASE_URL}/futures/usdt/dual_comp/positions/{contract}"
            d_headers = self._sign("GET", dual_path, "", "")
            d_resp = self.session.get(dual_url, headers=d_headers, timeout=self.timeout)
            if d_resp.status_code in (400, 404):
                return True, None
            if d_resp.status_code == 200:
                items = d_resp.json()
                if isinstance(items, list):
                    for it in items:
                        sz = int(float(it.get("size", 0) or 0))
                        if sz != 0:
                            return True, {
                                "size": sz,
                                "entry_price": float(it.get("entry_price", 0) or 0),
                                "mark_price": float(it.get("mark_price", 0) or 0),
                                "liq_price": float(it["liq_price"]) if it.get("liq_price") else None,
                                "unrealised_pnl": float(it.get("unrealised_pnl", 0) or 0),
                                "leverage": int(it.get("leverage", 1) or 1),
                                "margin": float(it.get("margin", 0) or 0),
                            }
                    return True, None

        return False, None

    def get_positions(self, contract: str, _retried: bool = False) -> Optional[dict]:
        """获取当前持仓"""
        if self._in_dual_mode and not _retried:
            self.ensure_single_position_mode()

        url_path = f"/api/v4/futures/usdt/positions/{contract}"
        full_url = f"{BASE_URL}/futures/usdt/positions/{contract}"
        
        headers = self._sign("GET", url_path, "", "")
        resp = self.session.get(full_url, headers=headers, timeout=self.timeout)
        if self.debug:
            try:
                print(f"[GATE DEBUG] GET {full_url} status={resp.status_code} text={self._redact(resp.text[:1000])}")
            except Exception:
                pass
        
        if resp.status_code == 404:
            return None

        if resp.status_code == 400 and not _retried:
            handled, val = self._handle_position_400(
                resp, contract, lambda: self.get_positions(contract, _retried=True)
            )
            if handled:
                return val
        elif resp.status_code == 400 and _retried:
            return None
        
        resp.raise_for_status()
        data = resp.json()
        
        # 无持仓返回 size=0
        try:
            size_val = float(data.get('size', 0))
        except (ValueError, TypeError):
            size_val = 0.0
            
        if size_val == 0:
            return None
        
        return {
            'size': int(size_val),  # 正=多, 负=空
            'entry_price': float(data['entry_price']),
            'mark_price': float(data['mark_price']),
            'liq_price': float(data['liq_price']) if data.get('liq_price') else None,
            'unrealised_pnl': float(data.get('unrealised_pnl', 0)),
            'leverage': int(data.get('leverage', 1)),
            'margin': float(data.get('margin', 0))
        }
    
    def get_account(self) -> dict:
        """
        获取账户信息
        
        【关键信息】：
        API返回的字段（Gate.io全仓模式）:
        - cross_available: 全仓可用余额（全仓账户的关键字段）
        - available: 隔离仓可用余额
        - total: 账户总资金
        
        【优先级】: cross_available > available > total
        脚本会自动选择最合适的字段作为账户本金
        
        【调试】:
        设置 DEBUG=1 环境变量可看完整账户数据输出
        """
        url_path = "/api/v4/futures/usdt/accounts"
        full_url = f"{BASE_URL}/futures/usdt/accounts"
        
        headers = self._sign("GET", url_path, "", "")
        resp = self.session.get(full_url, headers=headers, timeout=self.timeout)
        # Debug: print request/response info to trace behavior in CI/actions
        if self.debug:
            try:
                text = self._redact(resp.text)
            except Exception:
                text = '<no-text>'
            masked_headers = headers.copy()
            if 'KEY' in masked_headers:
                masked_headers['KEY'] = '***'
            if 'SIGN' in masked_headers:
                masked_headers['SIGN'] = '***'
            print(f"[GATE DEBUG] GET {full_url} headers={masked_headers} status={resp.status_code}")
            print(f"[GATE DEBUG] resp.text (redacted): {text[:1000]}")

        resp.raise_for_status()

        try:
            data = resp.json()
            if self.debug:
                import sys
                print(f"[GATE RAW ACCOUNT] {self._redact(json.dumps(data))}", file=sys.stderr)
        except Exception as e:
            if self.debug:
                print(f"[GATE DEBUG] Failed to parse JSON: {self._redact(e)}")
                try:
                    print(f"[GATE DEBUG] resp.text full: {self._redact(resp.text)}")
                except Exception:
                    pass
            raise

        def _safe_float(value):
            try:
                return float(value or 0)
            except Exception:
                return 0.0

        def _parse_entry(entry: dict) -> dict:
            if isinstance(entry, dict) and "in_dual_mode" in entry:
                self._in_dual_mode = bool(entry.get("in_dual_mode"))
            cross_margin_balance = _safe_float(entry.get('cross_margin_balance', 0))
            cross_available = _safe_float(entry.get('cross_available', 0))
            cross_initial_margin = _safe_float(entry.get('cross_initial_margin', 0))
            cross_order_margin = _safe_float(entry.get('cross_order_margin', 0))

            available = _safe_float(entry.get('available', entry.get('free', 0)))
            raw_total = _safe_float(entry.get('total', entry.get('equity', entry.get('wallet_balance', 0))))
            unrealised_pnl = _safe_float(entry.get('unrealised_pnl', entry.get('unrealized_pnl', entry.get('cross_unrealised_pnl', 0))))

            if cross_margin_balance <= 0 and (cross_available > 0 or cross_initial_margin > 0 or cross_order_margin > 0):
                cross_margin_balance = cross_available + cross_initial_margin + cross_order_margin

            total = cross_margin_balance if cross_margin_balance > 0 else raw_total
            final_available = cross_available if cross_available > 0 else available
            initial_margin = cross_initial_margin + cross_order_margin
            if initial_margin <= 0 and total > 0 and final_available >= 0 and total > final_available:
                initial_margin = max(0.0, total - final_available)

            if self.debug:
                print(
                    f"[GATE DEBUG] selected total equity: {total}, available: {final_available}, "
                    f"initial_margin: {initial_margin}, unrealised_pnl: {unrealised_pnl}"
                )

            return {
                'total': total,
                'available': final_available,
                'initial_margin': initial_margin,
                'unrealised_pnl': unrealised_pnl
            }

        if isinstance(data, list):
            entry = None
            for item in data:
                if str(item.get('currency', '')).upper() in ('USDT', 'USD'):
                    entry = item
                    break
            if entry is None and len(data) > 0:
                entry = data[0]
            if entry:
                return _parse_entry(entry)
            return {'total': 0.0, 'available': 0.0, 'initial_margin': 0.0, 'unrealised_pnl': 0.0}

        if isinstance(data, dict):
            return _parse_entry(data)

        if self.debug:
            print(f"[GATE DEBUG] get_account: unknown response shape: {type(data)}")
        return {'total': 0.0, 'available': 0.0, 'initial_margin': 0.0, 'unrealised_pnl': 0.0}
    
    def get_ticker(self, contract: str) -> dict:
        """获取最新价格"""
        url = f"{BASE_URL}/futures/usdt/tickers"
        params = {"contract": contract}
        
        resp = self.session.get(url, params=params, timeout=self.timeout)
        resp.raise_for_status()
        data = resp.json()
        
        if data:
            return {
                'last': float(data[0]['last']),
                'mark_price': float(data[0]['mark_price'])
            }
        return {'last': 0, 'mark_price': 0}

    def get_funding_rates(self, contract: str, limit: int = 10) -> list:
        """
        Fetch historical 8h settled funding rates for a USDT perpetual contract.
        Returns a list of dicts [{'t': int_unix_ts, 'r': float_rate}, ...] sorted ascending by 't'.
        """
        url = f"{BASE_URL}/futures/usdt/funding_rate"
        params = {"contract": contract, "limit": limit}
        resp = self.session.get(url, params=params, timeout=self.timeout)
        resp.raise_for_status()
        data = resp.json()
        if not isinstance(data, list):
            return []
        parsed = []
        for item in data:
            try:
                ts = (int(item["t"]) // 28800) * 28800
                rate = float(item["r"])
                parsed.append({"t": ts, "r": rate})
            except (KeyError, ValueError, TypeError):
                continue
        parsed.sort(key=lambda x: x["t"])
        return parsed

    def get_prior_24h_funding(self, contract: str, before_ts: Optional[int] = None) -> float:
        """
        Sum the 3 most recent settled 8h funding rates strictly prior to before_ts (or <= now if before_ts is None).
        Matches backtest sig_funding_24h definition without lookahead.
        """
        rates = self.get_funding_rates(contract, limit=12)
        if not rates:
            return 0.0003
        if before_ts is not None:
            eligible = [item["r"] for item in rates if item["t"] < int(before_ts)]
        else:
            now_ts = int(time.time())
            eligible = [item["r"] for item in rates if item["t"] <= now_ts]
        if len(eligible) >= 3:
            return float(sum(eligible[-3:]))
        elif eligible:
            return float(sum(eligible))
        return 0.0003
    
    def get_position_closes(self, contract: str, limit: int = 10) -> list:
        """
        获取平仓记录
        用于判断最近的交易是盈利还是亏损
        """
        url_path = f"/api/v4/futures/usdt/position_close"
        full_url = f"{BASE_URL}/futures/usdt/position_close"
        query_string = f"contract={contract}&limit={limit}"
        
        headers = self._sign("GET", url_path, query_string, "")
        resp = self.session.get(full_url, params={"contract": contract, "limit": limit}, headers=headers, timeout=self.timeout)
        
        if resp.status_code != 200:
            return []
        
        data = resp.json()
        
        results = []
        for item in data:
            results.append({
                'time': int(item.get('time', 0)),
                'side': item.get('side', ''),  # long 或 short
                'pnl': float(item.get('pnl', 0)),  # 已实现盈亏
                'pnl_pnl': float(item.get('pnl_pnl', 0)),  # 仓位盈亏
                'pnl_fee': float(item.get('pnl_fee', 0)),  # 手续费
                'text': item.get('text', ''),  # 备注
                'entry_price': float(item.get('long_price', 0) or item.get('short_price', 0)),
            })
        
        return results
    
    def get_my_trades(self, contract: str, limit: int = 20) -> list:
        """
        获取成交记录
        """
        url_path = f"/api/v4/futures/usdt/my_trades"
        full_url = f"{BASE_URL}/futures/usdt/my_trades"
        query_string = f"contract={contract}&limit={limit}"
        
        headers = self._sign("GET", url_path, query_string, "")
        resp = self.session.get(full_url, params={"contract": contract, "limit": limit}, headers=headers, timeout=self.timeout)
        
        if resp.status_code != 200:
            return []
        
        data = resp.json()
        
        results = []
        for item in data:
            results.append({
                'id': item.get('id'),
                'time': int(item.get('create_time', 0)),
                'size': int(float(item.get('size', 0))),  # 正=买, 负=卖
                'price': float(item.get('price', 0)),
                'order_id': item.get('order_id'),
                'role': item.get('role', ''),
            })
        
        return results
    
    def get_order_book_top(self, contract: str) -> Optional[dict]:
        """Fetch top-of-book best bid/ask for Maker Post-Only pricing."""
        full_url = f"{BASE_URL}/futures/usdt/order_book"
        try:
            resp = self.session.get(
                full_url,
                params={"contract": contract, "limit": 1},
                timeout=self.timeout,
            )
            if resp.status_code != 200:
                return None
            data = resp.json()
            bids = data.get("bids") or []
            asks = data.get("asks") or []
            bid = float(bids[0]["p"]) if bids else 0.0
            ask = float(asks[0]["p"]) if asks else 0.0
            if bid > 0 and ask > 0:
                return {"bid": bid, "ask": ask}
            return None
        except Exception:
            return None

    def get_order(self, order_id: str) -> Optional[dict]:
        """Fetch a single futures order status by order ID."""
        url_path = f"/api/v4/futures/usdt/orders/{order_id}"
        full_url = f"{BASE_URL}/futures/usdt/orders/{order_id}"
        headers = self._sign("GET", url_path, "", "")
        resp = self.session.get(full_url, headers=headers, timeout=self.timeout)
        if resp.status_code != 200:
            return None
        data = resp.json()
        return data if isinstance(data, dict) else None

    def cancel_order(self, order_id: str) -> Optional[dict]:
        """Cancel a single open futures order by order ID."""
        url_path = f"/api/v4/futures/usdt/orders/{order_id}"
        full_url = f"{BASE_URL}/futures/usdt/orders/{order_id}"
        headers = self._sign("DELETE", url_path, "", "")
        resp = self.session.delete(full_url, headers=headers, timeout=self.timeout)
        if resp.status_code not in (200, 201):
            return None
        data = resp.json()
        return data if isinstance(data, dict) else None

    def create_order(self, contract: str, size: int, price: Optional[float] = None,
                     reduce_only: bool = False, text: str = "",
                     tif: Optional[str] = None) -> dict:
        """
        下单
        
        Args:
            contract: 交易对（如 "ETH_USDT"）
            size: 数量（正=做多, 负=做空）
            price: 价格（None 表示市价）
            reduce_only: 是否仅减仓
            text: 订单备注
            tif: 有效类型（如 "poc" 表示 Post-Only Maker，"gtc"/"ioc" 为默认）
        
        Returns:
            API 返回的订单信息
        """
        import json
        
        url_path = "/api/v4/futures/usdt/orders"
        full_url = f"{BASE_URL}/futures/usdt/orders"
        
        # 构建订单体
        cleaned_text = self._clean_text(text) if text else ""
        order = {
            "contract": contract,
            "size": str(size),
            "reduce_only": reduce_only,
        }
        if cleaned_text:
            order["text"] = cleaned_text
        
        if price is not None:
            order["price"] = self._format_price(contract, price)
            order["tif"] = tif or "gtc"  # Default limit Good-till-cancel, supports "poc" for Maker
        else:
            order["price"] = "0"
            order["tif"] = tif or "ioc"  # Immediate-or-cancel
        
        body = json.dumps(order)
        headers = self._sign("POST", url_path, "", body)
        
        resp = self.session.post(full_url, data=body, headers=headers, timeout=self.timeout)
        try:
            resp.raise_for_status()
        except requests.exceptions.HTTPError as e:
            import sys
            print(f"[GATE ERROR RESPONSE] POST {full_url} Status: {resp.status_code}, Body: {resp.text}", file=sys.stderr)
            try:
                err_data = resp.json()
                label = err_data.get("label", "")
                msg = err_data.get("message", "")
                if label or msg:
                    raise Exception(f"{e} (Gate Error: {label}: {msg})") from e
            except Exception:
                pass
            raise e
        
        return resp.json()

    def get_price_orders(self, contract: str, status: str = "open", limit: int = 100) -> list:
        """获取触发单（price orders）列表。"""
        url_path = "/api/v4/futures/usdt/price_orders"
        full_url = f"{BASE_URL}/futures/usdt/price_orders"

        params = {
            "contract": contract,
            "status": status,
            "limit": limit,
        }
        query_parts = [f"{k}={v}" for k, v in params.items()]
        query_string = "&".join(query_parts)

        headers = self._sign("GET", url_path, query_string, "")
        resp = self.session.get(full_url, params=params, headers=headers, timeout=self.timeout)
        if resp.status_code != 200:
            return []
        data = resp.json()
        return data if isinstance(data, list) else []

    def create_price_stop_order(self, contract: str, position_side: str,
                                stop_price: float, text: str = "") -> dict:
        """
        创建持仓止损触发单（price_orders）。

        Args:
            contract: 交易对，例如 ETH_USDT
            position_side: 持仓方向，"long" 或 "short"
            stop_price: 触发价格
            text: 订单备注
        """
        import json

        if position_side not in ("long", "short"):
            raise ValueError("position_side 必须是 long 或 short")

        # Gate 规则：rule=1 价格 >= 触发价；rule=2 价格 <= 触发价
        # 多仓止损：价格下破触发，使用 rule=2
        # 空仓止损：价格上破触发，使用 rule=1
        rule = 2 if position_side == "long" else 1

        url_path = "/api/v4/futures/usdt/price_orders"
        full_url = f"{BASE_URL}/futures/usdt/price_orders"

        order_text = text or f"stop_loss_{position_side}_{int(time.time())}"
        cleaned_text = self._clean_text(order_text)
        body_obj = {
            "trigger": {
                "strategy_type": 0,
                "price_type": 0,
                "price": self._format_price(contract, stop_price),
                "rule": rule,
                "expiration": 0,
            },
            "initial": {
                "contract": contract,
                "size": 0,
                "price": "0",
                "tif": "ioc",
                "text": cleaned_text,
                "reduce_only": True,
                "auto_size": "close",
            },
        }

        body = json.dumps(body_obj)
        headers = self._sign("POST", url_path, "", body)
        resp = self.session.post(full_url, data=body, headers=headers, timeout=self.timeout)
        try:
            resp.raise_for_status()
        except requests.exceptions.HTTPError as e:
            import sys
            print(f"[GATE ERROR RESPONSE] POST {full_url} Status: {resp.status_code}, Body: {resp.text}", file=sys.stderr)
            try:
                err_data = resp.json()
                label = err_data.get("label", "")
                msg = err_data.get("message", "")
                if label or msg:
                    raise Exception(f"{e} (Gate Error: {label}: {msg})") from e
            except Exception:
                pass
            raise e
        return resp.json()

    def cancel_price_order(self, order_id: str) -> dict:
        """按 ID 取消单个触发单。"""
        url_path = f"/api/v4/futures/usdt/price_orders/{order_id}"
        full_url = f"{BASE_URL}/futures/usdt/price_orders/{order_id}"

        headers = self._sign("DELETE", url_path, "", "")
        resp = self.session.delete(full_url, headers=headers, timeout=self.timeout)
        try:
            resp.raise_for_status()
        except requests.exceptions.HTTPError as e:
            import sys
            print(f"[GATE ERROR RESPONSE] DELETE {full_url} Status: {resp.status_code}, Body: {resp.text}", file=sys.stderr)
            raise e
        return resp.json()

    def update_price_order(self, order_id: str, new_trigger_price: float, contract: str = "ETH_USDT") -> dict:
        """
        更新触发单的触发价格。
        
        由于Gate.io REST API的PUT端点返回"Invalid param:order_id"错误，
        暂无法直接修改现有订单。采用cancel+create方案实现功能等价性：
        1. 取消现有订单（order_id会改变）
        2. 创建新订单，保留所有原始参数（除trigger_price外）
        
        注：WebSocket或Gate.io UI可能支持真正的in-place修改，但REST API限制。
        """
        try:
            # 第1步：查询现有订单获取参数
            existing = self.get_price_orders(contract=contract, status="open", limit=100)
            target_order = None
            for o in existing:
                if str(o.get("id")) == str(order_id):
                    target_order = o
                    break
            
            if not target_order:
                return {"success": False, "message": f"Order {order_id} not found"}
            
            # 第2步：提取原订单参数
            contract = target_order.get("initial", {}).get("contract", "ETH_USDT")
            rule = target_order.get("trigger", {}).get("rule", 1)
            original_text = target_order.get("initial", {}).get("text", "")
            cleaned_text = self._clean_text(original_text)
            
            # 第3步：创建新订单（保留所有原始参数，仅更新价格）
            new_body = {
                "trigger": {
                    "strategy_type": 0,
                    "price_type": 0,
                    "price": self._format_price(contract, new_trigger_price),
                    "rule": rule,
                    "expiration": 0,
                },
                "initial": {
                    "contract": contract,
                    "size": 0,
                    "price": "0",
                    "tif": "ioc",
                    "text": cleaned_text,
                    "reduce_only": True,
                    "auto_size": "close",
                },
            }
            
            url_path = "/api/v4/futures/usdt/price_orders"
            full_url = f"{BASE_URL}/futures/usdt/price_orders"
            body = json.dumps(new_body)
            headers = self._sign("POST", url_path, "", body)
            resp = self.session.post(full_url, data=body, headers=headers, timeout=self.timeout)
            try:
                resp.raise_for_status()
            except requests.exceptions.HTTPError as e:
                import sys
                print(f"[GATE ERROR RESPONSE] POST {full_url} Status: {resp.status_code}, Body: {resp.text}", file=sys.stderr)
                try:
                    err_data = resp.json()
                    label = err_data.get("label", "")
                    msg = err_data.get("message", "")
                    if label or msg:
                        raise Exception(f"{e} (Gate Error: {label}: {msg})") from e
                except Exception:
                    pass
                raise e
            
            new_order = resp.json()
            
            # 第4步：创建新单成功后，取消旧订单
            try:
                self.cancel_price_order(order_id)
            except Exception as cancel_err:
                import sys
                print(f"[GATE WARNING] 新止损单已创建成功 ({new_order.get('id')})，但取消旧止损单 {order_id} 失败: {cancel_err}", file=sys.stderr)
            
            return {
                "success": True,
                "message": f"Order updated (API constraint: ID changed from {order_id})",
                "old_id": order_id,
                "new_id": new_order.get("id")
            }
        except Exception as e:
            return {"success": False, "message": str(e)}

    def cancel_price_orders(self, contract: str, except_order_id: Optional[str] = None) -> list:
        """取消某个合约的所有 open 触发单，可指定排除某个订单 ID。"""
        cancelled = []
        for order in self.get_price_orders(contract=contract, status="open", limit=100):
            order_id = order.get("id") or order.get("id_string")
            if not order_id:
                continue
            if except_order_id and str(order_id) == str(except_order_id):
                continue
            try:
                result = self.cancel_price_order(str(order_id))
                cancelled.append(result)
            except Exception:
                # 单笔取消失败不影响其他单
                continue
        return cancelled
    
    def cancel_orders(self, contract: str, side: Optional[str] = None, text: str = "") -> list:
        """
        取消订单
        
        Args:
            contract: 交易对
            side: "buy" 或 "sell" 或 None（取消该交易对的所有订单）
            text: 订单备注（取消指定备注的订单）
        
        Returns:
            取消的订单列表
        """
        url_path = "/api/v4/futures/usdt/orders"
        full_url = f"{BASE_URL}/futures/usdt/orders"
        
        params = {"contract": contract}
        if side:
            params["side"] = side
        if text:
            params["text"] = self._clean_text(text)
        
        # 构建查询字符串
        query_parts = [f"{k}={v}" for k, v in params.items()]
        query_string = "&".join(query_parts)
        
        headers = self._sign("DELETE", url_path, query_string, "")
        resp = self.session.delete(full_url, params=params, headers=headers, timeout=self.timeout)
        try:
            resp.raise_for_status()
        except requests.exceptions.HTTPError as e:
            import sys
            print(f"[GATE ERROR RESPONSE] DELETE {full_url} Status: {resp.status_code}, Body: {resp.text}", file=sys.stderr)
            raise e
        
        return resp.json()
    
    def get_orders(self, contract: str, status: str = "open", limit: int = 100) -> list:
        """
        获取订单列表
        
        Args:
            contract: 交易对
            status: "open" / "finished"
            limit: 限制数量
        
        Returns:
            订单列表
        """
        url_path = "/api/v4/futures/usdt/orders"
        full_url = f"{BASE_URL}/futures/usdt/orders"
        
        params = {
            "contract": contract,
            "status": status,
            "limit": limit
        }
        
        query_parts = [f"{k}={v}" for k, v in params.items()]
        query_string = "&".join(query_parts)
        
        headers = self._sign("GET", url_path, query_string, "")
        resp = self.session.get(full_url, params=params, headers=headers, timeout=self.timeout)
        
        if resp.status_code != 200:
            return []
        
        return resp.json()
    
    def update_position_margin(self, contract: str, change: float) -> dict:
        """
        调整保证金（用于杠杆调整）
        
        Args:
            contract: 交易对
            change: 增加的保证金额度（USDT），负数表示减少
        
        Returns:
            API 返回结果
        """
        import json
        
        url_path = f"/api/v4/futures/usdt/positions/{contract}/margin"
        full_url = f"{BASE_URL}/futures/usdt/positions/{contract}/margin"
        
        body = json.dumps({"change": str(change)})
        headers = self._sign("POST", url_path, "", body)
        
        resp = self.session.post(full_url, data=body, headers=headers, timeout=self.timeout)
        resp.raise_for_status()
        
        return resp.json()

    def get_position_detail(self, contract: str, _retried: bool = False) -> Optional[dict]:
        """
        获取合约的持仓/配置详情（即使无持仓也能返回配置信息，包含 pos_margin_mode, leverage 等）
        """
        if self._in_dual_mode and not _retried:
            self.ensure_single_position_mode()

        url_path = f"/api/v4/futures/usdt/positions/{contract}"
        full_url = f"{BASE_URL}/futures/usdt/positions/{contract}"
        
        headers = self._sign("GET", url_path, "", "")
        resp = self.session.get(full_url, headers=headers, timeout=self.timeout)
        if self.debug:
            try:
                print(f"[GATE DEBUG] GET {full_url} status={resp.status_code} text={self._redact(resp.text[:1000])}")
            except Exception:
                pass
        
        if resp.status_code == 404:
            return None

        if resp.status_code == 400 and not _retried:
            handled, val = self._handle_position_400(
                resp, contract, lambda: self.get_position_detail(contract, _retried=True)
            )
            if handled:
                return val
        elif resp.status_code == 400 and _retried:
            return None
        
        resp.raise_for_status()
        return resp.json()

    def update_position_leverage(self, contract: str, leverage: str, cross_leverage_limit: str = "") -> dict:
        """
        更新合约持仓杠杆
        
        Args:
            contract: 交易对，如 "ETH_USDT"
            leverage: 杠杆数，字符型。对于全仓模式，应设为 "0"。
            cross_leverage_limit: 全仓杠杆限制（仅在 leverage 为 "0" 时有效），字符型。
        """
        import json
        
        url_path = f"/api/v4/futures/usdt/positions/{contract}/leverage"
        full_url = f"{BASE_URL}/futures/usdt/positions/{contract}/leverage"
        
        body_obj = {
            "leverage": str(leverage)
        }
        if str(leverage) == "0" and cross_leverage_limit:
            body_obj["cross_leverage_limit"] = str(cross_leverage_limit)
            
        body = json.dumps(body_obj)
        headers = self._sign("POST", url_path, "", body)
        
        resp = self.session.post(full_url, data=body, headers=headers, timeout=self.timeout)
        resp.raise_for_status()
        
        return resp.json()

    def get_futures_contract(self, settle: str = "usdt", contract: str = "ETH_USDT") -> dict:
        """
        获取合约的详细配置信息 (包括 tick_size / order_price_round 等)
        
        Args:
            settle: 结算币种 (如 "usdt")
            contract: 永续合约名称 (如 "BTC_USDT")
        """
        cache_key = f"{settle}_{contract}"
        if cache_key in self._contract_cache:
            return self._contract_cache[cache_key]
            
        full_url = f"{BASE_URL}/futures/{settle}/contracts/{contract}"
        resp = self.session.get(full_url, timeout=self.timeout)
        resp.raise_for_status()
        data = resp.json()
        self._contract_cache[cache_key] = data
        return data

    def _format_price(self, contract: str, price: float) -> str:
        """
        根据合约的价格单位 (order_price_round) 对价格进行舍入并格式化为正确精度的字符串。
        """
        if price is None:
            return None
        try:
            contract_info = self.get_futures_contract(settle="usdt", contract=contract)
            tick_size = float(contract_info.get("order_price_round", "0.01"))
        except Exception as e:
            # 异常时使用统一配置中心默认 tick_size 兜底
            tick_size = get_default_tick_size(contract)
                
        rounded = round(price / tick_size) * tick_size
        tick_str = f"{tick_size:.10f}".rstrip('0')
        decimals = len(tick_str.split('.')[1]) if '.' in tick_str else 0
        return f"{rounded:.{decimals}f}"
