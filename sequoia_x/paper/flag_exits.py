"""把 FLAG 卖出公式产生的档位接到账本和计划。"""

from bisect import bisect_left, bisect_right
from datetime import date
from decimal import Decimal
from typing import Literal

from sequoia_x.planning.exit_targets import (
    KNOWN_UNSUPPORTED_ACTIONS,
    FlagExitTarget,
    adjust_flag_exit_target,
    adjusted_reduction_quantity,
    compute_flag_exit_target,
    day30_reduction_quantity,
)
from sequoia_x.planning.models import AccountPosition, TargetExitProjection, TargetExitTier
from sequoia_x.planning.operator_selection import (
    OperatorReference,
    ResistanceSellRule,
    operator_reference_for_version,
)
from sequoia_x.research.dataset import DatasetSnapshot
from sequoia_x.research.exit_targets import adjusted_entry_price
from sequoia_x.research.replay import ActionAdjustment, FillAttempt

from .models import (
    PaperExitTarget,
    PaperExitTargets,
    PaperFallbackExitTargets,
    PaperLot,
    PaperOrder,
)
from .settlement import ExitTargetUpdate


def _sell_rule(version: str, reference: OperatorReference | None) -> ResistanceSellRule | None:
    if reference is not None and reference.strategy_version == version:
        return reference.sell_rule
    try:
        return operator_reference_for_version(version).sell_rule
    except ValueError:
        return None


def _paper_targets(target: FlagExitTarget) -> PaperExitTargets | str:
    if target.reason:
        return target.reason
    assert target.reference_price is not None
    assert target.lower_price is not None and target.upper_price is not None
    return PaperExitTargets(
        reference_price=target.exact_reference_price or Decimal(str(target.reference_price)),
        lower=PaperExitTarget(
            limit_price=Decimal(str(target.lower_price)),
            remaining_quantity=target.lower_quantity,
            unrounded_price=target.lower_unrounded_price,
        ),
        upper=PaperExitTarget(
            limit_price=Decimal(str(target.upper_price)),
            remaining_quantity=target.upper_quantity,
            unrounded_price=target.upper_unrounded_price,
        ),
    )


def initialize_exit_targets(
    lot: PaperLot, order: PaperOrder, fill: FillAttempt, market: DatasetSnapshot,
    *, reference: OperatorReference | None = None,
) -> ExitTargetUpdate:
    if _sell_rule(order.strategy_version, reference) is None:
        return None
    assert fill.price is not None and order.terms.rules is not None
    target = compute_flag_exit_target(
        market,
        symbol=lot.symbol,
        acquired_on=lot.acquired_on,
        entry_price=fill.price,
        quantity=fill.quantity,
        lot_size=order.terms.rules.lot_size,
    )
    if target.reason:
        entry_price = Decimal(str(fill.price))
        return PaperFallbackExitTargets(
            reason=target.reason,
            raw_reference_price=entry_price,
            reference_price=entry_price,
        )
    return _paper_targets(target)


def adjust_exit_targets(
    lot: PaperLot, change: ActionAdjustment, market: DatasetSnapshot, session: date,
    *, reference: OperatorReference | None = None,
) -> ExitTargetUpdate:
    targets = lot.exit_targets
    fallback = lot.exit_target_fallback
    sell_rule = _sell_rule(lot.strategy_version, reference)
    assert sell_rule is not None
    acquired = bisect_left(market.calendar, lot.acquired_on)
    if bisect_left(market.calendar, session) - acquired >= sell_rule.backstop_sessions:
        return None
    has_action = (
        (lot.symbol, session) in KNOWN_UNSUPPORTED_ACTIONS
        or any(event.startswith("corporate_action:") for event in change.events)
    )
    if not has_action:
        return fallback or targets
    state = market.state_at(lot.symbol, lot.acquired_on)
    if fallback is not None:
        if (lot.symbol, session) in KNOWN_UNSUPPORTED_ACTIONS:
            return "known_unsupported_corporate_action"
        if any(
            action.symbol == lot.symbol
            and action.ex_date == session
            and action.available_on > session
            for action in market.actions
        ):
            return "corporate_action_not_known_at_session"
        return fallback.model_copy(update={
            "reference_price": adjusted_entry_price(
                market,
                symbol=lot.symbol,
                entry_date=lot.acquired_on,
                entry_price=fallback.raw_reference_price,
                on=session,
            ),
            "reduction_remaining": adjusted_reduction_quantity(
                fallback.reduction_remaining,
                lot.quantity,
                change.quantity,
                state.lot_size if state else 0,
            ),
        })
    assert targets is not None
    adjusted = adjust_flag_exit_target(
        market,
        symbol=lot.symbol,
        session=session,
        target=FlagExitTarget(
            reference_price=float(targets.reference_price),
            lower_price=float(targets.lower.limit_price),
            upper_price=float(targets.upper.limit_price),
            lower_quantity=targets.lower.remaining_quantity,
            upper_quantity=targets.upper.remaining_quantity,
            exact_reference_price=targets.reference_price,
            lower_unrounded_price=targets.lower.unrounded_price,
            upper_unrounded_price=targets.upper.unrounded_price,
        ),
        lower_remaining_quantity=targets.lower.remaining_quantity,
        upper_remaining_quantity=targets.upper.remaining_quantity,
        quantity=change.quantity,
        lot_size=state.lot_size if state else 0,
    )
    result = _paper_targets(adjusted)
    if isinstance(result, str):
        return result
    return result.model_copy(update={
        "day30_lower_filled": targets.day30_lower_filled,
        "day30_decided_on": targets.day30_decided_on,
        "reduction_remaining": adjusted_reduction_quantity(
            targets.reduction_remaining, lot.quantity, change.quantity, state.lot_size
        ) if state is not None else 0,
    })


