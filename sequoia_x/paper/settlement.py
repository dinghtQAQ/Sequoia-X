"""按已提交的 DAY 单使用研究原语撮合、记账和对账。"""

from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from typing import Literal

from pydantic import ValidationError

from sequoia_x.planning.exit_targets import reduction_allocations
from sequoia_x.planning.models import (
    AccountOrder,
    AccountPosition,
    AccountSnapshot,
    TargetExitProjection,
)
from sequoia_x.research.dataset import CorporateAction, DailyBar, DatasetSnapshot, SecurityState
from sequoia_x.research.entry_allocation import cash_amount
from sequoia_x.research.entry_limit_execution import (
    BELOW_SESSION_LIMIT_DOWN,
    MODELED_LIMIT_REJECTIONS,
    match_limited_buy,
    prepare_limited_buy,
)
from sequoia_x.research.replay import (
    DAY_LIMIT_NOT_REACHED,
    DAY_LIMIT_ONLY_TOUCHED,
    TARGET_ABOVE_LIMIT_UP,
    ActionAdjustment,
    ExecutionPolicy,
    FillAttempt,
    OpeningFillBasis,
    TargetMatching,
    apply_corporate_actions,
    mark_position,
    quote_day_limit_sell,
    quote_open_fill,
)

from .models import (
    ExitTargetTier,
    PaperAction,
    PaperConfig,
    PaperDay,
    PaperExitTargets,
    PaperFallbackExitTargets,
    PaperLot,
    PaperOrder,
    PaperOrderResult,
    PaperShareRelease,
)

PAPER_SOURCE = "sequoia-x-paper"
ZERO = Decimal("0.00")
OPENING_BELOW_TARGET = "opening_below_target_limit"
ExitTargetUpdate = PaperExitTargets | PaperFallbackExitTargets | str | None
InitializeExitTargets = Callable[
    [PaperLot, PaperOrder, FillAttempt, DatasetSnapshot], ExitTargetUpdate
]
AdjustExitTargets = Callable[
    [PaperLot, ActionAdjustment, DatasetSnapshot, date], ExitTargetUpdate
]
ProjectExitTargets = Callable[
    [AccountPosition, PaperExitTargets | PaperFallbackExitTargets],
    AccountPosition,
]

# Normal limits in the research model also count as covered observations.
_COVERED_EXECUTION = {
    "daily_volume_is_simulation_upper_bound",
    "not_tradable",
    "t_plus_one",
    "shares_not_yet_listed",
    "insufficient_cash_at_limit_or_lot",
    "open_at_limit_up",
    "open_at_limit_down",
    "slipped_price_outside_observed_range",
    "slipped_price_outside_price_limits",
    "insufficient_capacity_or_lot",
    "insufficient_cash_for_execution_costs",
    TARGET_ABOVE_LIMIT_UP,
    OPENING_BELOW_TARGET,
    DAY_LIMIT_NOT_REACHED,
    DAY_LIMIT_ONLY_TOUCHED,
} | set(MODELED_LIMIT_REJECTIONS) | {BELOW_SESSION_LIMIT_DOWN}


def uncovered_reason(reason: str | None) -> bool:
    return reason is not None and reason not in _COVERED_EXECUTION


class ReconciliationError(ValueError):
    """输入与事前申报或账目不可对账。"""


@dataclass(frozen=True)
class Settlement:
    cash: Decimal
    costs: Decimal
    lots: tuple[PaperLot, ...]
    orders: tuple[PaperOrderResult, ...]
    actions: tuple[PaperAction, ...]

    @property
    def market_value(self) -> Decimal:
        return sum((lot.market_value for lot in self.lots), ZERO)

    @property
    def receivables_value(self) -> Decimal:
        return sum(
            (cash_amount(item.amount) for lot in self.lots for item in lot.receivables), ZERO
        )

    @property
    def nav(self) -> Decimal:
        return self.cash + self.market_value + self.receivables_value


def account_snapshot(
    config: PaperConfig,
    at: datetime,
    lots: tuple[PaperLot, ...],
    orders: tuple[AccountOrder, ...],
    cash: Decimal,
    nav: Decimal,
    *,
    project_exit_targets: ProjectExitTargets | None = None,
) -> AccountSnapshot:
    positions = []
    for lot in lots:
        if not lot.quantity:
            continue
        position = AccountPosition(
            position_id=lot.position_id,
            signal_id=lot.signal_id,
            symbol=lot.symbol,
            strategy_version=lot.strategy_version,
            signal_date=lot.signal_date,
            acquired_on=lot.acquired_on,
            quantity=lot.quantity,
            available_quantity=lot.sellable_quantity(at.date()),
        )
        if project_exit_targets is not None and lot.exit_targets is not None:
            position = project_exit_targets(position, lot.exit_targets)
        elif project_exit_targets is not None and lot.exit_target_fallback is not None:
            position = project_exit_targets(position, lot.exit_target_fallback)
        elif project_exit_targets is not None and lot.exit_target_fallback_reason:
            fallback = TargetExitProjection(fallback_reason=lot.exit_target_fallback_reason)
            position = position.model_copy(update={"target_exit": fallback})
        positions.append(position)
    return AccountSnapshot(
        account_id=config.account_id,
        source=PAPER_SOURCE,
        evidence_kind="paper_trading",
        as_of=at,
        complete=True,
        available_cash=float(cash),
        nav=float(nav),
        positions=tuple(positions),
        orders=orders,
    )


