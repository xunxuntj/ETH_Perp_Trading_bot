# 📦 A1 / V1 Post-ETF SuperTrend 经典策略统一存档目录

本目录完整归档了第一代实盘运行的 **A1（V1 Post-ETF 30m/1H SuperTrend 多资产趋势策略）** 的全部核心代码、辅助脚本与标准作业文档（SOP）。

---

## 📊 1. A1 (V1) 实盘阶段最终收官基准指标 (144 天实盘定格)

在切换至第二代 **V2 Post-ETF 双账户双核低相关架构（`N1_CarryXSec` + `N2_SafeFund`）** 之前，A1 策略完成了 144 天完整实盘周期并主动结清全部仓位，定格基准如下：

| 审计指标 | 实盘收官定格数据 |
| :--- | :--- |
| **组合权重（Opt A1）** | `BTC_USDT 45%` ｜ `SOL_USDT 35%` ｜ `ETH_USDT 10%` ｜ `DOGE_USDT 10%` |
| **实盘运行周期** | **144 天**（`2026-07-29 ~ 2026-12-21`） |
| **总成交笔数 / 胜率** | **111 笔**（48 胜 / 63 负，胜率 **`43.24%`**） |
| **累计收益率 / 折算年化** | **`+25.96%`** / 折算年化 **`+65.80%`** |
| **获利因子 (PF) / 盈亏比** | **PF `1.50`** / 平均盈亏比 **`1.97`** |
| **最大回撤 (MaxDD) / 夏普** | **MaxDD `-16.39%`** / **Sharpe `1.43`** |

> **退役与迭代原因**：5 年全周期（`2022–2026`，含真实 8h 资金费与双倍滑点压力测试）严格回测表明，单一 `30m SuperTrend CTA` 约 70%+ 时间处于震荡观望期，5 年全周期年化天花板稳定在 `~14.7%`（Calmar `0.67`）。因此主线升级至 100% 非 SuperTrend 的 **V2 双核架构（`N1` 日频截面分化 + `N2` 小时频资金费错配）**，并将 A1 完整封存作为永久对照基线与热备回退引擎。

---

## 📂 2. 存档目录文件清单

```
archive/a1_v1_supertrend/
├── README.md                              # 本归档总览与回退指南
├── strategy_a1_v1.py                      # A1/V1 核心策略引擎完整源码 (1,623 行)
├── generate_single_asset_report_v1.py     # 早期单币种评估报告脚本
├── paper_trading_harness_v1.py            # V1 模拟盘运行框架
├── docs/                                  # A1/V1 策略说明文档与 SOP 合集
│   ├── TRADING_STRATEGY_CARD_A1_V1.md     # A1/V1 生产交易卡片 (Trading Card)
│   ├── SIGNAL_LOGIC_QUICK_REFERENCE.md    # 信号过滤与三阶段持仓速查卡
│   ├── STOPLOSS_FLOW_DIAGRAM.md           # 三阶段移动止损状态机流程图
│   ├── STOPLOSS_TIGHTENING_MECHANISM.md   # SURVIVAL -> LOCKED -> HOURLY 换轨机制详解
│   └── STOP_LOSS_API_RESEARCH.md          # Gate.io 触发单先创后撤 API 调研笔记
└── research_scripts/                      # V1 阶段参数扫描与历史诊断脚本归档
```

---

## 🔄 3. 如何快速切回 A1 / V1 策略（双重回退通道）

1. **5 秒热开关无代码切回（推荐）**：
   * 根目录保留了指向 `archive/a1_v1_supertrend/strategy_a1_v1.py` 的兼容代理模块 `strategy.py`。
   * 只需在 GitHub Repository Variables 中将 `STRATEGY_MODE` 从 `v2_post_etf` 改为 `v1_supertrend`，下一轮 5 分钟定时任务即刻无缝切回 A1 四币种策略，无需回滚任何 Git 提交。
2. **Git 永久标签 / 备份分支检出**：
   * 永久标签：`git checkout v1.0-supertrend-stable`
   * 备份分支：`git checkout backup/v1-supertrend-e1dce60`
