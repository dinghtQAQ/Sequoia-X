# Issue #19：卖出规则的净增益研究（计划修订 1）

## 结论

**仍不采用 `fixed_40` 或 `close_stop_8pct`，生产继续使用原策略的 60 日退出。**

本次已经修掉三个审查阻塞：生产指纹回归、送转/分红造成的假止损、复现身份受输出路径和当前钟表影响。修正后重新跑完 16 组比较，结论仍是 `evidence insufficient`：FLAG `fixed_40` 的收益点估计为正，但最大回撤只从基线约 **33.83% 下降到 23.00%**，仍高于 20% 门槛；年化增量校正下界、胜率下界和胜率差下界都没有通过。MA 上两个候选的收益差仍为负，`close_stop_8pct` 在两个策略上都没有净增益。FLAG 的正增量还受到已知 603826 缺口的污染，不能作为采用证据。

本次只有历史模拟，没有纸面交易、没有真实成交、没有连接券商或提交委托。`adoption_recorded=false`，生产计划、纸面入口、原 60 日退出和已启用的 FLAG 反弹入场规则都没有被替换。

## 计划修订和证据链

计划在观察候选结果之前冻结；发现缺陷后没有改 40 日、8%、样本窗口、成本或采用门槛，而是先提交计划修订，再重跑修正结果。

| 项目 | 值 |
|---|---|
| 初版冻结计划 | `examples/research_issue19_exits.json`，`c31e2c5e04dd798df08fff45482f3838f7b0ef30c7d34540a2b9707c72243177`，提交 `fa1fb60` |
| 初版计划冻结时间 | `2026-12-05T13:04:15Z` |
| 初版缺陷结果摘要 | `/private/tmp/sequoia-issue19-exits-20261205-r5/summary.json`，`d85d88bedf5d3a2eb7d093a89e7546e0094694cfb7407cc635cd58accb426f1d` |
| 初版紧凑结果 | 旧 `docs/research-issue19-exits-results.json`，`ea97cf77b538f5d4e440a915ef86c01658b715b7811df0febe5c59ccc9f2c22e` |
| 初版结果提交 | `a161610b9b0fad3f1a47f6b15132c036efe5c4e6` |
| 计划修订 | `examples/research_issue19_exits_revision1.json`，`fd750faa50ddd9b5b1e586fb35a5ca90349b2b36ba5bbb02d8e1699aea80b244`，提交 `f99e4d2` |
| 修正后复跑代码 SHA | `8bc04f65203f7eaf52316dfa37e0b442fbdb3ed2`（在 `458007d` 基础上只修 Pyright 类型契约和测试构造） |
| 复跑日期 | `2026-12-05` |

修订文件记录了初版计划、初版结果证据、初版提交和五类缺陷；完整旧报告仍在 Git 历史里。初版结果只作为“带缺陷的探索性历史模拟”保留，不作为采用证据。

冻结项没有变化：40 个完整交易日、8% 收盘止损、2025-01-01 至 2026-11-06 的 446 个交易日、原始/双倍成本、16 个比较成员、24 个账户，以及年化增量下界、胜率下界、胜率差下界、20% 回撤、100% 敞口和联合功效门槛。

## 阻塞一：生产指纹恢复和旧产物兼容

### 恢复基线字节

`portfolio.py`、`protocol.py` 和没有必要的 `entry_portfolio.py` 已恢复为 `e78d78c` 的基线字节；`git diff --quiet e78d78c -- <这三个文件>` 返回 0。

| 文件 | `e78d78c` Git blob | 当前文件 SHA-256 |
|---|---|---|
| `sequoia_x/research/portfolio.py` | `7ff7fc96b9d9d9200d38acd4ae765018b8c1b250` | `548d0d438b793de2fa9cf3948978f46478ddeaa570f20ce0861ae098fa6353d3` |
| `sequoia_x/research/protocol.py` | `bf3a5cdaa9de1061947a79045d1e9ccc96491b7d` | `11f3cbe0b8bd67d30cb7bdc3eed96a9dc9c4f8cdde388e6e05d1b4380dc472e9` |
| `sequoia_x/research/entry_portfolio.py` | `f60aa9563e3a832e7a6512722a4a591ef6a85205` | `964753361a6142b90cf930ee377cfbe704ad1f9208e29beb7782ce28be40e170` |

