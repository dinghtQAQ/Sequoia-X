"""Research entry replay with shared cash, capacity, and exits."""

from collections.abc import Iterable, Mapping
from datetime import date
from decimal import Decimal

from .dataset import DailyBar, DatasetSnapshot, SecurityState
from .entry_allocation import EntryRequest, cash_amount, reserve_close_entries
from .entry_rules import EntryRule, EntryRuleObservation, EntryRuleObserver
from .portfolio import (
    BenchmarkDay,
    PortfolioOrder,
    PortfolioPolicy,
    PortfolioResult,
    _benchmark_series,
    _SharedAccount,
)
from .protocol import DateWindow, FrozenProtocol
from .replay import ExecutionPolicy, FillAttempt, Signal, quote_open_fill

_OPEN_ABOVE_BUY_LIMIT = "open_above_buy_limit"
_SLIPPED_PRICE_ABOVE_BUY_LIMIT = "slipped_price_above_buy_limit"
_MATCHING_REJECTIONS = frozenset(
    {
        "slipped_price_outside_observed_range",
        "slipped_price_outside_price_limits",
        "insufficient_capacity_or_lot",
        "insufficient_cash_for_execution_costs",
    }
)


def _validate_execution_policy(
    frozen: FrozenProtocol,
    policy: ExecutionPolicy,
    entry_rule: EntryRule,
) -> None:
    if f"execution_policy:{policy.policy_id}" not in frozen.protocol.trading.fees:
        raise ValueError("冻结协议未精确绑定 execution_policy 指纹；请先登记数值执行模型再冻结")
    if frozen.protocol.trading.entry_order_time != entry_rule.entry_order_time:
        raise ValueError("冻结协议订单时点与当前入场规则不符；须新建并冻结精确绑定版本")


def run_entry_portfolio(
    snapshot: DatasetSnapshot,
    frozen_protocol: FrozenProtocol,
    execution_policy: ExecutionPolicy,
    selection_policy: PortfolioPolicy,
    *,
    entry_rule: EntryRule,
    signals: tuple[Signal, ...],
    benchmark: Mapping[date, float] | None = None,
    window: DateWindow | None = None,
) -> PortfolioResult:
    """Replay research entry decisions in one shared account."""
    protocol = frozen_protocol.protocol
    _validate_execution_policy(frozen_protocol, execution_policy, entry_rule)
    if f"selection_policy:{selection_policy.policy_id}" not in protocol.trading.capacity.split():
        raise ValueError("中性选择政策未通过 selection_policy 标识绑定冻结协议")
    if protocol.data_snapshot_id != snapshot.snapshot_id:
        raise ValueError("数据快照与冻结协议不符")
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
    account = (
        _LimitedEntryRuleAccount
        if entry_rule.kind in {"next_open_limit", "rebound_close"}
        else _EntryRuleAccount
    )
    return account(
        snapshot,
        frozen_protocol,
        execution_policy,
        selection_policy,
        window,
        calendar,
        signals,
        reference,
        entry_rule,
    ).run()