def account_orders(
    results: tuple[PaperOrderResult, ...], session: date
) -> tuple[AccountOrder, ...]:
    orders = []
    for result in results:
        order = result.order
        terms = order.terms
        if not terms.planned_quantity or result.status == "excluded":
            continue
        status: Literal["filled", "cancelled", "expired"] = "expired"
        if result.status in ("filled", "cancelled"):
            status = result.status
        orders.append(
            AccountOrder(
                order_id=order.order_id,
                symbol=order.symbol,
                strategy_version=order.strategy_version,
                signal_id=order.signal_id,
                signal_date=order.signal_date,
                side=terms.side,
                valid_on=session,
                quantity=terms.planned_quantity,
                cash_budget=terms.cash_budget if terms.side == "buy" else None,
                status=status,
                target_tier=order.exit_target_tier,
            )
        )
    return tuple(orders)


def outstanding(lots: tuple[PaperLot, ...]) -> tuple[PaperLot, ...]:
    return tuple(lot for lot in lots if lot.quantity or lot.receivables)


def _validated_targets(
    lot: PaperLot,
    targets: PaperExitTargets | None,
    quantity: int,
) -> PaperExitTargets | None:
    if targets is None:
        return None
    try:
        targets = PaperExitTargets.model_validate(targets.model_dump())
    except ValidationError as error:
        raise ReconciliationError(f"{lot.symbol}: 止盈档位状态无效") from error
    if targets.remaining_quantity != quantity:
        raise ReconciliationError(f"{lot.symbol}: 两档止盈余量合计与持仓不一致")
    return targets


def _validated_fallback(
    lot: PaperLot,
    fallback: PaperFallbackExitTargets | None,
    quantity: int,
) -> PaperFallbackExitTargets | None:
    if fallback is None:
        return None
    try:
        fallback = PaperFallbackExitTargets.model_validate(fallback.model_dump())
    except ValidationError as error:
        raise ReconciliationError(f"{lot.symbol}: 无目标价退出状态无效") from error
    if fallback.reduction_remaining > quantity:
        raise ReconciliationError(f"{lot.symbol}: 无目标价减仓余量超过持仓")
    return fallback


def initialize_lot_exit_state(
    lot: PaperLot, update: ExitTargetUpdate, day30_reduce: bool,
) -> PaperLot:
    targets = update if isinstance(update, PaperExitTargets) else None
    fallback = update if isinstance(update, PaperFallbackExitTargets) else None
    if targets is not None and day30_reduce:
        targets = targets.model_copy(update={"day30_lower_filled": False})
    if fallback is not None and day30_reduce:
        fallback = fallback.model_copy(update={"day30_lower_filled": False})
    return lot.model_copy(update={
        "exit_targets": _validated_targets(lot, targets, lot.quantity),
        "exit_target_fallback_reason": fallback.reason if fallback else (
            update if isinstance(update, str) else None
        ),
        "exit_target_fallback": _validated_fallback(lot, fallback, lot.quantity),
    })


def _share_releases(
    releases: tuple[PaperShareRelease, ...],
    session: date,
    before: int,
    after: int,
    action: CorporateAction | None,
) -> tuple[PaperShareRelease, ...]:
    pending = tuple(release for release in releases if release.listed_on > session)
    if after == before:
        return pending
    if action is None or Decimal(str(action.share_multiplier)) * before != after:
        raise ReconciliationError("持仓股数变动缺少可核对的公司行动")
    if after > before:
        if action.share_available_on is not None and action.share_available_on > session:
            return (*pending, PaperShareRelease(
                listed_on=action.share_available_on, quantity=after - before,
            ))
        return pending
    adjusted = []
    for release in pending:
        quantity, fraction = divmod(release.quantity * after, before)
        if fraction:
            raise ReconciliationError("公司行动后的待上市股份含未核实零股")
        if quantity:
            adjusted.append(release.model_copy(update={"quantity": quantity}))
    return tuple(adjusted)