当前 `implementation_fingerprint()` 为 `ca844f1f7c74d85303e77b9024af4e8600b8b3977f4d0e7ae2b19a6cfccff731`，与 `e78d78c` 的生产指纹一致。没有降低 `planning/approval.py`、`paper/account.py` 或任何生产指纹校验。

退出规则的身份改为研究专用 `ExitRuleBinding` sidecar：它绑定冻结 `protocol_id` 和 `ExitRule.policy_id`，`run_exit_portfolio()` 必须显式接收它。`TradingPolicy` 没有新增字段，现有报告、协议和纸面账户的序列化契约没有变化。卖出委托、撮合、现金冻结和公司行动处理继续复用共享账户引擎，没有第二套账本；`exit_portfolio.py` 只负责决定何时生成卖单。

### 旧版本产物实际继续运行

为了证明不是“只检查 import”或“把旧产物重建为当前指纹”，实际用了两个不同的 Python 进程：

1. 从 `git archive e78d78c` 导出旧源码到 `/private/tmp/sequoia-issue19-old-e78d78c`，在旧源码进程里用 `tests/test_planning.py::approved_example.__wrapped__` 和 `tests/test_paper.py::ready_run` 生成旧采用报告、旧计划库和纸面首日。
2. 在修正后源码的另一个进程里，加载同一批旧产物，继续纸面提交、次日收盘和下一日计划生成。

旧进程输出：

```text
source_commit: e78d78c
implementation_fingerprint: ca844f1f7c74d85303e77b9024af4e8600b8b3977f4d0e7ae2b19a6cfccff731
report_implementation_fingerprint: ca844f1f7c74d85303e77b9024af4e8600b8b3977f4d0e7ae2b19a6cfccff731
paper_events: PaperStarted, PaperCloseDraft, PaperDay
plans: 1
```

旧产物和当前进程结果：

| 项目 | 值 |
|---|---|
| 旧 `report.json` SHA-256 | `b03bd843210c1b67540a74da8992b12c4c80db35f6ab10cba96ecdfb733f9f36` |
| 旧 `paper.sqlite` SHA-256 | `dbaeee1cc30e76193f8aa715b9cbfdce223f983cba66e75352768f8c01a49b28` |
| 旧 `registry.sqlite` SHA-256 | `55846314479f4e4ac7135eb05c9587fdec59b12573479f36aaadda4c0fffe120` |
| 旧 `plans.sqlite` SHA-256 | `15c130396eb8cc7462c1934b45dafaf7769ba3be2d4ca336f54ae77044b58026` |
| 旧报告指纹是否等于当前指纹 | 是 |
| 修正后加载旧报告后 `paper.submit()` | `submission`，2 个订单 |
| 次日 `paper.close()` | `day`，NAV `100674.90`，现金 `48994.90`，2 个持仓 |
| 下一日 `generate_plan()` | `ready`，6 个 plan items |

完整兼容证据在 `/private/tmp/sequoia-issue19-compat/compat-evidence.json`，SHA-256 `2b67cd2e826b4bff80f13d609b851a37e53482ba6243c24215ee8ea00f9e0e82`；旧产物目录为 `/private/tmp/sequoia-issue19-compat/old-artifacts-final`。这证明旧批准报告和旧纸面账户在修正后代码下实际通过指纹核查，并继续生成了每日计划和纸面追加。

实际使用的两进程命令：

```sh
PY="$HOME/.local/share/uv/python/cpython-3.13.18-macos-aarch64-none/bin/python3.13"
mkdir -p /private/tmp/sequoia-issue19-old-e78d78c
git archive e78d78c | tar -x -C /private/tmp/sequoia-issue19-old-e78d78c

PYTHONPATH=/private/tmp/sequoia-issue19-old-e78d78c:/Volumes/samsung980/Sequoia-X/.venv/lib/python3.13/site-packages:/private/tmp/sequoia-uv-cache/archive-v0/k_eqdRdXIPBtlKLy \
  "$PY" /private/tmp/sequoia-issue19-compat/old_generate.py \
  /private/tmp/sequoia-issue19-old-e78d78c \
  /private/tmp/sequoia-issue19-compat/old-artifacts-final

PYTHONPATH=/Users/lihao/.t3/worktrees/Sequoia-X/t3-da81975b-1507c3183d29b866:/Volumes/samsung980/Sequoia-X/.venv/lib/python3.13/site-packages:/private/tmp/sequoia-uv-cache/archive-v0/k_eqdRdXIPBtlKLy \
  "$PY" /private/tmp/sequoia-issue19-compat/new_load.py \
  /Users/lihao/.t3/worktrees/Sequoia-X/t3-da81975b-1507c3183d29b866 \
  /private/tmp/sequoia-issue19-compat/old-artifacts-final
```

