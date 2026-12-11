"""Resolve research entry rules from completed bars."""

import hashlib
import json
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date
from decimal import ROUND_DOWN, Decimal, InvalidOperation
from typing import Any, Literal

from pydantic import (
    Field,
    SerializerFunctionWrapHandler,
    field_validator,
    model_serializer,
    model_validator,
)

from .dataset import CorporateAction, DailyBar, DatasetSnapshot, SecurityState
from .protocol import FrozenModel

ENTRY_RULE_MISSING_BAR = "entry_rule_missing_bar"
ENTRY_RULE_LATE_BAR = "entry_rule_late_bar"
ENTRY_RULE_INVALID_BAR = "entry_rule_invalid_bar"
ENTRY_RULE_MISSING_STATE = "entry_rule_missing_state"
ENTRY_RULE_LATE_STATE = "entry_rule_late_state"
ENTRY_RULE_INVALID_STATE = "entry_rule_invalid_state"
ENTRY_RULE_EX_DATE = "entry_rule_ex_date"
ENTRY_RULE_NO_TRIGGER = "entry_rule_no_trigger"
ENTRY_RULE_REPLAY_CUTOFF = "entry_rule_replay_cutoff"
ENTRY_RULE_INVALID_BUY_LIMIT = "entry_rule_invalid_buy_limit"

_CENT = Decimal("0.01")


def _state_limit_problem(state: SecurityState) -> Literal["unknown_rule", "missing_limits"] | None:
    if state.limit_rule == "unknown":
        return "unknown_rule"
    if state.limit_rule == "bounded" and (
        state.limit_up is None
        or state.limit_down is None
        or state.limit_down >= state.limit_up
    ):
        return "missing_limits"
    return None


def _bar_prices_within_state_limits(bar: DailyBar, state: SecurityState) -> bool:
    if state.limit_rule != "bounded":
        return True
    if state.limit_up is None or state.limit_down is None:
        return False
    return all(
        value is None or state.limit_down <= value <= state.limit_up
        for value in (bar.open, bar.high, bar.low, bar.close)
    )


