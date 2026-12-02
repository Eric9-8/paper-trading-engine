# 模拟交易引擎 · Paper Trading Engine

> **English summary:** A dependency-free Python paper-trading simulator for BTC/ETH spot strategies. It runs 32 parallel books (4 strategies × 2 allocations × 2 sizes × 2 cash yields) on Binance public daily candles, with no-lookahead execution, realistic fees, and a 5 USDT minimum-order rule. Simulation only — it never places real orders and needs no API key.

> ⚠️ **免责声明**：本项目是个人学习用的**模拟盘**，不产生真实交易，不构成任何投资建议。回测结果不代表未来收益。

## 它是干什么的

用同一套规则同时跑 32 本模拟账本，对比几种常见 BTC/ETH 现货策略在真实市场里的表现：

| 维度 | 取值 |
| --- | --- |
| 策略 | BH 买入持有、DCA 12 期定投、MA 均线趋势、REB 再平衡 |
| 仓位 | BTC/ETH 50/50、70/30 |
| 规模 | 1000 USDT（标准账本）、12 USDT（真实小资金账本） |
| 现金收益 | 0%、Venus 4.77% 年化（现金部分的收益对照） |

小资金账本存在的意义是暴露**真实摩擦**：交易所 5 USDT 最小下单量会让 DCA 分期和 70/30 的小额 ETH 腿直接下不了单——这些在回测里看不见的问题，模拟盘会如实记下来。

## 策略规则

- **MA（均线趋势，核心策略）**：每个币种独立判断，SMA20 > SMA60 持币，否则持现金。BTC 和 ETH 各有自己的资金池（sleeve），互不干扰。
- **BH（买入持有）**：开局按比例一次性买入，之后不动。
- **DCA（定投）**：12 期、每 30 天投一期，每期按比例买入 BTC/ETH。
- **REB（再平衡）**：BTC 权重偏离目标超过 5 个百分点时调回目标比例。

## 执行规则（防未来函数）

- 只用**已收盘的日线**算信号；当日收盘产生的信号，**次日收盘价**执行。
- 成本：每腿 0.15%（0.10% 手续费 + 0.05% 滑点）。
- 最小下单量 5 USDT；低于该金额的交易被拒绝并记为 `blocked` 事件。
- 每天只处理新出现的收盘日；状态写进 `state.json`，所有事件追加到 `paper-ledger.jsonl`。

## 数据来源

Binance 公开接口（`data-api.binance.vision`），**不需要 API key**：

- 历史日线：`GET /api/v3/klines?symbol=BTCUSDT&interval=1d`
- 实时价格：`GET /api/v3/ticker/price?symbol=BTCUSDT`

## 怎么跑

```bash
# 需要 Python 3.10+，无第三方依赖
python3 paper.py init     # 初始化 32 本账本（用最近一个收盘日建仓）
python3 paper.py update   # 处理新增的收盘日（可每天跑一次，如 cron）
python3 paper.py report   # 打印各账本净值、收益、最大回撤、交易数、手续费、被拒次数
```

跑完之后目录里会多出两个文件（已加入 `.gitignore`，不会进仓库）：

- `state.json` —— 账本状态，每天重写
- `paper-ledger.jsonl` —— 追加式事件日志（买入/卖出/信号/被拒）

## 配置

不改代码也能调参数：复制 `config.example.json` 为 `config.json`，改里面的值即可。留空或删除 `config.json` 则使用默认值。

```json
{
  "COST": 0.0015,
  "MIN_ORDER": 5.0,
  "VENUS_APY": 0.0477,
  "MA_FAST": 20,
  "MA_SLOW": 60,
  "SIZES": [1000.0, 12.0],
  "RATIOS": {"50/50": 0.5, "70/30": 0.7},
  "STRATS": ["BH", "DCA", "MA", "REB"],
  "YIELDS": ["c0", "cv"],
  "REB_THRESHOLD": 0.05,
  "DCA_PERIODS": 12,
  "DCA_INTERVAL_DAYS": 30
}
```

## 回测摘要

在决定用模拟盘跟踪之前，先用同一套执行假设（收盘信号、次日执行、0.15%/腿）对 2022-03-02 → 2026-11-19（1723 天）做了回测，起始资金 1000 USDT：

| 策略 | 总收益 | 最大回撤 | 交易数 | 手续费（USDT） |
| --- | --- | --- | --- | --- |
| MA 均线趋势 20/60 | **+89.0%** | −44.9% | 70 | 65.43 |
| DCA 12 期定投 | +93.9% | −57.7% | 24 | 1.53 |
| 再平衡 | +3.2% | −66.7% | 116 | 5.97 |
| 买入持有 50/50 | +0.27% | −67.4% | 2 | 1.50 |
| 参考：只拿 BTC | +45.1% | −66.7% | 1 | 1.50 |
| 参考：只拿 ETH | −39.1% | −71.7% | 1 | 1.50 |
| 参考：Venus 4.77% 年化 | +24.6% | 0.0% | 0 | 0 |

注：买入持有 50/50 的 +0.27% 为收盘价口径修正值（原始回测文件末日用了盘中价，记为 +3.0%）。

另外做了参数敏感性测试：快线 {10,15,20,25,30} × 慢线 {40,50,60,75,90} 共 25 组参数，在主窗口和对照窗口（2024-01-02 起）**全部跑赢买入持有**。20/60 处于高原中部而非孤峰——赢的是趋势跟踪这个逻辑本身，不是某一组幸运数字。但保留意见不变：收益主要来自避开 ETH 的长跌段，震荡市样本仍然不足，所以用模拟盘继续积累；参数不再往细调。

## 项目结构

```
paper-trading-engine/
├── paper.py              # 引擎本体（标准库 only）
├── config.example.json   # 可调参数示例，复制为 config.json 使用
├── requirements.txt      # 无第三方依赖
├── README.md
└── LICENSE               # MIT
```

## License

MIT，见 [LICENSE](LICENSE)。