def restore_unlisted_shares(
    lots: tuple[PaperLot, ...], days: tuple[PaperDay, ...], market: DatasetSnapshot, session: date,
) -> tuple[PaperLot, ...]:
    """从已入账的股数变动和同一行动 ID 补回旧批次仍未上市的股份。"""
    actions_by_event = {
        f"corporate_action:{action.action_id}": action
        for action in market.actions if action.share_multiplier != 1
    }
    restored = []
    for lot in lots:
        if not lot.quantity or lot.unlisted_shares:
            restored.append(lot)
            continue
        pending = ()
        changes = []
        for day in reversed(days):
            if day.session <= lot.acquired_on:
                break
            previous = next((item for item in day.lots if item.signal_id == lot.signal_id), None)
            if previous is not None and previous.unlisted_shares:
                pending = previous.unlisted_shares
                break
            changes.extend((day.session, action) for action in day.actions if (
                action.signal_id == lot.signal_id and action.quantity_before != action.quantity_after
            ))
        for on, change in reversed(changes):
            matching = tuple(
                action for event in change.events
                if (action := actions_by_event.get(event)) is not None
                and action.ex_date == on and action.available_on <= on and action.symbol == lot.symbol
            )
            if len(matching) != 1:
                raise ReconciliationError(f"{lot.symbol}: 旧账本缺少可核对的公司行动 {on}")
            pending = _share_releases(
                pending, on, change.quantity_before, change.quantity_after, matching[0],
            )
        pending = tuple(release for release in pending if release.listed_on > session)
        if sum(release.quantity for release in pending) > lot.quantity:
            raise ReconciliationError(f"{lot.symbol}: 旧账本剩余持仓不足以覆盖待上市股份")
        restored.append(lot.model_copy(update={"unlisted_shares": pending}) if pending else lot)
    return tuple(restored)


def adjust_lots(
    lots: tuple[PaperLot, ...],
    market: DatasetSnapshot,
    session: date,
    *,
    adjust_exit_targets: AdjustExitTargets | None = None,
) -> tuple[tuple[PaperLot, ...], tuple[PaperAction, ...]]:
    """对已启用的档位传入调整前批次与公司行动结果，回调可返回 None 结束档位。"""
    updated = []
    actions = []
    share_actions = {
        action.symbol: action for action in market.actions
        if action.ex_date == session and action.share_multiplier != 1
    }
    for lot in lots:
        before = lot.quantity
        change = apply_corporate_actions(market, lot.symbol, session, before, lot.receivables)
        if change.reasons:
            raise ReconciliationError(f"{lot.symbol}: " + "、".join(change.reasons))
        targets = _validated_targets(lot, lot.exit_targets, before)
        fallback_state = _validated_fallback(lot, lot.exit_target_fallback, before)
        fallback_reason = lot.exit_target_fallback_reason
        if (targets is not None or fallback_state is not None) and before:
            ex_date = any(event.startswith("corporate_action:") for event in change.events)
            if adjust_exit_targets is None:
                if ex_date:
                    raise ReconciliationError(f"{lot.symbol}: 公司行动缺少止盈目标调整")
            else:
                update = adjust_exit_targets(lot, change, market, session)
                if isinstance(update, str):
                    fallback_reason = update
                    fallback_state = None
                    targets = None
                elif isinstance(update, PaperFallbackExitTargets):
                    fallback_state = _validated_fallback(lot, update, change.quantity)
                    fallback_reason = update.reason
                    targets = None
                else:
                    adjusted = _validated_targets(lot, update, change.quantity)
                    if adjusted is not None:
                        if targets is None:
                            raise ReconciliationError(
                                f"{lot.symbol}: 无目标价回退不能恢复两档卖价"
                            )
                        if adjusted != targets and not ex_date:
                            raise ReconciliationError(f"{lot.symbol}: 无公司行动不能修改止盈档位")
                        if any(
                            not before_tier.remaining_quantity and after_tier.remaining_quantity
                            for before_tier, after_tier in (
                                (targets.lower, adjusted.lower),
                                (targets.upper, adjusted.upper),
                            )
                        ):
                            raise ReconciliationError(
                                f"{lot.symbol}: 已成交完毕的止盈档位不能恢复余量"
                            )
                    targets = adjusted
                    if fallback_state is not None and update is None:
                        fallback_reason = fallback_state.reason
                        fallback_state = None
        distribution = cash_amount(change.distribution_accrual)
        withholding = cash_amount(change.withholding_tax)
        updated.append(
            lot.model_copy(
                update={
                    "quantity": change.quantity,
                    "unlisted_shares": _share_releases(
                        lot.unlisted_shares, session, before, change.quantity,
                        share_actions.get(lot.symbol),
                    ),
                    "receivables": change.receivables,
                    "distributions": lot.distributions + distribution,
                    "costs": lot.costs + withholding,
                    "market_value": cash_amount(change.carry_market_value(lot.market_value)),
                    "exit_targets": targets,
                    "exit_target_fallback_reason": fallback_reason,
                    "exit_target_fallback": fallback_state,
                }
            )
        )
        if change.events:
            actions.append(
                PaperAction(
                    signal_id=lot.signal_id,
                    symbol=lot.symbol,
                    quantity_before=before,
                    quantity_after=change.quantity,
                    cash_delta=cash_amount(change.cash_delta),
                    distribution_accrual=distribution,
                    withholding_tax=withholding,
                    events=change.events,
                )
            )
    return tuple(updated), tuple(actions)


