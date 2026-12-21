# ⚙️ 配置参数完整指南 (Configuration Reference)

本系统的所有运行参数均收拢于 [`config.py`](config.py)，**零硬编码**，支持通过系统环境变量、GitHub Repository Secrets（敏感凭证）及 GitHub Repository Variables（策略与风控开关）动态注入与热更新。

---

## 🔐 1. 认证凭证与通知配置 (GitHub Secrets)

> [!CAUTION]
> 以下敏感凭证必须仅存储于 **GitHub Repository Secrets** 或本地未追踪的环境变量中，严禁写入任何代码或提交至公开仓库。所有 API Key 必须**禁用提币（Withdraw）权限**。

| 环境变量 | 必需 | 默认值 | 说明 |
| :--- | :---: | :---: | :--- |
| `GATE_API_KEY` | ✅ | `""` | **主账号（Pod 1 - `N1_CarryXSec`）** Gate.io API Key（需永续合约读写权限） |
| `GATE_API_SECRET` | ✅ | `""` | **主账号** Gate.io API Secret |
| `GATE_SUB_API_KEY` | 推荐 | `""` | **子账号（Pod 2 - `N2_SafeFund`）** Gate.io API Key（未配置时仅运行主账号 Pod 1） |
| `GATE_SUB_API_SECRET` | 推荐 | `""` | **子账号** Gate.io API Secret |
| `TELEGRAM_BOT_TOKEN` | 可选 | `""` | Telegram 机器人 Token（异常日志已内置全自动脱敏） |
| `TELEGRAM_CHAT_ID` | 可选 | `""` | 接收实盘通知与 HTML 绩效报告的 Telegram 会话 / 频道 ID |
| `AI_API_KEY` | 可选 | `""` | 生成绩效报告时的可选 LLM 诊断 API Key（不配置则跳过 AI 点评） |

---

## 🚀 2. 策略总控与 V2 双核凯利风控参数 (GitHub Variables)

| 环境变量 | 默认值 | 说明与调优建议 |
| :--- | :---: | :--- |
| `STRATEGY_MODE` | 代码默认 `v1_supertrend`<br>线上工作流 `v2_post_etf` | **核心策略路由开关**：<br>• `v2_post_etf`：运行现行主账号 `N1` + 子账号 `N2` 双核策略<br>• `v1_supertrend`：5 秒无代码热切回退至归档版 A1/V1 策略 |
| `ENABLE_AUTO_TRADING` | `false` | **实盘下单总开关**：`true` 为实盘交易；`false` 为纯信号模拟观察模式 |
| `V2_RISK_SCALE` | `2.0` | **V2 凯利风险缩放系数**：<br>• `1.0`：保守档（`N1 6.5% + N2 2.5%`，Post-ETF MaxDD `~ -14.3%`）<br>• `1.3`：甜点档（`N1 8.5% + N2 3.5%`，Post-ETF MaxDD `~ -18.7%`）<br>• `1.6`：进阶档（`N1 10.4% + N2 4.0%`，Post-ETF MaxDD `~ -22.1%`）<br>• `2.0`：**凯利收益上限档**（`N1 13.0% + N2 5.0%`，Post-ETF 年化 `+81.5%` / MaxDD `-26.1%`） |
| `GLOBAL_CIRCUIT_BREAKER_EQUITY` | `880` | **主+子合并总权益永久硬熔断线（USDT）**：当主子合约账户均已入金且合并权益 `<=` 该阈值时，永久锁定停止开仓 |
| `CIRCUIT_BREAKER_FORCE_CLOSE` | `true` | **熔断主动强平开关**：触发硬熔断锁时，是否立即对主/子账号现有在途持仓执行 `reduce_only` 市价保护平仓 |
| `CIRCUIT_BREAKER_EQUITY` | `450`（线上推荐 `580`） | 子账号未激活或单账户运行时的主账号独立本金熔断线（USDT） |
| `RESET_CIRCUIT_BREAKER` | `false` | **人工解除熔断锁**：核实风险解除后临时设为 `true` 运行一轮即可清除锁文件，随后改回 `false` |
| `REPORT_START_TIME` | `2026-07-29 11:00` | **绩效报告统计起点**（东八区 `YYYY-MM-DD HH:MM`），用于切分新老策略独立账期 |

