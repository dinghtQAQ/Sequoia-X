"""旗形持仓的分档卖出目标，从实际买入价和买入前的原始日线计算。"""

from datetime import date
from decimal import ROUND_CEILING, Decimal
from math import isfinite

from pydantic import Field, SerializerFunctionWrapHandler, model_serializer

from sequoia_x.research.dataset import CorporateAction, DatasetSnapshot
from sequoia_x.research.protocol import FrozenModel

METHOD_ID = "resistance_60_75_95"
WINDOW_SESSIONS = 60
QUOTE_TICK = Decimal("0.01")
KNOWN_UNSUPPORTED_ACTIONS = frozenset({("603826", date(2026, 7, 14))})


class FlagExitTarget(FrozenModel):
    reference_price: float | None = None
    lower_price: float | None = None
    upper_price: float | None = None
    lower_quantity: int = 0
    upper_quantity: int = 0
    reason: str | None = None
    exact_reference_price: Decimal | None = Field(default=None, gt=0)
    lower_unrounded_price: Decimal | None = Field(default=None, gt=0)
    upper_unrounded_price: Decimal | None = Field(default=None, gt=0)

    @model_serializer(mode="wrap")
    def archive_payload(self, serialize: SerializerFunctionWrapHandler) -> dict:
        payload = serialize(self)
        for field in ("exact_reference_price", "lower_unrounded_price", "upper_unrounded_price"):
            if getattr(self, field) is None:
                payload.pop(field, None)
        return payload


def day30_reduction_quantity(
    holding_sessions: int, *, close_price: Decimal | None, reference_price: Decimal,
    lower_filled: bool, quantity: int, lot_size: int = 100,
) -> int:
    """买入为第 1 日。下档零成交且第 30 日收盘浮亏时，至多减半并向下取整手。"""
    if (
        holding_sessions != 30 or lower_filled or close_price is None
        or not 0 < close_price < reference_price or lot_size <= 0
    ):
        return 0
    return quantity // (2 * lot_size) * lot_size


def reduction_allocations(quantity: int, lower_remaining: int, upper_remaining: int) -> tuple[int, int]:
    """从两档余量中为减仓单预留股数；先用下档，再用上档。"""
    if min(quantity, lower_remaining, upper_remaining) < 0 or quantity > lower_remaining + upper_remaining:
        raise ValueError("减仓数量超过档位余量")
    lower = min(quantity, lower_remaining)
    return lower, quantity - lower


def adjusted_reduction_quantity(pending: int, before: int, after: int, lot_size: int) -> int:
    """对未成交减仓额度应用同一股数比例，零股留给原持仓。"""
    return pending * after // (before * lot_size) * lot_size


class _Fallback(Exception):
    pass


def adjust_reference_price(
    snapshot: DatasetSnapshot,
    *,
    symbol: str,
    session: date,
    reference_price: Decimal,
) -> Decimal:
    """只把已调整参考价换算到 session 当天的原始行情口径。"""
    actions = [
        action
        for action in snapshot.actions
        if action.symbol == symbol and action.ex_date == session
    ]
    if any(action.available_on > session for action in actions):
        raise ValueError("corporate_action_not_known_at_session")
    try:
        cash, multiplier = _action_terms(actions)
    except _Fallback as error:
        raise ValueError(str(error)) from error
    adjusted = (reference_price - cash) / multiplier
    if not adjusted.is_finite() or adjusted <= 0:
        raise ValueError("invalid_corporate_action_reference_price")
    return adjusted


def _ceil_cent(value: Decimal) -> Decimal:
    return value.quantize(QUOTE_TICK, rounding=ROUND_CEILING)


def _quantile(ordered: list[Decimal], fraction: Decimal) -> Decimal:
    position = (len(ordered) - 1) * fraction
    lower_index = int(position)
    upper_index = min(len(ordered) - 1, lower_index + 1)
    weight = position - lower_index
    return ordered[lower_index] + (ordered[upper_index] - ordered[lower_index]) * weight