def quote_target_sell(
    bar: DailyBar | None,
    state: SecurityState | None,
    quantity: int,
    target_price: Decimal,
    execution: ExecutionPolicy,
    *,
    acquired_on: date | None,
    requested_quantity: int | None = None,
    used_volume: int = 0,
    fee_cash: Decimal = ZERO,
    matching: TargetMatching = "open_only",
    opening_fill_basis: OpeningFillBasis = "daily_range",
) -> FillAttempt:
    """对冻结的目标卖单使用选定的开盘或全天口径。

    ``quantity`` 是实际申报量；``requested_quantity`` 仅用于保留请求与未报数量。
    只有 bounded 且双限完整时才核对目标与跌停/涨停边界。
    """
    if (
        not target_price.is_finite()
        or target_price <= ZERO
        or cash_amount(target_price) != target_price
    ):
        raise ValueError("止盈限价须为正数且按分报价")
    requested = quantity if requested_quantity is None else requested_quantity
    if requested < quantity:
        raise ValueError("止盈卖单实报数量不能超过请求数量")
    if matching in ("day_strict", "day_touch"):
        fill = quote_day_limit_sell(
            bar, state, quantity, target_price, float(fee_cash), execution,
            acquired_on=acquired_on, used_volume=used_volume, fill_on_touch=matching == "day_touch",
            opening_fill_basis=opening_fill_basis,
        )
        return fill.model_copy(update={
            "requested_quantity": requested,
            "unsubmitted_quantity": requested - fill.submitted_quantity,
        })
    if matching != "open_only":
        raise ValueError("未知止盈卖单撮合口径")
    fill = quote_open_fill(
        bar,
        state,
        "sell",
        quantity,
        float(fee_cash),
        execution,
        acquired_on=acquired_on,
        used_volume=used_volume,
        opening_fill_basis=opening_fill_basis,
    )
    fill = fill.model_copy(
        update={
            "requested_quantity": requested,
            "unsubmitted_quantity": requested - fill.submitted_quantity,
        }
    )
    if (
        state is None
        or state.limit_rule != "bounded"
        or state.limit_up is None
        or state.limit_down is None
        or not fill.submitted_quantity
    ):
        return fill.model_copy(update={"limit_price": float(target_price)})
    limit_up = Decimal(str(state.limit_up))
    limit_down = Decimal(str(state.limit_down))
    if target_price > limit_up:
        return FillAttempt(
            session=fill.session,
            symbol=fill.symbol,
            side="sell",
            requested_quantity=requested,
            unsubmitted_quantity=requested,
            limit_price=float(target_price),
            reason=TARGET_ABOVE_LIMIT_UP,
        )
    limit = max(target_price, limit_down)
    fill = fill.model_copy(update={"limit_price": float(limit)})
    if fill.submitted_quantity != quantity:
        raise ReconciliationError(f"{fill.symbol}: 止盈卖单申报数量不能改变")
    if fill.price is not None and Decimal(str(fill.price)) < limit:
        return FillAttempt(
            session=fill.session,
            symbol=fill.symbol,
            side="sell",
            requested_quantity=requested,
            submitted_quantity=fill.submitted_quantity,
            unsubmitted_quantity=requested - fill.submitted_quantity,
            reserved_quantity=fill.reserved_quantity,
            released_quantity=fill.submitted_quantity,
            market_price=fill.market_price,
            limit_price=float(limit),
            reason=OPENING_BELOW_TARGET,
        )
    return fill


def submission_gaps(
    orders: tuple[PaperOrder, ...],
    lots: tuple[PaperLot, ...],
    execution: ExecutionPolicy,
    opening_fill_basis: OpeningFillBasis = "daily_range",
) -> tuple[str, ...]:
    positions = {lot.signal_id: lot for lot in lots}
    gaps = []
    for order in orders:
        terms = order.terms
        if terms.planned_quantity or not terms.requested_quantity:
            continue
        if terms.rules is None:
            gaps.append(f"{order.symbol}:{terms.side}:missing_submission_rules")
            continue
        if (terms.rules.symbol, terms.rules.effective_date) != (order.symbol, terms.session):
            gaps.append(f"{order.symbol}:{terms.side}:state_date_or_symbol_mismatch")
            continue
        lot = positions.get(order.signal_id)
        acquired_on = lot.acquired_on if lot is not None else None
        if terms.side == "buy" and terms.strategy_buy_limit is not None:
            _, checked = prepare_limited_buy(
                terms.rules,
                terms.requested_quantity,
                cash_amount(terms.cash_budget),
                Decimal(str(terms.strategy_buy_limit)),
                execution,
            )
        elif order.exit_target_tier is not None:
            if lot is None or lot.exit_targets is None:
                gaps.append(f"{order.symbol}:sell:missing_exit_target")
                continue
            checked = quote_target_sell(
                None,
                terms.rules,
                terms.requested_quantity,
                lot.exit_targets.tier(order.exit_target_tier).limit_price,
                execution,
                acquired_on=acquired_on,
                opening_fill_basis=opening_fill_basis,
            )
        else:
            checked = quote_open_fill(
                None,
                terms.rules,
                terms.side,
                terms.requested_quantity,
                terms.cash_budget,
                execution,
                acquired_on=acquired_on,
                opening_fill_basis=opening_fill_basis,
            )
        if not checked.submitted_quantity and uncovered_reason(checked.reason):
            gaps.append(f"{order.symbol}:{terms.side}:{checked.reason}")
    return tuple(dict.fromkeys(gaps))