class _EntryRuleAccount(_SharedAccount):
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
        entry_rule: EntryRule,
    ) -> None:
        super().__init__(
            snapshot,
            frozen,
            execution,
            selection,
            window,
            calendar,
            signals,
            benchmark,
        )
        self.entry_cancellations: dict[date, list[tuple[Signal, str]]] = {}
        self.entry_triggers: dict[date, list[tuple[Signal, EntryRuleObservation]]] = {}
        states = {(state.symbol, state.effective_date): state for state in snapshot.states}
        observer = EntryRuleObserver(snapshot, bars=self.bars, states=states)
        for signal in signals:
            observation = observer.observe(
                entry_rule,
                symbol=signal.symbol,
                signal_date=signal.signal_date,
                through=window.end,
            )
            if observation.status == "triggered":
                assert observation.trigger_date is not None
                self.entry_triggers.setdefault(observation.trigger_date, []).append(
                    (signal, observation)
                )
            else:
                assert observation.reason is not None
                self.entry_cancellations.setdefault(observation.resolved_on, []).append(
                    (signal, observation.reason)
                )

    def _append_entry_orders(
        self,
        candidates: Iterable[Signal],
        session: date,
        nav: Decimal,
        *,
        bars: Mapping[str, DailyBar | None],
        states: Mapping[str, SecurityState | None],
        buy_limits: Mapping[str, Decimal | None],
    ) -> None:
        candidates = tuple(candidates)
        if not candidates:
            return
        symbols = {signal.symbol for signal in candidates}
        decisions = reserve_close_entries(
            candidates,
            self.frozen.protocol.trading,
            self.selection.daily_entry_slots,
            nav=nav,
            available_cash=self.cash - self._reserved(),
            universe=self.snapshot.manifest.symbols,
            held={lot.signal.symbol for lot in self.lots.values() if lot.quantity},
            pending={
                order.symbol
                for order in self.orders
                if order.side == "buy" and order.status == "pending"
            },
            bars={symbol: bars.get(symbol) for symbol in symbols},
            states={symbol: states.get(symbol) for symbol in symbols},
        )
        next_session = next((day for day in self.snapshot.calendar if day > session), None)
        for signal in candidates:
            lot = self.lots[signal.signal_id]
            decision = decisions[signal.signal_id]
            entry = decision if isinstance(decision, EntryRequest) else None
            limit = buy_limits[signal.signal_id]
            pending_reason = "entry_rule_awaiting_open" if limit is not None else "next_session_day"
            self.orders.append(
                PortfolioOrder(
                    order_id="buy:" + signal.signal_id,
                    trade_id=lot.trade_id,
                    signal_id=signal.signal_id,
                    episode_id=signal.episode_id,
                    symbol=signal.symbol,
                    side="buy",
                    created_on=session,
                    scheduled_for=next_session,
                    requested_quantity=entry.quantity if entry else 0,
                    filled_quantity=0,
                    frozen_cash=float(entry.reserved_cash) if entry else 0,
                    cash_budget=float(entry.budget) if entry else 0,
                    order_type=(
                        "strategy_buy_limit_reserved_at_session_limit_up"
                        if limit is not None
                        else self.execution.order_type
                    ),
                    limit_price=float(limit) if limit is not None else None,
                    status="rejected" if isinstance(decision, str) else "pending",
                    reason=decision if isinstance(decision, str) else pending_reason,
                    attempt_count=0,
                )
            )

    def _append_no_entry_order(self, signal: Signal, session: date, reason: str) -> None:
        lot = self.lots[signal.signal_id]
        self.orders.append(
            PortfolioOrder(
                order_id="buy:" + signal.signal_id,
                trade_id=lot.trade_id,
                signal_id=signal.signal_id,
                episode_id=signal.episode_id,
                symbol=signal.symbol,
                side="buy",
                created_on=session,
                scheduled_for=None,
                requested_quantity=0,
                filled_quantity=0,
                frozen_cash=0,
                status="rejected",
                reason=reason,
                attempt_count=0,
            )
        )

    def _issue_orders(self, session: date, nav: Decimal) -> None:
        for signal, reason in self.entry_cancellations.get(session, ()):
            self._append_no_entry_order(signal, session, reason)
        triggered = self.entry_triggers.get(session)
        if not triggered:
            return
        candidates = [signal for signal, _ in triggered]
        self._append_entry_orders(
            self.selection.ordered_signals(candidates, session),
            session,
            nav,
            bars={
                signal.symbol: observation.trigger_bar
                for signal, observation in triggered
            },
            states={
                signal.symbol: observation.trigger_state
                for signal, observation in triggered
            },
            buy_limits={
                signal.signal_id: observation.buy_limit
                for signal, observation in triggered
            },
        )