`old_generate.py` 和 `new_load.py` 在 `/private/tmp/sequoia-issue19-compat`，不进入仓库；它们只用于这次旧产物兼容复跑。

## 阻塞二：假止损和公司行动

### 603067 和 605117

初版把“送转后的收盘价”直接和“送转前的买入价”比较，导致价格口径不一致。修正后的止损参考不是原始报价，而是经济参考值：

- 用实际买入成交价乘实际买入数量作为成本；
- 减去当时已知且已生效的每股现金分红（快照中是税后实收，税另列）；
- 按送转倍数换算到当前股数；
- 用同一价格口径和当前收盘价比较。

603067 的实际修正：

| 项目 | 数值 |
|---|---|
| 实际买入成交价 | `21.58` |
| 买入数量 | `800` 股 |
| 1.4 倍送转后数量 | `1120` 股 |
| 现金分红（实收） | `136.80` 元 |
| 经济参考价 | `15.292142857142856` |
| 8% 止损阈值 | `14.068771428571427` |
| 2025-07-14 收盘 | `14.86`，高于修正阈值，不再假触发 |
| 2025-07-15 收盘 | `14.03`，低于修正阈值，触发止损 |
| 实际成交 | `2025-07-16`，`14.02`，`1120` 股 |
| 参考到实际成交价差 | `-8.3189%` |

605117 同类修正：

| 项目 | 数值 |
|---|---|
| 实际买入成交价 | `125.07` |
| 买入数量 | `100` 股 |
| 1.4 倍送转后数量 | `140` 股 |
| 现金分红（实收） | `162.00` 元 |
| 经济参考价 | `88.17857142857143` |
| 8% 止损阈值 | `81.12428571428572` |
| 2026-07-06 收盘 | `96.12`，高于修正阈值，不再假触发 |
| 实际退出 | `2026-07-07`，`96.00`，`140` 股，原 60 日兜底 |

初版里 603067 的原始阈值是 `21.58 × 92% = 19.8536`，送转后 `14.86` 会被它假触发；修正后 `14.86` 不再触发，只有经济上确实超过 8% 的 `14.03` 才触发。605117 也是同一类错误：原始阈值 `115.0644` 会把 `96.12` 当成止损，修正后 `96.12` 高于 `81.1243`，不会误卖。

### 路径选择

本次选择“按实际买入持仓换算的经济口径”，而不是只按送转比例粗暴改价，原因是：

- 只用实际成交价和实际成交数量，避免把计划价、收盘价或未成交订单当成入场成本；
- 只用 `available_on <= 当前会话` 且 `ex_date <= 当前会话` 的公司行动，避免引用未来公告；
- 现金分红按快照可审计的税后实收扣除，送转按股数倍数换算，二者在同一价格口径下比较；
- 遇到多个送转、碎股、没有可审计现金、未知或已知未适配行动，跳过该仓的**可选止损**，保留原 60 日固定兜底，并写入 `StopSkip`；
- 早卖后的分红应收/实收继续沿用基线账户逻辑，没有新增提前确认或补发规则。

603826/2026-07-14 是已声明但未适配的混合送股派现事件。代码在 `KNOWN_UNSUPPORTED_STOP_ACTIONS` 中登记它；持仓跨过该事件时，只禁用可选止损，不补贴收益，60 日兜底仍有效，并记录跳过原因。这是明确偏差，不是修复成功。本轮 16 组候选的 `stop_skips` 总计为 0，不是机制没实现，而是没有候选仓位实际跨过该事件；回归测试覆盖了强制跳过和记录原因。

### 603826 污染和敏感性边界

min 和 max 两个封存 FLAG 基线账户都持有同一笔 603826：

| 项目 | 值 |
|---|---|
| 数量 | `900` 股 |
| 买入 | `2026-05-25`，成交价 `34.03` |
| 卖出 | `2026-08-18`，成交价 `17.56` |
| 单账户封存净损益 | `-14,845.56` 元 |
| 占 10 万初始资金 | `14.84556%` |
| 公司行动记录 | `0` 条 |

