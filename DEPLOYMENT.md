# 🌐 生产部署与日常运维指南 (Deployment & Operations SOP)

本文档说明如何部署、监控及日常运维 **V2 Post-ETF 双账户双核量化交易系统**。

---

## 1. 推荐生产部署拓扑：GitHub Actions 单容器 + 外部精准 Cron

```
┌─────────────────────────┐   HTTPS POST (每 5 分钟)   ┌──────────────────────────────────────────┐
│  cron-job.org 外部定时器 ├──────────────────────────►│ GitHub Actions: trading-external-trigger │
└─────────────────────────┘   event: trading-check    │ • 单容器并发预取 5 币行情 (< 5s 核心耗时) │
                                                      │ • 自动同步合并状态包 trading-state-portfolio│
                                                      └──────────────┬──────────────┬────────────┘
                                                                     │              │
                                                      ┌──────────────▼───┐    ┌─────▼────────────┐
                                                      │ Gate.io 主账号   │    │ Gate.io 子账号   │
                                                      │ Pod 1: N1 截面   │    │ Pod 2: N2 资金费 │
                                                      └──────────────────┘    └──────────────────┘
```

### 为什么不使用 GitHub 原生 `schedule`？
GitHub Actions 原生 `schedule` 在整点高峰期存在 5~30 分钟的排队抖动；使用外部免费定时器（如 `cron-job.org`）通过 `repository_dispatch` 触发，可保证 `00:00 UTC` 日线收盘与每个 `1H` 整点收盘在 **1 分钟内准时响应**。

---

## 2. GitHub Actions 工作流说明

仓库内置 3 个自动化工作流（位于 `.github/workflows/`）：

| 工作流文件 | 名称 | 触发方式 | 核心职责 |
| :--- | :--- | :--- | :--- |
| `trading-external-trigger.yml` | **ETH Trading Monitor (External Trigger)** | `repository_dispatch` (每 5m) / `workflow_dispatch` | 单容器并发拉取 5 币行情，依次巡检主账号 `Pod 1` 与子账号 `Pod 2`，自动持久化 `trading-state-portfolio` 状态包 |
| `report.yml` | **Generate Strategy Evaluation Report** | `workflow_dispatch` (手动按需触发) | 从 `REPORT_START_TIME` 起算，汇总主账号 + 子账号全部已平仓记录与合并净值，生成自包含交互式 HTML 报告并推送到 Telegram |
| `ci.yml` | **CI Test Suite** | 每次 `push` / `pull_request` | 自动运行全套 `164+` 项单元测试（含资金回滚保护与公开仓库零隐私静态扫描） |

---

## 3. 常用日常运维操作手册

### 3.1 动态调整凯利仓位档位（无需改代码）
进入 GitHub 仓库 `Settings -> Secrets and variables -> Actions -> Variables`，修改 `V2_RISK_SCALE`：
* **`1.0`**：保守防守档（Post-ETF 历史回撤 `-14.3%`）
* **`1.3`**：黄金甜点档（Post-ETF 历史回撤 `-18.7%`，年化 `+60.3%`）
* **`2.0`**：凯利收益上限档（Post-ETF 历史回撤 `-26.1%`，年化 `+81.5%`）
> 修改后立即在下一轮 5 分钟巡检生效，不影响已在途持仓的服务端止损单。

### 3.2 一键主动清仓收尾（`flatten_legacy`）
当需要阶段性清盘结算或切换账期时：
1. 打开 GitHub **Actions -> ETH Trading Monitor (External Trigger) -> Run workflow**；
2. 将 `flatten_legacy` 输入框填为 `true` 并运行；
3. 系统会自动以 `reduce_only` 市价平掉主账号在途持仓、撤净全部残留限价单与触发单、重置本地持仓状态并推送 Telegram 清仓回执（单次生效，不影响后续定时任务）。

### 3.3 解除全局永久熔断锁
当账户合并总权益跌破 `GLOBAL_CIRCUIT_BREAKER_EQUITY` 时，系统会自动平清在途仓位并写入 `circuit_breaker_lock.json` 永久熔断锁。人工复盘确认或补充保证金后：
1. 在 GitHub Variables 中调整好新的 `GLOBAL_CIRCUIT_BREAKER_EQUITY`，并将 `RESET_CIRCUIT_BREAKER` 设为 `true`；
2. 等待或手动跑完 1 轮 `ETH Trading Monitor`（锁文件即被清除）；
3. 立即将 `RESET_CIRCUIT_BREAKER` 改回 `false`。

### 3.4 5 秒无代码回退至第一代 A1 / V1 策略
若需紧急切回第一代 SuperTrend 策略：
* 直接在 GitHub Variables 中将 `STRATEGY_MODE` 改为 `v1_supertrend`，下一轮 5 分钟巡检即刻切回归档版 A1 四币种引擎（详见 [`archive/a1_v1_supertrend/README.md`](archive/a1_v1_supertrend/README.md)）。