def _action_terms(actions: list[CorporateAction]) -> tuple[Decimal, Decimal]:
    share_actions = [action for action in actions if action.share_multiplier != 1]
    if len(share_actions) > 1:
        raise _Fallback("multiple_same_day_share_actions")
    cash = sum((Decimal(str(action.cash_per_share)) for action in actions), Decimal(0))
    multiplier = Decimal(str(share_actions[0].share_multiplier)) if share_actions else Decimal(1)
    if not cash.is_finite() or not multiplier.is_finite():
        raise _Fallback("invalid_corporate_action")
    return cash, multiplier


def _history_highs(
    snapshot: DatasetSnapshot, symbol: str, sessions: tuple[date, ...], acquired_on: date,
) -> list[Decimal]:
    bars = {bar.date: bar for bar in snapshot.bars_as_of(sessions[-1], symbol=symbol)}
    actions_by_date: dict[date, list[CorporateAction]] = {}
    for action in snapshot.actions:
        if action.symbol != symbol or not sessions[0] < action.ex_date <= acquired_on:
            continue
        if action.available_on > acquired_on:
            raise _Fallback("corporate_action_not_known_at_entry")
        actions_by_date.setdefault(action.ex_date, []).append(action)
    if any(
        affected_symbol == symbol and sessions[0] < ex_date <= acquired_on
        for affected_symbol, ex_date in KNOWN_UNSUPPORTED_ACTIONS
    ):
        raise _Fallback("known_unsupported_corporate_action")
    adjustments = [
        (ex_date, *_action_terms(actions)) for ex_date, actions in sorted(actions_by_date.items())
    ]

    highs: list[Decimal] = []
    for session in sessions:
        bar = bars.get(session)
        if bar is None:
            raise _Fallback("missing_history")
        if (
            bar.available_on > session
            or bar.status != "trading"
            or bar.price_basis != "raw"
            or bar.open is None
            or bar.high is None
            or bar.low is None
            or bar.close is None
            or bar.volume is None
            or bar.volume <= 0
            or not 0 < bar.low <= bar.high
            or not isfinite(bar.high)
        ):
            raise _Fallback("invalid_history")
        high = Decimal(str(bar.high))
        for ex_date, cash, multiplier in adjustments:
            if session < ex_date:
                high = (high - cash) / multiplier
                if high <= 0:
                    raise _Fallback("non_positive_adjusted_price")
        highs.append(high)
    return highs