这两个账户是同一笔交易的 min/max 两种现金模型，不能把 `-29,691.12` 当成组合总亏损；单账户的 `-14,845.56` 也只是封存适配器下的已实现损失，不是送转缺口的经济调整额。

更重要的是：FLAG `fixed_40` 候选账户里这笔 603826 是未成交，而基线账户实际持有并亏损。候选相对基线的 `+11.52pp` 点估计与这笔 `14.85%` 的已知缺口处于同一数量级，不能把这 `+11.52pp` 当作干净的退出规则增益，也不能把 `-14.85%` 直接当成“全部缺口调整”去反推一个修正收益。没有可靠公司行动数据，就不做补贴、不删除股票、不把旧历史升级为采用证据。这是本次结论仍为 `evidence insufficient` 的核心原因之一。

### 资金释放和诊断字段

每个比较的 `capital_release.details[]` 现在逐笔记录退出日和下一交易日的六项现金：

- `cash_on_exit_session_cny`
- `available_cash_on_exit_session_cny`
- `frozen_cash_on_exit_session_cny`
- `cash_on_next_session_cny`
- `available_cash_on_next_session_cny`
- `frozen_cash_on_next_session_cny`

本轮 16 个比较共有 144 条退出明细，六项字段全部存在。仓库内的紧凑结果每个比较保留一个示例和 `detail_count`，完整 144 条明细在 `summary.json`，可从原始摘要复算。以 `min/flag/original/close_stop_8pct` 的 603067 为例：

| 会话 | cash | available_cash | frozen_cash |
|---|---:|---:|---:|
| 退出日 2025-07-16 | `58,896.26` | `40,576.81` | `18,319.45` |
| 下一交易日 2025-07-17 | `43,528.11` | `25,023.49` | `18,504.62` |

同一开盘批次的买单在撮合前已经冻结，卖出款不能回头支付同批买单；所以退出日 `available_cash` 可能小于 `cash`，次日又可能因为新买单冻结而变化。这个顺序没有改。

`exit_event_diagnostics` 保留实际卖出成交日期、加权成交价、成交数量和可审计的重试原因。止损参考到实际成交的价差按 `actual_fill_price / stop_reference_price - 1` 计算；如果触发日和成交日之间股数口径发生变化，价差留空并写明不可比原因。603067 的实际成交是 `2025-07-16 @ 14.02`，无重试；测试还覆盖了跌停未成交后重试、停牌重试，以及触发后发生送转导致价差不可比的场景。

## 阻塞三：稳定复现身份

`summary.json` 的文件哈希会包含输出路径、运行环境和目录等元数据，因此不再把它当作唯一结果身份。稳定的 `result_evidence.sha256` 只覆盖计划、修订、输入身份和 16 组测量结果，不含输出路径、当前钟表或运行时包信息；`input_identity_sha256` 也不含输出路径和当前时间，固定使用计划冻结时间与代码提交。

本轮代码 SHA `8bc04f65203f7eaf52316dfa37e0b442fbdb3ed2` 的实际结果：

| 项目 | 值 |
|---|---|
| 输出目录 | `/private/tmp/sequoia-issue19-exits-20261205-pyright-3` |
| 完整摘要 `summary.json` | `2,516,892` 字节，SHA-256 `2537d2b780e3b9675e5fe16e50a1ccfbfa2a8e91d970b2275bc3e055bd5c495a` |
| 紧凑结果 `compact.json` | `203,135` 字节，单行 JSON，SHA-256 `4397913c713a15f4e62bc59b77ffd4a508ca626579c44a7029117cbc7bc9d099` |
| 稳定结果证据 `result_evidence.sha256` | `0bcc0d023e9290a512b831eedcc9f0c1a53c9d3fefcf7ec4b66514dfa68b274a` |
| 输入身份 `input_identity_sha256` | `c590b35c5010793459289167337cd0673e7d4fccd3efb8ee8ebec81eca7ce9b6` |
| 运行环境 `environment.json` | `ee461a1f601fb708882351fb8ce46b55b1e6d1ed250d102bb480d9ab62bb4667`，单独追踪 |
| 输入清单 `inputs.json` | `72ec0b7237d5076186d8b4ab5a41a3bb3ca815be488bb49eff5b48af59f62ec2` |

