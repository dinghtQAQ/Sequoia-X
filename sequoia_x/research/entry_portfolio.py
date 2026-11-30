"""Research-only delayed-entry replay; the production account stays unchanged."""

from collections.abc import Iterable, Mapping
from datetime import date
from decimal import Decimal

from .dataset import DailyBar, DatasetSnapshot, SecurityState
from .entry_allocation import EntryRequest, reserve_close_entries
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
from .replay import ExecutionPolicy, Signal


def _validate_execution_policy(
    frozen: FrozenProtocol,
    policy: ExecutionPolicy,
    entry_rule: EntryRule,
) -> None:
    fee_items = tuple(
        token
        for item in frozen.protocol.trading.fees
        for token in item.split()
    )
    if f"execution_policy:{policy.policy_id}" not in fee_items:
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
    """Replay delayed entry decisions without changing the production entry point."""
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
    return _EntryRuleAccount(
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
                    status="rejected" if isinstance(decision, str) else "pending",
                    reason=decision if isinstance(decision, str) else "next_session_day",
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
        )
