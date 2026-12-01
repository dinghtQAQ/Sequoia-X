"""版本化用户选用契约，与研究准入登记独立。"""

from datetime import date
from hashlib import sha256
from typing import Literal

from pydantic import model_validator

from sequoia_x.research.entry_rules import EntryRule
from sequoia_x.research.portfolio import PortfolioPolicy
from sequoia_x.research.protocol import FrozenModel, TradingPolicy
from sequoia_x.research.replay import ExecutionPolicy, FeeSchedule

FLAG_REBOUND_STUDY = "flag-rebound"


class OperatorPolicy(FrozenModel):
    study_id: Literal["flag-rebound"]
    evidence_kind: Literal["operator_selected"] = "operator_selected"
    source_issue: str
    effective_from: date
    strategy_version: str
    family: Literal["flag"] = "flag"
    universe_id: str
    trading: TradingPolicy
    execution: ExecutionPolicy
    selection: PortfolioPolicy
    entry_rule: EntryRule


class OperatorReference(OperatorPolicy):
    strategy_fingerprint: str

    @model_validator(mode="after")
    def verify_fingerprint(self) -> "OperatorReference":
        payload = self.model_dump_json(exclude={"strategy_fingerprint"})
        if self.strategy_fingerprint != "sha256:" + sha256(payload.encode()).hexdigest():
            raise ValueError("用户选用策略的内容指纹不一致")
        return self


_EXECUTION = ExecutionPolicy(
    fees=(
        FeeSchedule(
            effective_from=date(2024, 1, 1),
            commission_rate=0.0003,
            min_commission=5,
            stamp_tax_rate=0.0005,
            transfer_fee_rate=0.00001,
        ),
    ),
    max_order_quantity=1_000_000,
    slippage_bps=10,
    max_volume_participation=0.01,
    volume_model="daily_volume_upper_bound",
)
_SELECTION = PortfolioPolicy(daily_entry_slots=5, selection="symbol_order", seed=20261114)
_ENTRY = EntryRule(kind="rebound_close", wait_sessions=3, rebound_bps=200)
_POLICY = OperatorPolicy(
    study_id=FLAG_REBOUND_STUDY,
    source_issue="https://github.com/dinghtQAQ/Sequoia-X/issues/18",
    effective_from=date(2026, 12, 1),
    strategy_version="flag-rebound-close-v1",
    universe_id=(
        "frozen-cache-SSE_MAIN:c653f220de5b8f8008a40dc65bd5be84cb9f8b8e03ec014d26f33eafe2baec5b"
    ),
    trading=TradingPolicy(
        initial_capital=100000,
        max_position_fraction=0.2,
        max_positions=5,
        entry_order_time=_ENTRY.entry_order_time,
        fees=(f"execution_policy:{_EXECUTION.policy_id}",),
        slippage=f"execution_policy:{_EXECUTION.policy_id}",
        capacity=f"selection_policy:{_SELECTION.policy_id}",
        repeat_signal_policy="ignore_while_open",
    ),
    execution=_EXECUTION,
    selection=_SELECTION,
    entry_rule=_ENTRY,
)
FLAG_REBOUND = OperatorReference(
    **_POLICY.model_dump(),
    strategy_fingerprint="sha256:" + sha256(_POLICY.model_dump_json().encode()).hexdigest(),
)