`result_evidence` 在重复计算时不受输出目录和当前钟表影响；`summary.json` 的字节哈希只用于定位这一份运行产物。本次从 `8bc04f6` 完整跑了一遍，同一套评测源文件在 `61d5e02` 时也用两个新目录各完整跑过，那两次的 `result_evidence` 和 `input_identity` 完全相同。三个目录之间的 `comparisons` 只有写入产物的 `artifacts.path` 和 `artifacts.binding.sha256` 不同（`binding.json` 内含输出路径），16 组稳定测量逐项一致。summary 字节哈希会随路径、运行环境或代码提交变化，稳定身份用 `result_evidence`。仓库内只保留单行紧凑结果，完整 2.5 MB 摘要留在上述输出目录并可复算，避免把五千多行派生 JSON 再提交一遍。

`input_identity` 从上一轮的 `7a6742...` 变成 `c590b3...`，原因是身份覆盖的源文件里 `tools/evaluate_issue19.py` 和 `sequoia_x/research/exit_portfolio.py` 改了类型契约，加上 `git_commit` 变为 `8bc04f6`（相对 `61d5e02` 只改测试构造，测试文件不在身份覆盖的 source files 里）。两份快照、source case 和计划/修订哈希都没有变；`result_evidence` 里 16 组稳定测量与上一轮 `75d64d...` 版本逐项相同，变的只是它引用的 `input_identity`。

复跑必须使用新的输出目录，不能覆盖旧目录：

```sh
PY="$HOME/.local/share/uv/python/cpython-3.13.18-macos-aarch64-none/bin/python3.13"
export PYTHONPATH=/Volumes/samsung980/Sequoia-X/.venv/lib/python3.13/site-packages:/private/tmp/sequoia-uv-cache/archive-v0/k_eqdRdXIPBtlKLy

"$PY" -m tools.evaluate_issue19 \
  --research-root /Volumes/samsung980/Sequoia-X/data/research-runs \
  --out /private/tmp/sequoia-issue19-exits-<新的目录名>
```

从已有原始摘要重新生成紧凑结果：

```sh
"$PY" -m tools.evaluate_issue19 \
  --compact-summary /private/tmp/sequoia-issue19-exits-20261205-pyright-3/summary.json \
  --compact-out /private/tmp/sequoia-issue19-exits-20261205-pyright-3/compact-regenerated.json
```

本次重新生成的紧凑文件与原 `compact.json` 字节一致，SHA-256 均为 `4397913...`。

## 结果

16 组比较、24 个账户。收益是扣费后的组合净收益；`Δ` 是候选减基线。所有组合的结论都是 `evidence insufficient`。

| 现金 | 策略 | 成本 | 退出 | 基线收益 | 候选收益 | Δ | 基线回撤 | 候选回撤 | 基线胜率 | 候选胜率 | 基线年化 | 候选年化 |
|---|---|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| min | ma | original | fixed_40 | 69.30% | -12.01% | -81.31pp | 22.72% | 30.48% | 51.43% | 34.00% | 33.08% | -6.71% |
| min | ma | original | close_stop_8pct | 69.30% | 6.92% | -62.38pp | 22.72% | 26.14% | 51.43% | 25.35% | 33.08% | 3.70% |
| min | ma | 2x | fixed_40 | 64.79% | -8.51% | -73.30pp | 22.92% | 24.00% | 51.43% | 34.00% | 31.14% | -4.71% |
| min | ma | 2x | close_stop_8pct | 64.79% | 31.44% | -33.35pp | 22.92% | 23.46% | 51.43% | 31.82% | 31.14% | 15.99% |
| min | flag | original | fixed_40 | 26.51% | 38.03% | +11.52pp | 33.83% | 23.00% | 60.00% | 40.91% | 13.61% | 19.12% |
| min | flag | original | close_stop_8pct | 26.51% | 10.28% | -16.24pp | 33.83% | 31.78% | 60.00% | 23.08% | 13.61% | 5.45% |
| min | flag | 2x | fixed_40 | 29.04% | 38.03% | +8.99pp | 28.31% | 23.28% | 63.33% | 40.91% | 14.84% | 19.12% |
| min | flag | 2x | close_stop_8pct | 29.04% | 5.40% | -23.64pp | 28.31% | 32.17% | 63.33% | 23.08% | 14.84% | 2.90% |
| max | ma | original | fixed_40 | 69.45% | -11.80% | -81.25pp | 22.72% | 30.35% | 51.43% | 34.00% | 33.14% | -6.59% |
| max | ma | original | close_stop_8pct | 69.45% | 6.95% | -62.50pp | 22.72% | 26.11% | 51.43% | 25.35% | 33.14% | 3.71% |
| max | ma | 2x | fixed_40 | 64.94% | -8.32% | -73.27pp | 22.92% | 23.88% | 51.43% | 34.00% | 31.21% | -4.61% |
| max | ma | 2x | close_stop_8pct | 64.94% | 31.49% | -33.45pp | 22.92% | 23.43% | 51.43% | 31.82% | 31.21% | 16.02% |
| max | flag | original | fixed_40 | 26.62% | 38.15% | +11.53pp | 33.79% | 22.96% | 60.00% | 40.91% | 13.67% | 19.17% |
| max | flag | original | close_stop_8pct | 26.62% | 10.82% | -15.80pp | 33.79% | 32.56% | 60.00% | 23.08% | 13.67% | 5.73% |
| max | flag | 2x | fixed_40 | 29.23% | 38.15% | +8.92pp | 28.27% | 23.24% | 63.33% | 40.91% | 14.93% | 19.17% |
| max | flag | 2x | close_stop_8pct | 29.23% | 5.42% | -23.81pp | 28.27% | 32.25% | 63.33% | 23.08% | 14.93% | 2.91% |

