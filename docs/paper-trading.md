# 逐日纸面交易

纸面账户用已启用的单策略和每日计划模拟执行。账本单独存储现金、模拟委托和成交、
持仓、应收及净值。成交复用研究的原始价格、交易日历、T+1、限价、数量、按日费用、
滑点与日成交量上界。日线无法观测开盘排队和实际可成交量。结果标记为
`paper_trading`，历史对照标记为 `historical_simulation`。

## 启动与逐日运行

准备账户配置 JSON。首日和复核日期按上海时间填写，复核列表及事件和样本收集门槛
在账户启动时冻结。以下日期仅用于展示格式。收集门槛应由观察需要确定，未指定时
成熟信号日的收集门槛视为未定。实际运行使用 `prospective`。

```json
{
  "account_id": "forward-ma",
  "study_id": "ma-baseline",
  "first_session": "2031-01-06",
  "initial_cash": "100000.00",
  "input_kind": "prospective",
  "review_dates": ["2031-05-06", "2031-08-06"],
  "required_events": ["mature_trade", "partial_fill", "unfilled_order", "blocked_exit"],
  "minimum_mature_signal_dates": null
}
```

```sh
python -m sequoia_x.paper init /path/to/paper-account.json
```

研究通过版本在首日收盘后提供 [每日计划的行情输入](daily-plan.md#行情输入-marketsnapshot)、
研究登记簿和已采用报告。纸面账户以自身现金和持仓生成 `AccountSnapshot`。
报告文件须提供登记时的原始 SHA256。首个合格计划要求初始现金与通过版本一致，
观察从冻结研究数据截止之后开始。当前可见研究登记簿缺少已采用报告时，日结
记录无通过策略，次晨保持暂停。

```sh
python -m sequoia_x.paper close --market /path/to/close-market.json \
  --registry /path/to/research.sqlite \
  --report /path/to/approved-report.json --report-sha256 ORIGINAL_SHA256
```

下一市场交易日上海时间 09:15 前登记申报。保留收盘时的行情、候选、顺序、触发、
请求和收盘预留，只补齐盘前可知但收盘时尚未确认的申报规则、公司行动和盘前账户。
实际盘前输入若与收盘已确认的限价、每手数量或证券状态冲突，登记告警并暂停该批申报，
原收盘计划留作核对依据。提交事件保留实际登记时间、收盘计划及申报修订标识。批次先
持久保存，再于截止前确认已落库。未确认的草案即使重启也保持原内容，过了截止会记录
缺失申报。个别证券缺少规则时，暂停该证券并报告执行覆盖缺口，其余已核实的申报条件
继续按冻结计划结算。

```sh
python -m sequoia_x.paper submit --market /path/to/pre-open-market.json \
  --registry /path/to/research.sqlite \
  --report /path/to/approved-report.json --report-sha256 ORIGINAL_SHA256
```

当日收盘再次执行 `close`，使用当日完整行情核对已登记批次，再冻结下一日计划。
先确认存量公司行动、买单限价冻结和卖单费用预算，之后才模拟撮合。买单当日有效，
未成交余量到期。卖出从实际入场第 60 个市场交易日收盘后的下一会话开始，停牌、
跌停或容量不足后的剩余持仓由后续计划继续管理。同批卖款和当日收盘到账的股息
留给后续批次。费用、现金流水、每批股数与估值共同对账。若持仓只能沿用旧价，或
没有可核对的估值，日结保留估值告警并标记暂停。已登记且能用实际输入核对的订单仍按
冻结条件结算。报告从已验证执行日中扣除此类日期。

默认纸面账本、计划存档依次为 `data/paper-trading.sqlite` 和 `data/paper-plans.sqlite`。
用 `--paper-store` 和 `--plan-store` 指定位置，纸面账本须使用独立数据库。读取时会
核对流水顺序和账本末尾。打开旧版单表账本时，程序校验流水后登记末尾摘要。
保留原始输入、已采用报告、
研究登记簿及两份 SQLite，便于按 `plan_id` 与输入摘要核对。计划内容可用
`sequoia_x.planning show` 查看。已有研究执行指纹变化时，恢复原契约后才能继续核对
这一账户。采用新版后，旧账户只按仍可核对的原通过契约处理存量退出，新版测量
使用独立账户。新版在盘前到来时，原收盘候选与触发留在存档中，旧买单停止申报。

## FLAG 收盘反弹的独立账户

为 FLAG 用户选用版本使用独立账户配置。将示例中的 `account_id` 改为独立标识，
`study_id` 填 `flag-rebound`，`initial_cash` 填 `100000.00`，`first_session` 填实际准备
开始观察的市场交易日，最早为 2026-12-01。复核日期须晚于首日。历史行情保留至少
40 + 3 个市场交易日和下一市场交易日。新版目标计算还需要实际买入前 60 个市场
交易日的原始日线和当时可核实的公司行动。供应与每日计划相同的沪主板证券池及核实状态。
首次收盘和日后续跑均使用该账户的实际观察起点。 [FLAG 每日计划](daily-plan.md#用户选用的-flag-收盘反弹)

```sh
python -m sequoia_x.paper --paper-store /path/to/flag-rebound-paper.sqlite \
  init /path/to/flag-rebound-account.json
python -m sequoia_x.paper --paper-store /path/to/flag-rebound-paper.sqlite \
  close --market /path/to/close-market.json --plan-store /path/to/flag-rebound-paper-plans.sqlite
python -m sequoia_x.paper --paper-store /path/to/flag-rebound-paper.sqlite \
  submit --market /path/to/pre-open-market.json --plan-store /path/to/flag-rebound-paper-plans.sqlite
python -m sequoia_x.paper --paper-store /path/to/flag-rebound-paper.sqlite report
```

收盘冻结和次日上海时间 09:15 前的申报核对沿用同一流程，可省略研究登记簿和研究报告。
只有及时冻结的信号才能接续观察，等待确认期间没有买单和资金预留。确认后按上一收盘
冻结的策略上限和盘前核实的报单规则模拟一次，未成交或部分成交的余量到期。行情缺失
时记下告警或执行覆盖缺口。`PaperDay` 和纸面报告保存 `operator_reference`，申报历史用
`operator_reference_id` 对应其中的策略指纹。历史报告对照和偏差只用于有有效历史报告的
账户，FLAG 用户选用账户的 `historical_reference` 和 `deviation` 均为空。

自 2026-12-07 收盘起，新买单使用高点分位退出的 `flag-rebound-close-v2`。纸面账户
按实际模拟买价和成交股数冻结两档，从下一市场交易日开盘尝试卖出。模拟用开盘价扣除
滑点核对限价，两档共享同一证券的成交量上限。未成交余量下一交易日重新核对申报。
第 60 个市场交易日收盘后，剩余股数按原规则退出。已有 v1 持仓沿用原退出，原账本和
计划存档可继续使用。 [规则与历史回放](research-issue19-flag-quantile.md)

要观察明确选择的冻结候选，在独立账户配置中增加：

```json
{
  "operator_version": "flag-rebound-close-v2+flag_consolidation_10d_asc+day_strict+day30_reduce+up_close",
  "opening_fill_basis": "open_known"
}
```

这项选择把全天严格止盈、第 30 日弱势减半、确认日严格收涨和十日整理宽度升序
一起冻结，并把纸面开盘成交固定为当时已知开盘价的 `open_known`。旧配置未写
`opening_fill_basis` 时仍使用原来的 `daily_range`，冻结 JSON 也不会多出该字段。
候选自 2026-12-11 起可启用，但不会自动替换旧账户。原有配置不写
`operator_version` 时仍按 v1/v2 的日期规则运行。候选账户应从自己的
`first_session` 重新开始观察，不要改写已冻结的旧账户配置。

## 暂停、重跑与人工干预

`close` 和 `submit` 的返回为 JSON。退出码 `2` 表示账本已记录暂停或告警，
`1` 表示操作错误。自动运行可据此触发值班处理。相同输入的并发重跑返回同一会话
记录。计划发布中断时，用原输入重跑；在账本已持久登记的观察和计划内容保持固定。
错误行情或结算失败时可在输入核实后重跑，已登记申报保持固定。错过收盘采集时
可用 `close --session YYYY-MM-DD` 按顺序补核对原会话行情。迟到观察会留痕，
当天的历史计划和申报不会补发。

```sh
python -m sequoia_x.paper cancel ORDER_ID --actor OPERATOR --reason '撤单原因'
python -m sequoia_x.paper exclude YYYY-MM-DD --input-id sha256:INPUT_ID \
  --actor OPERATOR --reason '收盘核实的偏离原因'
python -m sequoia_x.paper history
```

人工撤单限于已登记且尚未到集合竞价的订单。实际市场规则或公司行动与事前申报
冲突时，先暂停并核实输入。确认无法按冻结规则模拟时，`exclude` 可绑定收盘告警和
其输入指纹，将整批记为执行缺口。随后用该份已核实的行情再次 `close`，核对持仓、
应收和净值并接续下一会话。整批排除留有原订单、告警及操作人，并纳入样本覆盖报告。

## 报告与证据

```sh
python -m sequoia_x.paper report
python -m sequoia_x.paper review
```

日常报告包含成熟的已平仓批次净胜率、净期望、净值收益、费用、未平仓及受限退出
暴露，以及待结算、错过申报、迟到、暂停、执行缺口和时效。未平仓和未到 60 个市场
交易日的批次不进入平仓指标。历史对照固定到报告、策略、协议、最终窗口、
费用与执行模型；两个窗口的报告差值用于定位偏差。同日成熟批次按信号日显示覆盖，
事件覆盖和成熟信号日最低计数分别展示。有效样本需另经依赖和功效分析，当前状态为
`not_established`，整体观察门槛尚未达成。历史执行覆盖缺口
保留在报告中，后续恢复不会移除。

仅在已冻结的复核日期收盘后登记一次当时可知的报告。缺数据的复核照实登记，
并保留错过的复核日期。日常输出为描述性诊断；当前账本的收益或过拟合结论保持
`insufficient_evidence`。60 个会话、到达复核日期或达到事件收集门槛，均不足以
支持采用增强策略的判断。

`python -m pytest -q tests/test_paper.py` 覆盖公开入口与受控样例。
64 个会话的样例包含部分买入、涨停未成交、T+1、满期后跌停、部分卖出和最终平仓。
同一冻结成本及分配规则下，纸面和独立研究重放逐日净值一致。样例从 100,000 元
开始，期末 100,172 元，费用 3 元，只有一个完成的信号批次。样例标记为
`synthetic_fixture`，仅验证机制。