def _validate_sell_orders(
    orders: tuple[PaperOrder, ...], lots: dict[str, PaperLot], session: date,
) -> None:
    quantities: dict[str, int] = defaultdict(int)
    seen_tiers: set[tuple[str, ExitTargetTier]] = set()
    seen_reductions: set[str] = set()
    for order in orders:
        terms = order.terms
        if terms.side != "sell" or not (terms.requested_quantity or terms.planned_quantity):
            continue
        lot = lots.get(order.signal_id)
        tier = order.exit_target_tier
        if tier is not None or terms.day30_reduction:
            if lot is None:
                raise ReconciliationError(f"{order.symbol}: 止盈订单缺少对应持仓")
            if (lot.symbol, lot.strategy_version, lot.signal_date) != (
                order.symbol, order.strategy_version, order.signal_date
            ):
                raise ReconciliationError(f"{order.symbol}: 止盈订单与持仓信号不一致")
            targets = lot.exit_targets
            if terms.day30_reduction:
                duplicate = order.signal_id in seen_reductions
                seen_reductions.add(order.signal_id)
                if targets is not None:
                    remaining = targets.reduction_remaining
                elif lot.exit_target_fallback is not None:
                    remaining = lot.exit_target_fallback.reduction_remaining
                else:
                    raise ReconciliationError(f"{order.symbol}: 减仓订单缺少冻结退出状态")
            else:
                if targets is None:
                    raise ReconciliationError(f"{order.symbol}: 止盈订单缺少对应持仓档位")
                assert tier is not None
                key = (order.signal_id, tier)
                duplicate = key in seen_tiers
                seen_tiers.add(key)
                reserved = reduction_allocations(
                    targets.reduction_remaining,
                    targets.lower.remaining_quantity, targets.upper.remaining_quantity,
                )
                remaining = targets.tier(tier).remaining_quantity - reserved[int(tier == "upper")]
            if (
                duplicate
                or terms.planned_quantity > terms.requested_quantity
                or terms.planned_quantity > remaining
                or terms.planned_quantity % 100
            ):
                raise ReconciliationError(f"{order.symbol}: 止盈订单重复或数量与档位余量不符")
        elif lot is not None and lot.exit_targets is not None and terms.planned_quantity:
            raise ReconciliationError(f"{order.symbol}: 原期限卖单须先结束止盈档位")
        quantities[order.signal_id] += terms.planned_quantity
        if terms.planned_quantity and (
            lot is None or quantities[order.signal_id] > lot.sellable_quantity(session)
        ):
            raise ReconciliationError(f"{order.symbol}: 申报卖出数量超过该信号批次可卖股数")


def _matching_priority(order: PaperOrder, bars: dict[str, DailyBar]) -> tuple[int, str, int]:
    if order.terms.side == "buy":
        return (2, "", 0)
    if order.terms.day30_reduction:
        return (0, order.signal_id, -1)
    if order.exit_target_tier is None:
        return (1, "", 0)
    bar = bars.get(order.symbol)
    intraday = (
        order.terms.target_matching != "open_only" and bar is not None and bar.open is not None
        and order.terms.limit_price is not None and bar.open <= order.terms.limit_price
    )
    return (3 if intraday else 0, order.signal_id, int(order.exit_target_tier == "upper"))


def _suspended_fill(order: PaperOrder, state: SecurityState) -> FillAttempt:
    terms = order.terms
    reserved_cash = cash_amount(terms.submission_reserved_cash or 0)
    return FillAttempt(
        session=state.effective_date,
        symbol=order.symbol,
        side=terms.side,
        requested_quantity=terms.requested_quantity,
        submitted_quantity=terms.planned_quantity,
        unsubmitted_quantity=terms.requested_quantity - terms.planned_quantity,
        limit_price=terms.limit_price,
        reserved_cash=float(reserved_cash) if terms.side == "buy" else 0,
        released_cash=float(reserved_cash) if terms.side == "buy" else 0,
        reserved_quantity=terms.planned_quantity if terms.side == "sell" else 0,
        released_quantity=terms.planned_quantity if terms.side == "sell" else 0,
        reason="not_tradable",
    )