### 关键区间和门槛

下表保留全部 16 组的年化增量下界、候选胜率下界、胜率差下界和回撤。完整 192 个 familywise 区间在 `summary.json` 和紧凑结果的 `adjusted_intervals` 中。

本次 90 日分块区间仅描述既往样本，无正式确认资格；summary 保留的旧 62 日警告是 B0 来源限制。

| 现金 | 策略 | 成本 | 退出 | 年化增量下界 | 胜率下界 | 胜率差下界 | 回撤 | 回撤门槛 |
|---|---|---|---|---:|---:|---:|---:|---|
| min | ma | original | fixed_40 | -296.49% | 22.00% | -68.15% | 30.48% | fail |
| min | ma | original | close_stop_8pct | -272.16% | 11.54% | -80.39% | 26.14% | fail |
| min | ma | 2x | fixed_40 | -282.79% | 22.64% | -60.52% | 24.00% | fail |
| min | ma | 2x | close_stop_8pct | -248.31% | 14.08% | -74.18% | 23.46% | fail |
| min | flag | original | fixed_40 | -53.65% | 12.20% | -59.17% | 23.00% | fail |
| min | flag | original | close_stop_8pct | -117.42% | 3.92% | -72.54% | 31.78% | fail |
| min | flag | 2x | fixed_40 | -50.82% | 12.20% | -59.02% | 23.28% | fail |
| min | flag | 2x | close_stop_8pct | -108.22% | 3.92% | -67.25% | 32.17% | fail |
| max | ma | original | fixed_40 | -296.10% | 22.00% | -68.15% | 30.35% | fail |
| max | ma | original | close_stop_8pct | -272.47% | 11.54% | -80.39% | 26.11% | fail |
| max | ma | 2x | fixed_40 | -282.39% | 22.64% | -60.52% | 23.88% | fail |
| max | ma | 2x | close_stop_8pct | -248.15% | 14.08% | -74.18% | 23.43% | fail |
| max | flag | original | fixed_40 | -53.67% | 12.20% | -59.17% | 22.96% | fail |
| max | flag | original | close_stop_8pct | -117.27% | 3.92% | -72.54% | 32.56% | fail |
| max | flag | 2x | fixed_40 | -50.83% | 12.20% | -59.02% | 23.24% | fail |
| max | flag | 2x | close_stop_8pct | -108.10% | 3.92% | -67.25% | 32.25% | fail |

FLAG `fixed_40` 的收益差 95% 区间也没有排除零或负值：

| 现金 | 成本 | 收益差 | 收益差区间 | 年化增量区间 | 胜率差区间 | 净期望差区间 |
|---|---|---:|---|---|---|---:|
| min | original | +11.52pp | -138.33%～+200.33% | -53.65%～+67.13% | -59.17%～+43.26% | -3,642.66～+6,813.58 |
| min | 2x | +8.99pp | -125.81%～+211.57% | -50.82%～+69.98% | -59.02%～+26.67% | -3,220.66～+1,999.86 |
| max | original | +11.53pp | -138.36%～+200.55% | -53.67%～+66.99% | -59.17%～+43.26% | -3,641.19～+6,810.11 |
| max | 2x | +8.92pp | -125.87%～+211.44% | -50.83%～+69.99% | -59.02%～+26.67% | -3,223.47～+2,002.04 |

