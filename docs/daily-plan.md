# 每日条件计划

`python main.py` 和 `python -m sequoia_x.planning generate` 使用同一入口。
收盘后导入经过核对的行情与账户快照，选择一个已启用的单策略版本，
先冻结计划，再输出报告；添加 `--notify` 才发送相同内容到 Bark。
计划不提交交易订单。

```sh
python main.py --study-id ma-baseline --date 2026-11-13 \
  --cutoff 2026-11-13T18:00:00+08:00 \
  --market /path/to/market.json --account /path/to/account.json \
  --registry /path/to/research.sqlite \
  --report /path/to/research-report.json --report-sha256 ORIGINAL_SHA256 \
  --store /path/to/daily-plans.sqlite
```

报告 SHA256 是 `record_report` 返回的原始文件摘要。文件读取、研究报告或账户输入
有问题时，失败原因也进入冻结结果。未提供输入的 `python main.py` 会明确显示
“无通过策略”和缺失输入的原因，不假定空仓或启用探索规则。

## 策略准入

完整 `BaselineReport` 必须与研究登记簿在计划截止时已经可知的最近历史模拟
`adopted` 结论、确认性最终测试、冻结协议及统计参数相符，且源码指纹仍与研究时
一致。合成样例、探索、不采用、证据不足或缺少完整报告均不能通过研究准入。
纸面交易、真实成交及截止后的结论不参与该准入或未通过原因。

当前支持 #14 已实现的 MA 或 flag 单策略版本，复用其信号、60 个市场交易日退出、
资金上限、名额及数值执行政策。计划不要求另行完成排序、入场优化或退出优化。
`symbol_order` 和 `seeded_shuffle` 仅为研究冻结的中性顺序，收益排序分数为 NA。
升级到最近独立通过的完整版本时重新提供相应报告，旧计划仍按原版本读取。

MA 和 flag 分别通过不能组合为共享资金策略。账户中存在其他策略版本的持仓或挂单时，
本次新计划暂停并列明原因；那些持仓仍完整展示，不把新版本的退出规则套给它们。
登记簿中可核对的原通过版本、数值执行契约及源码指纹一致时，仍按原版本管理存量
持仓退出，每条退出记录保留原协议和报告标识；无原通过契约时仅展示待核对状态。

## 用户选用的 FLAG 收盘反弹

