"""Shared-account replay with a frozen research exit rule.

This module is deliberately outside the production planner and paper-account
paths. It reuses the published account engine and changes only the exit trigger.
"""

from collections.abc import Mapping
from datetime import date
from decimal import Decimal
from typing import Literal

from pydantic import Field

from .dataset import DatasetSnapshot
from .exit_rules import ExitRule, ExitRuleBinding, exit_trigger
from .portfolio import (
    BenchmarkDay,
    PortfolioOrder,
    PortfolioPolicy,
    PortfolioResult,
    _benchmark_series,
    _SharedAccount,
)
from .protocol import DateWindow, FrozenModel, FrozenProtocol
from .replay import (
    ExecutionPolicy,
    FillAttempt,
    Signal,
    replay_ma_signals,
    validate_execution_policy,
)

IMPLEMENTATION_VERSION = "shared-account-exit-rule-v1"

KNOWN_UNSUPPORTED_STOP_ACTIONS = {
    ("603826", date(2026, 7, 14)): (
        "frozen_snapshot_has_no_reliable_mixed_stock_cash_action"
    ),
}

StopReferenceMethod = Literal[
    "actual_entry_fill_price",
    "corporate_action_adjusted_entry_fill_price",
]


class ExitEvent(FrozenModel):
    """The close-confirmed trigger and its next-open order."""

    order_id: str
    trade_id: str
    signal_id: str
    symbol: str
    entry_date: date
    entry_index: int = Field(ge=0)
    trigger_date: date
    trigger_index: int = Field(ge=0)
    holding_sessions: int = Field(ge=1)
    reasons: tuple[str, ...]
    trigger_reason: str
    close_price: float | None = None
    entry_fill_price: float | None = None
    stop_reference_price: float | None = None
    stop_reference_method: StopReferenceMethod | None = None
    stop_reference_actions: tuple[str, ...] = ()
    stop_threshold: float | None = None
    scheduled_for: date | None = None
    backstop_sessions: int = Field(ge=1)


class StopSkip(FrozenModel):
    """An optional stop was not evaluated because its economic reference is unsafe."""

    trade_id: str
    signal_id: str
    symbol: str
    entry_date: date
    first_skipped_session: date
    reason: str
    entry_fill_price: float | None = None


class ExitPortfolioResult(FrozenModel):
    account: PortfolioResult
    binding: ExitRuleBinding
    exit_rule: ExitRule
    implementation_version: str = IMPLEMENTATION_VERSION
    events: tuple[ExitEvent, ...]
    stop_skips: tuple[StopSkip, ...] = ()


def run_exit_portfolio(
    snapshot: DatasetSnapshot,
    frozen_protocol: FrozenProtocol,
    execution_policy: ExecutionPolicy,
    selection_policy: PortfolioPolicy,
    *,
    exit_rule: ExitRule,
    binding: ExitRuleBinding,
    signals: tuple[Signal, ...] | None = None,
    benchmark: Mapping[date, float] | None = None,
    window: DateWindow | None = None,
) -> ExitPortfolioResult:
    """Replay the original entry and shared cash with one frozen exit rule."""
    protocol = frozen_protocol.protocol
    validate_execution_policy(frozen_protocol, execution_policy)
    if binding.protocol_id != frozen_protocol.protocol_id:
        raise ValueError("exit-rule sidecar binding protocol_id does not match the frozen protocol")
    if binding.exit_rule.policy_id != exit_rule.policy_id:
        raise ValueError("exit-rule sidecar binding does not match the requested rule")
    if protocol.trading.exit_order_time != "after_day_60_close_next_tradable_open":
        raise ValueError("退出规则仍须保留原 60 日兜底协议")
    if exit_rule.backstop_sessions != protocol.trading.holding_sessions:
        raise ValueError("退出规则兜底必须与原持有期限一致")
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
    if signals is None:
        signals = replay_ma_signals(snapshot, through=window.end)
    signals = tuple(
        signal for signal in signals if window.start <= signal.signal_date <= window.end
    )
    if any(signal.signal_date not in calendar for signal in signals):
        raise ValueError("外部信号日期必须属于重放窗口的全市场交易日历")
    if len({signal.signal_id for signal in signals}) != len(signals):
        raise ValueError("同一 signal_id 不可重复提交")
    reference = _benchmark_series(calendar, benchmark, protocol.trading.initial_capital)
    replay = _ExitRuleAccount(
        snapshot,
        frozen_protocol,
        execution_policy,
        selection_policy,
        window,
        calendar,
        signals,
        reference,
        exit_rule,
    )
    account = replay.run()
    return ExitPortfolioResult(
        account=account,
        binding=binding,
        exit_rule=exit_rule,
        events=tuple(replay.exit_events),
        stop_skips=tuple(replay.stop_skips),
    )


