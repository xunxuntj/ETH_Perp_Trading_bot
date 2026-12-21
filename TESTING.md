# 🧪 自动化测试与安全验证指南 (Testing Guide)

本项目配备 **17 个测试模块、164+ 项自动化单元与集成测试**，覆盖 V2 双核策略信号、Post-Only Maker 报单状态机、六道资金安全回滚防线、公开仓库零隐私静态扫描及 V1 热备回归。所有测试均通过 Mock 隔离外部网络，可在本地离线 **10 秒内** 跑完。

---

## 1. 快速运行测试

```bash
# 运行全量测试套件（推荐提交前必跑）
python -m pytest -q tests/

# 运行详细模式查看每条用例
python -m pytest -v tests/

# 仅运行 V2 双核策略与资金安全兜底专项测试
python -m pytest -v tests/test_strategy_v2_post_etf.py tests/test_security_safeguards_and_efficiency.py
```

---

## 2. 核心测试模块矩阵

| 测试文件 | 覆盖领域与关键验证点 |
| :--- | :--- |
| **`test_strategy_v2_post_etf.py`** | • `LINK_USDT` 合约面值/Tick 精度与 V2 配置解析<br>• `get_prior_24h_funding` 严格 `< cutoff_ts` 零未来函数资金费求和<br>• `TradeExecutor` 无固定止盈（`tp_price=0.0`）绝不误发 `price=0` 市价平仓单<br>• `Pod 1 (N1)` 日频截面多空排名、弱势币独立做空、盘中防追滞后信号、止损丢单自愈<br>• `Pod 2 (N2)` 子账号未划转资金保护（不误触 1000U/880U 熔断）、负费率轧空入场、`48h` 时间止损、3 连亏 `24h` 独立冷静期及 `*_sub_*.json` 状态隔离<br>• `GateClient` 新开合约 `HTTP 400 POSITION_NOT_FOUND` 与双向持仓自动切单向模式 |
| **`test_security_safeguards_and_efficiency.py`** | • **零裸仓强平回滚**：开仓后止损单连续 3 次失败时自动触发 `reduce_only=True` 市价平仓回滚<br>• **止损漂移自适应恢复**：首轮触发价越界后自动按实时最新价外推 `2 × tick` 重试成功<br>• **防双倍超仓**：Maker 超时撤单未确认 `finished` 时严禁发市价补单；部分成交自动挂止损保护<br>• **实盘防重仓拦截**：交易所已存在非零持仓时拒绝重复叠加开仓<br>• **改止损失败兜底**：`update_price_order` 返回失败时自动回退新建止损单<br>• **防插针滑点拦截**：`last` 与 `mark_price` 偏离 `> 1.5%` 时暂缓入场且保留信号重试权<br>• **熔断主动强平**：触发全局硬熔断时自动平清主/子账号在途持仓<br>• **并发预取与脱敏扫描**：5 币多线程预取缓存效率、异常文本 Token/UID 脱敏及全仓追踪文件零个人隐私静态断言 |
| **`test_maker_entry.py`** | Post-Only (`tif="poc"`) 买一/卖一挂单、轮询成交通知、部分成交补市价单、POC 拒单回退 |
| **`test_trading_executor.py`** | 全仓/逐仓 10x 杠杆强制同步、开多/开空/调止损/平仓生命周期、触发单“先创后撤”原子时序 |
| **`test_daily_ema_validator_paths.py`** | `00:00 UTC` 跨日边界、API 超时、数据断档（`>2天`）、预热不足（`<150根`）及 NaN/Inf 安全降级 |
| **`test_execution_and_reports.py`** | `ExecutionFlow` 模拟信号模式零下单隔离、反手半成交告警、组合报告单币统计计算 |
| **其余 11 个历史回归模块** | 指标精度（ADX / RMA / EMA50 / SuperTrend）、冷静期对账、Tick 感知止损状态机及归档版 A1/V1 热备引擎全量回归 |

---

## 3. 提交代码前的质量门禁 (Pre-Commit Checklist)

1. `python -m pytest -q tests/` 必须 **0 failed**（特别是 `test_credential_redaction_and_public_repo_zero_pii_leak` 静态隐私守门测试必须通过）。
2. `git status` 检查确认没有任何 `.env`、密钥文件、运行时 `*state*.json` 或实盘生成的 `.html` 报告被暂存。