def _match(
    order: PaperOrder,
    bar: DailyBar | None,
    state: SecurityState | None,
    lot: PaperLot | None,
    execution: ExecutionPolicy,
    fee_cash: Decimal,
    used_volume: int,
    opening_fill_basis: OpeningFillBasis,
) -> PaperOrderResult:
    terms = order.terms
    if not terms.planned_quantity:
        return PaperOrderResult(
            order=order,
            status="rejected",
            reasons=order.reasons or ("unsubmitted",),
            market_bar=bar,
            market_state=state,
        )
    frozen_state = terms.rules
    if frozen_state is None or state is None:
        raise ReconciliationError(f"{order.symbol}: 已申报订单缺少与行情可核对的申报规则")
    if (
        (state.symbol, state.effective_date) != (order.symbol, terms.session)
        or (frozen_state.symbol, frozen_state.effective_date) != (order.symbol, terms.session)
        or state.available_on > state.effective_date
    ):
        raise ReconciliationError(f"{order.symbol}: 实际市场规则与事前申报不一致")
    if terms.side == "buy" and lot is not None:
        raise ReconciliationError(f"{order.symbol}: 同一信号不能重复入账")
    if state.suspended:
        fill = _suspended_fill(order, state)
        reasons = [fill.reason]
        if fill.quantity < fill.submitted_quantity:
            reasons.append(
                "entry_remainder_expired" if terms.side == "buy" else "exit_remainder"
            )
        return PaperOrderResult(
            order=order,
            status="unfilled",
            reasons=tuple(reasons),
            fill=fill,
            market_bar=bar,
            market_state=state,
            released_cash=cash_amount(fill.released_cash),
        )
    if frozen_state.model_dump(exclude={"available_on", "suspended"}) != state.model_dump(
        exclude={"available_on", "suspended"}
    ):
        raise ReconciliationError(f"{order.symbol}: 实际市场规则与事前申报不一致")
    budget = cash_amount(terms.submission_reserved_cash or 0) if terms.side == "buy" else fee_cash
    if terms.side == "buy" and terms.strategy_buy_limit is not None:
        try:
            matching_cash, submission = prepare_limited_buy(
                frozen_state,
                terms.requested_quantity,
                budget,
                Decimal(str(terms.strategy_buy_limit)),
                execution,
            )
            if (
                submission.submitted_quantity != terms.planned_quantity
                or submission.limit_price != terms.limit_price
                or cash_amount(submission.reserved_cash) != budget
            ):
                raise ReconciliationError(f"{order.symbol}: 限价申报不能按冻结资金与上限复算")
            fill = match_limited_buy(
                submission,
                bar,
                frozen_state,
                matching_cash,
                execution,
                used_volume=used_volume,
                opening_fill_basis=opening_fill_basis,
            )
        except ArithmeticError as error:
            raise ReconciliationError(f"{order.symbol}: {error}") from error
    elif order.exit_target_tier is not None:
        assert lot is not None and lot.exit_targets is not None
        target = lot.exit_targets.tier(order.exit_target_tier).limit_price
        if terms.target_price is None or Decimal(str(terms.target_price)) != target:
            raise ReconciliationError(f"{order.symbol}: 止盈订单目标价与冻结档位不一致")
        if (
            frozen_state.limit_rule == "bounded"
            and frozen_state.limit_up is not None
            and frozen_state.limit_down is not None
            and target <= Decimal(str(frozen_state.limit_up))
        ):
            submitted_limit = max(target, Decimal(str(frozen_state.limit_down)))
            if (
                terms.limit_price is None
                or Decimal(str(terms.limit_price)) != submitted_limit
            ):
                raise ReconciliationError(
                    f"{order.symbol}: 止盈订单实报限价与冻结目标/跌停不一致"
                )
        fill = quote_target_sell(
            bar,
            frozen_state,
            terms.planned_quantity,
            target,
            execution,
            acquired_on=lot.acquired_on,
            requested_quantity=terms.requested_quantity,
            used_volume=used_volume,
            fee_cash=fee_cash,
            matching=terms.target_matching,
            opening_fill_basis=opening_fill_basis,
        )
    else:
        fill = quote_open_fill(
            bar,
            frozen_state,
            terms.side,
            terms.requested_quantity,
            float(budget),
            execution,
            acquired_on=lot.acquired_on if lot else None,
            used_volume=used_volume,
            opening_fill_basis=opening_fill_basis,
        )
    if order.exit_target_tier is not None and not fill.submitted_quantity:
        return PaperOrderResult(
            order=order,
            status="rejected",
            reasons=(fill.reason,),
            fill=fill,
            market_bar=bar,
            market_state=state,
            released_cash=cash_amount(fill.released_cash),
        )
    if (
        fill.submitted_quantity != terms.planned_quantity
        or fill.limit_price != terms.limit_price
        or (terms.side == "buy" and cash_amount(fill.reserved_cash) != budget)
        or fill.quantity > terms.planned_quantity
    ):
        raise ReconciliationError(f"{order.symbol}: 事后撮合改变了事前申报或资金冻结")
    reasons = [fill.reason]
    if fill.quantity < fill.submitted_quantity:
        reasons.append("entry_remainder_expired" if terms.side == "buy" else "exit_remainder")
    return PaperOrderResult(
        order=order,
        status=fill.status,
        reasons=tuple(reasons),
        fill=fill,
        market_bar=bar,
        market_state=state,
        released_cash=cash_amount(fill.released_cash),
    )


