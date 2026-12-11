"""Pre-auction sizing and opening matching for research buy limits."""

from decimal import Decimal

from .dataset import DailyBar, SecurityState
from .entry_allocation import cash_amount
from .replay import (
    ExecutionPolicy,
    FeeSchedule,
    FillAttempt,
    OpeningFillBasis,
    quote_open_fill,
)

BELOW_SESSION_LIMIT_DOWN = "buy_limit_below_session_limit_down"
_OPEN_ABOVE_BUY_LIMIT = "open_above_buy_limit"
_SLIPPED_PRICE_ABOVE_BUY_LIMIT = "slipped_price_above_buy_limit"
MODELED_LIMIT_REJECTIONS = frozenset({_OPEN_ABOVE_BUY_LIMIT, _SLIPPED_PRICE_ABOVE_BUY_LIMIT})
_INSUFFICIENT_CASH = "insufficient_cash_at_limit_or_lot"
_AFTER_BAR_VALIDATION = frozenset(
    {
        "open_at_limit_up",
        "slipped_price_outside_observed_range",
        "slipped_price_outside_price_limits",
        "insufficient_capacity_or_lot",
        "insufficient_cash_for_execution_costs",
    }
)


def _buy_cost(price: Decimal, shares: int, fee: FeeSchedule) -> Decimal:
    gross = cash_amount(price * shares)
    commission = cash_amount(
        max(gross * Decimal(str(fee.commission_rate)), Decimal(str(fee.min_commission)))
    )
    transfer = cash_amount(gross * Decimal(str(fee.transfer_fee_rate)))
    return gross + commission + transfer


def prepare_limited_buy(
    state: SecurityState | None,
    quantity: int,
    budget: Decimal,
    strategy_limit: Decimal,
    execution: ExecutionPolicy,
) -> tuple[Decimal, FillAttempt]:
    """Size at the effective limit and return the cash needed by the shared matcher."""
    # A zero-cash quote runs the shared exchange, quantity, and fee checks without a bar.
    quote = quote_open_fill(None, state, "buy", quantity, 0, execution)
    if quote.reason != _INSUFFICIENT_CASH:
        return Decimal(0), quote
    assert state is not None and state.limit_up is not None and state.limit_down is not None
    limit_down = Decimal(str(state.limit_down))
    if (
        cash_amount(limit_down) != limit_down
        or not strategy_limit.is_finite()
        or strategy_limit <= 0
        or cash_amount(strategy_limit) != strategy_limit
    ):
        return Decimal(0), quote.model_copy(update={"reason": "unsupported_limit_price_tick"})
    if strategy_limit < limit_down:
        return Decimal(0), quote.model_copy(update={"reason": BELOW_SESSION_LIMIT_DOWN})
    limit_up = Decimal(str(state.limit_up))
    limit = min(strategy_limit, limit_up)
    fee = next(
        fee for fee in reversed(execution.fees) if fee.effective_from <= state.effective_date
    )
    lot = state.lot_size
    submitted = min(quantity // lot, int(budget // (limit * lot))) * lot
    while submitted:
        reserve = _buy_cost(limit, submitted, fee)
        if reserve <= budget:
            # The matcher sizes at the real exchange limit-up. This cash is only for its quote.
            matching_cash = _buy_cost(limit_up, submitted, fee)
            return matching_cash, quote.model_copy(
                update={
                    "submitted_quantity": submitted,
                    "unsubmitted_quantity": quantity - submitted,
                    "limit_price": float(limit),
                    "reserved_cash": float(reserve),
                    "released_cash": float(reserve),
                    "reason": "not_matched",
                }
            )
        submitted -= lot
    return Decimal(0), quote


def match_limited_buy(
    submission: FillAttempt,
    bar: DailyBar | None,
    state: SecurityState | None,
    matching_cash: Decimal,
    execution: ExecutionPolicy,
    *,
    used_volume: int,
    opening_fill_basis: OpeningFillBasis = "daily_range",
) -> FillAttempt:
    if not submission.submitted_quantity:
        return submission
    assert submission.limit_price is not None
    fill = quote_open_fill(
        bar, state, "buy", submission.submitted_quantity, float(matching_cash), execution,
        used_volume=used_volume, opening_fill_basis=opening_fill_basis,
    )
    if fill.submitted_quantity != submission.submitted_quantity:
        raise ArithmeticError("同批撮合结果不能改变事前申报股数")
    if bar is not None and (fill.quantity or fill.reason in _AFTER_BAR_VALIDATION):
        assert bar.open is not None
        limit = Decimal(str(submission.limit_price))
        opening = Decimal(str(bar.open))
        reason = None
        if opening_fill_basis == "daily_range":
            # The legacy matcher requires a structurally valid completed bar.
            if bar.low is None or bar.high is None:
                reason = "missing_execution_data"
            elif bar.close is None:
                reason = "missing_execution_data"
            elif not bar.low <= bar.close <= bar.high:
                reason = "invalid_execution_data"
        if reason is None and fill.reason != "open_at_limit_up":
            if opening > limit:
                reason = _OPEN_ABOVE_BUY_LIMIT
            else:
                slipped = (
                    Decimal(str(fill.price))
                    if fill.price is not None
                    else cash_amount(opening * (1 + Decimal(str(execution.slippage_bps)) / 10_000))
                )
                if slipped > limit:
                    reason = _SLIPPED_PRICE_ABOVE_BUY_LIMIT
        if reason is not None:
            return submission.model_copy(update={"reason": reason, "market_price": bar.open})
    released_cash = cash_amount(submission.reserved_cash) + cash_amount(fill.cash_delta)
    if released_cash < 0:
        raise ArithmeticError("撮合实际支出不能超过申报冻结资金")
    return fill.model_copy(
        update={
            "requested_quantity": submission.requested_quantity,
            "unsubmitted_quantity": submission.unsubmitted_quantity,
            "limit_price": submission.limit_price,
            "reserved_cash": submission.reserved_cash,
            "released_cash": float(released_cash),
        }
    )
