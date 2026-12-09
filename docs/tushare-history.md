# TuShare Pro 历史数据下载

从仓库根目录运行。下载器使用 Python 3.10 及以上版本的标准库，以 HTTPS 调用 TuShare Pro。以下命令用 zsh 隐藏 token 输入。

```zsh
read -rs 'TUSHARE_TOKEN?TuShare token: '
printf '\n'
export TUSHARE_TOKEN

python3 tools/tushare_history.py --out "$HOME/tushare-history" \
  --start 2020-01-01 --end 2026-12-08 --probe
```

`--probe` 抽查区间首尾交易日的六种每日接口，按证券代码后缀统计，并抽查两端各一个附近退市代码的日线和分红。样本不足时输出 `no_sample`。用近端 `daily` 有返回行的日期作为下载截止日。北京时区当天 21:30 之前，下载器最多接受到昨天。下面的截止日与上面的探测示例对应，按实际探测结果填写。

```zsh
python3 tools/tushare_history.py --out "$HOME/tushare-history" \
  --start 2020-01-01 --end 2026-12-08

python3 tools/tushare_history.py --out "$HOME/tushare-history" --coverage
python3 tools/tushare_history.py --out "$HOME/tushare-history" --probe --coverage
```

采样写入 `tushare_probe.sqlite`，下载写入 `tushare_history.sqlite`。同一条命令可以续跑。工具按请求提交数据，跳过已保存的响应，重试失败的请求。`--apis daily,adj_factor` 等参数可限制接口范围，依赖的查询仍会执行。默认两次 HTTP 调用至少间隔 1.25 秒，网络和限流错误最多重试三次，权限错误立即停止。要获取源站更新后的数据库快照，请使用新的输出目录。

## 接口和口径

| 接口 | 查询范围 | 官方单次行数上限 |
| --- | --- | ---: |
| `trade_cal` | `SSE` 和 `SZSE` 分别按日期段，逐日核对。北交所参照沪深日历。 | 未列 |
| `stock_basic` | 沪深京各自查询上市、暂停上市和退市状态，保留上市和退市日期。 | 6,000 |
| `bse_mapping` | 旧代码、新代码和原始上市日期。 | 1,000 |
| `bak_basic` | 按交易日请求历史股票名单，官方标注从 2016 年开始。 | 7,000 |
| `daily` | 按交易日请求未复权日线。源端停牌期间可无日线。 | 6,000 |
| `adj_factor` | 按交易日请求复权因子原值。 | 未列 |
| `suspend_d` | 按交易日请求停复牌记录，空结果可表示当日没有事件。 | 5,000 |
| `stock_st` | 按交易日请求历史 ST 名单，保留类别字段和空值。 | 1,000 |
| `stk_limit` | 按交易日请求，源端全市场包含 A/B 股和基金。 | 5,800 |
| `dividend` | 按 `ts_code` 请求。接口没有日期区间参数，保留选中代码返回的全期记录。 | 2,000 |

这些接口的说明未列出分页参数。命中已知上限时，数据库把原始响应标为 `at_limit`。`stk_limit` 会用股票基础表、北交所代码映射、当日历史名单和已下载的当日日线补查未返回的已知候选股票。原始市场响应和补查响应分开存储。补查范围以这些已知代码为准。其他触顶请求和触顶的单代码补查会报错退出。TuShare 没公布上限的接口没有硬编码官方上限，日历逐日查漏，复权因子可与同日已下载日线核对。

## 查看覆盖

`--coverage` 离线显示每个接口的请求状态和缺口数量。`complete` 指一次请求成功且低于已知上限，`empty` 指成功但返回零行，`failed` 指请求失败。`at_limit` 行属于可能截断的响应。`gaps` 记录目前能核对出的缺口及部分样例代码。`rows.row_json` 保留源端字段和值，包括空值与重复行，`rows.row_number` 保留原请求顺序。

```zsh
sqlite3 "$HOME/tushare-history/tushare_history.sqlite" '
  SELECT api_name, status, params_json, rows, detail
  FROM requests WHERE status IN ("at_limit", "failed", "empty")
  ORDER BY api_name, params_json LIMIT 40;
  SELECT api_name, kind, params_json, count, detail
  FROM gaps ORDER BY api_name, kind, params_json LIMIT 40;
'
```

可用 `bak_basic` 和 `daily` 的相互缺失项核对股票覆盖。默认下载也记录历史名单中未被 `stock_basic` 的上市退市日期范围或北交所映射解释的代码。名单有股票而日线无记录也可能是停牌。`stock_st` 缺日或空值不能用于判定非 ST。北交所旧代码、新代码、换码生效日以及沪深京各接口的历史退市覆盖仍需验收。数据库保留映射原值，不会改写行情代码或推定历史上市状态。

现在下载的复权因子不能直接当作当时可知的后复权行情。分红记录中的公开字段也不能单独证明公告的可知时间、特定持有期的税款、现金或股票实际到账时间，或配股。涨跌停空值保留原状。这份下载是源数据采集，无法据此认定数据达到研究的 `qualified` 标准。积分权限决定接口访问，复用与分发仍受数据授权条款约束。

官方文档见 [HTTP 接口](https://tushare.pro/document/1?doc_id=130)、[积分与调用频次](https://tushare.pro/document/1?doc_id=290)、[交易日历](https://tushare.pro/document/2?doc_id=26)、[股票基础](https://tushare.pro/document/2?doc_id=25)、[北交所代码映射](https://tushare.pro/document/2?doc_id=375)、[历史名单](https://tushare.pro/document/2?doc_id=262)、[日线](https://tushare.pro/document/2?doc_id=27)、[复权因子](https://tushare.pro/document/2?doc_id=28)、[停复牌](https://tushare.pro/document/2?doc_id=214)、[ST 名单](https://tushare.pro/document/2?doc_id=397)、[涨跌停价格](https://tushare.pro/document/2?doc_id=183)和[分红送股](https://tushare.pro/document/2?doc_id=103)。