def _mark(
    lots: dict[str, PaperLot],
    market: DatasetSnapshot,
    session: date,
    bars: dict[str, DailyBar],
    execution: ExecutionPolicy | None,
    fee_cash: Decimal,
    used_volume: dict[str, int],
    opening_fill_basis: OpeningFillBasis,
) -> tuple[PaperLot, ...]:
    result = []
    for lot in sorted(lots.values(), key=lambda entry: entry.position_id):
        if not lot.quantity:
            result.append(lot)
            continue
        mark = mark_position(market, lot.symbol, session, lot.quantity)
        values: dict[str, object] = {"valuation_status": mark.status}
        if mark.status == "current" and mark.value is not None:
            values.update(
                market_value=cash_amount(mark.value), price=mark.price, price_as_of=mark.as_of
            )
        elif mark.status == "unreliable":
            values.update(price=None, price_as_of=mark.as_of)
        sellable = lot.sellable_quantity(session)
        if not sellable and lot.acquired_on < session:
            values.update(
                unavailable_to_exit=lot.quantity, exit_preview_reason="shares_not_yet_listed",
            )
        elif execution is not None:
            preview = quote_open_fill(
                bars.get(lot.symbol),
                market.state_at(lot.symbol, session),
                "sell",
                sellable if lot.acquired_on < session else lot.quantity,
                float(fee_cash),
                execution,
                acquired_on=lot.acquired_on,
                used_volume=used_volume[lot.symbol],
                opening_fill_basis=opening_fill_basis,
            )
            used_volume[lot.symbol] += preview.quantity
            fee_cash += min(ZERO, cash_amount(preview.cash_delta))
            values.update(
                unavailable_to_exit=lot.quantity - preview.quantity,
                exit_preview_reason=preview.reason,
            )
        result.append(lot.model_copy(update=values))
    return tuple(result)


