# 每日条件计划

`python main.py` 和 `python -m sequoia_x.planning generate` 使用同一入口。
收盘后导入经过核对的行情与账户快照，选择一个研究已采用的完整单策略版本，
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

完整 `BaselineReport` 必须与研究登记簿最近的历史模拟 `adopted` 结论、确认性最终
测试、冻结协议及统计参数相符，且源码指纹仍与研究时一致。结论必须在计划截止时
已经可知。合成样例、探索、不采用、证据不足或缺少完整报告均不能启用策略。

当前支持 #14 已实现的 MA 或 flag 单策略版本，复用其信号、60 个市场交易日退出、
资金上限、名额及数值执行政策。计划不要求另行完成排序、入场优化或退出优化。
`symbol_order` 和 `seeded_shuffle` 仅为研究冻结的中性顺序，收益排序分数为 NA。
升级到最近独立通过的完整版本时重新提供相应报告，旧计划仍按原版本读取。

MA 和 flag 分别通过不能组合为共享资金策略。账户中存在其他策略版本的持仓或挂单时，
本次新计划暂停并列明原因；那些持仓仍完整展示，不把新版本的退出规则套给它们。
登记簿中可核对的原通过版本、数值执行契约及源码指纹一致时，仍按原版本管理存量
持仓退出，每条退出记录保留原协议和报告标识；无原通过契约时仅展示待核对状态。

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

`next_session_rules` 使用 `SecurityState` 结构，但 `effective_date` 是明确的下一市场
交易日、`available_on` 不晚于信号日，来源写入 `rules_source`。规则必须在整个
`MarketSnapshot.as_of` 时点已知，不能导入次日成交行情后倒填。只支持既有研究执行模型
已核实的普通沪主板 `SSE_MAIN`、100 股单位和精确到分的有界限价。

若尚无已核实的次日规则，保留“候选（条件待核实）”：价格区间、限价为 null，
可申报数量为 0，补齐条件后另存修订。不能用今日涨跌停价、复权收盘价或事后开盘价
推算明日具体申报价。买入限价是已核实申报日涨停价，卖出限价是该日跌停价；
同一数值执行模型按限价和费用核定可申报数量，不能预花同批卖款或日末股息。
计划中的价格全是条件，`actual_fill_price` 始终为 null。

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
保留实际入场日，按市场日历计数，停牌也计入持有期；第 60 日收盘后产生下一交易日
退出条件，受阻保留待退出状态并逐日核对。已有退出挂单仅跟踪，不重复产生卖单。

订单字段：`order_id/symbol/strategy_version/signal_id/signal_date/side/valid_on/quantity/status`。
`side` 为 `buy/sell`，`status` 为 `pending/cancelled/filled/expired`；过期 DAY 挂单
保留为失效记录。研究的 `ignore_while_open` 政策同时检查持仓和有效买单，相同
`signal_id` 不重复计划；证券名额和资金由同一账户分配，不预用明日卖出释放的名额。
有效买单还须提供明确的 `cash_budget`（含费用的原分配预算），缺失时暂停新计划。
允许 `independent_signal_lots` 的通过版本也会从单证券仓位上限扣除已有市值和有效
买单预算；退出按证券、原信号及挂单覆盖数量核对，只计划尚未覆盖的可卖余量。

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
