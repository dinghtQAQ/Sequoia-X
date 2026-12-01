"""按已提交的 DAY 单使用研究原语撮合、记账和对账。"""

from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from typing import Literal

from sequoia_x.planning.models import AccountOrder, AccountPosition, AccountSnapshot
from sequoia_x.research.dataset import DailyBar, DatasetSnapshot, SecurityState
from sequoia_x.research.entry_allocation import cash_amount
from sequoia_x.research.entry_limit_execution import (
    BELOW_SESSION_LIMIT_DOWN,
    MODELED_LIMIT_REJECTIONS,
    match_limited_buy,
    prepare_limited_buy,
)
from sequoia_x.research.replay import (
    ExecutionPolicy,
    apply_corporate_actions,
    mark_position,
    quote_open_fill,
)

from .models import PaperAction, PaperConfig, PaperLot, PaperOrder, PaperOrderResult

PAPER_SOURCE = "sequoia-x-paper"
ZERO = Decimal("0.00")

# Normal limits in the research model also count as covered observations.
_COVERED_EXECUTION = {
    "daily_volume_is_simulation_upper_bound",
    "not_tradable",
    "t_plus_one",
    "insufficient_cash_at_limit_or_lot",
    "open_at_limit_up",
    "open_at_limit_down",
    "slipped_price_outside_observed_range",
    "slipped_price_outside_price_limits",
    "insufficient_capacity_or_lot",
    "insufficient_cash_for_execution_costs",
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
) -> AccountSnapshot:
    return AccountSnapshot(
        account_id=config.account_id,
        source=PAPER_SOURCE,
        evidence_kind="paper_trading",
        as_of=at,
        complete=True,
        available_cash=float(cash),
        nav=float(nav),
        positions=tuple(
            AccountPosition(
                position_id=lot.position_id,
                signal_id=lot.signal_id,
                symbol=lot.symbol,
                strategy_version=lot.strategy_version,
                signal_date=lot.signal_date,
                acquired_on=lot.acquired_on,
                quantity=lot.quantity,
                available_quantity=lot.quantity if lot.acquired_on < at.date() else 0,
            )
            for lot in lots
            if lot.quantity
        ),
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
            )
        )
    return tuple(orders)


def outstanding(lots: tuple[PaperLot, ...]) -> tuple[PaperLot, ...]:
    return tuple(lot for lot in lots if lot.quantity or lot.receivables)


def adjust_lots(
    lots: tuple[PaperLot, ...], market: DatasetSnapshot, session: date
) -> tuple[tuple[PaperLot, ...], tuple[PaperAction, ...]]:
    updated = []
    actions = []
    for lot in lots:
        before = lot.quantity
        change = apply_corporate_actions(market, lot.symbol, session, before, lot.receivables)
        if change.reasons:
            raise ReconciliationError(f"{lot.symbol}: " + "、".join(change.reasons))
        distribution = cash_amount(change.distribution_accrual)
        withholding = cash_amount(change.withholding_tax)
        updated.append(
            lot.model_copy(
                update={
                    "quantity": change.quantity,
                    "receivables": change.receivables,
                    "distributions": lot.distributions + distribution,
                    "costs": lot.costs + withholding,
                    "market_value": cash_amount(change.carry_market_value(lot.market_value)),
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


def submission_gaps(
    orders: tuple[PaperOrder, ...],
    lots: tuple[PaperLot, ...],
    execution: ExecutionPolicy,
) -> tuple[str, ...]:
    acquired = {lot.signal_id: lot.acquired_on for lot in lots}
    gaps = []
    for order in orders:
        terms = order.terms
        if terms.planned_quantity or not terms.requested_quantity:
            continue
        if terms.rules is None:
            gaps.append(f"{order.symbol}:{terms.side}:missing_submission_rules")
            continue
        if terms.side == "buy" and terms.strategy_buy_limit is not None:
            _, checked = prepare_limited_buy(
                terms.rules,
                terms.requested_quantity,
                cash_amount(terms.cash_budget),
                Decimal(str(terms.strategy_buy_limit)),
                execution,
            )
        else:
            checked = quote_open_fill(
                None,
                terms.rules,
                terms.side,
                terms.requested_quantity,
                terms.cash_budget,
                execution,
                acquired_on=acquired.get(order.signal_id),
            )
        if not checked.submitted_quantity and uncovered_reason(checked.reason):
            gaps.append(f"{order.symbol}:{terms.side}:{checked.reason}")
    return tuple(dict.fromkeys(gaps))


def _match(
    order: PaperOrder,
    bar: DailyBar | None,
    state: SecurityState | None,
    lot: PaperLot | None,
    execution: ExecutionPolicy,
    fee_cash: Decimal,
    used_volume: int,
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
    # 停牌可以在申报后才发生。限价、板块和数量单位等口径须与事前规则一致。
    if frozen_state.model_dump(exclude={"available_on", "suspended"}) != state.model_dump(
        exclude={"available_on", "suspended"}
    ):
        raise ReconciliationError(f"{order.symbol}: 实际市场规则与事前申报不一致")
    if terms.side == "sell" and (lot is None or terms.planned_quantity > lot.quantity):
        raise ReconciliationError(f"{order.symbol}: 申报卖出数量超过该信号批次")
    if terms.side == "buy" and lot is not None:
        raise ReconciliationError(f"{order.symbol}: 同一信号不能重复入账")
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
            )
        except ArithmeticError as error:
            raise ReconciliationError(f"{order.symbol}: {error}") from error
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
        )
    if state.suspended and bar is None:
        fill = fill.model_copy(update={"reason": "not_tradable"})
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
        if execution is not None:
            preview = quote_open_fill(
                bars.get(lot.symbol),
                market.state_at(lot.symbol, session),
                "sell",
                lot.quantity,
                float(fee_cash),
                execution,
                acquired_on=lot.acquired_on,
                used_volume=used_volume[lot.symbol],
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
) -> Settlement:
    """相同事前订单、可知市场输入和前一结算状态产生相同分账。"""
    opening, actions = adjust_lots(prior_lots, market, session)
    lots = {lot.signal_id: lot for lot in opening}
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
    for order in sorted(orders, key=lambda entry: entry.terms.side == "buy"):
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
            lots[signal_id] = PaperLot(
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
        else:
            assert lot is not None and lot.quantity
            remaining = lot.quantity - fill.quantity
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
                }
            )
    marked = _mark(lots, market, session, bars, execution, fee_cash, used_volume)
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