`flag-rebound` 从 2026-12-01 起观察新信号。自 2026-12-07 收盘起，新买入使用
`flag-rebound-close-v2`，默认按高点分位分档卖出。已有的 `flag-rebound-close-v1`
持仓按原 60 日规则退出。计划保存 `operator_selected`、选用日期、内容指纹、
执行参数和工单来源。启动时可省略 `--report`、`--report-sha256` 和 `--registry`。
FLAG 使用独立账户和计划存档。 [#18](https://github.com/dinghtQAQ/Sequoia-X/issues/18) [#19](https://github.com/dinghtQAQ/Sequoia-X/issues/19)

同一入口还登记了一个只供明确选择的冻结候选。候选版本把全天严格止盈、
第 30 日弱势减半、确认日收盘必须高于前一日，以及 FLAG 十日整理宽度升序放在同一份
内容指纹中：

```text
flag-rebound-close-v2+flag_consolidation_10d_asc+day_strict+day30_reduce+up_close
```

该候选从 2026-12-11 起可以显式选择，但不会自动替换默认的 v1/v2 选择。日报用
`--operator-version` 点名版本，paper 在账户配置中写 `operator_version`。未写这个字段的
旧配置继续按原启用日期选择 v1/v2。

```sh
python main.py --study-id flag-rebound --date 2026-12-01 \
  --cutoff 2026-12-01T18:00:00+08:00 \
  --observation-start 2026-12-01 \
  --market /path/to/close-market.json --account /path/to/flag-close-account.json \
  --store /path/to/flag-rebound-plans.sqlite
```

候选版本的日报命令只需在原命令上增加明确版本：

```sh
python main.py --study-id flag-rebound --date 2026-12-11 \
  --cutoff 2026-12-11T18:00:00+08:00 \
  --operator-version 'flag-rebound-close-v2+flag_consolidation_10d_asc+day_strict+day30_reduce+up_close' \
  --market /path/to/close-market.json --account /path/to/candidate-close-account.json \
  --store /path/to/flag-candidate-plans.sqlite
```

手工账户的 `--observation-start` 填该账户首次观察的市场交易日。连续使用同一账户标识、
观察起始日和计划存档，程序会接续上一日冻结的待观察信号。选用日、账户启用日前的
行情只用于预热。行情覆盖至少最近 40 + 3 个市场交易日，另附下一市场交易日。每个
信号需要 40 根有效指标行情，遇停牌时可能要向前多取。计算高点分位还需要实际买入前
60 个市场交易日的原始日线和当时可核实的公司行动。计算持有期时仍需覆盖实际入场日。
证券池固定沿用 FLAG `min` 原费用案例的沪主板 `SSE_MAIN`，报告核对
`snapshot.manifest.universe_id` 与 `operator_reference.universe_id`。

FLAG 信号出来后，程序观察接下来的第 1 至第 3 个市场交易日。第一次原始收盘价达到
当日最低价的 102% 时，确认日期才占每日名额并预留资金。程序保留原 FLAG 信号日期和
标识，把确认收盘价向下取到分，冻结为 `strategy_buy_limit`，仅计划下一市场交易日开盘
的一次 DAY 买单。最终报单限价取策略上限和经核实涨停价的较小值。观察期间缺少行情、
数据迟到、遇已知除权除息或三日到期时，结束该信号的入场观察。确认日无法获配或次日
因涨停、越价或其他条件未成交的信号同样结束本次机会。

盘前用同一存档和同一信号行情、收盘账户运行上面的命令，把 `--cutoff` 改为下一市场
交易日上海时间 09:15 前，增加 `--submission-account` 并提供新核实的申报规则。
文本会显示反弹观察状态、确认日、买入价格上限、有效报单价、申报日和手数。
预算为 10 万元起始资金、每日 5 个入场名额、同时最多 5 仓、每证券最多净值 20%，
使用证券代码中性顺序。

新版持仓从实际买入后的下一交易日起尝试两档开盘限价卖出。第一档按 75% 分位和
买入价上浮 3% 取较高值，第二档按 95% 分位和买入价上浮 6% 取较高值，两档至少相差
一分。第 60 个市场交易日收盘后，未卖完的股数交给原退出规则。手工账户通过持仓的
`target_exit` 提供两档目标和未成交股数。缺少可核对目标时，计划列出原因并按原 60 日
规则处理。 [规则与历史回放](research-issue19-flag-quantile.md)

在 #18 的 FLAG `min` 原费用探索案例中，基础到反弹的成交次数为 35 → 32，扣费后净值
收益为 26.51% → 51.10%，最大回撤为 33.83% → 34.74%。收益增量的校正区间包含零，
历史结论仍为证据不足。 [买点重测](research-issue18-buy-points.md)

## 行情输入 `MarketSnapshot`

输入为 UTF-8 JSON，字段对应 `sequoia_x.planning.models.MarketSnapshot`：

```json
{
  "snapshot": {"manifest": {}, "calendar": [], "bars": [], "states": [], "actions": []},
  "as_of": "2026-11-13T17:30:00+08:00",
  "sync_failures": [],
  "next_session_rules": [],
  "rules_source": null
}
```

`snapshot` 的结构与覆盖约定见 [研究数据契约](research-dataset.md)。上例仅展示外壳，
须替换为完整、可审计的 `DatasetSnapshot`。`as_of` 显式声明整个输入的可知截止时间，
必须在信号日上海时间 15:00 后、计划截止前；manifest 的 `end/as_of` 必须为信号日。
完整市场日历须包含下一交易日，并覆盖持仓入场日。仅采用该交易日的有效原始收盘价，
信号复用已验证的指标口径，MA 要求 21 根、flag 要求 40 根有效预热行情。

必须明确申报同步失败的证券。覆盖、原始价格、状态、公司行动、预热、时效或账户
校验失败时，保留全量筛选记录及拒绝理由，暂停新条件单。停牌、零量或未形成信号
不冒充当日候选；休市日不按缓存末行制造信号。

`next_session_rules` 使用 `SecurityState` 结构，`effective_date` 为下一市场交易日，
`available_on` 不晚于规则的采集日。来源写入 `rules_source`，采集时间写入可选
`rules_as_of`，省略时沿用 `MarketSnapshot.as_of`。规则采集时间不能晚于计划截止。
只支持既有研究执行模型核实的沪主板 `SSE_MAIN`、100 股单位和精确到分的有界限价。

## 收盘预留与申报前核算

收盘按冻结的中性顺序和每日名额保留候选。每只保留由该时点净值算出的策略预算上限
`cash_budget` 和请求数量。账户现金按顺序预留，记录为 `close_reserved_cash`。预留不足
或为零的候选仍可参与下一步核算。

申报前按已有持仓、有效买单、限价、整手单位及费用一次确定整批。`submission_reserved_cash`
是实际申报所需的冻结金额。只有能申报的新证券占用本批的名额，已持有和已有挂买的证券
继续占用名额。前序候选无法申报或用不完自己的预留，余额可供后序候选使用。
同批卖款、日末股息、成交价低于限价带来的资金释放及成交后的名额，用于后续批次。

收盘时规则尚未核实的候选以及受其资金和名额影响的后序候选显示“待核实”，可申报数量为 0。
补齐规则后，沿用信号日的行情和收盘账户，并更新规则和申报前账户，另存一份修订。仍缺规则的
候选不进入该批申报，后序候选可以使用释放的余额与名额。示例中的截止时间早于上交所 09:15
开盘集合竞价，详见[上交所交易规则第 2.4.2 条](https://www.sse.com.cn/lawandrules/sselawsrules2025/stocks/exchange/c/c_20260424_10816482.shtml)。

```sh
python main.py --study-id ma-baseline --date 2026-11-13 \
  --cutoff 2026-11-16T09:00:00+08:00 \
  --market /path/to/market-with-verified-rules.json --account /path/to/close-account.json \
  --submission-account /path/to/pre-open-account.json \
  --registry /path/to/research.sqlite \
  --report /path/to/research-report.json --report-sha256 ORIGINAL_SHA256 \
  --store /path/to/daily-plans.sqlite --revision-reason '申报前核对'
```

申报前快照须属于同一账户，在下一交易日集合竞价前采集。可用现金按该批申报前的已知余额
导入，扣除已有买单冻结，不计当日派息或本批卖款。次日除权除息时，用收盘持仓、已核实的
公司行动和申报前股数核对持仓市值。次日补齐的公司行动也应在 `rules_as_of` 时已知。
信号行情仍截止到当日收盘。研究通过版本的买入限价用已核实申报日涨停价，
FLAG 收盘反弹服从其报单上限，卖出限价用申报日跌停价。
`actual_fill_price` 保持 null。

## 账户输入 `AccountSnapshot`

必须提供明确的完整当前快照，包括空持仓和空订单。`available_cash` 是扣除已有挂单
冻结后的可用现金，`nav` 是同一时点的账户净值，单位为人民币元；数量单位为股。
`evidence_kind` 可为手工导入 `manual`、纸面交易 `paper_trading` 或真实账户 `real_fills`，
这一来源标记不改变研究证据，也不声称真实盈利。

```json
{
  "account_id": "explicit-account-id",
  "source": "broker-export-or-manual-snapshot-version",
  "evidence_kind": "manual",
  "as_of": "2026-11-13T17:30:00+08:00",
  "complete": true,
  "available_cash": 100000,
  "nav": 100000,
  "positions": [],
  "orders": []
}
```

持仓字段：`position_id/symbol/strategy_version/signal_id/signal_date/acquired_on/quantity/available_quantity`。
选用 FLAG 目标退出时可附 `target_exit`：`lower`/`upper` 两档各含目标价和剩余股数，
无法计算时只写 `fallback_reason`。日报据此为仍有未卖余量的档生成稳定的
`position-target:<lower|upper>:<position_id>` 计划项；盘前只申报下一交易日开盘限价
`max(目标价, 跌停价)`，目标价高于涨停价则不申报。下档先报，档位余量按原信号与
总可卖数量扣除既有挂单。余量不足一手时不申报，除非该档正好清掉整仓。
没有 `target_tier` 的旧卖单视为覆盖该信号的全部剩余数量，不另报目标卖单。
保留实际入场日，按市场日历计数，停牌也计入持有期；第 60 日收盘后产生下一交易日
退出条件，受阻保留待退出状态并逐日核对。已有退出挂单仅跟踪，不重复产生卖单。

订单字段：`order_id/symbol/strategy_version/signal_id/signal_date/side/valid_on/quantity/status`，
目标卖单另可带 `target_tier`（`lower/upper`）。
`side` 为 `buy/sell`，`status` 为 `pending/cancelled/filled/expired`；过期 DAY 挂单
保留为失效记录。研究的 `ignore_while_open` 政策同时检查持仓和有效买单，相同
`signal_id` 不重复计划；证券名额和资金由同一账户分配，不预用明日卖出释放的名额。
有效买单还须提供明确的 `cash_budget`（含费用的原分配预算），缺失时暂停新计划。
允许 `independent_signal_lots` 的通过版本在申报核算时也从单证券仓位上限扣除已有市值
和有效买单预算。退出按证券、原信号及挂单覆盖数量核对，只计划尚未覆盖的可卖余量。

## 冻结、报告和通知

四种主要状态分别是 `ready`、`no_candidates`、`data_unavailable`、
`no_approved_strategy`。最后三者均有可见报告，也可以显式选择 Bark 通知。
候选、待触发、持仓、待退出及已失效分开记录；全量筛选拒绝记录可从 JSON 或文本读取。

```sh
python -m sequoia_x.planning show sha256:PLAN_ID --store /path/to/daily-plans.sqlite
python -m sequoia_x.planning history --study-id ma-baseline --date 2026-11-13 \
  --store /path/to/daily-plans.sqlite --json
```

完全相同输入得到相同计划内容标识，追加保存幂等；改动行情、账户、通过版本或
`--revision-reason` 会生成可追踪修订，保留同日父版本。SQLite 事务串行追加，读取时
核验完整哈希链及内容指纹，历史计划不会因后来的报告日期或行情变化而重新计算。
请保留原始行情文件和报告，使用内容指纹核对来源。

`--notify` 需要现有 Bark 环境配置。通知失败不撤销已冻结计划，命令以非零退出并保留
可重读的计划标识。自动化调度可使用上述完整命令；日期和截止应来自当天快照，
周末或节假日仍以显式市场日历校验。旧 `--backfill` 继续提供历史回填，其后复权缓存
不具备日常计划所需的原始价格和完整状态资格，不能直接作为计划输入。

[逐日纸面交易](paper-trading.md)使用同一计划入口和冻结存档，从独立账本提供账户快照。