def settle(
    previous_cash: Decimal,
    prior_lots: tuple[PaperLot, ...],
    orders: tuple[PaperOrder, ...],
    market: DatasetSnapshot,
    session: date,
    execution: ExecutionPolicy | None,
    *,
    cancellations: set[str],
    excluded: bool,
    initialize_exit_targets: InitializeExitTargets | None = None,
    day30_reduce: bool = False,
    adjust_exit_targets: AdjustExitTargets | None = None,
    opening_fill_basis: OpeningFillBasis = "daily_range",
) -> Settlement:
    """按冻结订单结算，实际买入成交后可初始化该批次的止盈档位。"""
    if len({order.order_id for order in orders}) != len(orders):
        raise ReconciliationError("申报批次的订单编号不能重复")
    opening, actions = adjust_lots(
        prior_lots, market, session, adjust_exit_targets=adjust_exit_targets
    )
    lots = {lot.signal_id: lot for lot in opening}
    if not excluded:
        _validate_sell_orders(
            tuple(order for order in orders if order.order_id not in cancellations), lots, session,
        )
    cash = previous_cash + sum((action.cash_delta for action in actions), ZERO)
    costs = sum((action.withholding_tax for action in actions), ZERO)
    fee_cash = previous_cash - sum(
        (
            cash_amount(order.terms.submission_reserved_cash or 0)
            for order in orders
            if not excluded and order.order_id not in cancellations
        ),
        ZERO,
    )
    if fee_cash < ZERO or (orders and execution is None):
        raise ReconciliationError("申报批次的资金冻结或成本契约未通过")
    bars = {bar.symbol: bar for bar in market.bars_as_of(session) if bar.date == session}
    used_volume: dict[str, int] = defaultdict(int)
    results = []
    for order in sorted(orders, key=lambda order: _matching_priority(order, bars)):
        assert execution is not None
        symbol, signal_id = order.symbol, order.signal_id
        lot = lots.get(signal_id)
        if order.order_id in cancellations:
            results.append(
                PaperOrderResult(
                    order=order,
                    status="cancelled",
                    reasons=("operator_cancelled_before_auction",),
                    market_bar=None,
                    market_state=None,
                    released_cash=cash_amount(order.terms.submission_reserved_cash or 0),
                )
            )
            continue
        state = market.state_at(symbol, session)
        if excluded and order.terms.planned_quantity:
            results.append(
                PaperOrderResult(
                    order=order,
                    status="excluded",
                    reasons=("verified_submission_deviation",),
                    market_bar=bars.get(symbol),
                    market_state=state,
                    released_cash=cash_amount(order.terms.submission_reserved_cash or 0),
                )
            )
            continue
        result = _match(
            order,
            bars.get(symbol),
            state,
            lot,
            execution,
            fee_cash,
            used_volume[symbol],
            opening_fill_basis,
        )
        results.append(result)
        fill = result.fill
        if not fill or not fill.quantity:
            continue
        delta = cash_amount(fill.cash_delta)
        cost = sum(
            (
                cash_amount(x)
                for x in (
                    fill.commission,
                    fill.stamp_tax,
                    fill.transfer_fee,
                    fill.slippage_cost,
                )
            ),
            ZERO,
        )
        cash += delta
        costs += cost
        used_volume[symbol] += fill.quantity
        if order.terms.side == "buy":
            assert fill.market_price is not None
            bought = PaperLot(
                signal_id=signal_id,
                symbol=symbol,
                strategy_version=order.strategy_version,
                signal_date=order.signal_date,
                acquired_on=session,
                quantity=fill.quantity,
                entry_cash=-delta,
                costs=cost,
                market_value=cash_amount(Decimal(str(fill.market_price)) * fill.quantity),
            )
            if initialize_exit_targets is not None:
                bought = initialize_lot_exit_state(
                    bought, initialize_exit_targets(bought, order, fill, market), day30_reduce,
                )
            lots[signal_id] = bought
        else:
            assert lot is not None and lot.quantity
            remaining = lot.quantity - fill.quantity
            targets = lot.exit_targets
            fallback_targets = lot.exit_target_fallback
            tier = order.exit_target_tier
            if order.terms.day30_reduction:
                if targets is not None:
                    lower, upper = reduction_allocations(
                        fill.quantity,
                        targets.lower.remaining_quantity,
                        targets.upper.remaining_quantity,
                    )
                    targets = targets.model_copy(update={
                        "reduction_remaining": targets.reduction_remaining - fill.quantity,
                        "lower": targets.lower.model_copy(update={
                            "remaining_quantity": targets.lower.remaining_quantity - lower,
                        }),
                        "upper": targets.upper.model_copy(update={
                            "remaining_quantity": targets.upper.remaining_quantity - upper,
                        }),
                    })
                elif fallback_targets is not None:
                    if fill.quantity > fallback_targets.reduction_remaining:
                        raise ReconciliationError(
                            f"{order.symbol}: 无目标价减仓成交超过冻结余量"
                        )
                    fallback_targets = fallback_targets.model_copy(update={
                        "reduction_remaining": (
                            fallback_targets.reduction_remaining - fill.quantity
                        ),
                    })
                else:
                    raise ReconciliationError(f"{order.symbol}: 减仓订单缺少冻结退出状态")
            elif tier is not None:
                assert targets is not None
                if tier == "lower" and targets.day30_lower_filled is False:
                    targets = targets.model_copy(update={"day30_lower_filled": True})
                matched = targets.tier(tier)
                unmatched_quantity = matched.remaining_quantity - fill.quantity
                targets = targets.model_copy(
                    update={
                        tier: matched.model_copy(update={"remaining_quantity": unmatched_quantity})
                    }
                )
            fee_cash += min(ZERO, delta)
            lots[signal_id] = lot.model_copy(
                update={
                    "quantity": remaining,
                    "exit_cash": lot.exit_cash + delta,
                    "costs": lot.costs + cost,
                    "closed_on": session if not remaining else None,
                    "market_value": cash_amount(lot.market_value * remaining / lot.quantity),
                    "unavailable_to_exit": 0,
                    "exit_preview_reason": None,
                    "exit_targets": targets,
                    "exit_target_fallback": fallback_targets,
                }
            )
    marked = _mark(
        lots,
        market,
        session,
        bars,
        execution,
        fee_cash,
        used_volume,
        opening_fill_basis,
    )
    settled = Settlement(cash, costs, marked, tuple(results), actions)
    _reconcile(previous_cash, prior_lots, settled)
    return settled


def _reconcile(
    previous_cash: Decimal, prior_lots: tuple[PaperLot, ...], settled: Settlement
) -> None:
    expected_cash = previous_cash
    quantities = defaultdict(int, {lot.signal_id: lot.quantity for lot in prior_lots})
    for action in settled.actions:
        quantities[action.signal_id] += action.quantity_after - action.quantity_before
        expected_cash += action.cash_delta
    for outcome in settled.orders:
        fill = outcome.fill
        if fill and fill.quantity:
            gross = cash_amount(fill.gross)
            fees = sum(
                (cash_amount(fee) for fee in (fill.commission, fill.stamp_tax, fill.transfer_fee)),
                ZERO,
            )
            expected_delta = (-gross if fill.side == "buy" else gross) - fees
            if expected_delta != cash_amount(fill.cash_delta):
                raise ReconciliationError("成交金额、收费与现金流水不符")
            quantities[outcome.order.signal_id] += (
                fill.quantity if fill.side == "buy" else -fill.quantity
            )
            expected_cash += expected_delta
    actual = {lot.signal_id: lot.quantity for lot in settled.lots if lot.quantity}
    if (
        expected_cash != settled.cash
        or settled.cash < ZERO
        or settled.nav <= ZERO
        or {key: value for key, value in quantities.items() if value} != actual
    ):
        raise ReconciliationError("结算现金、持仓或订单数量不守恒")
