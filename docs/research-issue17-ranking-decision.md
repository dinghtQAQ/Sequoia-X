# #17 收益排序决策

跳过本轮收益排序实验，保留原策略和中性选取。本轮没有登记候选或计算排序增量。

本次决策日期为 2026-11-29，决策时源码基底为 `d46129ba9e9c618df867296f3101b84753caf6b8`。

## 版本及运行处理

- 正式运行策略仍为空（`no_approved_strategy`）。历史研究参照仍为 `B0-20261115-v1`，原实现 `ma-existing-fixed-rules-v1`、`flag-existing-fixed-rules-v1` 未变。
- 每日计划和纸面路径继续按现有准入检查，跳过不增加门槛。

## 现有协议入口

- 有 adopted 版本时，入口按冻结协议读取中性 `PortfolioPolicy`，只允许 `symbol_order` 或 `seeded_shuffle`，种子固定，`ranking_score=NA`。[docs/daily-plan.md](daily-plan.md) [docs/research-portfolio.md](research-portfolio.md)
- 正式准入仍要求最近已采用的历史模拟版本及其完整报告、确认性最终测试和一致源码指纹。

## 可复核依据

1. **历史样本**
   旧数据是否用于选型无法确认，这个区间已用于本轮历史诊断（`prior_exposure=unknown`、`current_run_exposure=known_historical_research_use`）。
   B0 样本窗口为 2025-01-01 至 2026-11-06。`B0-20261115-v1` 已冻结为描述性研究参照，正式采用状态见下方准入记录。信号到退出跨度达到 63 个交易日，超过冻结的 62 日统计块长。`data/research-runs/b0-metrics-20261115/B0.json` `data/research-runs/b0-live-20261115/historical-validation/phase-v3-sealed-manifest.json` [#14 评论](https://github.com/dinghtQAQ/Sequoia-X/issues/14#issuecomment-6710081331)

2. **计划准入**
   #15 登记簿 12 个事件、0 个 adopted 决定。两份实际计划均为 `no_approved_strategy`、0 个条件订单。
   `data/research-runs/issue15-plan-gate-20261128T200506Z/registry.sqlite` `data/research-runs/issue15-plan-gate-20261128T200506Z/ma-delivery-plan.json` `data/research-runs/issue15-plan-gate-20261128T200506Z/flag-delivery-plan.json` [#15 评论](https://github.com/dinghtQAQ/Sequoia-X/issues/15#issuecomment-7245244558)

3. **前瞻样本**
   #16 前瞻实际 0 个观察会话、0 笔成交、0 笔未平仓。采集仍待合格行情和通过策略，11/9–11/20 的 10 个恢复核对日排除在前瞻档案外。
   前瞻所用的研究登记簿为 0 个事件、0 个 adopted 决定（纸面账本的开户记录不计入）。`data/research-runs/issue16-forward-20261121/collection-freeze.json` `data/research-runs/issue16-paper-acceptance-20261128T202732Z/final-verification/prospective/report.json` `data/research-runs/issue16-paper-acceptance-20261128T202732Z/final-verification/prospective/operative-research.sqlite` [#16 评论](https://github.com/dinghtQAQ/Sequoia-X/issues/16#issuecomment-7250534303)

以上 `data/...` 是本地封存证据，不在 Git。GitHub 读者请点公开的 #14/#15/#16 评论。

[#17 工单](https://github.com/dinghtQAQ/Sequoia-X/issues/17) · [冻结协议](research-protocol.md)
