# 📁 仓库目录组织结构 (Directory Structure)

本仓库采用 **“现行 V2 双核生产主线”** 与 **“历史 A1/V1 统一封存归档”** 严格分离的目录结构，确保根目录清爽、职责单一、历史版本可随时审计与秒级回退。

---

## 1. 完整目录树

```
ETH_Perp_Trading_bot/
├── .github/workflows/                 # GitHub Actions 自动化运维流水线
│   ├── trading-external-trigger.yml   # [核心] 5 分钟单容器双账户并发实盘巡检工作流
│   ├── report.yml                     # [报告] 主子账户合并净值交互式 HTML 报告工作流
│   └── ci.yml                         # [质检] Push / PR 自动运行全套 Pytest 回归测试
│
├── 📄 核心生产代码 (V2 Dual-Pod 主线)
│   ├── main.py                        # 统一运行入口 (V2 双核主线 / V1 热备切换 / 一键收尾清仓)
│   ├── strategy_v2_post_etf.py        # V2 双核策略引擎 (DualPodContext + N1 截面 + N2 资金费)
│   ├── config.py                      # 零硬编码统一参数配置中心 (全环境变量可覆盖)
│   ├── execution_flow.py              # 信号 -> 交易动作编排与主/子账号状态隔离控制器
│   ├── trading_executor.py            # Maker 限价执行器 + 零裸仓止损重试与紧急强平回滚
│   ├── gate_client.py                 # Gate.io API v4 连接池客户端 (含自动脱敏与单向持仓对齐)
│   ├── indicators.py                  # 技术指标计算库 (ATR / ATR-Z / EMA / SuperTrend / CHOP / ER)
│   ├── daily_ema_validator.py         # 日线严格已收盘与预热完整性校验器
│   ├── cooldown.py                    # 全局永久本金熔断锁与冷静期状态管理
│   ├── position_state.py              # 持仓阶段与 Tick 精度止损更新状态机
│   ├── telegram_notifier.py           # 带异常凭证全自动脱敏的 Telegram 推送模块
│   ├── generate_portfolio_report.py   # 主子账户合并绩效与分币种归因 HTML 报告生成器
│   └── strategy.py                    # 轻量兼容代理 (映射至 archive/a1_v1_supertrend/strategy_a1_v1.py)
│
├── 🛠️ 运维辅助工具与模板
│   ├── clean_orphan_orders.py         # 无持仓合约残留孤立挂单/触发单一键清理工具
│   ├── sync_portfolio_leverage.py     # 全组合合约杠杆批量同步检修工具
│   ├── trigger_workflow.sh            # 本地命令行触发 GitHub Actions 工作流脚本
│   ├── monitor_runs.sh                # 命令行实时监听 GitHub Actions 运行状态脚本
│   └── templates/                     # HTML 评估报告前端交互模板 (Tailwind + Chart.js)
│
├── 🧪 自动化测试套件 (164+ 测试用例)
│   └── tests/
│       ├── test_strategy_v2_post_etf.py               # V2 双核信号、排名、冷静期与主子隔离单测
│       ├── test_security_safeguards_and_efficiency.py # 零裸仓回滚、防双倍超仓、插针拦截、并发预取与零隐私扫描
│       ├── test_maker_entry.py                        # Post-Only Maker 挂单、部分成交与超时撤单单测
│       ├── test_trading_executor.py                   # 交易执行器开平仓、杠杆同步与止损先创后撤单测
│       ├── test_daily_ema_validator_paths.py          # 日线跨日边界、缺口与脏数据降级保护单测
│       └── ...                                        # 其余指标、状态机与 V1 热备回归测试模块
│
├── 📉 历史数据与回测工具箱
│   └── backtest/
│       ├── data/                      # BTC / ETH / SOL / DOGE / LINK 5 年多周期历史 K 线 CSV
│       └── *.py                       # 历史回测与参数稳健性检验脚本
│
├── 📦 历史策略统一存档目录 (Archive)
│   └── archive/
│       ├── a1_v1_supertrend/          # ⭐ 第一代 A1/V1 策略完整源码、SOP 文档与研究脚本统一归档
│       │   ├── README.md              # A1 144 天实盘收官基准指标 (+25.96% / PF 1.50) 与回退说明
│       │   ├── strategy_a1_v1.py      # A1/V1 策略完整实现源码
│       │   ├── docs/                  # A1 交易卡片、信号速查、三阶段止损流程图与 API 调研文档
│       │   └── research_scripts/      # V1 阶段历史诊断与参数扫描脚本
│       ├── v9.7_legacy/               # 早期单币种 V9.6 / V9.7 PineScript 归档
│       └── obsolete_docs_and_reports/ # 早期开发阶段历史记录归档
│
└── 📚 根级权威文档套件 (全部对齐 V2 双核生产策略)
    ├── README.md                      # 项目总览、V2 双核收益矩阵与快速索引
    ├── TRADING_STRATEGY_CARD.md       # V2 双账户双核策略完整标准作业卡片 (SOP)
    ├── QUICK_START.md                 # 5 分钟快速安装、模拟验证与上线指南
    ├── CONFIGURATION.md               # 全量环境变量与 config.py 参数参考字典
    ├── DEPLOYMENT.md                  # GitHub Actions 部署与日常运维操作手册
    ├── SYSTEM_ARCHITECTURE.md         # 系统分层数据流与核心模块职责说明
    ├── DIRECTORY_STRUCTURE.md         # 本仓库目录组织说明
    ├── TESTING.md                     # 自动化测试矩阵与运行指南
    ├── EXTERNAL_SCHEDULING_GUIDE.md   # cron-job.org 外部 5 分钟精准调度配置指南
    ├── SAFETY_GUIDELINES.md           # 公开仓库零密钥/零隐私安全准则
    └── CONTRIBUTING.md                # 代码贡献与质量规范
```