---

## 🧭 3. V2 双核组合与因子超参数

### 3.1 标的池、权重与账户显示标签
| 环境变量 | 默认值 | 说明 |
| :--- | :--- | :--- |
| `V2_N1_BASKET` | `BTC_USDT,ETH_USDT,SOL_USDT,DOGE_USDT,LINK_USDT` | Pod 1（主账号）截面轮动标的池（逗号分隔，等权分配） |
| `V2_N2_BASKET` | `BTC_USDT,ETH_USDT,SOL_USDT` | Pod 2（子账号）主流币资金费微观策略标的池 |
| `V2_N2_WEIGHTS_JSON` | `{"BTC_USDT":0.40,"ETH_USDT":0.30,"SOL_USDT":0.30}` | Pod 2 各标的风险分配权重（JSON 字符串） |
| `V2_POD1_LABEL` / `V2_POD2_LABEL` | `Pod1-主账号` / `Pod2-子账号` | 日志与 Telegram 推送中的账户标识（不包含任何真实用户名） |
| `V2_SUB_MIN_FUNDED_USDT` | `20.0` | 子账号永续合约激活权益门槛（低于此值自动提示划转且不误触合并熔断） |

### 3.2 Pod 1（`N1_CarryXSec`）截面参数
| 环境变量 | 默认值 | 说明 |
| :--- | :---: | :--- |
| `V2_N1_BASE_RISK_PCT` | `0.065` | `Scale=1.0` 时 Pod 1 基础总风险比例（`6.5%`，5 币均分为 `1.3%/币`） |
| `V2_MAX_1D_SIGNAL_AGE_SEC` | `10800` | `00:00 UTC` 日线收盘后允许执行日频调仓的时间窗口（默认 `3 小时`，拒绝盘中追滞后信号） |
| `V2_N1_TOP_K` / `V2_N1_BOT_K` | `2` / `2` | 截面强势做多候选数（Top-2）与弱势做空候选数（Bottom-2） |
| `V2_N1_ATR_TRAIL_MULT` | `3.0` | 初始及每 4H 收盘只紧不松移动止损的 `4H ATR(14)` 倍数 |
| `V2_N1_SH7_WEIGHT` / `V2_N1_SH14_WEIGHT` | `0.45` / `0.55` | 7 日与 14 日年化夏普动量的融合权重 |
| `V2_N1_CARRY_PENALTY_FACTOR` | `0.5` | 年化资金费持有成本对截面动量分的惩罚系数 |
| `V2_N1_SHORT_MIN_FUNDING_24H` | `-0.0003` | 允许做空的 24h 累计资金费下限（低于 `-0.03%` 禁止追空防轧空） |
| `V2_N1_MAX_ATR_Z` | `3.0` | 允许日频建仓的最大 `1H ATR Z-Score` |

