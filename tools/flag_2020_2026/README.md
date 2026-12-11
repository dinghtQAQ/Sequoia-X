# FLAG 2020-2026 对照复跑

原版复现需要输入目录中的 `market.sqlite` 和旧 `scan.json`；正式预热比较只需要 `market.sqlite`，会重新生成扫描结果。所有账户从 `2020-01-02` 的 100,000 元开始，2019 行情只用于信号和指标预热，不进入账户净值。

## 原库开盘基准复现

直接使用输入目录中的 `scan.json`，开盘撮合沿用原版的 `daily_range`。

```sh
PYTHONPATH=. python tools/flag_2020_2026/compare.py \
  --data-dir /path/to/flag-2020-2026 \
  --out-root /tmp/flag-baseline \
  --scan-start 2020-01-02 \
  --only open_baseline
```

预期全期：1,682 个交易日、151 笔平仓、398 笔成交、期末净值 346,816.98 元。

## 正式预热比较

使用含 2019 行情的完整库重新扫描。正式 H2 八组的开盘撮合统一使用 `open_known`。

```sh
PYTHONPATH=. python tools/flag_2020_2026/compare.py \
  --market-db /path/to/market_with_warmup_2019h2.sqlite \
  --out-root /tmp/flag-compare-2019 \
  --rescan \
  --scan-start 2019-01-01 \
  --end 2026-12-10 \
  --only day_strict,day_strict_reduce,day_strict_up,day_strict_reduce_up,day_strict_code,day_strict_reduce_up_code,day_touch_reduce_up,day_strict_reduce_up_lower08
```

`--market-db` 直接指定 H2 导出库或任意 SQLite 行情文件。旧用法
`--data-dir <目录>` 仍可使用，此时读取 `<目录>/market.sqlite`；没有给
`--data-dir` 时，扫描结果默认写到输出目录。

公平比较变体包括：严格穿价公平基准、仅第 30 日减半、仅收涨确认、两者同时的主候选、代码顺序对照、恰好触价敏感性、第一档涨幅 0.8 倍。`open_baseline` 只在原版复现中运行，不与预热扫描混在一起。

无合法目标价的持仓仍按原 60 日兜底退出，并执行同样的第 30 日弱势减仓检查。这类持仓不会伪造下档或上档卖价，只保存原始买入价、按当日已知公司行动调整后的参考价和第 30 日减仓状态。旧纸面批次没有新增参考价字段时继续按原冻结条款运行。

## 输出

每个变体目录包含 `daily_nav.csv`、`trades.csv`、`fills.csv`、`positions_daily.csv`、`candidate_diagnostics.csv`、`summary.json` 等。顶层包含 `comparison_summary.csv`、`comparison_summary.json`、`report.md` 和 `ranking_diagnostics.json`。

`comparison_summary.json` 记录全组和各变体的 `opening_fill_basis`。同次运行采用多种口径时，顶层写 `mixed`，各变体保留实际口径。

`positions_daily.csv` 同时保存 `entry_price_raw`、`entry_price_adjusted` 和统一口径的 `entry_price`。弱势资金只对持有满 30 日、第一档尚未实际成交、当日估值有效的持仓计入，并只用 `available_on` 已到达的现金分红和送转调整买入价。排序报告分别列出多候选、五仓约束、资金约束、账户路径相同/分叉日，单候选但账户状态不同不会算成排序竞争。

独立对账：

```sh
cp tools/flag_2020_2026/verify_exports.py /tmp/flag-compare-2019/day_strict_reduce_up/
ln -s /path/to/market_with_warmup_2019h2.sqlite /tmp/flag-compare-2019/day_strict_reduce_up/market.sqlite
cd /tmp/flag-compare-2019/day_strict_reduce_up
python verify_exports.py
```

对账会逐笔重算成交费用、逐日现金和净值、年度与全期收益/回撤、交易分配和持有期，并检查：

```text
初始资金 + 已实现盈亏 + 未实现盈亏 = 期末净值
```