### 尾损

| 现金 | 策略 | 成本 | 退出 | 最差单笔 基线→候选 | 最差五笔 基线→候选 | 5% CVaR 基线→候选 |
|---|---|---|---|---:|---:|---:|
| min | ma | original | fixed_40 | -4,729.80→-5,805.36 | -17,337.51→-23,503.59 | -4,115.69→-4,984.14 |
| min | ma | original | close_stop_8pct | -4,729.80→-3,003.93 | -17,337.51→-12,948.69 | -4,115.69→-2,700.33 |
| min | ma | 2x | fixed_40 | -4,778.57→-6,122.87 | -17,453.30→-22,115.59 | -4,173.38→-5,367.97 |
| min | ma | 2x | close_stop_8pct | -4,778.57→-3,419.34 | -17,453.30→-15,020.93 | -4,173.38→-3,137.78 |
| min | flag | original | fixed_40 | -14,845.56→-8,328.12 | -36,084.10→-31,204.92 | -11,955.18→-7,117.82 |
| min | flag | original | close_stop_8pct | -14,845.56→-4,870.57 | -36,084.10→-20,333.49 | -11,955.18→-4,390.34 |
| min | flag | 2x | fixed_40 | -8,434.62→-8,395.25 | -22,976.05→-31,542.77 | -6,916.05→-7,188.61 |
| min | flag | 2x | close_stop_8pct | -8,434.62→-4,917.17 | -22,976.05→-19,912.90 | -6,916.05→-4,389.21 |
| max | ma | original | fixed_40 | -4,729.80→-5,805.36 | -17,337.51→-23,492.32 | -4,115.69→-4,982.02 |
| max | ma | original | close_stop_8pct | -4,729.80→-3,003.93 | -17,337.51→-12,948.69 | -4,115.69→-2,700.33 |
| max | ma | 2x | fixed_40 | -4,778.57→-6,122.87 | -17,453.30→-22,115.59 | -4,173.38→-5,367.97 |
| max | ma | 2x | close_stop_8pct | -4,778.57→-3,419.34 | -17,453.30→-15,020.93 | -4,173.38→-3,137.78 |
| max | flag | original | fixed_40 | -14,845.56→-8,328.12 | -36,065.60→-31,188.92 | -11,954.43→-7,112.48 |
| max | flag | original | close_stop_8pct | -14,845.56→-4,870.57 | -36,065.60→-20,333.49 | -11,954.43→-4,390.34 |
| max | flag | 2x | fixed_40 | -8,433.24→-8,395.25 | -22,958.67→-31,526.77 | -6,907.35→-7,183.27 |
| max | flag | 2x | close_stop_8pct | -8,433.24→-4,917.17 | -22,958.67→-19,902.10 | -6,907.35→-4,389.21 |

FLAG `fixed_40` 的尾损在原始成本下比基线小，但双倍成本下最差五笔和 CVaR 反而更大；不能把它写成“全面改善”。而且基线的 `-14,845.56` 单笔就是 603826 已知缺口，尾损比较本身也受污染。

### 全账户状态

- 16 个比较全部是 `evidence insufficient`，`adoption_recorded=false`。
- 24 个账户的 `data_qualified` 和 `execution_qualified` 都没有达到采用资格；共同原因是已使用历史、没有获批完整账户对照、没有独立未触碰样本、联合功效不可估。
- 所有 16 组的期末敞口条件通过；MA 基线和候选都保留 5 个持仓，FLAG 基线保留 5 个持仓，FLAG 候选期末为 0 个持仓。FLAG 的收益比较因此还包含“是否把期末持仓全部退出”的差异，不能只看组合收益。
- 早退和换手只作为观察到的账户路径描述，不写成“换手导致收益改善”的因果结论。

## 未资格原因和限制

16 组共同的未资格原因：

- 2024 预热和 2025-01-01 至 2026-11-06 的历史已经被观察和使用，不是独立确认样本。
- B0 只是描述性基准，不是获批的完整账户对照。
- 没有独立未触碰样本，正式联合功效无法估计；没有编造 achieved power。
- 控制和候选账户的数据、执行都没有达到资格。
- 年化增量下界、候选胜率下界、胜率差下界和 20% 回撤门槛全部失败；期末敞口门槛通过，但不足以采用。

其他限制：

