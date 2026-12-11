"""Research-only target interface used by the FLAG historical replay.

The price formula lives in ``sequoia_x.planning.exit_targets``.  This module
only exposes the small immutable shape that the shared-account research
wrapper needs; it deliberately does not re-implement the production formula.
"""

from __future__ import annotations

import hashlib
import json
from datetime import date
from decimal import ROUND_CEILING, Decimal
from typing import Literal

from pydantic import Field

from sequoia_x.planning.exit_targets import (
    FlagExitTarget,
    compute_flag_exit_target,
)
from sequoia_x.research.dataset import DatasetSnapshot
from sequoia_x.research.protocol import FrozenModel

QUOTE_TICK = Decimal("0.01")
KNOWN_UNSUPPORTED_ACTIONS = {("603826", date(2026, 7, 14)): "known_unsupported_stock_plus_cash_action"}


class TargetMethod(FrozenModel):
    id: str
    kind: Literal["resistance_quantile"]
    window: int = Field(ge=1, le=60)
    lower_quantile: float = Field(gt=0, lt=1)
    upper_quantile: float = Field(gt=0, lt=1)
    lower_floor: float = Field(gt=1)
    upper_floor: float = Field(gt=1)

    @property
    def policy_id(self) -> str:
        payload = {"schema": "research-target-shim-v1", **self.model_dump(mode="json")}
        encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
        return hashlib.sha256(encoded).hexdigest()


class TargetComputation(FrozenModel):
    method_id: str
    kind: str
    status: Literal["available", "fallback"]
    reason: str | None = None
    entry_price: float
    lower_price: float | None = None
    upper_price: float | None = None
    window_sessions: int = 0
    observations: int = 0
    adjusted_action_ids: tuple[str, ...] = ()
    diagnostics: dict[str, float | int | str | bool | None] = Field(default_factory=dict)


def _ceil_cent(value: Decimal) -> Decimal:
    return value.quantize(QUOTE_TICK, rounding=ROUND_CEILING)


def compute_target_range(
    snapshot: DatasetSnapshot,
    symbol: str,
    entry_date: date,
    entry_price: float,
    method: TargetMethod,
) -> TargetComputation:
    """Compatibility entry point; the replay patches this with the production target."""
    target: FlagExitTarget = compute_flag_exit_target(
        snapshot,
        symbol=symbol,
        acquired_on=entry_date,
        entry_price=entry_price,
        quantity=100,
        lot_size=100,
    )
    return TargetComputation(
        method_id=method.id,
        kind=method.kind,
        status="fallback" if target.reason else "available",
        reason=target.reason,
        entry_price=entry_price,
        lower_price=target.lower_price,
        upper_price=target.upper_price,
        window_sessions=0 if target.reason else method.window,
        observations=0 if target.reason else method.window,
    )


def split_target_quantity(
    quantity: int,
    *,
    lot_size: int = 100,
) -> tuple[int, int, str]:
    """Split an actual entry into a lower half-lot and an upper remainder."""
    if quantity <= 0 or lot_size <= 0 or quantity % lot_size:
        raise ValueError("entry quantity must be a positive whole lot")
    if quantity < 2 * lot_size:
        return quantity, 0, "single_tier_less_than_two_lots"
    lower = (quantity // 2) // lot_size * lot_size
    if lower <= 0:
        return quantity, 0, "single_tier_less_than_two_lots"
    return lower, quantity - lower, "two_tiers"
