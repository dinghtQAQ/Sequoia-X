"""报告和通知共用冻结内容，不读取机器当前日期或重新计算行情。"""

from .models import SELL_FEE_RULE, FrozenPlan

STATUS = {
    "ready": "计划已生成",
    "no_candidates": "无候选",
    "data_unavailable": "缺数据/数据未就绪",
    "no_approved_strategy": "无通过策略",
}
STATE = {
    "candidate": "候选（条件待核实）",
    "pending_entry": "待触发",
    "holding": "持仓",
    "pending_exit": "待退出",
    "invalidated": "已失效/已拒绝",
}


def render_plan(frozen: FrozenPlan) -> str:
    if frozen.plan_id != frozen.plan.plan_id:
        raise ValueError("冻结计划内容指纹不符，不能展示或通知")
    plan = frozen.plan
    reference = plan.operator_reference
    provenance = (
        f"策略来源：用户选用 | 启用日：{reference.effective_from} | 来源：{reference.source_issue}"
        if reference
        else f"研究来源：{plan.evidence_kind or '无'} | 报告：{plan.report_id or '无'}"
    )
    lines = [
        f"Sequoia-X 每日条件计划 | {plan.request.signal_date}",
        f"状态：{STATUS[plan.status]}",
        f"计划：{frozen.plan_id} | 修订：{frozen.revision} | 父版本：{frozen.parent_id or '无'}",
        f"修订依据：{plan.request.revision_reason}",
        f"数据截止：{plan.request.data_cutoff.isoformat()}",
        f"策略：{plan.strategy_version or '无通过版本'} | 单策略：{plan.strategy_family or '无'}",
        provenance,
        f"行情：{plan.market_snapshot_id or '缺失'} | 账户：{plan.account_snapshot_id or '缺失'}",
        f"下一市场交易日：{plan.next_session or '未核实'}",
        plan.ordering_basis,
    ]
    if reference:
        lines.append(f"选用策略指纹：{reference.strategy_fingerprint}")
    if plan.market_manifest:
        lines.append(
            f"行情来源：{plan.market_manifest.source}"
            f" | 来源版本：{plan.market_manifest.source_version}"
        )
    if plan.account:
        lines.append(
            f"账户来源：{plan.account.source} | 账户证据类型：{plan.account.evidence_kind}"
        )
    if plan.submission_account:
        current = plan.submission_account
        lines.append(
            f"申报前账户来源：{current.source} | 快照时点：{current.as_of.isoformat()}"
            f" | 账户摘要：{current.snapshot_id}"
        )
    if plan.rules_as_of:
        lines.append(f"申报规则时点：{plan.rules_as_of.isoformat()}")
    if plan.report_file_sha256:
        lines.append(f"原始研究报告 SHA256：{plan.report_file_sha256}")
    if any(item.order and item.order.side == "sell" for item in plan.items):
        shared = (
            f"{plan.shared_sell_fee_deficit_cash:.2f}"
            if plan.shared_sell_fee_deficit_cash is not None
            else "历史档案未单独冻结"
        )
        lines.append(f"本批卖出费用差额共用现金（仅扣已知本批买单）：{shared}")
        lines.append(SELL_FEE_RULE)
        if any(
            item.order and item.order.side == "buy" and item.state == "candidate"
            for item in plan.items
        ):
            lines.append("尚有待核实买单，金额不是最终余额")
    lines.extend(f"原因：{reason}" for reason in plan.reasons)
    for item in plan.items:
        lines.extend(
            [
                "",
                f"{item.display_order}. {item.symbol} [{STATE[item.state]}] ({item.kind})",
                f"信号日：{item.signal_date} | 截止：{item.data_cutoff.isoformat()}"
                f" | 版本：{item.strategy_version or '无'}",
                f"冻结协议：{item.protocol_id or '无'} | 版本报告：{item.report_id or '无'}",
                f"顺序依据：{item.ordering_basis} | 收益排序分数：NA",
                f"原始收盘价：{item.raw_close if item.raw_close is not None else '未就绪'}"
                f" | 行情日：{item.raw_close_date or '缺失'}",
            ]
        )
        lines.extend(f"依据/拒绝理由：{reason}" for reason in item.reasons)
        if item.entry_observation:
            observed = item.entry_observation
            status = {
                "waiting": "等待收盘确认",
                "confirmed": "首次反弹确认",
                "cancelled": "观察结束",
            }[observed.status]
            lines.append(f"反弹观察：{status} | 处理日：{observed.resolved_on}")
            if observed.buy_limit is not None:
                lines.append(f"策略买入上限：{observed.buy_limit:.2f} 元")
                if item.order is None:
                    lines.append("有效报单价：未确定 | 申报：0 手")
        if item.market_state:
            state = item.market_state
            lines.append(
                f"行情状态：{state.effective_date} | 上市={state.listed} | 停牌={state.suspended}"
                f" | ST={state.is_st} | 板块={state.board}"
            )
        if item.features:
            lines.append(
                "信号特征：" + ", ".join(f"{name}={value:g}" for name, value in item.features)
            )
        if item.order:
            order = item.order
            if order.target_tier and order.target_price is not None:
                tier = "下档" if order.target_tier == "lower" else "上档"
                lines.append(f"{tier}目标价：{order.target_price:.2f} 元")
            budget_label = "资金预算" if order.close_reserved_cash is None else "资金预算上限"
            budget_detail = (
                f" | {budget_label}：{order.cash_budget:.2f}"
                if order.side == "buy"
                else ""
            )
            lines.extend(
                [
                    f"条件：{order.side} | {order.trigger} | 申报日：{order.session or '待核实'}",
                    f"申报价格范围：{order.minimum_price} ~ {order.maximum_price}"
                    f" | 限价：{order.limit_price} | 规则来源：{order.rules_source or '未核实'}",
                    f"请求数量：{order.requested_quantity}"
                    f" | 条件可申报数量：{order.planned_quantity}"
                    f"{budget_detail}",
                    f"有效期：{order.valid_until or '待核实'} 当日 | 实际成交价：无（未执行）",
                ]
            )
            if order.close_reserved_cash is not None:
                cash = order.submission_reserved_cash
                reserved = f"{cash:.2f}" if cash is not None else "待核实"
                lines.append(f"收盘预留：{order.close_reserved_cash:.2f} | 申报需冻结：{reserved}")
            if item.entry_observation:
                if order.rules and order.limit_price is not None:
                    lots = order.planned_quantity // order.rules.lot_size
                    lines.append(f"有效报单价：{order.limit_price:.2f} 元 | 申报：{lots} 手")
                else:
                    lines.append("有效报单价：未确定 | 申报：0 手")
            lines.extend(f"失效/执行限制：{reason}" for reason in order.invalidation)
        if item.holding_sessions is not None:
            lines.append(
                f"已持有市场交易日：{item.holding_sessions}"
                f" | 最早退出日：{item.exit_not_before or '待后续日历核实'}"
            )
        if item.exit_rule:
            lines.append(f"退出规则：{item.exit_rule}")
        if item.max_position_fraction is not None:
            lines.append(f"单仓资金上限：{item.max_position_fraction:.2%}")
    lines.extend(("", *plan.limitations))
    return "\n".join(lines)