class EntryRule(FrozenModel):
    """A frozen, causal observation rule between the signal and entry order."""

    kind: Literal["breakout_close", "pullback_close", "next_open_limit", "rebound_close"]
    wait_sessions: Literal[1, 3] = 3
    pullback_bps: Literal[200] | None = None
    entry_offset_bps: Literal[-200, 200] | None = None
    limit_price_cny: Decimal | None = Field(default=None, gt=0, decimal_places=2)
    rebound_bps: Literal[200] | None = None
    require_up_close: bool = False

    @model_validator(mode="before")
    @classmethod
    def default_pullback_threshold(cls, data: Any) -> Any:
        if (
            isinstance(data, dict)
            and data.get("kind") == "pullback_close"
            and "pullback_bps" not in data
        ):
            return {**data, "pullback_bps": 200}
        return data

    @field_validator("limit_price_cny")
    @classmethod
    def normalize_limit_price(cls, price: Decimal | None) -> Decimal | None:
        if price is None:
            return None
        try:
            return price.quantize(_CENT)
        except InvalidOperation as exc:
            raise ValueError("买入限价无法表示为分") from exc

    @model_validator(mode="after")
    def thresholds_match_kind(self) -> "EntryRule":
        if self.kind == "breakout_close" and self.pullback_bps is not None:
            raise ValueError("突破入场不能设置 pullback_bps")
        if self.kind == "pullback_close" and self.pullback_bps != 200:
            raise ValueError("回踩入场必须显式使用 200 bps")
        if self.kind == "next_open_limit":
            if self.wait_sessions != 1 or self.pullback_bps is not None:
                raise ValueError("固定限价入场必须在下一交易日尝试且不能设置 pullback_bps")
            if (self.entry_offset_bps is None) == (self.limit_price_cny is None):
                raise ValueError("固定限价入场必须且只能设置一种买入限价")
        elif (
            self.wait_sessions != 3
            or self.entry_offset_bps is not None
            or self.limit_price_cny is not None
        ):
            raise ValueError("收盘确认规则须等待三个交易日且不能设置固定限价")
        if self.kind == "rebound_close":
            if self.rebound_bps != 200 or self.pullback_bps is not None:
                raise ValueError("反弹入场必须设置 200 bps 的反弹幅度")
        elif self.rebound_bps is not None:
            raise ValueError("其他入场规则不能设置 rebound_bps")
        if self.require_up_close and self.kind != "rebound_close":
            raise ValueError("仅收盘反弹确认可要求收盘价高于前一交易日")
        return self

    @model_serializer(mode="wrap")
    def rule_payload(self, serialize: SerializerFunctionWrapHandler) -> dict[str, Any]:
        payload = serialize(self)
        # 旧规则原先的字段集合参与协议哈希。
        for name in ("entry_offset_bps", "limit_price_cny", "rebound_bps"):
            if payload.get(name) is None:
                payload.pop(name, None)
        if not self.require_up_close:
            payload.pop("require_up_close", None)
        return payload

    @property
    def policy_id(self) -> str:
        payload = json.dumps(self.model_dump(mode="json"), sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(payload.encode()).hexdigest()

    @property
    def entry_order_time(self) -> str:
        return f"next_session_open_limit entry_rule:{self.policy_id}"


@dataclass(frozen=True)
class EntryRuleObservation:
    status: Literal["triggered", "cancelled", "cutoff"]
    reason: str | None
    resolved_on: date
    trigger_date: date | None = None
    trigger_bar: DailyBar | None = None
    trigger_state: SecurityState | None = None
    buy_limit: Decimal | None = None


class EntryRuleObserver:
    """Resolve one rule using only each session's as-of raw bar and state."""

    def __init__(
        self,
        snapshot: DatasetSnapshot,
        *,
        bars: Mapping[tuple[str, date], DailyBar] | None = None,
        states: Mapping[tuple[str, date], SecurityState] | None = None,
    ) -> None:
        self.snapshot = snapshot
        self.bars = (
            bars if bars is not None else {(bar.symbol, bar.date): bar for bar in snapshot.bars}
        )
        self.states = (
            states
            if states is not None
            else {
                (state.symbol, state.effective_date): state for state in snapshot.states
            }
        )
        self.calendar_index = {session: index for index, session in enumerate(snapshot.calendar)}
        actions: dict[str, list[CorporateAction]] = {}
        for action in snapshot.actions:
            actions.setdefault(action.symbol, []).append(action)
        self.actions = {symbol: tuple(items) for symbol, items in actions.items()}

    def observe(
        self,
        rule: EntryRule,
        *,
        symbol: str,
        signal_date: date,
        through: date,
    ) -> EntryRuleObservation:
        if through < signal_date:
            raise ValueError("入场规则截止日不能早于信号日")
        calendar_index = self.calendar_index.get(signal_date)
        if calendar_index is None:
            raise ValueError("信号日不在数据交易日历中")
        anchor_bar = self.bars.get((symbol, signal_date))
        anchor_state = self.states.get((symbol, signal_date))
        anchor_reason = self._bar_reason(anchor_bar, signal_date, anchor_state)
        if anchor_reason:
            return EntryRuleObservation("cancelled", anchor_reason, signal_date)
        anchor_state_reason = self._state_reason(anchor_state, signal_date)
        if anchor_state_reason:
            return EntryRuleObservation("cancelled", anchor_state_reason, signal_date)
        assert anchor_bar is not None and anchor_bar.close is not None and anchor_state is not None

        if rule.kind == "next_open_limit":
            price = rule.limit_price_cny
            if price is None:
                assert rule.entry_offset_bps is not None
                price = Decimal(str(anchor_bar.close)) * (10_000 + rule.entry_offset_bps) / 10_000
            return self._limited_trigger(signal_date, anchor_bar, anchor_state, price)

        observations = self.snapshot.calendar[
            calendar_index + 1 : calendar_index + 1 + rule.wait_sessions
        ]
        last_observed = signal_date
        previous_close = anchor_bar.close
        for session in observations:
            if session > through:
                return EntryRuleObservation("cutoff", ENTRY_RULE_REPLAY_CUTOFF, last_observed)
            bar = self.bars.get((symbol, session))
            state = self.states.get((symbol, session))
            reason = self._bar_reason(bar, session, state)
            if reason:
                return EntryRuleObservation("cancelled", reason, session)
            reason = self._state_reason(state, session)
            if reason:
                return EntryRuleObservation("cancelled", reason, session)
            if any(
                action.available_on <= session
                and signal_date < action.ex_date <= session
                for action in self.actions.get(symbol, ())
            ):
                return EntryRuleObservation("cancelled", ENTRY_RULE_EX_DATE, session)
            assert bar is not None and bar.close is not None and state is not None
            if self._triggers(rule, anchor_bar, bar) and (
                not rule.require_up_close or bar.close > previous_close
            ):
                if rule.kind == "rebound_close":
                    assert bar.close is not None
                    return self._limited_trigger(session, bar, state, Decimal(str(bar.close)))
                return EntryRuleObservation(
                    "triggered",
                    None,
                    session,
                    trigger_date=session,
                    trigger_bar=bar,
                    trigger_state=state,
                )
            last_observed = session
            previous_close = bar.close
        if len(observations) < rule.wait_sessions:
            return EntryRuleObservation("cutoff", ENTRY_RULE_REPLAY_CUTOFF, last_observed)
        return EntryRuleObservation("cancelled", ENTRY_RULE_NO_TRIGGER, last_observed)

    @staticmethod
    def _limited_trigger(
        session: date,
        bar: DailyBar,
        state: SecurityState,
        price: Decimal,
    ) -> EntryRuleObservation:
        try:
            limit = price.quantize(_CENT, rounding=ROUND_DOWN)
        except InvalidOperation:
            return EntryRuleObservation("cancelled", ENTRY_RULE_INVALID_BUY_LIMIT, session)
        # The shared order ledger stores prices as floats.
        if limit <= 0 or Decimal(str(float(limit))) != limit:
            return EntryRuleObservation("cancelled", ENTRY_RULE_INVALID_BUY_LIMIT, session)
        return EntryRuleObservation(
            "triggered",
            None,
            session,
            trigger_date=session,
            trigger_bar=bar,
            trigger_state=state,
            buy_limit=limit,
        )

    @staticmethod
    def _bar_reason(
        bar: DailyBar | None,
        session: date,
        state: SecurityState | None,
    ) -> str | None:
        if bar is None:
            return ENTRY_RULE_MISSING_BAR
        if bar.available_on > session:
            return ENTRY_RULE_LATE_BAR
        if (
            bar.price_basis != "raw"
            or bar.status != "trading"
            or bar.open is None
            or bar.high is None
            or bar.low is None
            or bar.close is None
            or bar.volume is None
            or bar.volume <= 0
            or not (bar.low <= bar.open <= bar.high)
            or not (bar.low <= bar.close <= bar.high)
        ):
            return ENTRY_RULE_INVALID_BAR
        if (
            state is not None
            and state.available_on <= session
            and _state_limit_problem(state) is None
            and not _bar_prices_within_state_limits(bar, state)
        ):
            return ENTRY_RULE_INVALID_BAR
        return None

    @staticmethod
    def _state_reason(state: SecurityState | None, session: date) -> str | None:
        if state is None:
            return ENTRY_RULE_MISSING_STATE
        if state.available_on > session:
            return ENTRY_RULE_LATE_STATE
        if not state.listed or state.suspended or _state_limit_problem(state) is not None:
            return ENTRY_RULE_INVALID_STATE
        return None

    @staticmethod
    def _triggers(rule: EntryRule, anchor: DailyBar, observed: DailyBar) -> bool:
        assert anchor.high is not None and anchor.close is not None
        assert observed.close is not None
        if rule.kind == "breakout_close":
            return Decimal(str(observed.close)) > Decimal(str(anchor.high))
        if rule.kind == "rebound_close":
            assert observed.low is not None and rule.rebound_bps is not None
            return (
                Decimal(str(observed.close)) * 10_000
                >= Decimal(str(observed.low)) * (10_000 + rule.rebound_bps)
            )
        assert rule.pullback_bps is not None
        return (
            Decimal(str(observed.close)) * Decimal(10_000)
            <= Decimal(str(anchor.close)) * Decimal(10_000 - rule.pullback_bps)
        )