class _LimitedEntryRuleAccount(_EntryRuleAccount):
    def _prepare_opening_buys(
        self,
        session: date,
        opening_cash: Decimal,
        known_nav: Decimal,
    ) -> dict[str, tuple[Decimal, FillAttempt]]:
        limits: dict[int, float] = {}
        for position, order in enumerate(self.orders):
            if order.side != "buy" or order.status != "pending" or order.scheduled_for != session:
                continue
            assert order.limit_price is not None
            state = self.snapshot.state_at(order.symbol, session)
            if (
                state is not None
                and state.limit_rule == "bounded"
                and state.limit_down is not None
                and order.limit_price < state.limit_down
            ):
                rule_quote = quote_open_fill(
                    None, state, "buy", order.requested_quantity, order.cash_budget, self.execution
                )
                # Preserve unsupported exchange rules before enforcing a known price floor.
                if (
                    rule_quote.limit_price is not None
                    or rule_quote.reason == "insufficient_cash_at_limit_or_lot"
                ):
                    self.orders[position] = order.model_copy(
                        update={
                            "status": "rejected",
                            "reason": "buy_limit_below_session_limit_down",
                            "frozen_cash": 0,
                            "unsubmitted_quantity": order.requested_quantity,
                        }
                    )
                    continue
            limits[position] = order.limit_price
        # Keep the shared pre-auction reservation and size at the verified exchange limit-up.
        prepared = super()._prepare_opening_buys(session, opening_cash, known_nav)
        for position, limit in limits.items():
            order = self.orders[position]
            if order.order_id in prepared:
                self.orders[position] = order.model_copy(update={"limit_price": limit})
        return prepared

    def _buy_pending(
        self,
        session: date,
        index: int,
        prepared: dict[str, tuple[Decimal, FillAttempt]],
    ) -> None:
        # The shared settlement loop quotes inline. Use its bookkeeping with a capped quote.
        for position, order in enumerate(self.orders):
            if order.order_id not in prepared:
                continue
            budget, submission = prepared[order.order_id]
            bar = self._bar(order.symbol, session)
            fill = quote_open_fill(
                bar,
                self.snapshot.state_at(order.symbol, session),
                "buy",
                order.requested_quantity,
                float(budget),
                self.execution,
                used_volume=self.used_volume.get(order.symbol, 0),
            )
            if (
                fill.submitted_quantity != submission.submitted_quantity
                or fill.reserved_cash != submission.reserved_cash
            ):
                raise ArithmeticError("同批撮合结果不能改变事前申报预算")
            assert order.limit_price is not None
            fill = _apply_buy_limit(
                fill, submission, bar, Decimal(str(order.limit_price)), self.execution
            )
            if fill.session is None:
                fill = fill.model_copy(update={"session": session, "symbol": order.symbol})
            costs = self._record_fill(fill, order)
            if fill.quantity:
                lot = self.lots[order.signal_id]
                lot.quantity = lot.entry_quantity = fill.quantity
                lot.entry_date, lot.entry_index = session, index
                lot.entry_cash = -cash_amount(fill.cash_delta)
                lot.costs += costs
                assert fill.market_price is not None
                lot.last_market_value = cash_amount(Decimal(str(fill.market_price)) * fill.quantity)
            reason = fill.reason
            if fill.quantity < fill.submitted_quantity:
                reason += ";entry_remainder_expired"
            if fill.unsubmitted_quantity:
                reason += f";unsubmitted_request:{fill.unsubmitted_quantity}"
            self.orders[position] = order.model_copy(
                update={
                    "filled_quantity": fill.quantity,
                    "frozen_cash": 0,
                    "status": fill.status,
                    "reason": reason,
                    "attempt_count": 1,
                    "released_cash": fill.released_cash,
                    "reserved_quantity": fill.reserved_quantity,
                    "released_quantity": fill.released_quantity,
                }
            )

    def _record_execution_support(self, fill: FillAttempt, context: str) -> None:
        if fill.reason not in {_OPEN_ABOVE_BUY_LIMIT, _SLIPPED_PRICE_ABOVE_BUY_LIMIT}:
            super()._record_execution_support(fill, context)


def _apply_buy_limit(
    fill: FillAttempt,
    submission: FillAttempt,
    bar: DailyBar | None,
    buy_limit: Decimal,
    execution: ExecutionPolicy,
) -> FillAttempt:
    if submission.limit_price is None:
        return fill
    effective_limit = float(min(buy_limit, Decimal(str(submission.limit_price))))
    reason = None
    if (
        bar is not None
        and bar.open is not None
        and (fill.quantity > 0 or fill.reason in _MATCHING_REJECTIONS)
    ):
        opening = Decimal(str(bar.open))
        if opening > buy_limit:
            reason = _OPEN_ABOVE_BUY_LIMIT
        else:
            # The shared quote omits prices when the open passed checks but did not fill.
            slipped = (
                Decimal(str(fill.price))
                if fill.price is not None
                else cash_amount(opening * (1 + Decimal(str(execution.slippage_bps)) / 10_000))
            )
            if slipped > buy_limit:
                reason = _SLIPPED_PRICE_ABOVE_BUY_LIMIT
    if reason is not None and bar is not None:
        return submission.model_copy(
            update={"reason": reason, "limit_price": effective_limit, "market_price": bar.open}
        )
    return fill.model_copy(update={"limit_price": effective_limit})
