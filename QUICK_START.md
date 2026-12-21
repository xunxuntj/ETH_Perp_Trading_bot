# 🚀 5 分钟快速启动指南 (Quick Start Guide)

**当前生产版本**：`V2 Post-ETF Dual-Pod`（主账号 `N1_CarryXSec` + 子账号 `N2_SafeFund`）

---

## 步骤 1️⃣：准备主/子账户与 API 密钥（3 分钟）

1. **主账号 + 标准子账号准备**：
   * 在 Gate.io 主账号确保 USDT 永续合约账户有可用保证金（推荐主账号承载总资金约 `70%~75%`）。
   * 在 Gate.io 网页端新建一个 **Standard Sub-Account（标准子账号）**，划转总资金约 `25%~30%` 至该**子账号的 USDT 永续合约账户**（用于物理隔离运行 `Pod 2: N2_SafeFund`，两边互不干扰止损单）。
2. **创建最小权限 API Key**：
   * 分别为主账号和子账号创建 APIv4 Key：
     * ✅ **永续合约（Futures）**：读写（Read & Write）
     * ❌ **提币（Withdrawal）**：**严禁勾选**

---

## 步骤 2️⃣：本地环境安装与模拟信号验证（1 分钟）

```bash
# 1. 克隆仓库并安装依赖
git clone https://github.com/<your-github-username>/ETH_Perp_Trading_bot.git
cd ETH_Perp_Trading_bot
pip install -r requirements.txt

# 2. 运行全量 164+ 项单元测试（无需联网与真实密钥）
python -m pytest -q tests/

# 3. 以只读信号模式（不真实下单）试跑一轮 V2 双核巡检
export GATE_API_KEY="your_main_api_key"
export GATE_API_SECRET="your_main_api_secret"
export GATE_SUB_API_KEY="your_sub_api_key"
export GATE_SUB_API_SECRET="your_sub_api_secret"
export STRATEGY_MODE="v2_post_etf"
export ENABLE_AUTO_TRADING="false"

python main.py
```

**预期输出校验**：
* 控制台打印 `🚀 V2 POST-ETF DUAL-POD PORTFOLIO EXECUTOR`；
* `💰 Account Telemetry` 正确显示 `Main`、`Sub (Active=True)` 与 `Combined` 合并总权益；
* 5 个标的（`BTC`、`ETH`、`SOL`、`DOGE`、`LINK`）在 5 秒内完成并发预取与信号诊断，且零报错退出。

---

## 步骤 3️⃣：GitHub Actions 实盘上线（1 分钟）

1. 打开您的 GitHub 仓库 → **Settings → Secrets and variables → Actions**：
   * **Secrets** 中添加：`GATE_API_KEY`、`GATE_API_SECRET`、`GATE_SUB_API_KEY`、`GATE_SUB_API_SECRET`、`TELEGRAM_BOT_TOKEN`、`TELEGRAM_CHAT_ID`。
   * **Variables** 中添加：
     * `STRATEGY_MODE` = `v2_post_etf`
     * `ENABLE_AUTO_TRADING` = `true`
     * `V2_RISK_SCALE` = `2.0`（或首月保守起步设为 `1.0` / `1.3`）
     * `GLOBAL_CIRCUIT_BREAKER_EQUITY` = 按总资金约 `70%~72%` 设定硬保护底线（如 1,230U 本金对应 `880`）
     * `REPORT_START_TIME` = 上线当日北京时间（如 `2026-12-21 01:10`）
2. 配置 [cron-job.org](https://cron-job.org) 每 5 分钟（`*/5 * * * *`）向 GitHub API 发送 `repository_dispatch`（`{"event_type": "trading-check"}`，详见 [EXTERNAL_SCHEDULING_GUIDE.md](EXTERNAL_SCHEDULING_GUIDE.md)）。
3. 在 GitHub **Actions** 页面手动点击一次 `ETH Trading Monitor (External Trigger) -> Run workflow` 验收首轮实盘巡检！
