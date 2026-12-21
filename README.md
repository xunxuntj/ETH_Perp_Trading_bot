# Post-ETF V2 双账户双核低相关量化合约交易系统 (Dual-Pod Perpetual Engine)

面向现货 ETF 批复后（Post-ETF 机构化衍生品时代）市场结构设计的 **双账户物理隔离、双低相关 Alpha 引擎叠加** 自动化永续合约量化交易系统。运行于 Gate.io USDT 永续合约市场，支持 GitHub Actions 单任务多线程并发巡检、Post-Only Maker 限价挂单执行与六道资金安全兜底防线。

[![CI Test Suite](https://img.shields.io/badge/Pytest-164%2B%20Passed-success)](tests/)
[![GitHub Actions](https://img.shields.io/badge/GitHub%20Actions-Single--Job%20Concurrent-blue)](.github/workflows/trading-external-trigger.yml)
[![Python](https://img.shields.io/badge/Python-3.11%2B-green)](https://python.org)
[![License](https://img.shields.io/badge/License-MIT-yellow)](LICENSE)

---

## ✨ 1. 核心架构设计：为什么从单引擎 CTA 演进为 V2 双核架构？

在 5 年全周期（`2022–2026`，覆盖牛熊转换与 Post-ETF 机构化行情，含真实 Gate.io 手续费、滑点及 26,600+ 笔历史 8 小时资金费率结算、零未来函数）严格审计中，传统单周期趋势跟踪策略（A1 / V1 `30m SuperTrend`）在 70% 以上的震荡期内处于空仓或假突破磨损状态，5 年全周期年化天花板约为 `+14.7%`。

**V2 Post-ETF Dual-Pod** 彻底剥离单周期 SuperTrend 追涨杀跌，通过 **主账号 + 子账号** 物理隔离运行两套收益驱动源截然不同、跨周期低相关的量化引擎：

| 账户单元 | 引擎代号 | 交易标的与配重 | Alpha 收益来源 | 信号周期与止盈止损机制 |
| :--- | :--- | :--- | :--- | :--- |
| **Pod 1（主账号）** | **`N1_CarryXSec`**<br>资金费校准截面分化 | `BTC / ETH / SOL / DOGE / LINK`<br>（5 币等权各 `20%`） | 横截面动量强弱分化 + 资金费持有成本（Carry）惩罚校准；强者恒强做多、弱者独立做空 | **每日 `00:00 UTC` 日线收盘调仓**<br>`3.0x 4H ATR` 只紧不松移动止损 ｜ **无固定止盈上限** |
| **Pod 2（子账号）** | **`N2_SafeFund`**<br>主流币资金费微观错配 | `BTC (40%) / ETH (30%) / SOL (30%)` | 永续合约与现货基差错配：牛市负费率贴水轧空做多、熊市极端高正费率拥挤回归做空 | **每 `1H` 整点收盘扫描**<br>`max(2.2x 1H ATR, 0.5%)` 止损 ｜ **`4.0R` 限价止盈 + `48h` 时间止损** |

---

## 📊 2. 5 年全周期与 Post-ETF 严格回测表现（零未来函数 + 双倍滑点压力测试）

系统内置 **`V2_RISK_SCALE`** 凯利风险缩放系数，支持从保守防守态到凯利收益上限档的一键平滑调节：

| 风险档位 (`V2_RISK_SCALE`) | 组合风险预算 (`N1 + N2`) | **Post-ETF 年化** (`1x` / `2x`滑点) | **Post-ETF MaxDD** | **Post-ETF Calmar** | **5Y 全周期年化** (`2022–2026`) | **5Y Calmar** | `2022` 熊市收益 |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| **`1.0x` 保守稳健档** | `6.5% + 2.5%` | `+48.51%` / `+39.35%` | **`-14.32%`** | **`3.39`** | `+42.72%` | `1.49` | `+17.09%` |
| **`1.3x` 黄金甜点档** | `8.5% + 3.5%` | `+60.25%` / `+49.46%` | `-18.66%` | `3.23` | `+58.42%` | `1.67` | `+22.78%` |
| **`1.6x` 积极进阶档** | `10.4% + 4.0%` | `+65.46%` / `+51.07%` | `-22.08%` | `2.96` | `+64.43%` | `1.68` | `+21.49%` |
| 🔥 **`2.0x` 凯利上限档（默认）** | **`13.0% + 5.0%`** | **`+81.52%`** / **`+66.90%`** | `-26.13%` | **`3.12`** | **`+75.80%`** | **`1.77`** | **`+24.00%`** |

---

## 🛡️ 3. 工程级资金安全与运行效率特性

1. **六道资金安全兜底防线**：
   * **零裸仓强平回滚**：开仓成交后服务端止损单自动重试 3 次（含盘口漂移 `2 × tick` 自适应修正）；若极端故障导致止损仍无法挂出，**立即自动触发 `reduce_only=True` 市价平仓回滚**，严禁无止损裸仓过夜。
   * **Maker 超时防双倍超仓**：Post-Only 买一/卖一限价单 25s 超时撤单时，若未确认订单进入 `finished` 终态，绝不盲目补发市价单；部分成交则立即为已成张数补齐服务端止损。
   * **服务端止损 5 分钟自愈**：每轮核验交易所活跃 `price_orders`，缺失或修改失败当场自动重建并清理残单。
   * **防极端插针滑点拦截**：最新成交价与标记价格偏离 `> 1.5%` 时暂缓入场（不消耗信号时间戳，待下一轮盘口恢复再进）。
   * **日内闪崩贴身锁损**：`1H ATR Z-Score > 3.0` 时冻结新开仓，在途持仓止损瞬间收紧至 `现价 ∓ 0.5 × 1H ATR`。
   * **全局合并净值硬熔断 + 主动强平**：当主子账户合并总权益跌破 `GLOBAL_CIRCUIT_BREAKER_EQUITY` 时，立即写入永久熔断锁**并主动平清主/子账号全部在途持仓**。
2. **极速单容器并发架构**：
   * 采用 `HTTPAdapter` TLS 长连接池 + `ThreadPoolExecutor` 5 币种并发预取，GitHub Actions 单轮双账户 8 槽位完整巡检核心耗时 **`< 5 秒`**（含环境启动总耗时约 `30~40 秒`）。
3. **公开仓库零隐私脱敏**：
   * 全部配置通过环境变量注入，无硬编码参数；网络与 HTTP 异常输出自动抹除 API Key、Bot Token、Chat ID 及交易所 `user_id`。
4. **A1 / V1 经典策略完整封存与 5 秒热备回退**：
   * 第一代 A1（V1 `30m/1H SuperTrend`）完整代码与 SOP 文档统一归档于 [`archive/a1_v1_supertrend/`](archive/a1_v1_supertrend/README.md)，通过环境变量 `STRATEGY_MODE=v1_supertrend` 可 5 秒无代码热切换回退。

---

## 📚 4. 文档导航

* 🎴 **[TRADING_STRATEGY_CARD.md](TRADING_STRATEGY_CARD.md)**：V2 双账户双核策略完整标准作业卡片（公式、阈值、仓位与运维速查）
* 🚀 **[QUICK_START.md](QUICK_START.md)**：5 分钟环境准备、模拟验证与实盘启动指南
* ⚙️ **[CONFIGURATION.md](CONFIGURATION.md)**：全量环境变量与 `config.py` 参数配置字典
* 🌐 **[DEPLOYMENT.md](DEPLOYMENT.md)**：GitHub Actions + 外部 5 分钟定时触发器部署与运维指南
* 🏗️ **[SYSTEM_ARCHITECTURE.md](SYSTEM_ARCHITECTURE.md)**：模块分层架构、并发数据流与安全状态机设计
* 📁 **[DIRECTORY_STRUCTURE.md](DIRECTORY_STRUCTURE.md)**：仓库目录组织与归档结构说明
* 🧪 **[TESTING.md](TESTING.md)**：164+ 项单元、风控回滚与公开隐私扫描测试指南
* 🔒 **[SAFETY_GUIDELINES.md](SAFETY_GUIDELINES.md)**：公开仓库安全规范与最小 API 权限准则
* 📦 **[archive/a1_v1_supertrend/README.md](archive/a1_v1_supertrend/README.md)**：第一代 A1 / V1 策略源码、SOP 文档与 144 天实盘收官基准归档

---

## 📂 5. 仓库核心目录速览

```
ETH_Perp_Trading_bot/
├── .github/workflows/
│   ├── trading-external-trigger.yml   # 5 分钟单容器双账户实盘巡检工作流
│   ├── report.yml                     # 主子账户合并绩效 HTML 报告工作流
│   └── ci.yml                         # Push/PR 自动 Pytest 全量回归测试
├── main.py                            # 双模式统一入口 (V2 Dual-Pod / V1 热备 + 一键收尾平仓)
├── strategy_v2_post_etf.py            # V2 核心双引擎 (DualPodContext + PodN1 + PodN2)
├── config.py                          # 零硬编码统一参数配置中心
├── execution_flow.py                  # 策略信号 -> 交易执行编排与状态隔离控制器
├── trading_executor.py                # Post-Only Maker 执行器 + 零裸仓重试/回滚安全引擎
├── gate_client.py                     # Gate.io 永续合约连接池客户端 (含自动脱敏与单向持仓对齐)
├── indicators.py                      # SuperTrend / EMA / ATR / ATR-Z / CHOP / ER 指标库
├── daily_ema_validator.py             # 日线严格已收盘完整性与零未来函数校验器
├── cooldown.py & position_state.py    # 永久熔断锁、冷静期与持仓状态持久化模块
├── telegram_notifier.py               # 带异常凭证自动脱敏的 Telegram 消息/文档推送器
├── generate_portfolio_report.py       # 主子账户合并净值与交易归因交互式 HTML 报告生成器
├── tests/                             # 164+ 项策略、执行器、安全兜底与隐私扫描测试套件
├── backtest/                          # 5 年历史 K 线数据与多周期回测研究工具箱
└── archive/
    ├── a1_v1_supertrend/              # 第一代 A1/V1 策略完整源码、SOP 文档与研究脚本统一存档
    ├── v9.7_legacy/                   # 早期 V9.6/V9.7 PineScript 与单币阶段历史归档
    └── obsolete_docs_and_reports/     # 早期开源清单与历史开发记录归档
```

---

## ⚠️ 免责声明

* 本项目仅供量化工程技术研究与学习交流使用，**不构成任何投资或理财建议**。
* 加密货币衍生品及杠杆合约交易具有极高市场风险，极端行情可能导致本金大幅回撤。部署实盘前请充分阅读风控文档并使用可承受风险的资金严格测试。
