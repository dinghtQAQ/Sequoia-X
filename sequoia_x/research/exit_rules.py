"""Frozen, research-only exit rules; production entry points do not import this module."""

import hashlib
import json
from decimal import Decimal
from typing import Literal

from pydantic import Field, model_validator

from .protocol import FrozenModel


class ExitRule(FrozenModel):
    """A close-confirmed early exit with the original 60-session backstop."""

    kind: Literal["fixed_sessions", "close_stop"]
    fixed_sessions: int | None = Field(default=None, ge=1, le=60)
    stop_loss_bps: int | None = Field(default=None, ge=1, le=5000)
    backstop_sessions: Literal[60] = 60
    trigger_information: Literal["raw_session_close_only"] = "raw_session_close_only"
    order_time: Literal["next_session_open_limit"] = "next_session_open_limit"
    unfilled: Literal["retry_next_session_open_until_filled"] = (
        "retry_next_session_open_until_filled"
    )
    stop_reference: Literal["actual_entry_fill_price"] = "actual_entry_fill_price"
    same_close_policy: Literal["one_next_open_order_no_intraday"] = (
        "one_next_open_order_no_intraday"
    )

    @model_validator(mode="after")
    def one_trigger_parameter(self) -> "ExitRule":
        if self.kind == "fixed_sessions":
            if self.fixed_sessions is None or self.stop_loss_bps is not None:
                raise ValueError("fixed_sessions requires only fixed_sessions")
        elif self.stop_loss_bps is None or self.fixed_sessions is not None:
            raise ValueError("close_stop requires only stop_loss_bps")
        return self

    @property
    def priority(self) -> tuple[str, ...]:
        if self.kind == "close_stop":
            return ("close_stop", "holding_backstop")
        return ("fixed_sessions", "holding_backstop")

    @property
    def policy_id(self) -> str:
        payload = {
            "schema": "exit-rule-v1",
            **self.model_dump(mode="json"),
        }
        encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
        return hashlib.sha256(encoded).hexdigest()

    @property
    def protocol_token(self) -> str:
        return f"exit_rule:{self.policy_id}"


class ExitRuleBinding(FrozenModel):
    """Research-only sidecar binding; it does not alter the frozen protocol model."""

    schema_version: Literal[1] = 1
    protocol_id: str
    exit_rule: ExitRule

    @property
    def binding_id(self) -> str:
        payload = {
            "schema": "research-exit-rule-binding-v1",
            "protocol_id": self.protocol_id,
            "exit_rule": self.exit_rule.model_dump(mode="json"),
        }
        encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
        return hashlib.sha256(encoded).hexdigest()


class ExitTrigger(FrozenModel):
    reasons: tuple[str, ...]
    holding_sessions: int = Field(ge=1)
    close_price: float | None = None
    stop_threshold: float | None = None


def exit_trigger(
    rule: ExitRule,
    *,
    session_index: int,
    entry_index: int,
    close: float | None,
    entry_price: float | None,
) -> ExitTrigger | None:
    """Evaluate only information known at the session close."""
    if session_index < entry_index or entry_index < 0:
        return None
    holding = session_index - entry_index + 1
    stop_threshold = None
    reasons = []
    if rule.kind == "fixed_sessions":
        assert rule.fixed_sessions is not None
        if holding >= rule.fixed_sessions:
            reasons.append("fixed_sessions")
    else:
        assert rule.stop_loss_bps is not None
        if close is not None and entry_price is not None:
            threshold = Decimal(str(entry_price)) * (
                Decimal(1) - Decimal(rule.stop_loss_bps) / Decimal(10000)
            )
            stop_threshold = float(threshold)
            if Decimal(str(close)) <= threshold:
                reasons.append("close_stop")
    if holding >= rule.backstop_sessions:
        reasons.append("holding_backstop")
    if not reasons:
        return None
    order = {reason: index for index, reason in enumerate(rule.priority)}
    reasons.sort(key=lambda reason: order[reason])
    return ExitTrigger(
        reasons=tuple(reasons),
        holding_sessions=holding,
        close_price=close,
        stop_threshold=stop_threshold,
    )
