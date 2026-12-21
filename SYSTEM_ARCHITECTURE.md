# 🏗️ 系统架构与模块设计 (System Architecture)

## 1. 整体分层数据流图

```
┌────────────────────────────────────────────────────────────────────────────┐
│                   main.py (双模式总控入口 & 运维收尾编排)                    │
│        STRATEGY_MODE=v2_post_etf (生产主线) | v1_supertrend (热备回退)      │
└──────────────────────────────────────┬─────────────────────────────────────┘
                                       ▼
┌────────────────────────────────────────────────────────────────────────────┐
│                 DualPodContext (双账户共享上下文与并发预取层)                │
│  • ThreadPoolExecutor(5) 并发拉取 5 币 Ticker / 1D / 1H K线 / 8H 资金费    │
│  • validate_and_extract_daily_ema50 严格零未来函数日线收盘校验              │
│  • 主账号 + 子账号合并权益核算、成交后实时保证金刷新 (refresh_accounts)     │
│  • 全局永久熔断锁判定 (GLOBAL_CIRCUIT_BREAKER_EQUITY)                      │
└───────────────────┬────────────────────────────────────┬───────────────────┘
                    ▼                                    ▼
┌───────────────────────────────────────┐ ┌──────────────────────────────────┐
│  PodN1CarryXSecStrategy (主账号)      │ │ PodN2SafeFundStrategy (子账号)   │
│  • 5 币 Carry 校准截面夏普动量排名     │ │ • 3 主流币 24h 累计资金费错配扫描 │
│  • 00:00 UTC 调仓做多Top-2/做空Bot-2  │ │ • 牛市负费率轧空 / 熊市高费率回归 │
│  • 3.0x 4H ATR 只紧不松跟踪 (无止盈单)│ │ • 4.0R 限价止盈 + 48h 时间止损    │
└───────────────────┬───────────────────┘ └──────────────┬───────────────────┘
                    ▼                                    ▼
┌────────────────────────────────────────────────────────────────────────────┐
│            ExecutionFlow (状态文件隔离编排: *_sym.json vs *_sub_sym.json)   │
└──────────────────────────────────────┬─────────────────────────────────────┘
                                       ▼
┌────────────────────────────────────────────────────────────────────────────┐
│                   TradeExecutor (资金安全执行与兜底回滚引擎)                │
│  • 开仓前交易所 10x 杠杆强制同步 + 实盘防重仓二次校验                       │
│  • Post-Only Maker 买一/卖一挂单 + 25s 超时撤单终态确认 + 可选市价补单       │
│  • 服务端止损单 3 次自适应重试；若全部失败立即触发 reduce_only 市价回滚强平  │
│  • 修改止损先创后撤；若原单失效自动回退直接重建止损单                        │
└──────────────────────────────────────┬─────────────────────────────────────┘
                                       ▼
┌────────────────────────────────────────────────────────────────────────────┐
│         GateClient (HTTPAdapter Keep-Alive 连接池 + 单向持仓对齐 + 脱敏)    │
└──────────────────────────────────────┬─────────────────────────────────────┘
                                       ▼
                   Gate.io API v4 (主/子合约账户) & Telegram API
```

---

## 2. 核心生产模块职责对照表

| 文件路径 | 核心类 / 函数 | 架构职责 |
| :--- | :--- | :--- |
| `main.py` | `main()`, `_run_v2_dual_pod()` | 解析策略模式，初始化主/子 `GateClient` 与 `DualPodContext`，调度双账户巡检、一键收尾平仓及 Telegram 推送 |
| `config.py` | 全局配置常量与动态解析器 | 零硬编码统一参数中心，支持 JSON/CSV 环境变量热覆盖标的池、权重、凯利系数与安全阈值 |
| `strategy_v2_post_etf.py` | `DualPodContext`, `PodN1CarryXSecStrategy`, `PodN2SafeFundStrategy`, `compute_pod_order_qty()` | V2 双核信号生成、多线程并发预取、插针偏离拦截、回撤线性缩仓、单账户保证金上限裁剪、止损丢单自愈及熔断主动强平 |
| `execution_flow.py` | `ExecutionFlow` | 将策略输出的标准 `TradeResult` 映射为执行器原子动作，隔离维护主账号与子账号（`sub_*`）状态文件 |
| `trading_executor.py` | `TradeExecutor` | 封装杠杆同步、Post-Only Maker 挂单轮询、撤单终态确认、止损重试与零裸仓紧急强平回滚 |
| `gate_client.py` | `GateClient` | Gate.io REST API v4 签名、TLS 长连接池、`400 POSITION_NOT_FOUND` 未初始化合约兼容、双向持仓自动切单向及敏感字段脱敏 |
| `daily_ema_validator.py` | `validate_and_extract_daily_ema50()` | 严格校验日线单调性、缺口容忍度、150 根预热长度与 `open + 1 day <= decision_time` 零未来函数边界 |
| `indicators.py` | `calculate_supertrend()`, `calculate_atr()`, `calculate_atr_zscore()`, `calculate_ema()` | 与 TradingView PineScript 严格对齐的向量化技术指标库 |
| `cooldown.py` & `position_state.py` | `load_circuit_breaker_lock()`, `update_position_state()` | 永久熔断锁持久化、连亏冷静期及 Tick 精度感知的止损变动追踪 |
| `telegram_notifier.py` | `TelegramNotifier` | 消息与 HTML 报告附件发送，内置异常文本 Token / Chat ID 全自动脱敏 |
| `generate_portfolio_report.py` | `main()`, `fetch_all_position_closes()` | 跨主账号与子账号聚合历史平仓账单、手续费与资金费，生成离线交互式 HTML 评估报告 |
| `strategy.py` -> `archive/a1_v1_supertrend/strategy_a1_v1.py` | `TradingStrategy` | 模块级兼容映射，指向统一归档目录中的第一代 A1/V1 策略，保障 5 秒热切回退与历史单测兼容 |
