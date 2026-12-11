"""Compare the two FLAG orderings against actual buy ledgers on a confirmation date."""

from collections import Counter, defaultdict
from collections.abc import Sequence
from datetime import date
from decimal import Decimal

from .portfolio import PortfolioOrder, PortfolioPolicy, PortfolioResult
from .replay import Signal


def compare_flag_rank_day(
    on: date,
    candidates: Sequence[Signal],
    *,
    width_orders: Sequence[PortfolioOrder],
    code_orders: Sequence[PortfolioOrder],
    same_account_state: bool | None = None,
) -> dict:
    """Both ledgers must contain a buy decision (including rejections) for every candidate.

    Supply same_account_state only after comparing the two accounts' pre-decision
    cash, positions and outstanding orders. A later date on two continuous paths
    can have different outcomes even for one candidate.
    """
    ids = {signal.signal_id for signal in candidates}
    if len(ids) != len(candidates):
        raise ValueError("确认池含重复信号")
    rows = {
        signal.signal_id: {
            "signal_id": signal.signal_id,
            "symbol": signal.symbol,
            "signal_date": signal.signal_date.isoformat(),
            "width": signal.features.get("consolidation_ratio"),
        }
        for signal in candidates
    }
    summary = {}
    for method, orders in (
        ("flag_consolidation_10d_asc", width_orders),
        ("symbol_order", code_orders),
    ):
        policy = PortfolioPolicy(daily_entry_slots=5, selection=method, seed=20261114)
        ranked = policy.ordered_signals(candidates, on)
        if (
            len(orders) != len(candidates)
            or {order.signal_id for order in orders} != ids
            or any(order.created_on != on or order.side != "buy" for order in orders)
        ):
            raise ValueError(f"{method} 的逐笔买入决定与确认日期或候选池不符")
        by_id = {order.signal_id: order for order in orders}
        reasons = Counter()
        for rank, signal in enumerate(ranked, start=1):
            order = by_id[signal.signal_id]
            if order.symbol != signal.symbol:
                raise ValueError("买单证券与确认信号不一致")
            if not (
                0
                <= order.filled_quantity
                <= order.submitted_quantity
                <= order.requested_quantity
            ):
                raise ValueError("买单股数须满足成交 ≤ 已申报 ≤ 已请求")
            reason = order.reason.partition(";")[0]
            reasons[reason] += 1
            rows[signal.signal_id][method] = {
                "rank": rank,
                "top_five": rank <= policy.daily_entry_slots,
                "selected": order.requested_quantity > 0,
                "requested": order.requested_quantity,
                "submitted": order.submitted_quantity,
                "filled": order.filled_quantity,
                "was_submitted": order.submitted_quantity > 0,
                "was_filled": order.filled_quantity > 0,
                "status": order.status,
                "reason": order.reason,
            }
        summary[method] = {
            "selected": sum(o.requested_quantity > 0 for o in orders),
            "submitted": sum(o.submitted_quantity > 0 for o in orders),
            "filled": sum(o.filled_quantity > 0 for o in orders),
            "daily_slot_rejections": reasons["daily_entry_slots"],
            "position_slot_rejections": reasons["max_positions_pre_auction"],
            "budget_rejections": (
                reasons["allocation_below_lot"]
                + reasons["insufficient_cash_at_limit_or_lot"]
            ),
            "pending_at_cutoff": sum(o.status == "pending" for o in orders),
        }
    position_slot_constrained = any(
        item["position_slot_rejections"] for item in summary.values()
    )
    budget_constrained = any(item["budget_rejections"] for item in summary.values())

    def changed(field: str) -> bool:
        return any(
            row["flag_consolidation_10d_asc"][field] != row["symbol_order"][field]
            for row in rows.values()
        )

    return {
        "confirmation_date": on.isoformat(),
        "candidate_count": len(candidates),
        "multi_candidate": len(candidates) > 1,
        "same_account_state": same_account_state,
        "position_slot_constrained": position_slot_constrained,
        "budget_constrained": budget_constrained,
        "five_position_or_budget_constrained": (
            position_slot_constrained or budget_constrained
        ),
        "rank_changed": changed("rank"),
        "top_five_set_changed": changed("top_five"),
        "selected_set_changed": changed("selected"),
        "submitted_set_changed": changed("was_submitted"),
        "submitted_shares_changed": changed("submitted"),
        "filled_set_changed": changed("was_filled"),
        "filled_shares_changed": changed("filled"),
        "methods": summary,
        "candidates": sorted(rows.values(), key=lambda row: row["symbol_order"]["rank"]),
    }


def compare_flag_rankings(
    width_account: PortfolioResult, code_account: PortfolioResult
) -> list[dict]:
    """Pair complete continuous replays; keep cohort membership separate from later path effects."""
    if (
        width_account.data_snapshot_id != code_account.data_snapshot_id
        or width_account.execution_policy_id != code_account.execution_policy_id
        or width_account.initial_capital != code_account.initial_capital
        or width_account.window != code_account.window
        or width_account.signals != code_account.signals
    ):
        raise ValueError("排序诊断要求同一快照、执行规则、起始资金、窗口与原始信号")
    by_signal = {signal.signal_id: signal for signal in width_account.signals}

    def confirmed_buys(account: PortfolioResult, policy: PortfolioPolicy):
        if account.selection_policy_id != policy.policy_id:
            raise ValueError("账本没有绑定指定的冻结排序规则")
        days = defaultdict(list)
        for order in account.orders:
            if order.side == "buy" and order.order_type == "strategy_buy_limit":
                days[order.created_on].append(order)
        return days

    width = confirmed_buys(
        width_account,
        PortfolioPolicy(
            daily_entry_slots=5,
            selection="flag_consolidation_10d_asc",
            seed=20261114,
        ),
    )
    code = confirmed_buys(
        code_account,
        PortfolioPolicy(
            daily_entry_slots=5,
            selection="symbol_order",
            seed=20261114,
        ),
    )
    if width.keys() != code.keys():
        raise ValueError("账本的确认日期不一致")

    def confirmation_close_state(account: PortfolioResult, session: date) -> tuple:
        close = next(
            (day for day in reversed(account.daily_nav) if day.date <= session),
            None,
        )
        positions = (
            ()
            if close is None
            else tuple(
                sorted(
                    (position.symbol, position.quantity)
                    for position in close.positions
                    if position.quantity
                )
            )
        )
        pending = tuple(
            sorted(
                (
                    order.order_id,
                    order.side,
                    order.symbol,
                    order.scheduled_for,
                    order.requested_quantity,
                    order.filled_quantity,
                    order.status,
                )
                for order in account.orders
                if order.created_on < session and order.status == "pending"
            )
        )
        if close is None:
            return (
                Decimal(str(account.initial_capital)),
                Decimal(str(account.initial_capital)),
                Decimal(0),
                positions,
                pending,
            )
        return (
            Decimal(str(close.cash)),
            Decimal(str(close.available_cash)),
            Decimal(str(close.frozen_cash)),
            positions,
            pending,
        )

    return [
        compare_flag_rank_day(
            day,
            [by_signal[o.signal_id] for o in width[day]],
            width_orders=width[day],
            code_orders=code[day],
            same_account_state=(
                confirmation_close_state(width_account, day)
                == confirmation_close_state(code_account, day)
            ),
        )
        for day in sorted(width)
    ]
