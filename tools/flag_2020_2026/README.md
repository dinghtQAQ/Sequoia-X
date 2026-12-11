# FLAG 2020-2026 对照复跑

原版复现需要输入目录中的 `market.sqlite` 和旧 `scan.json`；正式预热比较只需要 `market.sqlite`，会重新生成扫描结果。所有账户从 `2020-01-02` 的 100,000 元开始，2019 行情只用于信号和指标预热，不进入账户净值。

## 原库开盘基准复现

不重新扫描，直接使用输入目录中的 `scan.json`：

```sh
PYTHONPATH=. python tools/flag_2020_2026/compare.py \
  --data-dir /path/to/flag-2020-2026 \
  --out-root /tmp/flag-baseline \
  --scan-start 2020-01-02 \
  --only open_baseline
```

预期全期：1,682 个交易日、151 笔平仓、398 笔成交、期末净值 346,816.98 元。

## 正式预热比较

必须用含 2019 行情的完整库重新扫描，不能复用旧 `scan.json`：

```sh
PYTHONPATH=. python tools/flag_2020_2026/compare.py \
  --data-dir /path/to/full-flag-library \
  --out-root /tmp/flag-compare-2019 \
  --rescan \
  --scan-start 2019-01-01 \
  --end 2026-12-10 \
  --only day_strict,day_strict_reduce,day_strict_up,day_strict_reduce_up,day_strict_code,day_strict_reduce_up_code,day_touch_reduce_up,day_strict_reduce_up_lower08
```

公平比较变体包括：严格穿价公平基准、仅第 30 日减半、仅收涨确认、两者同时的主候选、代码顺序对照、恰好触价敏感性、第一档涨幅 0.8 倍。`open_baseline` 只在原版复现中运行，不与预热扫描混在一起。

## 输出

每个变体目录包含 `daily_nav.csv`、`trades.csv`、`fills.csv`、`positions_daily.csv`、`candidate_diagnostics.csv`、`summary.json` 等。顶层包含 `comparison_summary.csv`、`comparison_summary.json`、`report.md` 和 `ranking_diagnostics.json`。

独立对账：

```sh
cp tools/flag_2020_2026/verify_exports.py /tmp/flag-compare-2019/day_strict_reduce_up/
ln -s /path/to/full-flag-library/market.sqlite /tmp/flag-compare-2019/day_strict_reduce_up/market.sqlite
cd /tmp/flag-compare-2019/day_strict_reduce_up
python verify_exports.py
```

对账会逐笔重算成交费用、逐日现金和净值、年度与全期收益/回撤、交易分配和持有期，并检查：

```text
初始资金 + 已实现盈亏 + 未实现盈亏 = 期末净值
```
