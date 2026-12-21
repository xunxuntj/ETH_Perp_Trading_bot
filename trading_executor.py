"""
完整的交易执行器
实现：开仓 → 设置止损 → 调整止损 → 平仓 → 反手

特点：
- 支持干运行模式（ENABLE_AUTO_TRADING=false 时仅模拟）
- 完整的错误处理和边界检查
- 详细的执行日志和状态跟踪
"""

import json
import os
import time
from typing import Dict, Any, Optional
from datetime import datetime, timezone

from gate_client import GateClient
from config import (
    ENABLE_AUTO_TRADING, AUTO_SET_STOP_LOSS,
    STOP_LOSS_MODE, CLOSE_MODE, LEVERAGE, TP_RATIO,
    ENTRY_ORDER_TYPE, MAKER_TIMEOUT_SECONDS, MAKER_POLL_INTERVAL, MAKER_FALLBACK_TO_MARKET,
    STOP_LOSS_MAX_RETRIES, STOP_LOSS_RETRY_DELAY_SEC, EMERGENCY_CLOSE_ON_SL_FAILURE,
    get_tp_ratio, get_default_tick_size
)


class TradeExecutor:
    """交易执行器：按照信号逻辑执行实际交易"""
    
    def __init__(self, client: GateClient, contract: str = "SOL_USDT"):
        self.client = client
        self.contract = contract
        self.dry_run = not ENABLE_AUTO_TRADING
        
        # 交易日志
        self.trade_log = []

    def _get_tick_size(self) -> float:
        """获取当前合约的价格单位 (order_price_round)"""
        try:
            contract_info = self.client.get_futures_contract(settle="usdt", contract=self.contract)
            return float(contract_info.get("order_price_round", "0.01"))
        except Exception as e:
            # 发生异常时根据合约名称给出安全的默认值
            print(f"⚠️ 获取合约 {self.contract} 配置失败, 使用默认精度: {e}")
            return get_default_tick_size(self.contract)

    def _round_price(self, price: float) -> float:
        """根据合约价格单位对价格进行舍入，避免交易所 API 报错"""
        if price is None:
            return None
        tick_size = self._get_tick_size()
        rounded = round(price / tick_size) * tick_size
        tick_str = f"{tick_size:.10f}".rstrip('0')
        decimals = len(tick_str.split('.')[1]) if '.' in tick_str else 0
        return round(rounded, decimals)
    
    def _log(self, action: str, message: str, details: Dict[str, Any] = None):
        """记录交易日志"""
        timestamp = datetime.now(timezone.utc).isoformat()
        log_entry = {
            "timestamp": timestamp,
            "action": action,
            "message": message,
            "details": details or {}
        }
        self.trade_log.append(log_entry)
        
        # 打印到控制台
        print(f"[{timestamp}] [{action}] {message}")
        if details:
            print(f"  Details: {json.dumps(details, ensure_ascii=False, indent=2)}")
    
    def _is_dry_run(self) -> bool:
        """判断是否为干运行模式"""
        return self.dry_run or os.getenv("DRY_RUN", "").lower() == "true"

    def _set_stop_loss_order(self, direction: str, stop_loss: float) -> Dict[str, Any]:
        """创建止损触发单（price_orders）。direction 为持仓方向 long/short。"""
        return self.client.create_price_stop_order(
            contract=self.contract,
            position_side=direction,
            stop_price=stop_loss,
            text=f"stop_loss_{direction}_{int(time.time())}"
        )

    def _place_stop_with_retry_or_emergency_close(
        self,
        direction: str,
        stop_loss: float,
        qty: int,
    ) -> tuple:
        """
        Place server-side stop-loss with bounded retries and dynamic price clamping.
        If all attempts fail on a live filled position, execute emergency reduce_only market flatten
        so an unprotected naked leveraged position is NEVER left open on the exchange.
        Returns: (ok: bool, stop_order: Optional[dict], effective_stop: float, err_msg: str)
        """
        max_retries = max(1, int(os.environ.get("STOP_LOSS_MAX_RETRIES", str(STOP_LOSS_MAX_RETRIES))))
        retry_delay = max(0.0, float(os.environ.get("STOP_LOSS_RETRY_DELAY_SEC", str(STOP_LOSS_RETRY_DELAY_SEC))))
        emergency_close = (
            str(os.environ.get("EMERGENCY_CLOSE_ON_SL_FAILURE", str(EMERGENCY_CLOSE_ON_SL_FAILURE))).lower() == "true"
        )
        candidate_stop = stop_loss
        last_err = ""

        for attempt in range(1, max_retries + 1):
            try:
                stop_order = self._set_stop_loss_order(direction, candidate_stop)
                self._log("SET_STOP", f"✅ 设置止损单 {qty}张 @ {candidate_stop:.4f} (attempt={attempt})")
                new_order_id = stop_order.get("id") if isinstance(stop_order, dict) else None
                try:
                    self.client.cancel_price_orders(contract=self.contract, except_order_id=new_order_id)
                except Exception as cancel_err:
                    self._log("SET_STOP_WARNING", f"⚠️ 新止损单已设置，但清理旧触发单失败: {str(cancel_err)}")
                return True, stop_order, candidate_stop, ""
            except Exception as sl_err:
                last_err = str(sl_err)
                self._log(
                    "SET_STOP_RETRY_WARN",
                    f"⚠️ 止损挂单第 {attempt}/{max_retries} 次失败: {last_err}",
                )
                if attempt < max_retries:
                    if retry_delay > 0:
                        time.sleep(retry_delay * attempt)
                    if hasattr(self.client, "get_ticker"):
                        try:
                            tk = self.client.get_ticker(self.contract)
                            if isinstance(tk, dict) and isinstance(tk.get("last"), (int, float)) and tk["last"] > 0:
                                live_p = float(tk["last"])
                                tick = self._get_tick_size()
                                if direction == "long" and candidate_stop >= live_p:
                                    candidate_stop = self._round_price(live_p - 2.0 * tick)
                                elif direction == "short" and candidate_stop <= live_p:
                                    candidate_stop = self._round_price(live_p + 2.0 * tick)
                        except Exception:
                            pass

        self._log(
            "CRITICAL_SL_FAILURE",
            f"🚨 严重资金风险：开仓后连续 {max_retries} 次无法创建服务端止损单 ({last_err})",
        )
        if emergency_close:
            rb_res = self.close_position(
                direction=direction,
                qty=qty,
                reason="emergency_sl_fail_rollback",
            )
            rb_msg = rb_res.get("message", "")
            return (
                False,
                None,
                candidate_stop,
                f"🚨 止损挂单连续 {max_retries} 次失败 ({last_err})，已触发零裸奔兜底紧急平仓回滚：{rb_msg}",
            )
        return False, None, candidate_stop, f"❌ 止损挂单连续 {max_retries} 次失败: {last_err}"

    def _compute_filled_qty(self, order: Optional[dict], requested_qty: int) -> int:
        """Extract executed contract quantity from a Gate.io order dict."""
        if not isinstance(order, dict):
            return 0
        if "left" in order and order.get("left") is not None:
            try:
                size_val = abs(int(float(order.get("size", requested_qty))))
                left_val = abs(int(float(order.get("left", 0))))
                return max(0, min(requested_qty, size_val - left_val))
            except Exception:
                pass
        if "filled_size" in order and order.get("filled_size") is not None:
            try:
                return max(0, min(requested_qty, abs(int(float(order.get("filled_size", 0))))))
            except Exception:
                pass
        status = str(order.get("status", "")).lower()
        finish_as = str(order.get("finish_as", "")).lower()
        if status == "finished" and finish_as == "filled":
            return requested_qty
        return 0

    def _get_maker_price(self, direction: str, fallback_price: float) -> float:
        """Resolve best Post-Only Maker limit price (best bid for long, best ask for short)."""
        book_top = None
        if hasattr(self.client, "get_order_book_top"):
            try:
                book_top = self.client.get_order_book_top(self.contract)
            except Exception:
                book_top = None
        if isinstance(book_top, dict):
            key = "bid" if direction == "long" else "ask"
            top_price = float(book_top.get(key) or 0.0)
            if top_price > 0:
                return self._round_price(top_price)
        return self._round_price(fallback_price)

    def _place_entry_order(self, direction: str, qty: int, entry_price: float) -> Dict[str, Any]:
        """
        Execute an opening order supporting Post-Only Maker limit with bounded timeout,
        cancel-on-timeout, partial-fill accounting, and optional market fallback.

        Returns:
            {
                "success": bool,
                "order": dict or None,
                "filled_qty": int,
                "entry_mode": str,  # "maker_filled", "maker_partial", "maker_partial_plus_market", "market_fallback", "market", "maker_timeout_unfilled", "dry_run_*"
                "error": str (optional)
            }
        """
        signed_qty = qty if direction == "long" else -qty
        order_type = str(os.environ.get("ENTRY_ORDER_TYPE", ENTRY_ORDER_TYPE)).lower()
        timeout_sec = max(0, int(os.environ.get("MAKER_TIMEOUT_SECONDS", str(MAKER_TIMEOUT_SECONDS))))
        poll_interval = max(0.1, float(os.environ.get("MAKER_POLL_INTERVAL", str(MAKER_POLL_INTERVAL))))
        fallback_market = str(os.environ.get("MAKER_FALLBACK_TO_MARKET", str(MAKER_FALLBACK_TO_MARKET))).lower() == "true"

        if self._is_dry_run():
            mode = "dry_run_maker" if order_type == "maker" else "dry_run_market"
            sim_price = self._get_maker_price(direction, entry_price) if order_type == "maker" else None
            main_order = {
                "id": f"sim_{direction}_{int(time.time())}",
                "contract": self.contract,
                "size": signed_qty,
                "price": sim_price,
                "status": "closed",
                "filled_size": qty,
            }
            self._log(f"OPEN_{direction.upper()}", f"✅ [模拟] {'Maker限价' if order_type == 'maker' else '市价'}开{'多' if direction == 'long' else '空'} {qty}张 @ {entry_price:.4f}")
            return {"success": True, "order": main_order, "filled_qty": qty, "entry_mode": mode}

        if order_type != "maker":
            main_order = self.client.create_order(
                contract=self.contract,
                size=signed_qty,
                price=None,
                reduce_only=False,
                text=f"auto_open_{direction}_{int(time.time())}",
            )
            self._log(f"OPEN_{direction.upper()}", f"✅ 开{'多' if direction == 'long' else '空'} {qty}张 @ 市价")
            return {"success": True, "order": main_order, "filled_qty": qty, "entry_mode": "market"}

        # Maker Post-Only limit entry path
        maker_price = self._get_maker_price(direction, entry_price)
        filled_qty = 0
        main_order = None
        poc_error = None

        try:
            main_order = self.client.create_order(
                contract=self.contract,
                size=signed_qty,
                price=maker_price,
                reduce_only=False,
                text=f"maker_open_{direction}_{int(time.time())}",
                tif="poc",
            )
            self._log(f"OPEN_{direction.upper()}_MAKER", f"⏳ 提交 Post-Only Maker 挂单 {qty}张 @ {maker_price:.4f}")
        except Exception as e:
            poc_error = str(e)
            self._log(f"OPEN_{direction.upper()}_MAKER_REJECT", f"⚠️ Maker Post-Only 提交失败: {poc_error}")

        if main_order is not None:
            order_id = main_order.get("id")
            status = str(main_order.get("status", "")).lower()
            finish_as = str(main_order.get("finish_as", "")).lower()

            if status == "finished":
                filled_qty = self._compute_filled_qty(main_order, qty)
                if filled_qty >= qty:
                    self._log(f"OPEN_{direction.upper()}_MAKER_FILLED", f"✅ Maker 限价立即全成 {qty}张 @ {maker_price:.4f}")
                    return {"success": True, "order": main_order, "filled_qty": qty, "entry_mode": "maker_filled"}
                if finish_as in ("poc", "cancelled", "ioc") and filled_qty == 0:
                    poc_error = f"finish_as={finish_as}"
            elif order_id and hasattr(self.client, "get_order"):
                deadline = time.time() + timeout_sec
                latest_order = main_order
                while time.time() < deadline:
                    time.sleep(poll_interval)
                    polled = None
                    try:
                        polled = self.client.get_order(order_id)
                    except Exception:
                        polled = None
                    if not isinstance(polled, dict):
                        continue
                    latest_order = polled
                    p_status = str(polled.get("status", "")).lower()
                    filled_qty = self._compute_filled_qty(polled, qty)
                    if filled_qty >= qty or (p_status == "finished" and filled_qty == qty):
                        self._log(f"OPEN_{direction.upper()}_MAKER_FILLED", f"✅ Maker 限价成交 {qty}张 @ {maker_price:.4f}")
                        return {"success": True, "order": latest_order, "filled_qty": qty, "entry_mode": "maker_filled"}
                    if p_status == "finished":
                        break

                # Cancel any remaining open order on timeout and STRICTLY verify cancellation before market fallback
                cancel_unconfirmed = False
                if str(latest_order.get("status", "")).lower() != "finished" and hasattr(self.client, "cancel_order"):
                    try:
                        cancelled = self.client.cancel_order(order_id)
                        if isinstance(cancelled, dict):
                            latest_order = cancelled
                        else:
                            recheck = self.client.get_order(order_id)
                            if isinstance(recheck, dict):
                                latest_order = recheck
                    except Exception as cancel_err:
                        self._log(f"OPEN_{direction.upper()}_CANCEL_WARN", f"⚠️ 撤单超时挂单提示: {cancel_err}")
                        try:
                            recheck = self.client.get_order(order_id)
                            if isinstance(recheck, dict):
                                latest_order = recheck
                        except Exception:
                            pass
                    if str(latest_order.get("status", "")).lower() != "finished":
                        cancel_unconfirmed = True
                main_order = latest_order
                filled_qty = self._compute_filled_qty(latest_order, qty)

                if cancel_unconfirmed:
                    self._log(
                        f"OPEN_{direction.upper()}_CANCEL_UNCONFIRMED",
                        f"🚨 Maker 挂单 {order_id} 撤单状态未确认 (已成 {filled_qty}/{qty})，中止市价补单以防双倍超仓！",
                    )
                    if filled_qty > 0:
                        return {
                            "success": True,
                            "order": main_order,
                            "filled_qty": filled_qty,
                            "entry_mode": "maker_partial_cancel_unconfirmed",
                        }
                    return {
                        "success": False,
                        "order": main_order,
                        "filled_qty": 0,
                        "entry_mode": "maker_cancel_unconfirmed_aborted",
                        "error": "maker_cancel_unconfirmed",
                    }
            else:
                # Minimal mock client without get_order support: treat returned order as filled
                self._log(f"OPEN_{direction.upper()}_MAKER_FILLED", f"✅ Maker 挂单已提交 {qty}张 @ {maker_price:.4f}")
                return {"success": True, "order": main_order, "filled_qty": qty, "entry_mode": "maker_filled"}

        remaining = max(0, qty - filled_qty)
        if remaining == 0 and filled_qty > 0:
            return {"success": True, "order": main_order, "filled_qty": filled_qty, "entry_mode": "maker_filled"}

        if fallback_market and remaining > 0:
            rem_signed = remaining if direction == "long" else -remaining
            reason = poc_error or f"timeout_{timeout_sec}s"
            self._log(
                f"OPEN_{direction.upper()}_FALLBACK",
                f"🔄 Maker 未全成 (已成 {filled_qty}/{qty}, 原因: {reason})，回退市价补齐 {remaining}张"
            )
            fb_order = self.client.create_order(
                contract=self.contract,
                size=rem_signed,
                price=None,
                reduce_only=False,
                text=f"fb_open_{direction}_{int(time.time())}",
            )
            mode = "maker_partial_plus_market" if filled_qty > 0 else "market_fallback"
            return {"success": True, "order": fb_order, "filled_qty": qty, "entry_mode": mode}

        if filled_qty > 0:
            self._log(f"OPEN_{direction.upper()}_MAKER_PARTIAL", f"⚠️ Maker 部分成交 {filled_qty}/{qty} 张（未开启市价补齐）")
            return {"success": True, "order": main_order, "filled_qty": filled_qty, "entry_mode": "maker_partial"}

        return {
            "success": False,
            "order": main_order,
            "filled_qty": 0,
            "entry_mode": "maker_timeout_unfilled",
            "error": poc_error or f"maker_timeout_{timeout_sec}s",
        }

    def sync_leverage(self, target_leverage: Optional[int] = None) -> bool:
        """
        显式设置与同步杠杆到 Gate.io 交易所。
        
        Args:
            target_leverage: 目标杠杆数（整数，如 10）。若为 None 则默认使用配置中的 LEVERAGE（默认为 10）。
            
        根据交易所当前的仓位保证金模式（cross/isolated）自动决定设置方式：
        - 全仓模式 (cross)：设置 leverage 为 "0"，并将 cross_leverage_limit 设为 target_leverage。
        - 逐仓模式 (isolated)：设置 leverage 为 target_leverage。
        如果获取持仓详情异常或返回空（可能由于合约未初始化），将进入强制更新的 fallback 逻辑：
        1. 优先尝试全仓（leverage="0", cross_leverage_limit=target_leverage）
        2. 若失败，尝试逐仓（leverage=target_leverage, cross_leverage_limit=""）
        """
        lev_val = target_leverage if target_leverage is not None else (LEVERAGE if LEVERAGE is not None else 10)
        if self._is_dry_run():
            self._log("SYNC_LEVERAGE", f"✅ [模拟] 同步杠杆为 {lev_val}x")
            return True
            
        pos_detail = None
        try:
            # 获取当前合约的仓位配置详情
            pos_detail = self.client.get_position_detail(self.contract)
        except Exception as ex:
            self._log("SYNC_LEVERAGE_WARNING", f"⚠️ 获取持仓详情异常（可能由于合约未初始化）: {str(ex)}。将尝试直接强制同步杠杆。")
            
        if not pos_detail:
            # Fallback 强制更新
            fallback_leverage = lev_val
            try:
                self._log("SYNC_LEVERAGE_FORCE_CROSS", f"🔄 [全仓] 尝试强制同步杠杆为 {fallback_leverage}x (全仓模式)")
                result = self.client.update_position_leverage(
                    contract=self.contract,
                    leverage="0",
                    cross_leverage_limit=str(fallback_leverage)
                )
                self._log("SYNC_LEVERAGE_FORCE_SUCCESS", f"✅ 强制同步全仓杠杆成功: {json.dumps(result)}")
                return True
            except Exception as force_ex:
                try:
                    self._log("SYNC_LEVERAGE_FORCE_ISOLATED", f"🔄 [逐仓] 尝试强制同步杠杆为 {fallback_leverage}x (逐仓模式)")
                    result = self.client.update_position_leverage(
                        contract=self.contract,
                        leverage=str(fallback_leverage),
                        cross_leverage_limit=""
                    )
                    self._log("SYNC_LEVERAGE_FORCE_ISOLATED_SUCCESS", f"✅ 强制同步逐仓杠杆成功: {json.dumps(result)}")
                    return True
                except Exception as iso_ex:
                    self._log("SYNC_LEVERAGE_ERROR", f"❌ 强制同步杠杆均失败 (全仓: {str(force_ex)}, 逐仓: {str(iso_ex)})")
                    return False
                    
        try:
            pos_margin_mode = pos_detail.get("pos_margin_mode", "cross")
            current_leverage = int(pos_detail.get("leverage", 0))
            current_cross_limit = int(pos_detail.get("cross_leverage_limit", 0))
            
            # 判断是否需要更新
            need_update = False
            leverage_param = "0"
            cross_limit_param = ""
            
            if pos_margin_mode == "cross":
                leverage_param = "0"
                cross_limit_param = str(lev_val)
                if current_leverage != 0 or current_cross_limit != lev_val:
                    need_update = True
            else: # isolated
                leverage_param = str(lev_val)
                cross_limit_param = ""
                if current_leverage != lev_val:
                    need_update = True
                    
            if need_update:
                self._log("SYNC_LEVERAGE", f"🔄 同步交易所杠杆配置 (模式: {pos_margin_mode}): leverage={leverage_param}, cross_leverage_limit={cross_limit_param or 'N/A'}")
                try:
                    result = self.client.update_position_leverage(
                        contract=self.contract,
                        leverage=leverage_param,
                        cross_leverage_limit=cross_limit_param
                    )
                    self._log("SYNC_LEVERAGE_SUCCESS", f"✅ 杠杆同步成功: {json.dumps(result)}")
                except Exception as update_ex:
                    self._log("SYNC_LEVERAGE_RETRY", f"⚠️ 按模式 {pos_margin_mode} 更新杠杆失败: {str(update_ex)}，尝试反向模式备用同步...")
                    alt_leverage = str(lev_val) if pos_margin_mode == "cross" else "0"
                    alt_cross_limit = "" if pos_margin_mode == "cross" else str(lev_val)
                    result = self.client.update_position_leverage(
                        contract=self.contract,
                        leverage=alt_leverage,
                        cross_leverage_limit=alt_cross_limit
                    )
                    self._log("SYNC_LEVERAGE_SUCCESS", f"✅ 备用方式杠杆同步成功: {json.dumps(result)}")
            else:
                self._log("SYNC_LEVERAGE", f"✅ 交易所杠杆已是最新，无需更新 (模式: {pos_margin_mode}, leverage={current_leverage}, cross_limit={current_cross_limit})")
            return True
        except Exception as e:
            self._log("SYNC_LEVERAGE_ERROR", f"❌ 同步杠杆异常: {str(e)}")
            return False

    
    def open_long(self, entry_price: float, stop_loss: float, qty: int, tp_price: Optional[float] = None, leverage: Optional[int] = None) -> Dict[str, Any]:
        """
        开多仓
        """
        target_lev = leverage if leverage is not None else (LEVERAGE if LEVERAGE is not None else 10)

        # 根据合约精度舍入价格 (tp_price <= 0 表示显式禁用固定限价止盈，交由动态跟踪止损托管)
        entry_price = self._round_price(entry_price)
        stop_loss = self._round_price(stop_loss)
        disable_tp = (tp_price is not None and float(tp_price) <= 0)
        if disable_tp:
            tp_price = None
        elif tp_price is not None:
            tp_price = self._round_price(tp_price)
        else:
            sl_dist = abs(entry_price - stop_loss)
            tp_price = self._round_price(entry_price + get_tp_ratio(self.contract) * sl_dist)

        if qty <= 0:
            return {
                "success": False,
                "order_id": None,
                "message": f"❌ 开多失败：张数必须 > 0，当前 {qty}",
                "details": {"error": "invalid_qty", "qty": qty}
            }
        
        if stop_loss >= entry_price:
            return {
                "success": False,
                "order_id": None,
                "message": f"❌ 开多失败：止损价 {stop_loss:.2f} >= 入场价 {entry_price:.2f}",
                "details": {"error": "invalid_stop_loss"}
            }
        
        try:
            # 第1步：同步杠杆到交易所（硬性检查：必须锁定为指定杠杆如 10x 才能开仓）
            if not self.sync_leverage(target_leverage=target_lev):
                self._log("OPEN_LONG_FAIL", f"❌ 开多中断：无法将交易所杠杆同步锁定为 {target_lev}x，拒绝带着高杠杆风险开仓！")
                return {
                    "success": False,
                    "order_id": None,
                    "message": f"❌ 开多中断：无法将交易所杠杆同步锁定为 {target_lev}x，拒绝带着高杠杆风险开仓！",
                    "details": {"error": "leverage_sync_failed", "target_leverage": target_lev}
                }



            # 第1.2步：实盘防重仓检查（若交易所已存在非零持仓，拒绝重复叠加开仓单）
            if not self._is_dry_run() and hasattr(self.client, "get_positions"):
                try:
                    existing_pos = self.client.get_positions(self.contract)
                    if isinstance(existing_pos, dict) and isinstance(existing_pos.get("size"), (int, float)) and abs(int(existing_pos["size"])) > 0:
                        msg = f"⚠️ 开多拦截：{self.contract} 已存在实盘持仓 ({existing_pos['size']}张)，拒绝重复叠加开仓"
                        self._log("OPEN_LONG_DUP_GUARD", msg)
                        return {
                            "success": False,
                            "order_id": None,
                            "message": msg,
                            "details": {"error": "position_already_exists", "existing_size": existing_pos["size"]},
                        }
                except Exception:
                    pass

            # 第1.5步：下新单前清理当前合约任何可能的旧遗留挂单/触发单
            if not self._is_dry_run():
                try:
                    self.client.cancel_orders(contract=self.contract)
                    self.client.cancel_price_orders(contract=self.contract)
                except Exception as clean_err:
                    self._log("PRE_OPEN_CLEAN_WARNING", f"⚠️ 开仓前清理遗留挂单提示: {clean_err}")

            # 第2步：下开仓单（支持 Post-Only Maker 限价 + 超时撤单/回退市价）
            entry_exec = self._place_entry_order("long", qty, entry_price)
            if not entry_exec["success"]:
                return {
                    "success": False,
                    "order_id": entry_exec["order"].get("id") if isinstance(entry_exec.get("order"), dict) else None,
                    "message": f"⏸️ 开多 Maker 挂单未成交（{entry_exec.get('error', 'unfilled')}），已取消挂单等待下次信号",
                    "details": {"error": entry_exec.get("error", "maker_timeout_unfilled"), "entry_mode": entry_exec["entry_mode"], "qty": 0}
                }
            main_order = entry_exec["order"]
            qty = entry_exec["filled_qty"]
            entry_mode = entry_exec["entry_mode"]
            
            # 第3步：设置止损条件单（含自动重试 + 失败紧急平仓回滚兜底，严禁裸仓留存）
            stop_order = None
            if AUTO_SET_STOP_LOSS:
                if self._is_dry_run():
                    stop_order = {
                        "id": f"sim_stop_{int(time.time())}",
                        "contract": self.contract,
                        "size": -qty,
                        "price": str(stop_loss),
                        "status": "open"
                    }
                    self._log("SET_STOP", f"✅ [模拟] 设置止损单 {qty}张 @ {stop_loss:.2f}")
                else:
                    sl_ok, stop_order, eff_sl, sl_err = self._place_stop_with_retry_or_emergency_close(
                        "long", stop_loss, qty
                    )
                    stop_loss = eff_sl
                    if not sl_ok:
                        return {
                            "success": False,
                            "order_id": main_order.get("id") if isinstance(main_order, dict) else None,
                            "message": sl_err,
                            "details": {"error": "stop_loss_failed_rolled_back", "entry_mode": entry_mode, "qty": qty},
                        }
            
            # 第4步：设置限价止盈单 (若显式禁用固定止盈则跳过，绝不下 price=0 市价单)
            tp_order = None
            if AUTO_SET_STOP_LOSS and not disable_tp and tp_price is not None:
                if self._is_dry_run():
                    tp_order = {
                        "id": f"sim_tp_{int(time.time())}",
                        "contract": self.contract,
                        "size": -qty,  # 卖出平多
                        "price": str(tp_price),
                        "status": "open"
                    }
                    self._log("SET_TP_LIMIT", f"✅ [模拟] 设置限价止盈单 {qty}张 @ {tp_price:.2f}")
                else:
                    try:
                        # 实际挂限价止盈单（卖出平多）
                        tp_order = self.client.create_order(
                            contract=self.contract,
                            size=-qty,  # 负数卖出平多
                            price=tp_price,
                            reduce_only=True,
                            text=f"tp_long_{int(time.time())}"
                        )
                        self._log("SET_TP_LIMIT", f"✅ 设置限价止盈单 {qty}张 @ {tp_price:.2f}")
                    except Exception as tp_ex:
                        self._log("SET_TP_LIMIT_ERROR", f"❌ 设置限价止盈单异常: {str(tp_ex)}")

            tp_desc = f"限价止盈 @ {tp_price:.2f}" if (not disable_tp and tp_price is not None) else "无固定止盈(动态跟踪)"
            return {
                "success": True,
                "order_id": main_order.get("id"),
                "message": f"🟢 成功开多 {qty}张 @ {entry_price:.2f}，止损 @ {stop_loss:.2f}，{tp_desc}",
                "details": {
                    "order_id": main_order.get("id"),
                    "qty": qty,
                    "entry_price": entry_price,
                    "stop_loss": stop_loss,
                    "tp_price": tp_price,
                    "stop_order_id": stop_order.get("id") if stop_order else None,
                    "tp_order_id": tp_order.get("id") if tp_order else None,
                    "entry_mode": entry_mode,
                    "dry_run": self._is_dry_run()
                }
            }
        
        except Exception as e:
            error_msg = f"❌ 开多异常：{str(e)}"
            self._log("ERROR_OPEN_LONG", error_msg, {"error": str(e)})
            return {
                "success": False,
                "order_id": None,
                "message": error_msg,
                "details": {"exception": str(e)}
            }
    
    def open_short(self, entry_price: float, stop_loss: float, qty: int, tp_price: Optional[float] = None, leverage: Optional[int] = None) -> Dict[str, Any]:
        """
        开空仓
        """
        target_lev = leverage if leverage is not None else (LEVERAGE if LEVERAGE is not None else 10)

        # 根据合约精度舍入价格 (tp_price <= 0 表示显式禁用固定限价止盈，交由动态跟踪止损托管)
        entry_price = self._round_price(entry_price)
        stop_loss = self._round_price(stop_loss)
        disable_tp = (tp_price is not None and float(tp_price) <= 0)
        if disable_tp:
            tp_price = None
        elif tp_price is not None:
            tp_price = self._round_price(tp_price)
        else:
            sl_dist = abs(entry_price - stop_loss)
            tp_price = self._round_price(entry_price - get_tp_ratio(self.contract) * sl_dist)

        if qty <= 0:
            return {
                "success": False,
                "order_id": None,
                "message": f"❌ 开空失败：张数必须 > 0，当前 {qty}",
                "details": {"error": "invalid_qty", "qty": qty}
            }
        
        if stop_loss <= entry_price:
            return {
                "success": False,
                "order_id": None,
                "message": f"❌ 开空失败：止损价 {stop_loss:.2f} <= 入场价 {entry_price:.2f}",
                "details": {"error": "invalid_stop_loss"}
            }
        
        try:
            # 第1步：同步杠杆到交易所（硬性检查：必须锁定为指定杠杆如 10x 才能开仓）
            if not self.sync_leverage(target_leverage=target_lev):
                self._log("OPEN_SHORT_FAIL", f"❌ 开空中断：无法将交易所杠杆同步锁定为 {target_lev}x，拒绝带着高杠杆风险开仓！")
                return {
                    "success": False,
                    "order_id": None,
                    "message": f"❌ 开空中断：无法将交易所杠杆同步锁定为 {target_lev}x，拒绝带着高杠杆风险开仓！",
                    "details": {"error": "leverage_sync_failed", "target_leverage": target_lev}
                }



            # 第1.2步：实盘防重仓检查（若交易所已存在非零持仓，拒绝重复叠加开仓单）
            if not self._is_dry_run() and hasattr(self.client, "get_positions"):
                try:
                    existing_pos = self.client.get_positions(self.contract)
                    if isinstance(existing_pos, dict) and isinstance(existing_pos.get("size"), (int, float)) and abs(int(existing_pos["size"])) > 0:
                        msg = f"⚠️ 开空拦截：{self.contract} 已存在实盘持仓 ({existing_pos['size']}张)，拒绝重复叠加开仓"
                        self._log("OPEN_SHORT_DUP_GUARD", msg)
                        return {
                            "success": False,
                            "order_id": None,
                            "message": msg,
                            "details": {"error": "position_already_exists", "existing_size": existing_pos["size"]},
                        }
                except Exception:
                    pass

            # 第1.5步：下新单前清理当前合约任何可能的旧遗留挂单/触发单
            if not self._is_dry_run():
                try:
                    self.client.cancel_orders(contract=self.contract)
                    self.client.cancel_price_orders(contract=self.contract)
                except Exception as clean_err:
                    self._log("PRE_OPEN_CLEAN_WARNING", f"⚠️ 开仓前清理遗留挂单提示: {clean_err}")

            # 第2步：下开仓单（支持 Post-Only Maker 限价 + 超时撤单/回退市价）
            entry_exec = self._place_entry_order("short", qty, entry_price)
            if not entry_exec["success"]:
                return {
                    "success": False,
                    "order_id": entry_exec["order"].get("id") if isinstance(entry_exec.get("order"), dict) else None,
                    "message": f"⏸️ 开空 Maker 挂单未成交（{entry_exec.get('error', 'unfilled')}），已取消挂单等待下次信号",
                    "details": {"error": entry_exec.get("error", "maker_timeout_unfilled"), "entry_mode": entry_exec["entry_mode"], "qty": 0}
                }
            main_order = entry_exec["order"]
            qty = entry_exec["filled_qty"]
            entry_mode = entry_exec["entry_mode"]
            
            # 第3步：设置止损条件单（含自动重试 + 失败紧急平仓回滚兜底，严禁裸仓留存）
            stop_order = None
            if AUTO_SET_STOP_LOSS:
                if self._is_dry_run():
                    stop_order = {
                        "id": f"sim_stop_{int(time.time())}",
                        "contract": self.contract,
                        "size": qty,  # 反向平仓
                        "price": str(stop_loss),
                        "status": "open"
                    }
                    self._log("SET_STOP", f"✅ [模拟] 设置止损单 {qty}张 @ {stop_loss:.2f}")
                else:
                    sl_ok, stop_order, eff_sl, sl_err = self._place_stop_with_retry_or_emergency_close(
                        "short", stop_loss, qty
                    )
                    stop_loss = eff_sl
                    if not sl_ok:
                        return {
                            "success": False,
                            "order_id": main_order.get("id") if isinstance(main_order, dict) else None,
                            "message": sl_err,
                            "details": {"error": "stop_loss_failed_rolled_back", "entry_mode": entry_mode, "qty": qty},
                        }
            
            # 第4步：设置限价止盈单 (若显式禁用固定止盈则跳过，绝不下 price=0 市价单)
            tp_order = None
            if AUTO_SET_STOP_LOSS and not disable_tp and tp_price is not None:
                if self._is_dry_run():
                    tp_order = {
                        "id": f"sim_tp_{int(time.time())}",
                        "contract": self.contract,
                        "size": qty,  # 买入平空
                        "price": str(tp_price),
                        "status": "open"
                    }
                    self._log("SET_TP_LIMIT", f"✅ [模拟] 设置限价止盈单 {qty}张 @ {tp_price:.2f}")
                else:
                    try:
                        # 实际挂限价止盈单（买入平空）
                        tp_order = self.client.create_order(
                            contract=self.contract,
                            size=qty,  # 正数买入平空
                            price=tp_price,
                            reduce_only=True,
                            text=f"tp_short_{int(time.time())}"
                        )
                        self._log("SET_TP_LIMIT", f"✅ 设置限价止盈单 {qty}张 @ {tp_price:.2f}")
                    except Exception as tp_ex:
                        self._log("SET_TP_LIMIT_ERROR", f"❌ 设置限价止盈单异常: {str(tp_ex)}")

            tp_desc = f"限价止盈 @ {tp_price:.2f}" if (not disable_tp and tp_price is not None) else "无固定止盈(动态跟踪)"
            return {
                "success": True,
                "order_id": main_order.get("id"),
                "message": f"🔴 成功开空 {qty}张 @ {entry_price:.2f}，止损 @ {stop_loss:.2f}，{tp_desc}",
                "details": {
                    "order_id": main_order.get("id"),
                    "qty": qty,
                    "entry_price": entry_price,
                    "stop_loss": stop_loss,
                    "tp_price": tp_price,
                    "stop_order_id": stop_order.get("id") if stop_order else None,
                    "tp_order_id": tp_order.get("id") if tp_order else None,
                    "entry_mode": entry_mode,
                    "dry_run": self._is_dry_run()
                }
            }
        
        except Exception as e:
            error_msg = f"❌ 开空异常：{str(e)}"
            self._log("ERROR_OPEN_SHORT", error_msg, {"error": str(e)})
            return {
                "success": False,
                "order_id": None,
                "message": error_msg,
                "details": {"exception": str(e)}
            }
    
    def adjust_stop_loss(self, direction: str, new_stop: float, qty: int,
                        old_stop: Optional[float] = None) -> Dict[str, Any]:
        """
        调整止损（注销旧止损单并创建新的）
        
        Args:
            direction: "long" 或 "short"
            new_stop: 新的止损价格
            qty: 持仓张数
            old_stop: 旧的止损价格（用于验证）
        
        Returns:
            {
                "success": bool,
                "message": str,
                "details": dict
            }
        """
        if qty <= 0:
            return {
                "success": False,
                "message": f"❌ 调整止损失败：张数必须 > 0",
                "details": {"error": "invalid_qty", "qty": qty}
            }
        
        try:
            # 根据合约精度舍入价格
            new_stop = self._round_price(new_stop)
            if old_stop is not None:
                old_stop = self._round_price(old_stop)
                
            old_stop_str = f"{old_stop:.2f}" if old_stop is not None else "N/A"

            # 验证止损方向
            if direction == "long":
                if old_stop is not None and new_stop < old_stop:
                    return {
                        "success": False,
                        "message": f"❌ 多仓止损只能上移，当前 {old_stop:.2f} 新止损 {new_stop:.2f}",
                        "details": {"error": "invalid_direction", "mode": "tight_only"}
                    }
            else:  # short
                if old_stop is not None and new_stop > old_stop:
                    return {
                        "success": False,
                        "message": f"❌ 空仓止损只能下移，当前 {old_stop:.2f} 新止损 {new_stop:.2f}",
                        "details": {"error": "invalid_direction", "mode": "tight_only"}
                    }
            
            if self._is_dry_run():
                # 模拟模式
                if direction == "long":
                    self._log("ADJUST_STOP", f"✅ [模拟] 多仓止损调整 {old_stop_str} → {new_stop:.2f}")
                else:
                    self._log("ADJUST_STOP", f"✅ [模拟] 空仓止损调整 {old_stop_str} → {new_stop:.2f}")
                
                return {
                    "success": True,
                    "message": f"✅ 止损已调整 {old_stop_str} → {new_stop:.2f}",
                    "details": {
                        "direction": direction,
                        "old_stop": old_stop,
                        "new_stop": new_stop,
                        "qty": qty,
                        "dry_run": True
                    }
                }
            else:
                # 实际交易：直接修改现有触发单的触发价（不取消重建）
                # 第1步：查询现有open的price_orders，按持仓方向匹配持仓止损单
                expected_rule = 2 if direction == "long" else 1
                existing_orders = self.client.get_price_orders(
                    contract=self.contract, status="open", limit=100
                )
                target_stop_order = None
                if existing_orders:
                    for o in existing_orders:
                        initial = o.get("initial", {}) or {}
                        trigger = o.get("trigger", {}) or {}
                        is_ro = initial.get("reduce_only")
                        if is_ro is None:
                            is_ro = initial.get("is_reduce_only")
                        rule_val = trigger.get("rule")
                        rule_ok = (rule_val is None) or (int(rule_val) == expected_rule)
                        if is_ro and str(initial.get("auto_size", "")).lower() == "close" and rule_ok:
                            target_stop_order = o
                            break
                    if target_stop_order is None:
                        target_stop_order = existing_orders[0]

                if target_stop_order:
                    # 第2步：存在触发单，执行先创后撤更新；若更新返回失败则自动回退新建止损单兜底
                    order_id = str(target_stop_order.get("id"))
                    updated_order = self.client.update_price_order(order_id, new_stop, self.contract)
                    if isinstance(updated_order, dict) and updated_order.get("success") is False:
                        self._log("ADJUST_STOP_FALLBACK", f"⚠️ 修改止损单 {order_id} 失败 ({updated_order.get('message')})，回退直接新建止损单")
                        new_order = self._set_stop_loss_order(direction, new_stop)
                        new_id = new_order.get("id") if isinstance(new_order, dict) else None
                        try:
                            self.client.cancel_price_orders(contract=self.contract, except_order_id=new_id)
                        except Exception:
                            pass
                        return {
                            "success": True,
                            "message": f"✅ 止损已重建保护 @ {new_stop:.2f}",
                            "details": {
                                "direction": direction,
                                "old_stop": old_stop,
                                "new_stop": new_stop,
                                "qty": qty,
                                "order_id": new_id,
                                "method": "fallback_create",
                            },
                        }
                    self._log("ADJUST_STOP", f"✅ 止损已修改 {old_stop_str} → {new_stop:.2f} (order_id={order_id})")
                    
                    return {
                        "success": True,
                        "message": f"✅ 止损已调整 {old_stop_str} → {new_stop:.2f}",
                        "details": {
                            "direction": direction,
                            "old_stop": old_stop,
                            "new_stop": new_stop,
                            "qty": qty,
                            "order_id": order_id,
                            "method": "update"  # 标记为修改而非创建
                        }
                    }
                else:
                    # 第3步：不存在触发单，创建新的
                    new_order = self._set_stop_loss_order(direction, new_stop)
                    self._log("ADJUST_STOP", f"✅ 止损已创建 {new_stop:.2f}")
                    
                    return {
                        "success": True,
                        "message": f"✅ 止损已创建 @ {new_stop:.2f}",
                        "details": {
                            "direction": direction,
                            "new_stop": new_stop,
                            "qty": qty,
                            "order_id": new_order.get("id"),
                            "method": "create"  # 标记为新建
                        }
                    }
        
        except Exception as e:
            error_msg = f"❌ 调整止损异常：{str(e)}"
            self._log("ERROR_ADJUST_STOP", error_msg, {"error": str(e)})
            return {
                "success": False,
                "message": error_msg,
                "details": {"exception": str(e)}
            }
    
    def close_position(self, direction: str, qty: int, 
                       pnl: Optional[float] = None,
                       reason: str = "signal") -> Dict[str, Any]:
        """
        平仓
        
        Args:
            direction: "long" 或 "short"
            qty: 张数
            pnl: 已实现盈亏（仅用于日志）
            reason: 平仓原因（用于日志）
        
        Returns:
            {
                "success": bool,
                "order_id": Optional[str],
                "message": str,
                "details": dict
            }
        """
        if qty <= 0:
            return {
                "success": False,
                "order_id": None,
                "message": f"❌ 平仓失败：张数必须 > 0",
                "details": {"error": "invalid_qty"}
            }
        
        try:
            # 第1步：取消所有现有的止盈限价单与止损条件单（避免平仓后自动触发）
            if not self._is_dry_run():
                try:
                    self.client.cancel_orders(contract=self.contract)
                except Exception as cancel_err:
                    self._log("CLOSE_CLEAN_WARNING", f"⚠️ 平仓前清理普通挂单提示: {cancel_err}")
                try:
                    self.client.cancel_price_orders(contract=self.contract)
                except Exception as cancel_err:
                    self._log("CLOSE_CLEAN_WARNING", f"⚠️ 平仓前清理触发单提示: {cancel_err}")
            
            # 第2步：下平仓单（市价）
            mode_str = "多" if direction == "long" else "空"
            close_size = -qty if direction == "long" else qty
            
            if self._is_dry_run():
                close_order = {
                    "id": f"sim_close_{int(time.time())}",
                    "contract": self.contract,
                    "size": close_size,
                    "price": None,
                    "status": "closed",
                    "filled_size": qty
                }
                pnl_str = f" 盈亏 {pnl:+.2f}U" if pnl is not None else ""
                self._log("CLOSE", f"✅ [模拟] 平{mode_str} {qty}张{pnl_str}")
            else:
                # 实际交易：市价平仓
                close_order = self.client.create_order(
                    contract=self.contract,
                    size=close_size,
                    price=None,  # 市价
                    reduce_only=True,
                    text=f"close_{reason}_{int(time.time())}"
                )
                pnl_str = f" 盈亏 {pnl:+.2f}U" if pnl is not None else ""
                self._log("CLOSE", f"✅ 平{mode_str} {qty}张{pnl_str}")
            
            return {
                "success": True,
                "order_id": close_order.get("id"),
                "message": f"🛑 成功平{mode_str} {qty}张" + (f"，盈亏 {pnl:+.2f}U" if pnl else ""),
                "details": {
                    "order_id": close_order.get("id"),
                    "direction": direction,
                    "qty": qty,
                    "pnl": pnl,
                    "reason": reason,
                    "dry_run": self._is_dry_run()
                }
            }
        
        except Exception as e:
            error_msg = f"❌ 平仓异常：{str(e)}"
            mode_str = "多" if direction == "long" else "空"
            self._log("ERROR_CLOSE", error_msg, {"error": str(e)})
            return {
                "success": False,
                "order_id": None,
                "message": error_msg,
                "details": {"exception": str(e), "direction": direction, "qty": qty}
            }
    
    def get_trade_log(self) -> list:
        """获取交易日志"""
        return self.trade_log
    
    def save_trade_log(self, filepath: str = "trade_log.json"):
        """保存交易日志到文件"""
        try:
            with open(filepath, 'w') as f:
                json.dump(self.trade_log, f, indent=2, ensure_ascii=False)
            print(f"✅ 交易日志已保存到 {filepath}")
        except Exception as e:
            print(f"❌ 保存日志失败：{str(e)}")