def close_exit_targets(
    lots: tuple[PaperLot, ...], market: DatasetSnapshot, session: date,
    *, reference: OperatorReference | None = None,
) -> tuple[PaperLot, ...]:
    closing = bisect_right(market.calendar, session)
    updated = []
    for lot in lots:
        sell_rule = _sell_rule(lot.strategy_version, reference)
        if sell_rule is not None:
            acquired = bisect_left(market.calendar, lot.acquired_on)
            held = closing - acquired
            targets = lot.exit_targets
            fallback = lot.exit_target_fallback
            if held == 30 and lot.quantity:
                state = market.state_at(lot.symbol, session)
                valid_close = (
                    state is not None and state.listed and not state.suspended
                    and lot.price_as_of == session and lot.valuation_status == "current"
                    and lot.price is not None
                )
                close_price = Decimal(str(lot.price)) if valid_close else None
                lot_size = state.lot_size if state else 0
                if (
                    targets is not None
                    and targets.day30_lower_filled is not None
                    and targets.day30_decided_on is None
                ):
                    pending = day30_reduction_quantity(
                        held,
                        close_price=close_price,
                        reference_price=targets.reference_price,
                        lower_filled=targets.day30_lower_filled,
                        quantity=lot.quantity,
                        lot_size=lot_size,
                    )
                    lot = lot.model_copy(update={"exit_targets": targets.model_copy(update={
                        "day30_decided_on": session, "reduction_remaining": pending,
                    })})
                elif (
                    fallback is not None
                    and fallback.day30_lower_filled is not None
                    and fallback.day30_decided_on is None
                ):
                    pending = day30_reduction_quantity(
                        held,
                        close_price=close_price,
                        reference_price=fallback.reference_price,
                        lower_filled=fallback.day30_lower_filled,
                        quantity=lot.quantity,
                        lot_size=lot_size,
                    )
                    lot = lot.model_copy(update={"exit_target_fallback": fallback.model_copy(
                        update={"day30_decided_on": session, "reduction_remaining": pending}
                    )})
            if held >= sell_rule.backstop_sessions:
                lot = lot.model_copy(update={
                    "exit_targets": None,
                    "exit_target_fallback": None,
                })
        updated.append(lot)
    return tuple(updated)


def project_exit_targets(
    position: AccountPosition,
    targets: PaperExitTargets | PaperFallbackExitTargets,
) -> AccountPosition:
    if isinstance(targets, PaperFallbackExitTargets):
        return position.model_copy(update={"target_exit": TargetExitProjection(
            fallback_reason=targets.reason,
            reference_price=float(targets.reference_price),
            exact_reference_price=targets.reference_price,
            reduction_remaining=targets.reduction_remaining,
        )})

    def project(name: Literal["lower", "upper"]) -> TargetExitTier:
        tier = targets.tier(name)
        return TargetExitTier(
            price=float(tier.limit_price),
            remaining_quantity=tier.remaining_quantity,
            unrounded_price=tier.unrounded_price,
        )

    target = TargetExitProjection(
        reference_price=float(targets.reference_price),
        lower=project("lower"),
        upper=project("upper"),
        exact_reference_price=targets.reference_price,
        reduction_remaining=targets.reduction_remaining,
    )
    return position.model_copy(update={"target_exit": target})
