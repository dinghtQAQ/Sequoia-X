"""Shared-account replay with a frozen research exit rule.

This module is deliberately outside the production planner and paper-account
paths. It reuses the published account engine and changes only the exit trigger.
"""

from collections.abc import Mapping
from datetime import date

from pydantic import Field

from .dataset import DatasetSnapshot
from .exit_rules import ExitRule, exit_trigger
from .portfolio import (
    BenchmarkDay,
    PortfolioOrder,
    PortfolioPolicy,
    PortfolioResult,
    _benchmark_series,
    _SharedAccount,
)
from .protocol import DateWindow, FrozenModel, FrozenProtocol
from .replay import ExecutionPolicy, Signal, replay_ma_signals, validate_execution_policy

IMPLEMENTATION_VERSION = "shared-account-exit-rule-v1"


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
    stop_threshold: float | None = None
    scheduled_for: date | None = None
    backstop_sessions: int = Field(ge=1)


class ExitPortfolioResult(FrozenModel):
    account: PortfolioResult
    exit_rule: ExitRule
    implementation_version: str = IMPLEMENTATION_VERSION
    events: tuple[ExitEvent, ...]


def run_exit_portfolio(
    snapshot: DatasetSnapshot,
    frozen_protocol: FrozenProtocol,
    execution_policy: ExecutionPolicy,
    selection_policy: PortfolioPolicy,
    *,
    exit_rule: ExitRule,
    signals: tuple[Signal, ...] | None = None,
    benchmark: Mapping[date, float] | None = None,
    window: DateWindow | None = None,
) -> ExitPortfolioResult:
    """Replay the original entry and shared cash with one frozen exit rule."""
    protocol = frozen_protocol.protocol
    validate_execution_policy(frozen_protocol, execution_policy)
    if protocol.trading.exit_rule_id != exit_rule.protocol_token:
        raise ValueError(
            "冻结协议未精确绑定 exit_rule 指纹；请先登记并冻结规则"
        )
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
        exit_rule=exit_rule,
        events=tuple(replay.exit_events),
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
            close = (
                self._valid_close(lot.signal.symbol, session)
                if self.exit_rule.kind == "close_stop"
                else None
            )
            trigger = exit_trigger(
                self.exit_rule,
                session_index=index,
                entry_index=lot.entry_index,
                close=close,
                entry_price=float(lot.entry_price) if lot.entry_price is not None else None,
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
                    entry_fill_price=(
                        float(lot.entry_price) if lot.entry_price is not None else None
                    ),
                    stop_threshold=trigger.stop_threshold,
                    scheduled_for=next_session,
                    backstop_sessions=self.exit_rule.backstop_sessions,
                )
            )