class _ExitRuleAccount(_SharedAccount):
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
        exit_rule: ExitRule,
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
        self.exit_rule = exit_rule
        self.exit_events: list[ExitEvent] = []
        self.stop_skips: list[StopSkip] = []
        self.entry_fill_prices: dict[str, float] = {}
        self._stop_skip_seen: set[tuple[str, str]] = set()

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
                assert fill.price is not None, "positive buy fill must have a price"
                self.entry_fill_prices[fill.trade_id] = fill.price

    def _record_stop_skip(
        self,
        lot,
        session: date,
        reason: str,
    ) -> None:
        key = (lot.trade_id, reason)
        if key in self._stop_skip_seen:
            return
        self._stop_skip_seen.add(key)
        assert lot.entry_date is not None
        self.stop_skips.append(
            StopSkip(
                trade_id=lot.trade_id,
                signal_id=lot.signal.signal_id,
                symbol=lot.signal.symbol,
                entry_date=lot.entry_date,
                first_skipped_session=session,
                reason=reason,
                entry_fill_price=self.entry_fill_prices.get(lot.trade_id),
            )
        )

    def _stop_reference(
        self,
        lot,
        session: date,
    ) -> tuple[
        float | None,
        StopReferenceMethod | None,
        str | None,
        tuple[str, ...],
    ]:
        """Return the economic entry reference on the same raw-price basis as the close."""
        entry_fill = self.entry_fill_prices.get(lot.trade_id)
        if entry_fill is None or lot.entry_date is None or lot.entry_quantity <= 0:
            return None, None, "missing_actual_entry_fill", ()
        for (symbol, event_date), gap_reason in KNOWN_UNSUPPORTED_STOP_ACTIONS.items():
            if (
                symbol == lot.signal.symbol
                and lot.entry_date < event_date <= session
            ):
                return (
                    None,
                    None,
                    f"known_unadapted_corporate_action:{symbol}/{event_date.isoformat()}:{gap_reason}",
                    (),
                )
        actions = [
            action
            for action in self.snapshot.actions
            if action.symbol == lot.signal.symbol
            and lot.entry_date < action.ex_date <= session
        ]
        if any(action.available_on > session for action in actions):
            return None, None, "corporate_action_not_known_by_session", ()
        share_actions = [action for action in actions if action.share_multiplier != 1]
        if len(share_actions) > 1:
            return (
                None,
                None,
                "multiple_share_actions_require_verified_combined_factor",
                (),
            )
        if any(
            action.cash_per_share == 0 and action.withholding_tax_per_share > 0
            for action in actions
        ):
            return (
                None,
                None,
                "withholding_tax_without_auditable_cash_distribution",
                (),
            )

        shares = Decimal(lot.entry_quantity)
        basis = Decimal(str(entry_fill)) * shares
        action_ids: list[str] = []
        for ex_date in sorted({action.ex_date for action in actions}):
            day_actions = [action for action in actions if action.ex_date == ex_date]
            day_share_actions = [
                action for action in day_actions if action.share_multiplier != 1
            ]
            if len(day_share_actions) > 1:
                return (
                    None,
                    None,
                    "multiple_share_actions_require_verified_combined_factor",
                    (),
                )
            shares_at_session_start = shares
            for action in day_actions:
                if action.cash_per_share:
                    basis -= Decimal(str(action.cash_per_share)) * shares_at_session_start
                action_ids.append(action.action_id)
            if day_share_actions:
                new_shares = shares * Decimal(str(day_share_actions[0].share_multiplier))
                if new_shares != new_shares.to_integral_value():
                    return None, None, "fractional_share_disposal_not_supported", ()
                shares = new_shares
        if shares <= 0:
            return (
                None,
                None,
                "corporate_action_produced_non_positive_quantity",
                (),
            )
        method: StopReferenceMethod = (
            "corporate_action_adjusted_entry_fill_price"
            if actions
            else "actual_entry_fill_price"
        )
        return float(basis / shares), method, None, tuple(action_ids)

    def _valid_close(self, symbol: str, session: date) -> float | None:
        bar = self._bar(symbol, session)
        state = self.snapshot.state_at(symbol, session)
        if bar is None or state is None:
            return None
        if not state.listed or state.suspended:
            return None
        if (
            state.limit_rule != "bounded"
            or state.limit_up is None
            or state.limit_down is None
        ):
            return None
        if (
            bar.status != "trading"
            or bar.price_basis != "raw"
            or bar.close is None
            or bar.volume is None
            or bar.volume <= 0
        ):
            return None
        if not state.limit_down <= bar.close <= state.limit_up:
            return None
        if bar.high is not None and bar.low is not None:
            if bar.high < bar.low:
                return None
            if bar.open is not None and not (
                bar.low <= bar.open <= bar.high
            ):
                return None
            if not bar.low <= bar.close <= bar.high:
                return None
        return bar.close

    def _schedule_exits(self, session: date, index: int) -> None:
        for lot in self.lots.values():
            if (
                not lot.quantity
                or lot.entry_index is None
                or lot.entry_date is None
                or any(
                    order.side == "sell" and order.signal_id == lot.signal.signal_id
                    for order in self.orders
                )
            ):
                continue
            close = None
            reference = None
            reference_method = None
            reference_skip_reason = None
            reference_actions: tuple[str, ...] = ()
            if self.exit_rule.kind == "close_stop":
                close = self._valid_close(lot.signal.symbol, session)
                (
                    reference,
                    reference_method,
                    reference_skip_reason,
                    reference_actions,
                ) = self._stop_reference(lot, session)
                if reference is None and close is not None:
                    assert reference_skip_reason is not None
                    self._record_stop_skip(lot, session, reference_skip_reason)
            trigger = exit_trigger(
                self.exit_rule,
                session_index=index,
                entry_index=lot.entry_index,
                close=close,
                entry_price=reference,
            )
            if trigger is None:
                continue
            next_session = next(
                (day for day in self.snapshot.calendar if day > session), None
            )
            reason = "+".join(trigger.reasons)
            order_id = "sell:" + lot.signal.signal_id
            self.orders.append(
                PortfolioOrder(
                    order_id=order_id,
                    trade_id=lot.trade_id,
                    signal_id=lot.signal.signal_id,
                    episode_id=lot.signal.episode_id,
                    symbol=lot.signal.symbol,
                    side="sell",
                    created_on=session,
                    scheduled_for=next_session,
                    requested_quantity=lot.quantity,
                    filled_quantity=0,
                    frozen_cash=0,
                    status="pending",
                    reason=f"{self.exit_rule.protocol_token}:{reason}",
                    attempt_count=0,
                )
            )
            self.exit_events.append(
                ExitEvent(
                    order_id=order_id,
                    trade_id=lot.trade_id,
                    signal_id=lot.signal.signal_id,
                    symbol=lot.signal.symbol,
                    entry_date=lot.entry_date,
                    entry_index=lot.entry_index,
                    trigger_date=session,
                    trigger_index=index,
                    holding_sessions=trigger.holding_sessions,
                    reasons=trigger.reasons,
                    trigger_reason=reason,
                    close_price=trigger.close_price,
                    entry_fill_price=self.entry_fill_prices.get(lot.trade_id),
                    stop_reference_price=reference,
                    stop_reference_method=reference_method,
                    stop_reference_actions=reference_actions,
                    stop_threshold=trigger.stop_threshold,
                    scheduled_for=next_session,
                    backstop_sessions=self.exit_rule.backstop_sessions,
                )
            )
