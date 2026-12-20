"""
交易执行流程控制器
按照信号逻辑协调策略分析和实际交易执行
"""

from typing import Dict, Any, Optional
import os
import json
import time

from strategy import TradingStrategy
from trading_executor import TradeExecutor
from gate_client import GateClient
from config import ENABLE_AUTO_TRADING
from position_state import update_position_state


class ExecutionFlow:
    """完整的交易执行流程控制器"""
    
    def __init__(
        self,
        client: GateClient,
        contract: str = "SOL_USDT",
        strategy: Optional[Any] = None,
        state_contract: Optional[str] = None,
    ):
        self.client = client
        self.contract = contract
        self.state_contract = state_contract or contract
        self.strategy = strategy if strategy is not None else TradingStrategy(client, contract)
        self.executor = TradeExecutor(client, contract)
        self.verbose = os.getenv("VERBOSE", "false").lower() == "true"
    
    def log(self, message: str):
        """输出日志信息"""
        if self.verbose or os.getenv("DEBUG"):
            print(f"[FLOW] {message}")
    
    def execute_strategy_and_trade(self) -> Dict[str, Any]:
        """
        执行完整的策略分析和交易流程
        
        Returns:
            {
                "strategy_action": str,
                "trade_executed": bool,
                "trade_details": dict,
                "message": str
            }
        """
        try:
            # 第1步：分析策略信号
            self.log("开始策略分析...")
            result = self.strategy.analyze()
            
            strategy_action = result.action
            self.log(f"策略生成信号: {strategy_action}")
            
            # 第2步：根据信号执行交易
            trade_result = self._execute_by_action(strategy_action, result)
            
            return trade_result
        
        except Exception as e:
            error_msg = f"❌ 执行流程错误: {str(e)}"
            self.log(error_msg)
            
            import traceback
            traceback.print_exc()
            
            return {
                "strategy_action": "error",
                "trade_executed": False,
                "trade_details": {"error": str(e), "traceback": traceback.format_exc()},
                "message": error_msg
            }
    
    def _execute_by_action(self, action: str, strategy_result) -> Dict[str, Any]:
        """根据策略信号执行相应的交易动作"""

        # 信号模式：严格只发信号，不执行任何交易 API。
        if not ENABLE_AUTO_TRADING:
            return {
                "strategy_action": action,
                "trade_executed": False,
                "trade_details": strategy_result.details or {},
                "message": strategy_result.message + "\n\n🔔 自动交易已关闭（ENABLE_AUTO_TRADING=false），仅发送信号"
            }
        
        # 无操作信号
        if action in ["none", "hold", "cooldown"]:
            return {
                "strategy_action": action,
                "trade_executed": False,
                "trade_details": strategy_result.details or {},
                "message": strategy_result.message
            }
        
        # 风控熔断
        elif action == "circuit_breaker":
            return {
                "strategy_action": action,
                "trade_executed": False,
                "trade_details": strategy_result.details or {},
                "message": strategy_result.message
            }
        
        # ============ 开仓信号 ============
        elif action == "open_long":
            return self._execute_open_long(strategy_result)
        
        elif action == "open_short":
            return self._execute_open_short(strategy_result)
        
        # ============ 平仓信号 ============
        elif action == "close":
            return self._execute_close(strategy_result)
        
        # ============ 平仓 + 反手 ============
        elif action == "close_and_reverse_long":
            return self._execute_close_and_reverse(strategy_result, "long")
        
        elif action == "close_and_reverse_short":
            return self._execute_close_and_reverse(strategy_result, "short")
        
        # ============ 反手信号（从多反空或从空反多）============
        elif action == "reverse_to_long":
            return self._execute_reverse(strategy_result, "long")
        
        elif action == "reverse_to_short":
            return self._execute_reverse(strategy_result, "short")
        
        # ============ 止损/阶段调整（持仓中）============
        elif action in ["stop_updated", "enter_locked", "switch_1h"]:
            return self._execute_stop_update(action, strategy_result)
        
        else:
            return {
                "strategy_action": action,
                "trade_executed": False,
                "trade_details": strategy_result.details or {},
                "message": f"⚠️ 未知操作: {action}"
            }

    def _execute_stop_update(self, action: str, strategy_result) -> Dict[str, Any]:
        """执行止损更新（仅自动交易模式）。"""
        details = strategy_result.details or {}
        new_stop = details.get("stop_loss")

        if not new_stop:
            return {
                "strategy_action": action,
                "trade_executed": False,
                "trade_details": details,
                "message": strategy_result.message + "\n\n⚠️ 缺少 stop_loss，未执行止损更新"
            }

        position = self.client.get_positions(self.contract)
        if not position:
            return {
                "strategy_action": action,
                "trade_executed": False,
                "trade_details": details,
                "message": strategy_result.message + "\n\n⚠️ 当前无持仓，未执行止损更新"
            }

        qty = abs(position.get("size", 0))
        if qty <= 0:
            return {
                "strategy_action": action,
                "trade_executed": False,
                "trade_details": details,
                "message": strategy_result.message + "\n\n⚠️ 持仓数量无效，未执行止损更新"
            }

        direction = "long" if position["size"] > 0 else "short"
        old_stop = details.get("old_stop")

        exec_result = self.executor.adjust_stop_loss(
            direction=direction,
            new_stop=float(new_stop),
            qty=int(qty),
            old_stop=old_stop
        )

        return {
            "strategy_action": action,
            "trade_executed": exec_result["success"],
            "trade_details": {
                "executor_result": exec_result,
                "strategy_details": details
            },
            "message": strategy_result.message + "\n\n" + exec_result["message"]
        }
    
    def _execute_open_long(self, strategy_result) -> Dict[str, Any]:
        """执行开多仓"""
        self.log("执行开多仓...")
        
        details = strategy_result.details or {}
        entry = details.get("entry")
        stop_loss = details.get("stop_loss")
        qty = details.get("qty")
        tp_price = details.get("tp_price")
        
        if not all([entry, stop_loss, qty]):
            return {
                "strategy_action": "open_long",
                "trade_executed": False,
                "trade_details": details,
                "message": "❌ 开多数据不完整"
            }
        
        # 执行开仓
        trade_exec = self.executor.open_long(entry, stop_loss, qty, tp_price)
        
        if trade_exec["success"]:
            update_position_state(
                direction="long",
                phase="SURVIVAL",
                stop_loss=stop_loss,
                entry_price=entry,
                current_time=time.time(),
                initial_30m_st=stop_loss,
                contract=self.state_contract
            )

        
        return {
            "strategy_action": "open_long",
            "trade_executed": trade_exec["success"],
            "trade_details": {
                "executor_result": trade_exec,
                "strategy_details": details
            },
            "message": trade_exec["message"] + "\n\n" + strategy_result.message
        }
    
    def _execute_open_short(self, strategy_result) -> Dict[str, Any]:
        """执行开空仓"""
        self.log("执行开空仓...")
        
        details = strategy_result.details or {}
        entry = details.get("entry")
        stop_loss = details.get("stop_loss")
        qty = details.get("qty")
        tp_price = details.get("tp_price")
        
        if not all([entry, stop_loss, qty]):
            return {
                "strategy_action": "open_short",
                "trade_executed": False,
                "trade_details": details,
                "message": "❌ 开空数据不完整"
            }
        
        # 执行开仓
        trade_exec = self.executor.open_short(entry, stop_loss, qty, tp_price)
        
        if trade_exec["success"]:
            update_position_state(
                direction="short",
                phase="SURVIVAL",
                stop_loss=stop_loss,
                entry_price=entry,
                current_time=time.time(),
                initial_30m_st=stop_loss,
                contract=self.state_contract
            )

        
        return {
            "strategy_action": "open_short",
            "trade_executed": trade_exec["success"],
            "trade_details": {
                "executor_result": trade_exec,
                "strategy_details": details
            },
            "message": trade_exec["message"] + "\n\n" + strategy_result.message
        }
    
    def _execute_close(self, strategy_result) -> Dict[str, Any]:
        """执行平仓（不反手）"""
        self.log("执行平仓...")
        
        details = strategy_result.details or {}
        pnl = details.get("pnl", 0)
        reason = details.get("reason", "signal")
        
        # 从持仓信息获取方向和数量
        position = self.client.get_positions(self.contract)
        if not position:
            return {
                "strategy_action": "close",
                "trade_executed": False,
                "trade_details": details,
                "message": "⚠️ 没有持仓"
            }
        
        qty = abs(position.get("size", 0))
        direction = "long" if position["size"] > 0 else "short"
        
        # 执行平仓
        trade_exec = self.executor.close_position(direction, qty, pnl, reason)
        
        return {
            "strategy_action": "close",
            "trade_executed": trade_exec["success"],
            "trade_details": {
                "executor_result": trade_exec,
                "strategy_details": details
            },
            "message": trade_exec["message"] + "\n\n" + strategy_result.message
        }
    
    def _execute_close_and_reverse(self, strategy_result, reverse_direction: str) -> Dict[str, Any]:
        """执行平仓并反手"""
        self.log(f"执行平仓并反手到{reverse_direction}...")
        
        details = strategy_result.details or {}
        pnl = details.get("pnl", 0)
        reason = details.get("reason", "signal")
        reverse_stop = details.get("reverse_stop", 0)
        reverse_qty = details.get("reverse_qty", 0)
        
        # 获取当前持仓
        position = self.client.get_positions(self.contract)
        if not position:
            return {
                "strategy_action": f"close_and_reverse_{reverse_direction}",
                "trade_executed": False,
                "trade_details": details,
                "message": "⚠️ 没有持仓"
            }
        
        qty = abs(position.get("size", 0))
        current_direction = "long" if position["size"] > 0 else "short"
        current_price = self.client.get_ticker(self.contract)["last"]
        
        # 第1步：平仓
        close_exec = self.executor.close_position(current_direction, qty, pnl, reason)
        
        if not close_exec["success"]:
            return {
                "strategy_action": f"close_and_reverse_{reverse_direction}",
                "trade_executed": False,
                "trade_details": {
                    "close_result": close_exec,
                    "strategy_details": details
                },
                "message": close_exec["message"]
            }

        # 校验反手开仓参数（防 0 张或无效止损）
        if not reverse_qty or int(reverse_qty) <= 0 or not reverse_stop or float(reverse_stop) <= 0:
            warn_msg = (
                f"⚠️ 原仓位已平仓，但反手开{reverse_direction}参数无效"
                f" (qty={reverse_qty}, stop={reverse_stop})，已中止反手开仓"
            )
            return {
                "strategy_action": f"close_and_reverse_{reverse_direction}",
                "trade_executed": True,
                "trade_details": {
                    "close_result": close_exec,
                    "reverse_result": {"success": False, "error": "invalid_reverse_params"},
                    "partial_failure": True,
                    "strategy_details": details
                },
                "message": close_exec["message"] + "\n\n" + warn_msg + "\n\n" + strategy_result.message
            }

        # 计算反手限价止盈价并透传 (支持策略显式指定 reverse_tp_price，如 0.0 表示无固定止盈)
        if "reverse_tp_price" in details and details["reverse_tp_price"] is not None:
            reverse_tp = float(details["reverse_tp_price"])
        else:
            from config import get_tp_ratio
            tp_ratio = get_tp_ratio(self.contract)
            sl_dist = abs(current_price - float(reverse_stop))
            reverse_tp = (current_price + tp_ratio * sl_dist) if reverse_direction == "long" else (current_price - tp_ratio * sl_dist)
        
        # 第2步：反手开仓
        if reverse_direction == "long":
            reverse_exec = self.executor.open_long(current_price, float(reverse_stop), int(reverse_qty), tp_price=reverse_tp)
        else:
            reverse_exec = self.executor.open_short(current_price, float(reverse_stop), int(reverse_qty), tp_price=reverse_tp)
            
        if reverse_exec["success"]:
            update_position_state(
                direction=reverse_direction,
                phase="SURVIVAL",
                stop_loss=float(reverse_stop),
                entry_price=current_price,
                current_time=time.time(),
                initial_30m_st=float(reverse_stop),
                contract=self.state_contract
            )
            combined_msg = close_exec["message"] + "\n\n" + reverse_exec["message"]
        else:
            combined_msg = (
                close_exec["message"]
                + "\n\n🚨 [半成交告警] 原仓位已成功平仓，但反手开仓失败，当前为空仓：\n"
                + reverse_exec["message"]
            )
        
        return {
            "strategy_action": f"close_and_reverse_{reverse_direction}",
            "trade_executed": close_exec["success"] and reverse_exec["success"],
            "trade_details": {
                "close_result": close_exec,
                "reverse_result": reverse_exec,
                "partial_failure": close_exec["success"] and (not reverse_exec["success"]),
                "strategy_details": details
            },
            "message": combined_msg + "\n\n" + strategy_result.message
        }
    
    def _execute_reverse(self, strategy_result, new_direction: str) -> Dict[str, Any]:
        """执行反手建议（仅提示，不自动执行）"""
        self.log(f"反手建议: {new_direction}")
        
        details = strategy_result.details or {}
        
        return {
            "strategy_action": f"reverse_to_{new_direction}",
            "trade_executed": False,
            "trade_details": details,
            "message": strategy_result.message + "\n\n⚠️ 这是反手建议，需要手动确认执行"
        }
    
    def get_execution_log(self) -> list:
        """获取完整的执行日志"""
        return self.executor.get_trade_log()
    
    def save_execution_log(self, filepath: str = "execution_log.json"):
        """保存执行日志"""
        self.executor.save_trade_log(filepath)
