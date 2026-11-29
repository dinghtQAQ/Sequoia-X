# #17 收益排序决策

跳过本轮收益排序实验，保留原策略和中性选取。决策日期：2026-11-29；源码基底：`d46129ba9e9c618df867296f3101b84753caf6b8`。本次仅记录跳过，未登记 #17 实验。

## 决策

- 正式运行策略仍为空（`no_approved_strategy`）；历史研究参照仍为 `B0-20261115-v1`，原实现 `ma-existing-fixed-rules-v1`、`flag-existing-fixed-rules-v1` 未变，未增加收益排序代码。
- 每日计划和纸面路径继续按原准入检查，当前仍停在 `no_approved_strategy`；跳过不增加门槛，也不改变 #15/#16 软件验收或未来前向记录。
- 存在 adopted 版本时，入口从冻结协议读取中性 `PortfolioPolicy`，只允许 `symbol_order` 或 `seeded_shuffle`，种子冻结，`ranking_score=NA`；准入仍要求最近 adopted 完整报告、确认性最终测试和源码指纹一致。[docs/daily-plan.md](daily-plan.md) [docs/research-portfolio.md](research-portfolio.md)

## 可复核依据

1. **历史样本**
   `B0-20261115-v1` 是描述性研究参照而非正式采用；旧用途 `prior_exposure=unknown`，当前回放 `known_historical_research_use`。
   `admissible_for_strategy_adoption=false`，观察跨度 63 日超过冻结 62 日块。[B0.json](../data/research-runs/b0-metrics-20261115/B0.json) [封存清单](../data/research-runs/b0-live-20261115/historical-validation/phase-v3-sealed-manifest.json) [#14 评论](https://github.com/dinghtQAQ/Sequoia-X/issues/14#issuecomment-6710081331)

2. **计划准入**
   #15 登记簿 12 个事件、0 个 adopted 决定；两份实际计划均为 `no_approved_strategy`、0 个条件订单。
   [登记簿](../data/research-runs/issue15-plan-gate-20261128T200506Z/registry.sqlite) [MA 计划](../data/research-runs/issue15-plan-gate-20261128T200506Z/ma-delivery-plan.json) [flag 计划](../data/research-runs/issue15-plan-gate-20261128T200506Z/flag-delivery-plan.json) [#15 评论](https://github.com/dinghtQAQ/Sequoia-X/issues/15#issuecomment-7245244558)

3. **前瞻样本**
   #16 前瞻实际 0 个观察会话、0 笔成交、0 笔未平仓；采集仍待合格行情和通过策略，11/9–11/20 的 10 个恢复核对日排除在前瞻档案外。
   前瞻登记簿 0 个事件、0 个 adopted 决定。[采集冻结](../data/research-runs/issue16-forward-20261121/collection-freeze.json) [前瞻报告](../data/research-runs/issue16-paper-acceptance-20261128T202732Z/final-verification/prospective/report.json) [前瞻登记簿](../data/research-runs/issue16-paper-acceptance-20261128T202732Z/final-verification/prospective/operative-research.sqlite) [#16 评论](https://github.com/dinghtQAQ/Sequoia-X/issues/16#issuecomment-7250534303)

恢复时按 [#17](https://github.com/dinghtQAQ/Sequoia-X/issues/17) 和现有[冻结协议](research-protocol.md)重新研究；本次未运行 #17 实验。