### 3.3 Pod 2（`N2_SafeFund`）资金费微观参数
| 环境变量 | 默认值 | 说明 |
| :--- | :---: :---: | :--- |
| `V2_N2_BASE_RISK_PCT` | `0.025` | `Scale=1.0` 时 Pod 2 基础总风险比例（`2.5%`） |
| `V2_N2_NEG_FUND_24H` | `-0.00005` | 牛市负费率贴水做多阈值（24h 累计资金费 `<= -0.005%`） |
| `V2_N2_POS_FUND_24H` | `0.00030` | 熊市正费率拥挤做空阈值（24h 累计资金费 `>= +0.030%`） |
| `V2_N2_NORM_EXIT_LONG_FUND` | `0.00020` | 多单在 `1H ST` 转空时的资金费过热离场阈值（`> +0.020%`） |
| `V2_N2_NORM_EXIT_SHORT_FUND` | `-0.00010` | 空单资金费转负出清离场阈值（`< -0.010%`） |
| `V2_N2_SL_ATR_MULT` / `V2_N2_MIN_SL_PCT` | `2.2` / `0.005` | 初始止损距离 `max(2.2 × 1H ATR, 0.5% × 价格)` |
| `V2_N2_TP_RATIO` | `4.0` | 服务端 `reduce_only` 限价止盈盈亏比倍数（`4.0R`） |
| `V2_N2_MAX_HOLD_HOURS` | `48.0` | 最大持仓小时数（超时主动市价平仓释放资金效率） |
| `V2_N2_MAX_CONSECUTIVE_LOSSES` / `V2_N2_COOLDOWN_HOURS` | `3` / `24.0` | 单币连续亏损 `3` 笔后进入 `24 小时` 独立冷静期 |

---

## 🛡️ 4. 保证金隔离、报单执行与资金兜底参数

| 环境变量 | 默认值 | 说明 |
| :--- | :---: | :--- |
| `LEVERAGE` | `10` | 合约目标杠杆倍数（每次开仓前自动向交易所强制同步锁定） |
| `MAX_SINGLE_MARGIN_RATIO` | `0.30` | 主账号单笔开仓最大保证金占主账号权益比例（`30%`） |
| `MAX_TOTAL_MARGIN_RATIO` | `0.60` | 主账号总占用保证金占主账号权益上限（`60%`） |
| `V2_SUB_MAX_SINGLE_MARGIN_RATIO` | `0.50` | 子账号单笔开仓最大保证金占子账号权益比例（`50%`） |
| `V2_SUB_MAX_TOTAL_MARGIN_RATIO` | `0.75` | 子账号总占用保证金占子账号权益上限（`75%`） |
| `MIN_SL_DISTANCE_PCT` | `0.002` | 最小有效止损距离保护比例（`0.2%`，防止极窄止损导致张数异常放大） |
| `MAX_MARK_LAST_DEVIATION_PCT` | `0.015` | 最新价与标记价最大允许偏离（`1.5%`，拦截插针/流动性真空入场） |
| `ENTRY_ORDER_TYPE` | `maker` | 开仓订单模式：`maker`（Post-Only `poc` 买一/卖一挂单）或 `market` |
| `MAKER_TIMEOUT_SECONDS` / `MAKER_POLL_INTERVAL` | `25` / `2.0` | Maker 挂单最大等待秒数与状态轮询间隔 |
| `MAKER_FALLBACK_TO_MARKET` | `true` | Maker 超时且**严格确认撤单成功**后是否市价补齐剩余张数 |
| `STOP_LOSS_MAX_RETRIES` | `3` | 开仓后创建服务端止损单的最大重试次数 |
| `EMERGENCY_CLOSE_ON_SL_FAILURE` | `true` | 止损单连续重试均失败时，是否**立即执行 `reduce_only` 紧急平仓回滚** |
| `V2_PREFETCH_WORKERS` / `GATE_HTTP_POOL_MAXSIZE` | `5` / `12` | 多币种行情并发预取线程数与 HTTP 连接池大小 |
| `SIGNAL_NOTIFY_MODE` | `operation` | Telegram 推送级别：`operation`（仅在有交易/止损更新/熔断时推送）、`all`、`report` |

> **注**：归档版 A1 / V1 热备参数（`PORTFOLIO_BASKET`、`RISK_MODE`、`RISK_PERCENT`、`USE_ADX`、`TP_RATIO`、`LOCK_PROFIT_BUFFER` 等）仍完整保留于 [`config.py`](config.py) 中，详见 [`archive/a1_v1_supertrend/docs/TRADING_STRATEGY_CARD_A1_V1.md`](archive/a1_v1_supertrend/docs/TRADING_STRATEGY_CARD_A1_V1.md)。
