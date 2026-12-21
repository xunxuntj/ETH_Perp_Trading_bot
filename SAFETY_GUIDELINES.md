# 🔒 公开仓库安全与资金防护规范 (Safety & Security Guidelines)

> [!IMPORTANT]
> 本仓库为 **公开仓库 (Public Repository)**，源代码与 GitHub Actions 控制台日志均对外可见。任何开发与运维变更必须严格遵守以下安全红线，杜绝隐私/凭证泄露并保障实盘资金安全。

---

## 1. 零明文凭证与零个人隐私 (Zero Hardcoded Secrets & Zero PII)
* **严禁硬编码任何密钥或身份信息**：禁止在代码、注释、测试或文档中写入 API Key、API Secret、Telegram Bot Token、Chat ID、交易所 UID、子账号用户名或包含真实姓名的本地文件绝对路径。
* **运行时注入**：所有敏感凭证仅通过 `os.environ` 从 GitHub Repository Secrets 在运行时读取。
* **自动化门禁**：`tests/test_security_safeguards_and_efficiency.py` 内置全仓追踪文件静态扫描，每次 Push 自动校验。

---

## 2. 公开日志强制脱敏 (Mandatory Log Redaction)
* **严禁打印部分密钥或用户 ID**：公开 CI 日志中**禁止打印哪怕前 4 位/6 位的 API Key、签名、Chat ID 或交易所 `user_id`**，一律全量替换为 `***`。
* **异常 URL 脱敏**：`TelegramNotifier._redact()` 与 `GateClient._redact()` 会在打印任何网络超时或 HTTP 报错前自动剥离 URL 及响应体中的 Token、密钥与 UID。

---

## 3. 本地文件与运行时状态严格隔离 (.gitignore Isolation)
* `.env*`、`*.key`、`*.pem`、`*secret*`、运行时状态文件（`*state*.json`、`circuit_breaker_lock.json`）及包含真实订单号的实盘报告（`portfolio_report_*.html`）均已被 `.gitignore` 强制拦截，严禁强制 `git add -f` 提交。

---

## 4. 交易所 API 最小权限原则 (Principle of Least Privilege)
* 主账号与子账号的 Gate.io API Key 必须严格限制权限：
  * ❌ **提现 / 转账 (Withdrawal)**：**必须禁用**（资金安全终极底线）；
  * ✅ **永续合约 (Perpetual Futures)**：读写；
  * ✅ **IP 白名单**：如使用固定出口服务器，强烈建议绑定 IP 白名单。

---

## 5. 实盘交易执行零裸仓原则 (Zero Naked Position Invariant)
* 任何自动开仓动作必须同步绑定交易所服务端原生 `Stop-Market`（`auto_size="close"`, `reduce_only=True`）止损触发单；
* 若开仓成交后服务端止损单经重试仍无法创建，执行器必须立即执行 `reduce_only=True` 市价平仓回滚（`EMERGENCY_CLOSE_ON_SL_FAILURE=true`），绝不允许无服务端止损保护的仓位留存。