def compute_flag_exit_target(
    snapshot: DatasetSnapshot,
    *,
    symbol: str,
    acquired_on: date,
    entry_price: float,
    quantity: int,
    lot_size: int,
    lower_floor: Decimal = Decimal("1.03"),
    upper_floor: Decimal = Decimal("1.06"),
    lower_target_scale: Decimal = Decimal("1"),
) -> FlagExitTarget:
    """冻结实际买入后的两档目标。reason 有值时沿用原定期退出。"""
    if (
        not lower_floor > 1
        or not upper_floor > lower_floor
        or not lower_target_scale.is_finite()
        or not lower_target_scale > 0
    ):
        return FlagExitTarget(reason="invalid_target_floor")
    if acquired_on not in snapshot.calendar:
        return FlagExitTarget(reason="entry_date_outside_calendar")
    if not isfinite(entry_price) or entry_price <= 0:
        return FlagExitTarget(reason="invalid_entry_price")
    if lot_size <= 0 or quantity <= 0 or quantity % lot_size:
        return FlagExitTarget(reason="non_lot_entry_quantity")
    prior = tuple(session for session in snapshot.calendar if session < acquired_on)
    if len(prior) < WINDOW_SESSIONS:
        return FlagExitTarget(reason="insufficient_history")
    reference = Decimal(str(entry_price))
    try:
        highs = _history_highs(snapshot, symbol, prior[-WINDOW_SESSIONS:], acquired_on)
    except _Fallback as error:
        return FlagExitTarget(reason=str(error))
    above = sorted(high for high in highs if high > reference)
    if not above:
        return FlagExitTarget(reason="no_resistance_above_entry")

    original_lower = max(reference * lower_floor, _quantile(above, Decimal("0.75")))
    raw_lower = reference + (original_lower - reference) * lower_target_scale
    raw_upper = max(
        original_lower + QUOTE_TICK,
        reference * upper_floor,
        _quantile(above, Decimal("0.95")),
    )
    lower = _ceil_cent(raw_lower)
    upper = max(lower + QUOTE_TICK, _ceil_cent(raw_upper))
    lower_quantity = max(1, quantity // (2 * lot_size)) * lot_size
    return FlagExitTarget(
        reference_price=entry_price,
        lower_price=float(lower),
        upper_price=float(upper),
        lower_quantity=lower_quantity,
        upper_quantity=quantity - lower_quantity,
        exact_reference_price=reference,
        lower_unrounded_price=raw_lower,
        upper_unrounded_price=raw_upper,
    )


def adjust_flag_exit_target(
    snapshot: DatasetSnapshot,
    *,
    symbol: str,
    session: date,
    target: FlagExitTarget,
    lower_remaining_quantity: int,
    upper_remaining_quantity: int,
    quantity: int,
    lot_size: int,
) -> FlagExitTarget:
    """按单个除权日调整。传入除权前的剩余档量和除权后的实际持仓量。"""
    if target.reason is not None:
        return target
    if (symbol, session) in KNOWN_UNSUPPORTED_ACTIONS:
        return FlagExitTarget(reason="known_unsupported_corporate_action")
    actions = [
        action
        for action in snapshot.actions
        if action.symbol == symbol and action.ex_date == session
    ]
    if any(action.available_on > session for action in actions):
        return FlagExitTarget(reason="corporate_action_not_known_at_session")
    if not actions and lower_remaining_quantity + upper_remaining_quantity != quantity:
        return FlagExitTarget(reason="unexplained_quantity_change")
    try:
        cash, multiplier = _action_terms(actions)
    except _Fallback as error:
        return FlagExitTarget(reason=str(error))

    lower_quantity = lower_remaining_quantity * multiplier
    upper_quantity = upper_remaining_quantity * multiplier
    if (
        lot_size <= 0
        or not 0 <= lower_remaining_quantity <= target.lower_quantity
        or not 0 <= upper_remaining_quantity <= target.upper_quantity
        or lower_quantity + upper_quantity != quantity
        or lower_quantity % lot_size
        or upper_quantity % lot_size
    ):
        return FlagExitTarget(reason="non_lot_or_inconsistent_corporate_action_quantity")
    if target.reference_price is None or target.lower_price is None or target.upper_price is None:
        return FlagExitTarget(reason="invalid_corporate_action_target")
    if not actions:
        if not 0 < target.reference_price < target.lower_price < target.upper_price:
            return FlagExitTarget(reason="invalid_corporate_action_target")
        return target.model_copy(update={
            "lower_quantity": int(lower_quantity),
            "upper_quantity": int(upper_quantity),
        })

    reference_basis = target.exact_reference_price or Decimal(str(target.reference_price))
    lower_basis = target.lower_unrounded_price or Decimal(str(target.lower_price))
    upper_basis = target.upper_unrounded_price or Decimal(str(target.upper_price))
    reference = (reference_basis - cash) / multiplier
    raw_lower = (lower_basis - cash) / multiplier
    raw_upper = (upper_basis - cash) / multiplier
    if not all(value.is_finite() and value > 0 for value in (reference, raw_lower, raw_upper)):
        return FlagExitTarget(reason="invalid_corporate_action_target")
    lower = _ceil_cent(raw_lower)
    upper = _ceil_cent(raw_upper)
    if not reference < lower < upper:
        return FlagExitTarget(reason="invalid_corporate_action_target")
    return FlagExitTarget(
        reference_price=float(reference),
        lower_price=float(lower),
        upper_price=float(upper),
        lower_quantity=int(lower_quantity),
        upper_quantity=int(upper_quantity),
        exact_reference_price=reference,
        lower_unrounded_price=raw_lower,
        upper_unrounded_price=raw_upper,
    )