- 只有历史模拟，没有纸面交易或真实成交；日线不能证明盘中排队、成交顺序或真实可卖数量。
- 1% 日成交量参与率是保守模拟上限，不等于实际成交保证。
- 603826/2026-07-14 的混合送股派现缺口未修复；FLAG 基线的相关完整窗口收益未经核实。
- 封存快照 `states_complete=false`；2026-07-06 的 69 只 ST 证券中 68 只有明确的约 5%→10% 边界扩张，1 只缺少可用的成对边界。引擎逐日读取显式 `limit_up`/`limit_down`，没有按统一比例推算；这只能证明该日封存数据的行为，不能证明所有历史 ST 状态完整。
- 固定 1,700 只历史缓存不是经过独立核实的无幸存者偏差全市场股票池。
- 闭笔胜率和期望不含期末未平仓；组合收益和 NAV 含期末盯市，二者不是同一个指标。
- 没有恢复旧 MA 排序、双价体系、相关性去重或其他旧研究假设；没有拿已看过的窗口调止损、期限或显著性。

## 已启用 FLAG 反弹版本

`flag-rebound-close-v1` 是用户选择的已部署版本，不是统计上获批的版本。它的实盘观察从 `2026-12-01` 开始，而本研究窗口在 `2026-11-06` 结束，窗口内没有真实上线观察或成交。

因此：

- 组合互动的正式确认明确写为 `optional skipped`，不是通过，也不是失败。
- 旧 FLAG `flag-existing-fixed-rules-v1` 只作为同窗口的历史反事实，不是新反弹版本的确认。
- 没有把反弹入场规则偷偷替换进退出比较；生产入场规则保持不变。
- 以后若要组合新入场版本和退出规则，必须使用新的独立样本和新的冻结比较。

## 复现和检查

代码复跑使用 clean SHA `8bc04f65203f7eaf52316dfa37e0b442fbdb3ed2`；报告提交在复跑之后，报告提交本身不改变这个代码身份。

已实际执行：

```text
聚焦 Issue #19：31 passed in 0.35s
全量 pytest：655 passed, 4 warnings in 41.28s
Pyright 1.1.414（任务指定的 5 个 Python 文件）：0 errors, 0 warnings, 0 informations
```

Ruff 0.17.6 路径：

```text
/private/tmp/sequoia-issue18-uv-cache/archive-v0/L2rfAsa8MNappGnM/ruff-0.17.6.data/scripts/ruff
```

变更文件全部通过 Ruff；全库仍有 31 项既有 Ruff 错误，均不在本次变更文件内，变更范围零新增。Ruff 配置有既有的顶层 `select` 弃用警告，不是本次引入。

Pyright 1.1.414 的实际命令和结果：

```sh
PYTHONPATH=/Volumes/samsung980/Sequoia-X/.venv/lib/python3.13/site-packages:/private/tmp/sequoia-uv-cache/archive-v0/k_eqdRdXIPBtlKLy \
  node "$HOME/.cache/uv/archive-v0/b4uk2JraBEPdfHZs/pyright/dist/index.js" \
  --pythonpath "$HOME/.local/share/uv/python/cpython-3.13.18-macos-aarch64-none/bin/python3.13" \
  sequoia_x/research/exit_rules.py sequoia_x/research/exit_portfolio.py \
  tools/evaluate_issue19.py tests/research/test_issue19_exit_rules.py \
  tests/test_issue19_reproduction.py
```

```text
0 errors, 0 warnings, 0 informations
```

另把本次改动的 `tests/research/conftest.py` 一并加入同一 Pyright 脚本检查，同样为 0 errors。

六项原有报错按类型契约修复，没有改规则、阈值、样本窗口或既有数值：正成交必须带价格（用 assert 明确失败）；止损参考方法只在成功时赋 `Literal` 值，跳过原因单独返回；公司行动诊断只匹配同一 `trade_id`；测试改用真实 `ExitEvent`/`PortfolioFill`/`PortfolioCorporateAction` 模型；复现测试直接复用共享 fixture 工厂，不再访问 `__wrapped__`。

## 最终状态

- 未推送、未改 Issue、未下单。
- 未采用任何新退出规则；生产仍是原 60 日退出。
- 旧批准报告和旧纸面账户已在修正后代码下实际继续运行，生产指纹校验没有降低。
- 603826 缺口仍作为污染和敏感性边界保留，没有被补贴、删除或伪装成已修复。
- FLAG `fixed_40` 的正增量不能作为采用证据；当前结论是 `evidence insufficient`。
