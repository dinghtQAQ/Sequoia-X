"""收盘已核实的输入与申报条件，供集合竞价前核对。"""

import json
from datetime import date
from hashlib import sha256

from sequoia_x.research.dataset import SecurityState

from .models import DailyPlan, MarketSnapshot, PlanItem


def signal_input_id(market: MarketSnapshot, on: date, next_session: date) -> str:
    snapshot = market.snapshot
    signal_input = snapshot.model_copy(
        update={
            "calendar": tuple(day for day in snapshot.calendar if day <= next_session),
            "states": tuple(state for state in snapshot.states if state.effective_date <= on),
            "actions": tuple(action for action in snapshot.actions if action.ex_date <= on),
        }
    )
    identity = (signal_input.snapshot_id, market.as_of.isoformat())
    return "sha256:" + sha256(json.dumps(identity).encode()).hexdigest()


def _known_rule_facts(rule: SecurityState) -> dict[str, object]:
    excluded = {"available_on"}
    if rule.limit_rule == "unknown":
        excluded.update(("limit_rule", "limit_up", "limit_down"))
    if rule.board.startswith("UNVERIFIED"):
        excluded.add("board")
    return rule.model_dump(exclude=excluded, exclude_none=True)


def _order_conflict_reasons(close_item: PlanItem, revised_item: PlanItem) -> tuple[str, ...]:
    close_order = close_item.order
    revised_order = revised_item.order
    if close_order is None or revised_order is None:
        return ()

    reasons = []
    prefix = f"{close_item.item_id}:{close_item.symbol}"
    for field in (
        "side", "session", "valid_until", "trigger", "strategy_buy_limit", "target_matching",
        "day30_reduction",
    ):
        if getattr(close_order, field, None) != getattr(revised_order, field, None):
            reasons.append(f"{prefix}:{field}")

    close_rule = close_order.rules
    revised_rule = revised_order.rules
    if close_rule is not None and revised_rule is not None:
        revised_facts = _known_rule_facts(revised_rule)
        reasons.extend(
            f"{prefix}:rules.{field}"
            for field, value in _known_rule_facts(close_rule).items()
            if field in revised_facts and value != revised_facts[field]
        )

    for field in ("minimum_price", "maximum_price", "limit_price"):
        close_value = getattr(close_order, field)
        revised_value = getattr(revised_order, field)
        if close_value is not None and revised_value is not None and close_value != revised_value:
            reasons.append(f"{prefix}:{field}")
    return tuple(reasons)


def frozen_order_conflicts(close: DailyPlan, revised: DailyPlan) -> tuple[str, ...]:
    revised_orders = {item.item_id: item for item in revised.items if item.order is not None}
    reasons = []
    for close_item in close.items:
        if close_item.order is None:
            continue
        revised_item = revised_orders.get(close_item.item_id)
        if revised_item is None:
            if close_item.order.planned_quantity:
                reasons.append(f"{close_item.item_id}:{close_item.symbol}:missing_revised_order")
            continue
        reasons.extend(_order_conflict_reasons(close_item, revised_item))
    return tuple(dict.fromkeys(reasons))
