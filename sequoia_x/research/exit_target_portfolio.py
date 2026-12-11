"""Shared-account replay with Issue #19 two-tier target sells.

This is a research-only wrapper around the published shared account.  Entry,
cash, fees, capacity, corporate actions and the original 60-session backstop
remain the baseline implementation; only target-order scheduling and the
research sell limit are added here.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from inspect import signature
from typing import Literal

from sequoia_x.paper.settlement import quote_target_sell as quote_day_target_sell
from sequoia_x.planning.exit_targets import (
    adjusted_reduction_quantity,
    day30_reduction_quantity,
    reduction_allocations,
)

from .dataset import DailyBar, DatasetSnapshot, SecurityState
from .entry_allocation import cash_amount
from .exit_targets import (
    KNOWN_UNSUPPORTED_ACTIONS,
    TargetComputation,
    TargetMethod,
    _ceil_cent,
    adjusted_entry_price,
    compute_target_range,
    split_target_quantity,
)
from .portfolio import (
    BenchmarkDay,
    PortfolioFill,
    PortfolioOrder,
    PortfolioPolicy,
    PortfolioResult,
    _benchmark_series,
    _Lot,
    _SharedAccount,
)
from .protocol import DateWindow, FrozenModel, FrozenProtocol
from .replay import (
    ExecutionPolicy,
    FillAttempt,
    Signal,
    TargetMatching,
    mark_position,
    quote_open_fill,
    validate_execution_policy,
)

IMPLEMENTATION_VERSION = "issue19-target-range-research-v3"
OpeningFillBasis = Literal["daily_range", "open_known"]
_QUOTE_OPEN_FILL_HAS_BASIS = (
    "opening_fill_basis" in signature(quote_open_fill).parameters
)
_QUOTE_TARGET_SELL_HAS_BASIS = (
    "opening_fill_basis" in signature(quote_day_target_sell).parameters
)
MODELED_TARGET_REASONS = frozenset(
    {
        "opening_below_target_limit",
        "sell_target_above_session_limit_up_not_submitted",
        "target_order_cancelled_after_fallback",
        "non_lot_target_quantity",
        "insufficient_cash_for_execution_costs",
    }
)


def _require_opening_fill_basis(basis: OpeningFillBasis) -> None:
    if basis not in ("daily_range", "open_known"):
        raise ValueError("未知开盘成交口径")
    if basis == "open_known" and not _QUOTE_OPEN_FILL_HAS_BASIS:
        raise ValueError("当前回放实现尚不支持 open_known 开盘成交口径")


def _quote_open_fill(
    bar: DailyBar | None,
    state: SecurityState | None,
    side: Literal["buy", "sell"],
    quantity: int,
    available_cash: float,
    policy: ExecutionPolicy,
    *,
    acquired_on: date | None = None,
    used_volume: int = 0,
    opening_fill_basis: OpeningFillBasis = "daily_range",
) -> FillAttempt:
    _require_opening_fill_basis(opening_fill_basis)
    kwargs = {
        "acquired_on": acquired_on,
        "used_volume": used_volume,
    }
    if _QUOTE_OPEN_FILL_HAS_BASIS:
        kwargs["opening_fill_basis"] = opening_fill_basis
    return quote_open_fill(
        bar,
        state,
        side,
        quantity,
        available_cash,
        policy,
        **kwargs,
    )


def _quote_day_target_sell(
    bar: DailyBar | None,
    state: SecurityState | None,
    quantity: int,
    target_price: Decimal,
    execution: ExecutionPolicy,
    *,
    acquired_on: date | None,
    requested_quantity: int | None = None,
    used_volume: int = 0,
    fee_cash: Decimal = Decimal(0),
    matching: TargetMatching = "open_only",
    opening_fill_basis: OpeningFillBasis = "daily_range",
) -> FillAttempt:
    _require_opening_fill_basis(opening_fill_basis)
    kwargs = {
        "acquired_on": acquired_on,
        "requested_quantity": requested_quantity,
        "used_volume": used_volume,
        "fee_cash": fee_cash,
        "matching": matching,
    }
    if _QUOTE_TARGET_SELL_HAS_BASIS:
        kwargs["opening_fill_basis"] = opening_fill_basis
    return quote_day_target_sell(
        bar,
        state,
        quantity,
        target_price,
        execution,
        **kwargs,
    )


class TargetActionAdjustment(FrozenModel):
    session: date
    action_ids: tuple[str, ...]
    cash_per_share: float
    share_multiplier: float
    old_lower_price: float
    old_upper_price: float
    new_lower_price: float
    new_upper_price: float
    lower_quantity: int
    upper_quantity: int


class TargetPlanRecord(FrozenModel):
    trade_id: str
    signal_id: str
    symbol: str
    entry_date: date
    entry_price: float
    entry_quantity: int
    method_id: str
    status: Literal["available", "fallback"]
    reason: str | None = None
    lower_price: float | None = None
    upper_price: float | None = None
    lower_initial_quantity: int = 0
    upper_initial_quantity: int = 0
    lower_remaining_quantity: int = 0
    upper_remaining_quantity: int = 0
    lower_filled_quantity: int = 0
    upper_filled_quantity: int = 0
    split_reason: str = "not_available"
    fallback_session: date | None = None
    takeover_session: date | None = None
    target_orders_expired: bool = False
    same_day_two_tier: bool = False
    action_adjustments: tuple[TargetActionAdjustment, ...] = ()
    attempt_counts: dict[str, int] = field(default_factory=dict)
    blocked_reason_counts: dict[str, int] = field(default_factory=dict)
    target_fill_sessions: tuple[date, ...] = ()
    day30_decided_on: date | None = None
    day30_lower_filled: bool | None = None
    reduction_initial_quantity: int = 0
    reduction_remaining_quantity: int = 0
    reduction_filled_quantity: int = 0
    reduction_lower_reserved: int = 0
    reduction_upper_reserved: int = 0
    reduction_done: bool = False


class TargetEvent(FrozenModel):
    event: str
    trade_id: str
    signal_id: str
    symbol: str
    session: date
    tier: Literal["lower", "upper", "backstop"] | None = None
    target_price: float | None = None
    quantity: int = 0
    fill_price: float | None = None
    reason: str | None = None
    detail: str | None = None


class TargetPortfolioResult(FrozenModel):
    account: PortfolioResult
    method: TargetMethod
    implementation_version: str = IMPLEMENTATION_VERSION
    plans: tuple[TargetPlanRecord, ...]
    events: tuple[TargetEvent, ...]


def _target_attempt_is_trade(fill: FillAttempt) -> bool:
    """A zero-quantity target attempt is an audit record, not a trade."""
    return fill.quantity > 0


def _is_board_lot(quantity: int) -> bool:
    """The frozen account only trades 100-share board lots."""
    return quantity > 0 and quantity % 100 == 0


def _is_empty_or_board_lot(quantity: int) -> bool:
    """An emptied tier may stay at zero; any remaining tier must be a board lot."""
    return quantity == 0 or _is_board_lot(quantity)


def _record_target_attempt(
    account: _TargetAccount, fill: FillAttempt, order: PortfolioOrder
) -> Decimal:
    """Write every target attempt once without double-counting it as a trade.

    The shared ``_record_fill`` also updates volume, cash, day costs and execution
    support.  A target attempt can be a retry of the same order, so replaying all
    of those side effects for a zero-quantity row would be wrong (and would let
    repeated blocked attempts inflate ledger activity).  Positive fills still go
    through the shared accounting path.
    """
    if _target_attempt_is_trade(fill):
        return account._record_fill(fill, order)
    account.fills.append(
        PortfolioFill(
            **fill.model_dump(),
            order_id=order.order_id,
            trade_id=order.trade_id,
            signal_id=order.signal_id,
        )
    )
    # A blocked attempt does not move cash, volume or fees, but an unmodelled
    # execution reason still has to disqualify the account.  The target-account
    # override skips the reasons this study explicitly models.
    account._record_execution_support(fill, order.order_id)
    return Decimal(0)


def run_target_portfolio(
    snapshot: DatasetSnapshot,
    frozen_protocol: FrozenProtocol,
    execution_policy: ExecutionPolicy,
    selection_policy: PortfolioPolicy,
    *,
    target_method: TargetMethod,
    signals: tuple[Signal, ...],
    target_matching: TargetMatching = "open_only",
    day30_reduce: bool = False,
    benchmark: Mapping[date, float] | None = None,
    window: DateWindow | None = None,
    opening_fill_basis: OpeningFillBasis = "daily_range",
) -> TargetPortfolioResult:
    """Replay the baseline entry and shared cash with two research target tiers."""
    _require_opening_fill_basis(opening_fill_basis)
    protocol = frozen_protocol.protocol
    validate_execution_policy(frozen_protocol, execution_policy)
    if protocol.trading.entry_order_time != "next_session_open_limit":
        raise ValueError("目标卖出研究沿用原 next_session_open_limit 入场时点")
    if protocol.trading.exit_order_time != "after_day_60_close_next_tradable_open":
        raise ValueError("目标卖出研究必须保留原 60 日兜底")
    if f"selection_policy:{selection_policy.policy_id}" not in protocol.trading.capacity.split():
        raise ValueError("中性选择政策未通过 selection_policy 标识绑定冻结协议")
    if protocol.data_snapshot_id != snapshot.snapshot_id:
        raise ValueError("冻结协议与数据快照不符")
    if protocol.universe != snapshot.manifest.universe_id:
        raise ValueError("股票池与冻结协议不符")
    window = window or DateWindow(start=snapshot.manifest.start, end=snapshot.manifest.end)
    if window.start < snapshot.manifest.start or window.end > snapshot.manifest.end:
        raise ValueError("重放窗口超出数据样本范围")
    if window.end > protocol.data_cutoff:
        raise ValueError("重放窗口超出协议数据截止日")
    calendar = tuple(day for day in snapshot.calendar if window.start <= day <= window.end)
    if not calendar:
        raise ValueError("重放窗口没有交易日")
    signals = tuple(
        signal for signal in signals if window.start <= signal.signal_date <= window.end
    )
    if any(signal.signal_date not in calendar for signal in signals):
        raise ValueError("外部信号日期必须属于重放窗口的全市场交易日历")
    if len({signal.signal_id for signal in signals}) != len(signals):
        raise ValueError("同一 signal_id 不可重复提交")
    reference = _benchmark_series(calendar, benchmark, protocol.trading.initial_capital)
    account = _TargetAccount(
        snapshot,
        frozen_protocol,
        execution_policy,
        selection_policy,
        window,
        calendar,
        signals,
        reference,
        target_method,
        target_matching,
        day30_reduce,
        opening_fill_basis,
    )
    result = account.run()
    result = result.model_copy(update={"implementation_version": IMPLEMENTATION_VERSION})
    return TargetPortfolioResult(
        account=result,
        method=target_method,
        plans=tuple(account.target_plans()),
        events=tuple(account.target_events),
    )


def match_target_sell(
    bar: DailyBar | None,
    state: SecurityState | None,
    quantity: int,
    target: Decimal,
    execution: ExecutionPolicy,
    *,
    acquired_on: date | None,
    used_volume: int,
    fee_cash: float,
    opening_fill_basis: OpeningFillBasis = "daily_range",
) -> FillAttempt:
    """Match one opening sell only when its post-slippage price meets the target."""
    session = bar.date if bar is not None else (state.effective_date if state else None)
    base = FillAttempt(
        session=session,
        symbol=bar.symbol if bar is not None else (state.symbol if state else "unknown"),
        side="sell",
        requested_quantity=quantity,
        unsubmitted_quantity=quantity,
        reason="not_submitted",
    )
    if state is None or session is None:
        return base.model_copy(update={"reason": "missing_bar_or_state"})
    if state.effective_date != session or (bar is not None and state.symbol != bar.symbol):
        return base.model_copy(update={"reason": "state_date_or_symbol_mismatch"})
    if not target.is_finite() or target <= 0 or cash_amount(target) != target:
        return base.model_copy(
            update={
                "reason": "unsupported_target_price_tick",
                "limit_price": float(target) if target.is_finite() else None,
            }
        )
    if state.limit_rule == "bounded" and state.limit_up is not None:
        if target > Decimal(str(state.limit_up)):
            return base.model_copy(
                update={
                    "reason": "sell_target_above_session_limit_up_not_submitted",
                    "limit_price": float(target),
                }
            )
    effective_limit = target
    if state.limit_rule == "bounded" and state.limit_down is not None:
        limit_down = Decimal(str(state.limit_down))
        if target < limit_down:
            effective_limit = limit_down
    fill = _quote_open_fill(
        bar,
        state,
        "sell",
        quantity,
        fee_cash,
        execution,
        acquired_on=acquired_on,
        used_volume=used_volume,
        opening_fill_basis=opening_fill_basis,
    )
    if fill.quantity and fill.price is not None:
        if Decimal(str(fill.price)) < target:
            return fill.model_copy(
                update={
                    "quantity": 0,
                    "price": None,
                    "gross": 0,
                    "commission": 0,
                    "stamp_tax": 0,
                    "transfer_fee": 0,
                    "slippage_cost": 0,
                    "cash_delta": 0,
                    "status": "unfilled",
                    "reason": "opening_below_target_limit",
                    "limit_price": float(effective_limit),
                    "released_quantity": fill.submitted_quantity,
                }
            )
    return fill.model_copy(update={"limit_price": float(effective_limit)})


@dataclass
class _TargetState:
    lot: _Lot
    method: TargetMethod
    computation: TargetComputation
    reference_price: Decimal | None = None
    lower_price: Decimal | None = None
    upper_price: Decimal | None = None
    lower_initial_quantity: int = 0
    upper_initial_quantity: int = 0
    lower_remaining_quantity: int = 0
    upper_remaining_quantity: int = 0
    lower_filled_quantity: int = 0
    upper_filled_quantity: int = 0
    split_reason: str = ""
    fallback: bool = False
    fallback_reason: str | None = None
    fallback_session: date | None = None
    takeover_session: date | None = None
    target_orders_expired: bool = False
    same_day_two_tier: bool = False
    action_adjustments: list[TargetActionAdjustment] = field(default_factory=list)
    attempt_counts: dict[str, int] = field(default_factory=dict)
    blocked_reason_counts: dict[str, int] = field(default_factory=dict)
    target_fill_sessions: set[date] = field(default_factory=set)
    day30_decided_on: date | None = None
    day30_lower_filled: bool | None = None
    reduction_initial_quantity: int = 0
    reduction_remaining_quantity: int = 0
    reduction_filled_quantity: int = 0
    reduction_lower_reserved: int = 0
    reduction_upper_reserved: int = 0
    reduction_done: bool = False
    unlisted_releases: list[tuple[date, int]] = field(default_factory=list)


class _TargetAccount(_SharedAccount):
    def __init__(
        self,
        snapshot: DatasetSnapshot,
        frozen: FrozenProtocol,
        execution: ExecutionPolicy,
        selection: PortfolioPolicy,
        window: DateWindow,
        calendar: tuple[date, ...],
        signals: tuple[Signal, ...],
        benchmark: tuple[BenchmarkDay, ...],
        method: TargetMethod,
        target_matching: TargetMatching = "open_only",
        day30_reduce: bool = False,
        opening_fill_basis: OpeningFillBasis = "daily_range",
    ) -> None:
        _require_opening_fill_basis(opening_fill_basis)
        super().__init__(
            snapshot,
            frozen,
            execution,
            selection,
            window,
            calendar,
            signals,
            benchmark,
            opening_fill_basis=opening_fill_basis,
        )
        self.method = method
        self.target_matching = target_matching
        self.day30_reduce = day30_reduce
        self.opening_fill_basis = opening_fill_basis
        self.entry_fills: dict[str, PortfolioFill] = {}
        self.targets: dict[str, _TargetState] = {}
        self.target_events: list[TargetEvent] = []
        self._backstop_created: set[str] = set()
        self._first_blocked_event: set[tuple[str, str, str]] = set()
        self._first_reduction_blocked_event: set[tuple[str, str]] = set()

    def _record_execution_support(self, fill: FillAttempt, context: str) -> None:
        if fill.reason in MODELED_TARGET_REASONS:
            return
        super()._record_execution_support(fill, context)

    def _buy_pending(
        self,
        session: date,
        index: int,
        prepared: dict[str, tuple[Decimal, FillAttempt]],
    ) -> None:
        before = len(self.fills)
        super()._buy_pending(session, index, prepared)
        for fill in self.fills[before:]:
            if fill.side == "buy" and fill.quantity:
                self.entry_fills[fill.signal_id] = fill

    def _next_session(self, session: date) -> date | None:
        return next((day for day in self.snapshot.calendar if day > session), None)

    def _target_order(self, signal_id: str, tier: str) -> PortfolioOrder | None:
        order_id = f"sell-target:{signal_id}:{tier}"
        return next((order for order in self.orders if order.order_id == order_id), None)

    def _append_target_order(
        self,
        state: _TargetState,
        tier: Literal["lower", "upper"],
        session: date,
    ) -> None:
        if tier == "lower":
            price = state.lower_price
            quantity = state.lower_remaining_quantity
        else:
            price = state.upper_price
            quantity = state.upper_remaining_quantity
        if price is None or quantity <= 0:
            return
        next_session = self._next_session(session)
        self.orders.append(
            PortfolioOrder(
                order_id=f"sell-target:{state.lot.signal.signal_id}:{tier}",
                trade_id=state.lot.trade_id,
                signal_id=state.lot.signal.signal_id,
                episode_id=state.lot.signal.episode_id,
                symbol=state.lot.signal.symbol,
                side="sell",
                created_on=session,
                scheduled_for=next_session,
                requested_quantity=quantity,
                filled_quantity=0,
                frozen_cash=0,
                order_type="target_limit_sell",
                limit_price=float(price),
                status="pending",
                reason=f"target_limit_pending:{state.method.id}:{tier}",
                attempt_count=0,
            )
        )
        self.target_events.append(
            TargetEvent(
                event="target_order_created",
                trade_id=state.lot.trade_id,
                signal_id=state.lot.signal.signal_id,
                symbol=state.lot.signal.symbol,
                session=session,
                tier=tier,
                target_price=float(price),
                quantity=quantity,
            )
        )

    def _init_targets(self, lot: _Lot, session: date) -> None:
        signal_id = lot.signal.signal_id
        if signal_id in self.targets:
            return
        assert lot.entry_date is not None and lot.entry_quantity > 0
        fill = self.entry_fills.get(signal_id)
        if fill is None or fill.price is None:
            state = _TargetState(
                lot=lot,
                method=self.method,
                computation=TargetComputation(
                    method_id=self.method.id,
                    kind=self.method.kind,
                    status="fallback",
                    reason="missing_actual_entry_fill",
                    entry_price=0,
                ),
                fallback=True,
                fallback_reason="missing_actual_entry_fill",
                fallback_session=session,
            )
            self.targets[signal_id] = state
            self.target_events.append(
                TargetEvent(
                    event="target_fallback",
                    trade_id=lot.trade_id,
                    signal_id=signal_id,
                    symbol=lot.signal.symbol,
                    session=session,
                    reason="missing_actual_entry_fill",
                )
            )
            return
        computation = compute_target_range(
            self.snapshot,
            lot.signal.symbol,
            lot.entry_date,
            fill.price,
            self.method,
        )
        state = _TargetState(
            lot=lot,
            method=self.method,
            computation=computation,
            fallback=computation.status == "fallback",
            fallback_reason=computation.reason,
            fallback_session=session if computation.status == "fallback" else None,
        )
        self.targets[signal_id] = state
        if computation.status == "fallback":
            if computation.entry_price > 0:
                state.reference_price = Decimal(str(computation.entry_price))
            state.day30_lower_filled = False if self.day30_reduce else None
            self.target_events.append(
                TargetEvent(
                    event="target_fallback",
                    trade_id=lot.trade_id,
                    signal_id=signal_id,
                    symbol=lot.signal.symbol,
                    session=session,
                    reason=computation.reason,
                )
            )
            return
        assert computation.lower_price is not None and computation.upper_price is not None
        lower, upper, split_reason = split_target_quantity(lot.entry_quantity)
        state.reference_price = Decimal(str(fill.price))
        state.lower_price = Decimal(str(computation.lower_price))
        state.upper_price = Decimal(str(computation.upper_price))
        state.lower_initial_quantity = lower
        state.upper_initial_quantity = upper
        state.lower_remaining_quantity = lower
        state.upper_remaining_quantity = upper
        state.day30_lower_filled = False if self.day30_reduce else None
        state.split_reason = split_reason
        self._append_target_order(state, "lower", session)
        self._append_target_order(state, "upper", session)
        self.target_events.append(
            TargetEvent(
                event="targets_set",
                trade_id=lot.trade_id,
                signal_id=signal_id,
                symbol=lot.signal.symbol,
                session=session,
                target_price=float(state.lower_price),
                quantity=lower + upper,
                detail=(
                    f"method={self.method.id}; lower={state.lower_price}; "
                    f"upper={state.upper_price}; lower_qty={lower}; upper_qty={upper}; "
                    f"split={split_reason}"
                ),
            )
        )
    def _expire_target_orders(self, signal_id: str, session: date, reason: str) -> int:
        expired = 0
        for position, order in enumerate(self.orders):
            if (
                order.side == "sell"
                and (
                    order.order_id.startswith("sell-target:")
                    or order.order_id.startswith("sell-reduce:")
                )
                and order.signal_id == signal_id
                and order.status not in {"filled", "expired"}
            ):
                self.orders[position] = order.model_copy(
                    update={
                        "status": "expired",
                        "scheduled_for": None,
                        "reason": reason,
                    }
                )
                expired += 1
        return expired

    def _cancel_targets(self, state: _TargetState, session: date, reason: str) -> None:
        if state.fallback:
            return
        state.fallback = True
        state.fallback_reason = reason
        state.fallback_session = session
        self._expire_target_orders(
            state.lot.signal.signal_id,
            session,
            f"target_fallback:{reason}",
        )
        self.target_events.append(
            TargetEvent(
                event="target_fallback",
                trade_id=state.lot.trade_id,
                signal_id=state.lot.signal.signal_id,
                symbol=state.lot.signal.symbol,
                session=session,
                reason=reason,
            )
        )

    def _takeover(self, lot: _Lot, session: date) -> None:
        signal_id = lot.signal.signal_id
        state = self.targets.get(signal_id)
        if state is not None and not state.target_orders_expired:
            if state.reduction_remaining_quantity:
                state.reduction_lower_reserved = 0
                state.reduction_upper_reserved = 0
                state.reduction_remaining_quantity = 0
                state.reduction_done = True
                self._sync_reserved_target_orders(state)
            self._expire_target_orders(signal_id, session, "day_60_target_takeover")
            state.target_orders_expired = True
            state.takeover_session = session
            self.target_events.append(
                TargetEvent(
                    event="targets_expired_day_60",
                    trade_id=lot.trade_id,
                    signal_id=signal_id,
                    symbol=lot.signal.symbol,
                    session=session,
                    quantity=lot.quantity,
                )
            )
        if signal_id in self._backstop_created or not lot.quantity:
            return
        self._backstop_created.add(signal_id)
        self.orders.append(
            PortfolioOrder(
                order_id="sell:" + signal_id,
                trade_id=lot.trade_id,
                signal_id=signal_id,
                episode_id=lot.signal.episode_id,
                symbol=lot.signal.symbol,
                side="sell",
                created_on=session,
                scheduled_for=self._next_session(session),
                requested_quantity=lot.quantity,
                filled_quantity=0,
                frozen_cash=0,
                status="pending",
                reason="after_day_60_close_next_tradable_open",
                attempt_count=0,
            )
        )
        self.target_events.append(
            TargetEvent(
                event="backstop_scheduled",
                trade_id=lot.trade_id,
                signal_id=signal_id,
                symbol=lot.signal.symbol,
                session=session,
                tier="backstop",
                quantity=lot.quantity,
            )
        )

    def _schedule_exits(self, session: date, index: int) -> None:
        for lot in self.lots.values():
            if not lot.quantity or lot.entry_date is None or lot.entry_index is None:
                continue
            self._init_targets(lot, session)
            holding = index - lot.entry_index + 1
            self._day30_decide(lot, session, holding)
            if holding >= self.frozen.protocol.trading.holding_sessions:
                self._takeover(lot, session)

    def _day30_decide(self, lot: _Lot, session: date, holding: int) -> None:
        state = self.targets.get(lot.signal.signal_id)
        if (
            not self.day30_reduce
            or state is None
            or state.day30_lower_filled is None
            or state.day30_decided_on is not None
            or holding != 30
        ):
            return
        mark = mark_position(self.snapshot, lot.signal.symbol, session, lot.quantity)
        close_price = (
            Decimal(str(mark.price))
            if mark.status == "current" and mark.price is not None
            else None
        )
        assert state.reference_price is not None
        pending = day30_reduction_quantity(
            holding,
            close_price=close_price,
            reference_price=state.reference_price,
            lower_filled=bool(state.day30_lower_filled),
            quantity=lot.quantity,
        )
        state.day30_decided_on = session
        state.reduction_initial_quantity = pending
        state.reduction_remaining_quantity = pending
        if pending <= 0:
            reason = (
                "lower_target_already_filled"
                if state.day30_lower_filled
                else "no_current_close"
                if close_price is None
                else "close_not_below_entry"
                if close_price >= state.reference_price
                else "reduction_quantity_zero"
            )
            self.target_events.append(
                TargetEvent(
                    event="day30_reduction_decided",
                    trade_id=lot.trade_id,
                    signal_id=lot.signal.signal_id,
                    symbol=lot.signal.symbol,
                    session=session,
                    quantity=0,
                    reason=reason,
                )
            )
            return
        if not state.fallback:
            lower_reserved, upper_reserved = reduction_allocations(
                pending, state.lower_remaining_quantity, state.upper_remaining_quantity
            )
            state.reduction_lower_reserved = lower_reserved
            state.reduction_upper_reserved = upper_reserved
            self._sync_reserved_target_orders(state)
        self.orders.append(
            PortfolioOrder(
                order_id="sell-reduce:" + lot.signal.signal_id,
                trade_id=lot.trade_id,
                signal_id=lot.signal.signal_id,
                episode_id=lot.signal.episode_id,
                symbol=lot.signal.symbol,
                side="sell",
                created_on=session,
                scheduled_for=self._next_session(session),
                requested_quantity=pending,
                filled_quantity=0,
                frozen_cash=0,
                order_type="day30_reduction",
                limit_price=None,
                status="pending",
                reason="day30_reduction_open_next_session",
                attempt_count=0,
            )
        )
        self.target_events.append(
            TargetEvent(
                event="day30_reduction_decided",
                trade_id=lot.trade_id,
                signal_id=lot.signal.signal_id,
                symbol=lot.signal.symbol,
                session=session,
                quantity=pending,
                reason="weak_close_below_entry",
            )
        )

    def _sync_reserved_target_orders(self, state: _TargetState) -> None:
        for tier, remaining, reserved in (
            ("lower", state.lower_remaining_quantity, state.reduction_lower_reserved),
            ("upper", state.upper_remaining_quantity, state.reduction_upper_reserved),
        ):
            order = self._target_order(state.lot.signal.signal_id, tier)
            if order is None or order.status in {"filled", "expired"}:
                continue
            position = self.orders.index(order)
            self.orders[position] = order.model_copy(
                update={"requested_quantity": order.filled_quantity + max(0, remaining - reserved)}
            )

    def _apply_actions(self, session: date) -> None:
        before = {
            signal_id: (
                state.lot.quantity,
                state.lower_remaining_quantity,
                state.upper_remaining_quantity,
                state.reduction_remaining_quantity,
            )
            for signal_id, state in self.targets.items()
        }
        super()._apply_actions(session)
        for signal_id, state in self.targets.items():
            old_quantity, old_lower, old_upper, old_reduction = before[signal_id]
            self._register_unlisted_shares(state, session, old_quantity)
            self._release_listed_shares(state, session)
            self._adjust_target_for_actions(state, session, old_quantity, old_lower, old_upper)
            if state.fallback:
                continue
            if (
                state.reduction_remaining_quantity
                and state.lot.quantity != old_quantity
            ):
                state.reduction_lower_reserved = adjusted_reduction_quantity(
                    state.reduction_lower_reserved, old_quantity, state.lot.quantity, 100
                )
                state.reduction_upper_reserved = adjusted_reduction_quantity(
                    state.reduction_upper_reserved, old_quantity, state.lot.quantity, 100
                )
                state.reduction_remaining_quantity = (
                    state.reduction_lower_reserved + state.reduction_upper_reserved
                )
                self._sync_reserved_target_orders(state)
                self._sync_reduction_order(state, session)

    def _register_unlisted_shares(
        self,
        state: _TargetState,
        session: date,
        old_quantity: int,
    ) -> None:
        new_shares = state.lot.quantity - old_quantity
        if new_shares <= 0:
            return
        share_actions = tuple(
            action
            for action in self.snapshot.actions
            if action.symbol == state.lot.signal.symbol
            and action.ex_date == session
            and action.share_multiplier != 1
            and action.available_on <= session
        )
        if len(share_actions) != 1:
            return
        release_on = share_actions[0].share_available_on
        if release_on is None or release_on <= session:
            return
        state.unlisted_releases.append((release_on, new_shares))
        self.target_events.append(
            TargetEvent(
                event="target_shares_unlisted",
                trade_id=state.lot.trade_id,
                signal_id=state.lot.signal.signal_id,
                symbol=state.lot.signal.symbol,
                session=session,
                quantity=new_shares,
                reason="shares_not_yet_listed",
                detail=f"available_on={release_on.isoformat()}",
            )
        )

    def _release_listed_shares(self, state: _TargetState, session: date) -> None:
        state.unlisted_releases = [
            (release_on, quantity)
            for release_on, quantity in state.unlisted_releases
            if release_on > session
        ]

    def _sellable_quantity(self, state: _TargetState, session: date) -> int:
        unlisted = sum(
            quantity
            for release_on, quantity in state.unlisted_releases
            if release_on > session
        )
        return max(0, state.lot.quantity - unlisted)

    def _sync_reduction_order(self, state: _TargetState, session: date) -> None:
        order = next(
            (
                item
                for item in self.orders
                if item.order_id == "sell-reduce:" + state.lot.signal.signal_id
                and item.status not in {"filled", "expired"}
            ),
            None,
        )
        if order is None:
            return
        position = self.orders.index(order)
        if state.reduction_remaining_quantity <= 0:
            self.orders[position] = order.model_copy(
                update={
                    "status": "expired",
                    "scheduled_for": None,
                    "reason": "reduction_fully_reserved_by_corporate_action",
                }
            )
            return
        self.orders[position] = order.model_copy(
            update={
                "requested_quantity": state.reduction_remaining_quantity,
                "scheduled_for": (
                    order.scheduled_for
                    if order.scheduled_for is not None and order.scheduled_for <= session
                    else order.scheduled_for or self._next_session(session)
                ),
            }
        )

    def _adjust_target_for_actions(
        self,
        state: _TargetState,
        session: date,
        old_lot_quantity: int,
        old_lower_quantity: int,
        old_upper_quantity: int,
    ) -> None:
        if state.fallback:
            if (
                state.lot.quantity <= 0
                or state.lot.entry_date is None
                or state.computation.entry_price <= 0
            ):
                return
            state.reference_price = adjusted_entry_price(
                self.snapshot,
                symbol=state.lot.signal.symbol,
                entry_date=state.lot.entry_date,
                entry_price=state.computation.entry_price,
                on=session,
            )
            if (
                state.reduction_remaining_quantity
                and state.lot.quantity != old_lot_quantity
            ):
                state.reduction_remaining_quantity = adjusted_reduction_quantity(
                    state.reduction_remaining_quantity,
                    old_lot_quantity,
                    state.lot.quantity,
                    100,
                )
                self._sync_reduction_order(state, session)
            return
        if (
            state.target_orders_expired
            or state.lot.quantity <= 0
            or state.lower_price is None
            or state.upper_price is None
        ):
            return
        symbol = state.lot.signal.symbol
        known = KNOWN_UNSUPPORTED_ACTIONS.get((symbol, session))
        if known is not None:
            self._cancel_targets(state, session, f"known_unsupported_corporate_action:{known}")
            return
        actions = tuple(
            action
            for action in self.snapshot.actions
            if action.symbol == symbol and action.ex_date == session
        )
        if any(action.available_on > session for action in actions):
            self._cancel_targets(state, session, "corporate_action_not_known_at_session")
            return
        if not actions:
            if state.lot.quantity != old_lot_quantity:
                self._cancel_targets(state, session, "unexplained_quantity_change")
            return
        share_actions = [action for action in actions if action.share_multiplier != 1]
        if len(share_actions) > 1:
            self._cancel_targets(state, session, "multiple_same_day_share_actions")
            return
        cash = sum((Decimal(str(action.cash_per_share)) for action in actions), Decimal(0))
        multiplier = (
            Decimal(str(share_actions[0].share_multiplier)) if share_actions else Decimal(1)
        )
        assert state.reference_price is not None
        new_reference = (state.reference_price - cash) / multiplier
        new_lower = _ceil_cent((state.lower_price - cash) / multiplier)
        new_upper = _ceil_cent((state.upper_price - cash) / multiplier)
        new_lower_quantity = Decimal(old_lower_quantity) * multiplier
        new_upper_quantity = Decimal(old_upper_quantity) * multiplier
        if (
            any(value <= 0 for value in (new_reference, new_lower, new_upper))
            or new_lower <= new_reference
            or new_upper <= new_lower
        ):
            self._cancel_targets(state, session, "invalid_corporate_action_target")
            return
        if (
            new_lower_quantity != new_lower_quantity.to_integral_value()
            or new_upper_quantity != new_upper_quantity.to_integral_value()
            or int(new_lower_quantity + new_upper_quantity) != state.lot.quantity
            or not _is_empty_or_board_lot(int(new_lower_quantity))
            or not _is_empty_or_board_lot(int(new_upper_quantity))
        ):
            self._cancel_targets(
                state,
                session,
                "non_lot_or_inconsistent_corporate_action_quantity",
            )
            return
        old_lower_price, old_upper_price = state.lower_price, state.upper_price
        state.reference_price = new_reference
        state.lower_price = new_lower
        state.upper_price = new_upper
        state.lower_remaining_quantity = int(new_lower_quantity)
        state.upper_remaining_quantity = int(new_upper_quantity)
        state.action_adjustments.append(
            TargetActionAdjustment(
                session=session,
                action_ids=tuple(sorted(action.action_id for action in actions)),
                cash_per_share=float(cash),
                share_multiplier=float(multiplier),
                old_lower_price=float(old_lower_price),
                old_upper_price=float(old_upper_price),
                new_lower_price=float(new_lower),
                new_upper_price=float(new_upper),
                lower_quantity=state.lower_remaining_quantity,
                upper_quantity=state.upper_remaining_quantity,
            )
        )
        for tier, price, quantity in (
            ("lower", new_lower, state.lower_remaining_quantity),
            ("upper", new_upper, state.upper_remaining_quantity),
        ):
            order = self._target_order(state.lot.signal.signal_id, tier)
            if order is None or order.status in {"filled", "expired"}:
                continue
            position = self.orders.index(order)
            self.orders[position] = order.model_copy(
                update={
                    "requested_quantity": order.filled_quantity + quantity,
                    "limit_price": float(price),
                    "reason": f"{order.reason};corporate_action_adjusted",
                }
            )
        self.target_events.append(
            TargetEvent(
                event="action_adjusted_targets",
                trade_id=state.lot.trade_id,
                signal_id=state.lot.signal.signal_id,
                symbol=symbol,
                session=session,
                target_price=float(new_lower),
                quantity=state.lower_remaining_quantity + state.upper_remaining_quantity,
                detail=(
                    f"old_lower={old_lower_price}; old_upper={old_upper_price}; "
                    f"new_lower={new_lower}; new_upper={new_upper}; "
                    f"cash={cash}; multiplier={multiplier}"
                ),
            )
        )
        if state.reduction_remaining_quantity:
            self._sync_reserved_target_orders(state)

    def _record_target_fill_event(
        self,
        state: _TargetState,
        session: date,
        tier: Literal["lower", "upper"],
        fill: FillAttempt,
        target: Decimal,
        requested: int,
    ) -> None:
        if fill.quantity:
            self.target_events.append(
                TargetEvent(
                    event="target_fill",
                    trade_id=state.lot.trade_id,
                    signal_id=state.lot.signal.signal_id,
                    symbol=state.lot.signal.symbol,
                    session=session,
                    tier=tier,
                    target_price=float(target),
                    quantity=fill.quantity,
                    fill_price=fill.price,
                    reason=fill.reason,
                )
            )
            self._record_same_day_two_tier(state, session, tier)
            return
        key = (state.lot.signal.signal_id, tier, fill.reason)
        if key in self._first_blocked_event:
            return
        self._first_blocked_event.add(key)
        self.target_events.append(
            TargetEvent(
                event="target_blocked",
                trade_id=state.lot.trade_id,
                signal_id=state.lot.signal.signal_id,
                symbol=state.lot.signal.symbol,
                session=session,
                tier=tier,
                target_price=float(target),
                quantity=requested,
                reason=fill.reason,
                detail=f"market_price={fill.market_price}",
            )
        )

    def _record_same_day_two_tier(
        self,
        state: _TargetState,
        session: date,
        tier: Literal["lower", "upper"],
    ) -> None:
        if state.same_day_two_tier:
            return
        filled_tiers = {
            event.tier
            for event in self.target_events
            if event.event == "target_fill"
            and event.signal_id == state.lot.signal.signal_id
            and event.session == session
        }
        filled_tiers.add(tier)
        if filled_tiers != {"lower", "upper"}:
            return
        state.same_day_two_tier = True
        self.target_events.append(
            TargetEvent(
                event="same_day_two_tier",
                trade_id=state.lot.trade_id,
                signal_id=state.lot.signal.signal_id,
                symbol=state.lot.signal.symbol,
                session=session,
                quantity=state.lower_filled_quantity + state.upper_filled_quantity,
            )
        )

    def _target_quantity(
        self,
        state: _TargetState,
        tier: Literal["lower", "upper"],
        session: date,
    ) -> int:
        if tier == "lower":
            remaining = state.lower_remaining_quantity
            reserved = state.reduction_lower_reserved
        else:
            remaining = state.upper_remaining_quantity
            reserved = state.reduction_upper_reserved
        return max(0, min(remaining - reserved, self._sellable_quantity(state, session)))

    def _target_is_opening(
        self, order: PortfolioOrder, state: _TargetState, session: date
    ) -> bool:
        if self.target_matching == "open_only":
            return True
        target = (
            state.lower_price
            if order.order_id.endswith(":lower")
            else state.upper_price
        )
        bar = self._bar(order.symbol, session)
        state_obj = self.snapshot.state_at(order.symbol, session)
        submitted_limit = target
        if (
            target is not None
            and state_obj is not None
            and state_obj.limit_rule == "bounded"
            and state_obj.limit_up is not None
            and state_obj.limit_down is not None
            and target <= Decimal(str(state_obj.limit_up))
        ):
            submitted_limit = max(target, Decimal(str(state_obj.limit_down)))
        return (
            submitted_limit is not None
            and bar is not None
            and bar.open is not None
            and Decimal(str(bar.open)) > submitted_limit
        )

    def _process_target_orders(
        self, session: date, fee_cash: Decimal, *, opening: bool
    ) -> Decimal:
        due = sorted(
            (
                (position, order)
                for position, order in enumerate(self.orders)
                if order.side == "sell"
                and order.order_id.startswith("sell-target:")
                and order.status not in {"filled", "expired"}
                and order.scheduled_for is not None
                and order.scheduled_for <= session
            ),
            key=lambda item: (
                item[1].signal_id,
                0 if item[1].order_id.endswith(":lower") else 1,
            ),
        )
        for position, order in due:
            state = self.targets.get(order.signal_id)
            tier: Literal["lower", "upper"] = (
                "lower" if order.order_id.endswith(":lower") else "upper"
            )
            if state is None or state.fallback:
                self.orders[position] = order.model_copy(
                    update={
                        "status": "expired",
                        "scheduled_for": None,
                        "reason": "target_order_cancelled_after_fallback",
                    }
                )
                continue
            if self._target_is_opening(order, state, session) != opening:
                continue
            target = state.lower_price if tier == "lower" else state.upper_price
            remaining = (
                state.lower_remaining_quantity
                if tier == "lower"
                else state.upper_remaining_quantity
            )
            if target is None or remaining <= 0 or state.lot.quantity <= 0:
                self.orders[position] = order.model_copy(
                    update={"status": "filled", "scheduled_for": session}
                )
                continue
            quantity = self._target_quantity(state, tier, session)
            if quantity <= 0:
                # The tier still has shares, but the day-30 reduction has
                # reserved them.  Keep the target order pending instead of
                # treating a zero executable remainder as a completed tier.
                continue
            if not _is_board_lot(quantity):
                blocked = FillAttempt(
                    session=session,
                    symbol=order.symbol,
                    side="sell",
                    requested_quantity=quantity,
                    unsubmitted_quantity=quantity,
                    reason="non_lot_target_quantity",
                    limit_price=float(target),
                )
                state.attempt_counts[tier] = state.attempt_counts.get(tier, 0) + 1
                state.blocked_reason_counts[blocked.reason] = (
                    state.blocked_reason_counts.get(blocked.reason, 0) + 1
                )
                self._record_target_fill_event(state, session, tier, blocked, target, quantity)
                _record_target_attempt(self, blocked, order)
                self.orders[position] = order.model_copy(
                    update={
                        "requested_quantity": order.filled_quantity + quantity,
                        "scheduled_for": self._next_session(session),
                        "status": "unfilled",
                        "reason": f"{blocked.reason};target={target}",
                        "attempt_count": order.attempt_count + 1,
                        "submitted_quantity": 0,
                        "unsubmitted_quantity": quantity,
                        "limit_price": float(target),
                    }
                )
                continue
            bar = self._bar(order.symbol, session)
            state_obj = self.snapshot.state_at(order.symbol, session)
            fill = _quote_day_target_sell(
                bar,
                state_obj,
                quantity,
                target,
                self.execution,
                acquired_on=state.lot.entry_date,
                requested_quantity=order.requested_quantity,
                used_volume=self.used_volume.get(order.symbol, 0),
                fee_cash=fee_cash,
                matching=self.target_matching,
                opening_fill_basis=self.opening_fill_basis,
            )
            state.attempt_counts[tier] = state.attempt_counts.get(tier, 0) + 1
            if fill.quantity:
                costs = _record_target_attempt(self, fill, order)
                before_quantity = state.lot.quantity
                state.lot.exit_cash += cash_amount(fill.cash_delta)
                state.lot.costs += costs
                state.lot.quantity -= fill.quantity
                state.lot.last_market_value = cash_amount(
                    state.lot.last_market_value * state.lot.quantity / before_quantity
                )
                if tier == "lower":
                    state.lower_remaining_quantity -= fill.quantity
                    state.lower_filled_quantity += fill.quantity
                    if state.day30_lower_filled is not None:
                        state.day30_lower_filled = True
                else:
                    state.upper_remaining_quantity -= fill.quantity
                    state.upper_filled_quantity += fill.quantity
                state.target_fill_sessions.add(session)
                fee_cash += min(Decimal(0), cash_amount(fill.cash_delta))
                if not state.lot.quantity:
                    state.lot.exit_date = session
                elif fill.quantity < quantity:
                    state.lot.exit_reasons.append(f"{session.isoformat()}:{fill.reason}")
                self._record_target_fill_event(state, session, tier, fill, target, quantity)
                if (
                    state_obj is not None
                    and state_obj.limit_down is not None
                    and target < Decimal(str(state_obj.limit_down))
                ):
                    self.target_events.append(
                        TargetEvent(
                            event="target_below_limit_down_clipped",
                            trade_id=state.lot.trade_id,
                            signal_id=state.lot.signal.signal_id,
                            symbol=order.symbol,
                            session=session,
                            tier=tier,
                            target_price=float(target),
                            quantity=fill.quantity,
                            fill_price=fill.price,
                            reason="legal_limit_down_boundary_used",
                        )
                    )
            else:
                state.blocked_reason_counts[fill.reason] = (
                    state.blocked_reason_counts.get(fill.reason, 0) + 1
                )
                self._record_target_fill_event(state, session, tier, fill, target, quantity)
                _record_target_attempt(self, fill, order)
            remaining_after = (
                state.lower_remaining_quantity
                if tier == "lower"
                else state.upper_remaining_quantity
            )
            next_session = self._next_session(session)
            self.orders[position] = order.model_copy(
                update={
                    "requested_quantity": order.filled_quantity + quantity,
                    "filled_quantity": order.filled_quantity + fill.quantity,
                    "scheduled_for": next_session if remaining_after > 0 else session,
                    "status": (
                        "filled"
                        if remaining_after <= 0
                        else "partial"
                        if fill.quantity
                        else "unfilled"
                    ),
                    "reason": f"{fill.reason};target={target}",
                    "attempt_count": order.attempt_count + 1,
                    "submitted_quantity": fill.submitted_quantity,
                    "unsubmitted_quantity": fill.unsubmitted_quantity,
                    "limit_price": fill.limit_price,
                    "reserved_quantity": fill.reserved_quantity,
                    "released_quantity": fill.released_quantity,
                }
            )
        return fee_cash

    def _process_reduction_orders(self, session: date, fee_cash: Decimal) -> Decimal:
        due = sorted(
            (
                (position, order)
                for position, order in enumerate(self.orders)
                if order.side == "sell"
                and order.order_id.startswith("sell-reduce:")
                and order.status not in {"filled", "expired"}
                and order.scheduled_for is not None
                and order.scheduled_for <= session
            ),
            key=lambda item: item[1].signal_id,
        )
        for position, order in due:
            state = self.targets.get(order.signal_id)
            if (
                state is None
                or state.reduction_done
                or state.reduction_remaining_quantity <= 0
            ):
                self.orders[position] = order.model_copy(
                    update={
                        "status": "expired",
                        "scheduled_for": None,
                        "reason": "day30_reduction_no_longer_due",
                    }
                )
                continue
            lot = state.lot
            requested = min(state.reduction_remaining_quantity, lot.quantity)
            sellable = self._sellable_quantity(state, session)
            quantity = min(requested, sellable) // 100 * 100
            if quantity <= 0:
                if requested > 0 and sellable < requested:
                    self.orders[position] = order.model_copy(
                        update={
                            "scheduled_for": self._next_session(session),
                            "status": "unfilled",
                            "reason": "day30_reduction_shares_not_listed",
                        }
                    )
                    continue
                self.orders[position] = order.model_copy(
                    update={"status": "expired", "scheduled_for": None,
                            "reason": "day30_reduction_non_lot_quantity"}
                )
                continue
            fill = _quote_open_fill(
                self._bar(order.symbol, session),
                self.snapshot.state_at(order.symbol, session),
                "sell",
                quantity,
                float(fee_cash),
                self.execution,
                acquired_on=lot.entry_date,
                used_volume=self.used_volume.get(order.symbol, 0),
                opening_fill_basis=self.opening_fill_basis,
            )
            if fill.quantity:
                costs = self._record_fill(fill, order)
                before_quantity = lot.quantity
                lot.exit_cash += cash_amount(fill.cash_delta)
                lot.costs += costs
                lot.quantity -= fill.quantity
                lot.last_market_value = cash_amount(
                    lot.last_market_value * lot.quantity / before_quantity
                )
                if not state.fallback:
                    from_lower = min(fill.quantity, state.reduction_lower_reserved)
                    from_upper = fill.quantity - from_lower
                    state.lower_remaining_quantity -= from_lower
                    state.upper_remaining_quantity -= from_upper
                    state.reduction_lower_reserved -= from_lower
                    state.reduction_upper_reserved -= from_upper
                state.reduction_remaining_quantity -= fill.quantity
                state.reduction_filled_quantity += fill.quantity
                released_lower = state.reduction_lower_reserved
                released_upper = state.reduction_upper_reserved
                state.reduction_done = state.reduction_remaining_quantity <= 0
                if state.reduction_done:
                    state.reduction_lower_reserved = 0
                    state.reduction_upper_reserved = 0
                self._sync_reserved_target_orders(state)
                if not lot.quantity:
                    lot.exit_date = session
                    state.reduction_remaining_quantity = 0
                    state.reduction_lower_reserved = 0
                    state.reduction_upper_reserved = 0
                    state.reduction_done = True
                fee_cash += min(Decimal(0), cash_amount(fill.cash_delta))
                self.orders[position] = order.model_copy(
                    update={
                        "requested_quantity": order.filled_quantity + quantity,
                        "filled_quantity": order.filled_quantity + fill.quantity,
                        "scheduled_for": (
                            None
                            if state.reduction_done
                            else self._next_session(session)
                        ),
                        "status": "filled" if state.reduction_done else "partial",
                        "reason": (
                            "day30_reduction_filled_stop"
                            if state.reduction_done
                            else "day30_reduction_partial_retry"
                        ),
                        "attempt_count": order.attempt_count + 1,
                        "submitted_quantity": fill.submitted_quantity,
                        "unsubmitted_quantity": fill.unsubmitted_quantity,
                        "limit_price": fill.limit_price,
                        "reserved_quantity": fill.reserved_quantity,
                        "released_quantity": fill.released_quantity,
                    }
                )
                self.target_events.append(
                    TargetEvent(
                        event="day30_reduction_fill",
                        trade_id=lot.trade_id,
                        signal_id=order.signal_id,
                        symbol=order.symbol,
                        session=session,
                        quantity=fill.quantity,
                        fill_price=fill.price,
                        reason=(
                            "reduction_complete"
                            if state.reduction_done
                            else "partial_reduction_retry_scheduled"
                        ),
                        detail=(
                            f"requested={quantity}; released_lower={released_lower}; "
                            f"released_upper={released_upper}; "
                            f"remaining={state.reduction_remaining_quantity}"
                        ),
                    )
                )
                continue
            state.blocked_reason_counts[fill.reason] = (
                state.blocked_reason_counts.get(fill.reason, 0) + 1
            )
            _record_target_attempt(self, fill, order)
            key = (order.signal_id, fill.reason)
            if key not in self._first_reduction_blocked_event:
                self._first_reduction_blocked_event.add(key)
                self.target_events.append(
                    TargetEvent(
                        event="day30_reduction_blocked",
                        trade_id=lot.trade_id,
                        signal_id=order.signal_id,
                        symbol=order.symbol,
                        session=session,
                        quantity=quantity,
                        reason=fill.reason,
                    )
                )
            self.orders[position] = order.model_copy(
                update={
                    "scheduled_for": self._next_session(session),
                    "status": "unfilled",
                    "reason": fill.reason,
                    "attempt_count": order.attempt_count + 1,
                    "submitted_quantity": fill.submitted_quantity,
                    "unsubmitted_quantity": fill.unsubmitted_quantity,
                    "limit_price": fill.limit_price,
                    "reserved_quantity": fill.reserved_quantity,
                    "released_quantity": fill.released_quantity,
                }
            )
        return fee_cash

    def _process_backstops(self, session: date, fee_cash: Decimal) -> Decimal:
        for position, order in enumerate(self.orders):
            if (
                order.side != "sell"
                or not order.order_id.startswith("sell:")
                or order.status == "filled"
                or order.scheduled_for is None
                or order.scheduled_for > session
            ):
                continue
            state = self.targets.get(order.signal_id)
            lot = self.lots[order.signal_id]
            quantity = min(
                lot.quantity,
                self._sellable_quantity(state, session) if state is not None else lot.quantity,
            )
            if quantity <= 0:
                self.orders[position] = order.model_copy(
                    update={
                        "status": "unfilled",
                        "scheduled_for": self._next_session(session),
                        "reason": "backstop_shares_not_listed",
                    }
                )
                continue
            fill = _quote_open_fill(
                self._bar(order.symbol, session),
                self.snapshot.state_at(order.symbol, session),
                "sell",
                quantity,
                float(fee_cash),
                self.execution,
                acquired_on=lot.entry_date,
                used_volume=self.used_volume.get(order.symbol, 0),
                opening_fill_basis=self.opening_fill_basis,
            )
            costs = self._record_fill(fill, order)
            lot.exit_cash += cash_amount(fill.cash_delta)
            fee_cash += min(Decimal(0), cash_amount(fill.cash_delta))
            lot.costs += costs
            before_quantity = lot.quantity
            lot.quantity -= fill.quantity
            lot.last_market_value = cash_amount(
                lot.last_market_value * lot.quantity / before_quantity
            )
            if not lot.quantity:
                lot.exit_date = session
            else:
                lot.exit_reasons.append(f"{session.isoformat()}:{fill.reason}")
            self.orders[position] = order.model_copy(
                update={
                    "requested_quantity": order.filled_quantity + quantity,
                    "filled_quantity": order.filled_quantity + fill.quantity,
                    "scheduled_for": (self._next_session(session) if lot.quantity else session),
                    "status": (
                        "filled"
                        if not lot.quantity
                        else "partial"
                        if fill.quantity
                        else "unfilled"
                    ),
                    "reason": fill.reason,
                    "attempt_count": order.attempt_count + 1,
                    "submitted_quantity": fill.submitted_quantity,
                    "unsubmitted_quantity": fill.unsubmitted_quantity,
                    "limit_price": fill.limit_price,
                    "reserved_cash": fill.reserved_cash,
                    "released_cash": fill.released_cash,
                    "reserved_quantity": fill.reserved_quantity,
                    "released_quantity": fill.released_quantity,
                }
            )
            if fill.quantity:
                self.target_events.append(
                    TargetEvent(
                        event="backstop_fill",
                        trade_id=lot.trade_id,
                        signal_id=lot.signal.signal_id,
                        symbol=order.symbol,
                        session=session,
                        tier="backstop",
                        quantity=fill.quantity,
                        fill_price=fill.price,
                        reason=fill.reason,
                    )
                )
        return fee_cash

    def _sell_due(self, session: date, pre_auction_cash: Decimal) -> Decimal:
        fee_cash = max(Decimal(0), pre_auction_cash - self._reserved())
        fee_cash = self._process_backstops(session, fee_cash)
        fee_cash = self._process_reduction_orders(session, fee_cash)
        return self._process_target_orders(session, fee_cash, opening=True)

    def _sell_due_intraday(self, session: date, pre_auction_cash: Decimal) -> Decimal:
        fee_cash = max(Decimal(0), pre_auction_cash - self._reserved())
        return self._process_target_orders(session, fee_cash, opening=False)

    def _sell_due_legacy(self, session: date, pre_auction_cash: Decimal) -> Decimal:
        fee_cash = max(Decimal(0), pre_auction_cash - self._reserved())
        due_targets = sorted(
            (
                (position, order)
                for position, order in enumerate(self.orders)
                if order.side == "sell"
                and order.order_id.startswith("sell-target:")
                and order.status not in {"filled", "expired"}
                and order.scheduled_for is not None
                and order.scheduled_for <= session
            ),
            key=lambda item: (
                item[1].signal_id,
                0 if item[1].order_id.endswith(":lower") else 1,
            ),
        )
        for position, order in due_targets:
            state = self.targets.get(order.signal_id)
            tier: Literal["lower", "upper"] = (
                "lower" if order.order_id.endswith(":lower") else "upper"
            )
            if state is None or state.fallback:
                self.orders[position] = order.model_copy(
                    update={
                        "status": "expired",
                        "scheduled_for": None,
                        "reason": "target_order_cancelled_after_fallback",
                    }
                )
                continue
            target = state.lower_price if tier == "lower" else state.upper_price
            remaining = (
                state.lower_remaining_quantity
                if tier == "lower"
                else state.upper_remaining_quantity
            )
            if target is None or remaining <= 0:
                self.orders[position] = order.model_copy(
                    update={"status": "filled", "scheduled_for": session}
                )
                continue
            lot = state.lot
            quantity = min(remaining, lot.quantity)
            if quantity <= 0:
                self.orders[position] = order.model_copy(
                    update={"status": "filled", "scheduled_for": session}
                )
                continue
            if not _is_board_lot(quantity):
                blocked = FillAttempt(
                    session=session,
                    symbol=order.symbol,
                    side="sell",
                    requested_quantity=quantity,
                    unsubmitted_quantity=quantity,
                    reason="non_lot_target_quantity",
                    limit_price=float(target),
                )
                state.attempt_counts[tier] = state.attempt_counts.get(tier, 0) + 1
                state.blocked_reason_counts[blocked.reason] = (
                    state.blocked_reason_counts.get(blocked.reason, 0) + 1
                )
                self._record_target_fill_event(state, session, tier, blocked, target, quantity)
                _record_target_attempt(self, blocked, order)
                self.orders[position] = order.model_copy(
                    update={
                        "requested_quantity": order.filled_quantity + quantity,
                        "scheduled_for": self._next_session(session),
                        "status": "unfilled",
                        "reason": f"{blocked.reason};target={target}",
                        "attempt_count": order.attempt_count + 1,
                        "submitted_quantity": 0,
                        "unsubmitted_quantity": quantity,
                        "limit_price": float(target),
                    }
                )
                continue
            fill = match_target_sell(
                self._bar(order.symbol, session),
                self.snapshot.state_at(order.symbol, session),
                quantity,
                target,
                self.execution,
                acquired_on=lot.entry_date,
                used_volume=self.used_volume.get(order.symbol, 0),
                fee_cash=float(fee_cash),
                opening_fill_basis=self.opening_fill_basis,
            )
            state.attempt_counts[tier] = state.attempt_counts.get(tier, 0) + 1
            if fill.quantity:
                costs = _record_target_attempt(self, fill, order)
                before_quantity = lot.quantity
                lot.exit_cash += cash_amount(fill.cash_delta)
                lot.costs += costs
                lot.quantity -= fill.quantity
                lot.last_market_value = cash_amount(
                    lot.last_market_value * lot.quantity / before_quantity
                )
                if tier == "lower":
                    state.lower_remaining_quantity -= fill.quantity
                    state.lower_filled_quantity += fill.quantity
                else:
                    state.upper_remaining_quantity -= fill.quantity
                    state.upper_filled_quantity += fill.quantity
                state.target_fill_sessions.add(session)
                fee_cash += min(Decimal(0), cash_amount(fill.cash_delta))
                if not lot.quantity:
                    lot.exit_date = session
                elif fill.quantity < quantity:
                    lot.exit_reasons.append(f"{session.isoformat()}:{fill.reason}")
                self._record_target_fill_event(state, session, tier, fill, target, quantity)
                state_obj = self.snapshot.state_at(order.symbol, session)
                if (
                    state_obj is not None
                    and state_obj.limit_down is not None
                    and target < Decimal(str(state_obj.limit_down))
                ):
                    self.target_events.append(
                        TargetEvent(
                            event="target_below_limit_down_clipped",
                            trade_id=lot.trade_id,
                            signal_id=lot.signal.signal_id,
                            symbol=order.symbol,
                            session=session,
                            tier=tier,
                            target_price=float(target),
                            quantity=fill.quantity,
                            fill_price=fill.price,
                            reason="legal_limit_down_boundary_used",
                        )
                    )
            else:
                state.blocked_reason_counts[fill.reason] = (
                    state.blocked_reason_counts.get(fill.reason, 0) + 1
                )
                self._record_target_fill_event(state, session, tier, fill, target, quantity)
                _record_target_attempt(self, fill, order)
            remaining_after = (
                state.lower_remaining_quantity
                if tier == "lower"
                else state.upper_remaining_quantity
            )
            next_session = self._next_session(session)
            self.orders[position] = order.model_copy(
                update={
                    "requested_quantity": order.filled_quantity + quantity,
                    "filled_quantity": order.filled_quantity + fill.quantity,
                    "scheduled_for": next_session if remaining_after > 0 else session,
                    "status": (
                        "filled"
                        if remaining_after <= 0
                        else "partial"
                        if fill.quantity
                        else "unfilled"
                    ),
                    "reason": f"{fill.reason};target={target}",
                    "attempt_count": order.attempt_count + 1,
                    "submitted_quantity": fill.submitted_quantity,
                    "unsubmitted_quantity": fill.unsubmitted_quantity,
                    "limit_price": fill.limit_price,
                    "reserved_quantity": fill.reserved_quantity,
                    "released_quantity": fill.released_quantity,
                }
            )

        for position, order in enumerate(self.orders):
            if (
                order.side != "sell"
                or not order.order_id.startswith("sell:")
                or order.status == "filled"
                or order.scheduled_for is None
                or order.scheduled_for > session
            ):
                continue
            lot = self.lots[order.signal_id]
            quantity = lot.quantity
            state = self.targets.get(order.signal_id)
            if state is not None:
                quantity = min(quantity, self._sellable_quantity(state, session))
            if quantity <= 0:
                self.orders[position] = order.model_copy(
                    update={
                        "status": "unfilled",
                        "scheduled_for": self._next_session(session),
                        "reason": "backstop_shares_not_listed",
                    }
                )
                continue
            fill = _quote_open_fill(
                self._bar(order.symbol, session),
                self.snapshot.state_at(order.symbol, session),
                "sell",
                quantity,
                float(fee_cash),
                self.execution,
                acquired_on=lot.entry_date,
                used_volume=self.used_volume.get(order.symbol, 0),
                opening_fill_basis=self.opening_fill_basis,
            )
            costs = self._record_fill(fill, order)
            lot.exit_cash += cash_amount(fill.cash_delta)
            fee_cash += min(Decimal(0), cash_amount(fill.cash_delta))
            lot.costs += costs
            before_quantity = lot.quantity
            lot.quantity -= fill.quantity
            lot.last_market_value = cash_amount(
                lot.last_market_value * lot.quantity / before_quantity
            )
            if not lot.quantity:
                lot.exit_date = session
            else:
                lot.exit_reasons.append(f"{session.isoformat()}:{fill.reason}")
            self.orders[position] = order.model_copy(
                update={
                    "requested_quantity": order.filled_quantity + quantity,
                    "filled_quantity": order.filled_quantity + fill.quantity,
                    "scheduled_for": (self._next_session(session) if lot.quantity else session),
                    "status": (
                        "filled"
                        if not lot.quantity
                        else "partial"
                        if fill.quantity
                        else "unfilled"
                    ),
                    "reason": fill.reason,
                    "attempt_count": order.attempt_count + 1,
                    "submitted_quantity": fill.submitted_quantity,
                    "unsubmitted_quantity": fill.unsubmitted_quantity,
                    "limit_price": fill.limit_price,
                    "reserved_cash": fill.reserved_cash,
                    "released_cash": fill.released_cash,
                    "reserved_quantity": fill.reserved_quantity,
                    "released_quantity": fill.released_quantity,
                }
            )
            if fill.quantity:
                self.target_events.append(
                    TargetEvent(
                        event="backstop_fill",
                        trade_id=lot.trade_id,
                        signal_id=lot.signal.signal_id,
                        symbol=order.symbol,
                        session=session,
                        tier="backstop",
                        quantity=fill.quantity,
                        fill_price=fill.price,
                        reason=fill.reason,
                    )
                )
        return fee_cash

    def target_plans(self) -> tuple[TargetPlanRecord, ...]:
        records = []
        for state in self.targets.values():
            entry_date = state.lot.entry_date
            assert entry_date is not None
            records.append(
                TargetPlanRecord(
                    trade_id=state.lot.trade_id,
                    signal_id=state.lot.signal.signal_id,
                    symbol=state.lot.signal.symbol,
                    entry_date=entry_date,
                    entry_price=float(state.computation.entry_price),
                    entry_quantity=state.lot.entry_quantity,
                    method_id=state.method.id,
                    status="fallback" if state.fallback else "available",
                    reason=state.fallback_reason,
                    lower_price=float(state.lower_price) if state.lower_price is not None else None,
                    upper_price=float(state.upper_price) if state.upper_price is not None else None,
                    lower_initial_quantity=state.lower_initial_quantity,
                    upper_initial_quantity=state.upper_initial_quantity,
                    lower_remaining_quantity=state.lower_remaining_quantity,
                    upper_remaining_quantity=state.upper_remaining_quantity,
                    lower_filled_quantity=state.lower_filled_quantity,
                    upper_filled_quantity=state.upper_filled_quantity,
                    split_reason=state.split_reason or state.fallback_reason or "not_available",
                    fallback_session=state.fallback_session,
                    takeover_session=state.takeover_session,
                    target_orders_expired=state.target_orders_expired,
                    same_day_two_tier=state.same_day_two_tier,
                    action_adjustments=tuple(state.action_adjustments),
                    attempt_counts=dict(sorted(state.attempt_counts.items())),
                    blocked_reason_counts=dict(sorted(state.blocked_reason_counts.items())),
                    target_fill_sessions=tuple(sorted(state.target_fill_sessions)),
                    day30_decided_on=state.day30_decided_on,
                    day30_lower_filled=state.day30_lower_filled,
                    reduction_initial_quantity=state.reduction_initial_quantity,
                    reduction_remaining_quantity=state.reduction_remaining_quantity,
                    reduction_filled_quantity=state.reduction_filled_quantity,
                    reduction_lower_reserved=state.reduction_lower_reserved,
                    reduction_upper_reserved=state.reduction_upper_reserved,
                    reduction_done=state.reduction_done,
                )
            )
        return tuple(records)
