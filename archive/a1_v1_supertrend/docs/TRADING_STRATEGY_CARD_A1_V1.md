# 🎴 A1 / V1 Post-ETF 多资产 SuperTrend 交易卡片 (历史归档版)

> [!NOTE]
> 本文档为已退役封存的 **第一代 A1 / V1 Post-ETF SuperTrend 策略** 标准作业程序（可通过 `STRATEGY_MODE=v1_supertrend` 热备启用）。现行生产双核策略请查阅根目录 [TRADING_STRATEGY_CARD.md](../../../TRADING_STRATEGY_CARD.md)。

---

## 1. 基本配置 (Opt A1 生产参数)

| 属性 | A1 归档规范 |
| :--- | :--- |
| **交易标的与权重** | `BTC_USDT (45%)` ｜ `SOL_USDT (35%)` ｜ `ETH_USDT (10%)` ｜ `DOGE_USDT (10%)` |
| **信号周期** | `30m` 入场 + `1H` 换轨托管 + `4H` CHOP/ER 震荡锁 + `1D EMA50` 双重宏观同向 |
| **风险参数** | `RISK_MODE=percent` ｜ `RISK_PERCENT=0.04`（4% 组合风险按权重拆分）｜ `10x` 杠杆 |
| **关键开关** | `USE_ADX=false` ｜ `TP_RATIO=5.0`（5R 初始限价止盈）｜ `LOCK_PROFIT_BUFFER=0.5`（1R 解锁保 0.5R） |
| **入场执行** | Post-Only Maker 限价挂单（25s 超时撤单 + 市价补齐） |

---

## 2. 状态分类与开仓条件

1. **闪崩冻结**：`1H ATR Z-Score > 3.0` → 暂停新开仓，在途持仓止损收紧至 `现价 ∓ 0.5 × 1H ATR`。
2. **震荡现金锁**：`4H CHOP(14) >= 51.0` 或 `4H Kaufman ER(10) <= 0.40` → 100% 现金观望。
3. **双重 1D 宏观同向**：
   * 做多：`BTC 1D Close >= BTC 1D EMA50` 且 `标的 1D Close >= 标的 1D EMA50`；
   * 做空：`BTC 1D Close < BTC 1D EMA50` 且 `标的 1D Close < 标的 1D EMA50`。
4. **30m 触发确认**：
   * 做多：已收盘 `30m SuperTrend(10, 3.0) == +1` 且 `30m Close >= 30m EMA20`；
   * 做空：已收盘 `30m SuperTrend(10, 3.0) == -1` 且 `30m Close <= 30m EMA20`。

---

## 3. 三阶段持仓管理与风控

* **阶段 1（SURVIVAL 生存期）**：初始止损设于 `30m SuperTrend` 轨线（只紧不松），挂 `5.0R` 限价止盈单；`30m ST` 反向变色平仓。
* **阶段 2（LOCKED 锁利期）**：账面浮盈达到 `1.0R` 时，强制将止损推至 `入场价 ± 0.5R` 锁定保底利润。
* **阶段 3（HOURLY 换轨期）**：当 `1H SuperTrend` 越过锁利止损位后，换轨由 `1H SuperTrend` 托管移动止损直至触发止盈或 `1H ST` 反转。
* **连亏冷静期**：单标的连续 3 笔亏损平仓 → 强制休息 48 小时。
