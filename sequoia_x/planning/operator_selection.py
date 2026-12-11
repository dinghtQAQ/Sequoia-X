"""版本化用户选用契约，与研究准入登记独立。

``effective_from`` 是作出新买入决定的收盘日，不是实际成交日。
历史收盘和已冻结计划保存的 ``OperatorReference`` 原样保留，只有新买入才按
收盘日选择版本。
"""

from datetime import date
from hashlib import sha256
from typing import Literal

from pydantic import Field, SerializerFunctionWrapHandler, model_serializer, model_validator

from sequoia_x.research.entry_rules import EntryRule
from sequoia_x.research.portfolio import PortfolioPolicy
from sequoia_x.research.protocol import FrozenModel, TradingPolicy
from sequoia_x.research.replay import ExecutionPolicy, FeeSchedule, TargetMatching

OpeningFillBasis = Literal["daily_range", "open_known"]

FLAG_REBOUND_STUDY = "flag-rebound"
FLAG_REBOUND_SOURCE_ISSUE_18 = "https://github.com/dinghtQAQ/Sequoia-X/issues/18"
FLAG_REBOUND_SOURCE_ISSUE_19 = "https://github.com/dinghtQAQ/Sequoia-X/issues/19"
FLAG_REBOUND_ENTRY_OBSERVATION_START = date(2026, 12, 1)
FLAG_REBOUND_SELL_SELECTION_DATE = date(2026, 12, 7)
FLAG_REBOUND_CANDIDATE_SELECTION_DATE = date(2026, 12, 11)
FLAG_REBOUND_CANDIDATE_VERSION = (
    "flag-rebound-close-v2+flag_consolidation_10d_asc+"
    "day_strict+day30_reduce+up_close"
)


class ResistanceSellRule(FrozenModel):
    """#19 选定的高点分位双档卖出规则；第 60 日余仓交回原退出。"""

    rule_id: Literal["resistance_60_75_95"] = "resistance_60_75_95"
    version: Literal["resistance-60-75-95-v1"] = "resistance-60-75-95-v1"
    kind: Literal["resistance_quantile"] = "resistance_quantile"
    lookback_sessions: Literal[60] = 60
    lower_quantile: float = Field(default=0.75, ge=0.75, le=0.75)
    upper_quantile: float = Field(default=0.95, ge=0.95, le=0.95)
    lower_floor: float = Field(default=1.03, ge=1.03, le=1.03)
    upper_floor: float = Field(default=1.06, ge=1.06, le=1.06)
    rounding: Literal["ceil_to_cent"] = "ceil_to_cent"
    quote_tick: float = Field(default=0.01, ge=0.01, le=0.01)
    tiers: Literal[2] = 2
    lower_tier_fraction: float = Field(default=0.5, ge=0.5, le=0.5)
    lower_tier_lot_rounding: Literal["down_to_board_lot"] = "down_to_board_lot"
    first_sell_session: Literal["next_market_session"] = "next_market_session"
    order_time: Literal["opening_auction_limit"] = "opening_auction_limit"
    t_plus_one: Literal[True] = True
    backstop_sessions: Literal[60] = 60
    backstop_order_time: Literal["after_day_60_close_next_tradable_open"] = (
        "after_day_60_close_next_tradable_open"
    )
    fallback: Literal["original_60_session_exit"] = "original_60_session_exit"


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
    sell_rule: ResistanceSellRule | None = None
    target_matching: TargetMatching = "open_only"
    day30_reduce: bool = False
    opening_fill_basis: OpeningFillBasis = "daily_range"

    @model_serializer(mode="wrap")
    def archive_payload(self, serialize: SerializerFunctionWrapHandler) -> dict:
        payload = serialize(self)
        # 旧版本没有这些字段，旧 JSON 和原指纹必须保持逐字节兼容。
        if payload.get("sell_rule") is None:
            payload.pop("sell_rule", None)
        if self.target_matching == "open_only":
            payload.pop("target_matching", None)
        if not self.day30_reduce:
            payload.pop("day30_reduce", None)
        if self.opening_fill_basis == "daily_range":
            payload.pop("opening_fill_basis", None)
        return payload


class OperatorReference(OperatorPolicy):
    strategy_fingerprint: str

    @model_validator(mode="after")
    def verify_fingerprint(self) -> "OperatorReference":
        payload = self.model_dump_json(exclude={"strategy_fingerprint"})
        if self.strategy_fingerprint != "sha256:" + sha256(payload.encode()).hexdigest():
            raise ValueError("用户选用策略的内容指纹不一致")
        return self


class OperatorMigration(FrozenModel):
    """旧版本到新版本的已知迁移关系；只用于新买入，不改写历史引用。"""

    from_reference: OperatorReference
    to_reference: OperatorReference
    effective_from: date
    applies_to: Literal["new_buys_only"] = "new_buys_only"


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
    source_issue=FLAG_REBOUND_SOURCE_ISSUE_18,
    effective_from=FLAG_REBOUND_ENTRY_OBSERVATION_START,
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

FLAG_REBOUND_CLOSE_V1 = FLAG_REBOUND

_SELL_RULE = ResistanceSellRule()
_POLICY_V2 = OperatorPolicy(
    **{
        **_POLICY.model_dump(),
        "source_issue": FLAG_REBOUND_SOURCE_ISSUE_19,
        "effective_from": FLAG_REBOUND_SELL_SELECTION_DATE,
        "strategy_version": "flag-rebound-close-v2",
        "sell_rule": _SELL_RULE,
    }
)
FLAG_REBOUND_CLOSE_V2 = OperatorReference(
    **_POLICY_V2.model_dump(),
    strategy_fingerprint="sha256:" + sha256(_POLICY_V2.model_dump_json().encode()).hexdigest(),
)
FLAG_REBOUND_RESISTANCE = FLAG_REBOUND_CLOSE_V2

FLAG_OPERATOR_REFERENCES = (FLAG_REBOUND_CLOSE_V1, FLAG_REBOUND_CLOSE_V2)

_CANDIDATE_SELECTION = PortfolioPolicy(
    daily_entry_slots=_SELECTION.daily_entry_slots,
    selection="flag_consolidation_10d_asc",
    seed=_SELECTION.seed,
)
_CANDIDATE_ENTRY = EntryRule(
    kind="rebound_close",
    wait_sessions=3,
    rebound_bps=200,
    require_up_close=True,
)
_POLICY_CANDIDATE = OperatorPolicy(
    **{
        **_POLICY_V2.model_dump(),
        "source_issue": FLAG_REBOUND_SOURCE_ISSUE_19,
        "effective_from": FLAG_REBOUND_CANDIDATE_SELECTION_DATE,
        "strategy_version": FLAG_REBOUND_CANDIDATE_VERSION,
        "trading": _POLICY_V2.trading.model_copy(
            update={
                "entry_order_time": _CANDIDATE_ENTRY.entry_order_time,
                "capacity": f"selection_policy:{_CANDIDATE_SELECTION.policy_id}",
            }
        ),
        "selection": _CANDIDATE_SELECTION,
        "entry_rule": _CANDIDATE_ENTRY,
        "target_matching": "day_strict",
        "day30_reduce": True,
        "opening_fill_basis": "open_known",
    }
)
FLAG_REBOUND_CLOSE_CANDIDATE = OperatorReference(
    **_POLICY_CANDIDATE.model_dump(),
    strategy_fingerprint=(
        "sha256:" + sha256(_POLICY_CANDIDATE.model_dump_json().encode()).hexdigest()
    ),
)

FLAG_OPERATOR_CANDIDATES = (FLAG_REBOUND_CLOSE_CANDIDATE,)
FLAG_OPERATOR_VERSIONS = FLAG_OPERATOR_REFERENCES + FLAG_OPERATOR_CANDIDATES


def operator_reference_for_version(strategy_version: str) -> OperatorReference:
    """返回明确点名的 FLAG 版本；未知名称直接拒绝。"""
    reference = next(
        (
            candidate
            for candidate in FLAG_OPERATOR_VERSIONS
            if candidate.strategy_version == strategy_version
        ),
        None,
    )
    if reference is None:
        raise ValueError(f"未知的 FLAG 用户选用版本：{strategy_version}")
    return reference


def select_operator_reference(
    trading_date: date,
    strategy_version: str | None = None,
) -> OperatorReference | None:
    """默认按收盘日选择旧版本；点名候选版本时只按明确选择启用。"""
    if strategy_version is not None:
        reference = operator_reference_for_version(strategy_version)
        return reference if reference.effective_from <= trading_date else None
    eligible = [
        reference
        for reference in FLAG_OPERATOR_REFERENCES
        if reference.effective_from <= trading_date
    ]
    return max(eligible, key=lambda reference: reference.effective_from) if eligible else None


def resolve_operator_reference(
    stored_reference: OperatorReference | None,
    trading_date: date,
    strategy_version: str | None = None,
) -> OperatorReference | None:
    """冻结计划保留原引用；只有新买入缺少引用时才按收盘日选择。"""
    if stored_reference is not None:
        return stored_reference
    return select_operator_reference(trading_date, strategy_version)


def operator_migration(reference: OperatorReference) -> OperatorMigration | None:
    """识别已知 v1 -> v2 迁移；返回关系不代表历史计划要改写。"""
    if reference.strategy_fingerprint != FLAG_REBOUND_CLOSE_V1.strategy_fingerprint:
        return None
    return OperatorMigration(
        from_reference=FLAG_REBOUND_CLOSE_V1,
        to_reference=FLAG_REBOUND_CLOSE_V2,
        effective_from=FLAG_REBOUND_SELL_SELECTION_DATE,
    )


def operator_transition_allowed(previous: OperatorReference, current: OperatorReference) -> bool:
    migration = operator_migration(previous)
    return migration is not None and current == migration.to_reference


__all__ = [
    "FLAG_OPERATOR_CANDIDATES",
    "FLAG_OPERATOR_REFERENCES",
    "FLAG_OPERATOR_VERSIONS",
    "FLAG_REBOUND",
    "FLAG_REBOUND_CANDIDATE_SELECTION_DATE",
    "FLAG_REBOUND_CANDIDATE_VERSION",
    "FLAG_REBOUND_CLOSE_CANDIDATE",
    "FLAG_REBOUND_CLOSE_V1",
    "FLAG_REBOUND_CLOSE_V2",
    "FLAG_REBOUND_ENTRY_OBSERVATION_START",
    "FLAG_REBOUND_RESISTANCE",
    "FLAG_REBOUND_SELL_SELECTION_DATE",
    "FLAG_REBOUND_SOURCE_ISSUE_18",
    "FLAG_REBOUND_SOURCE_ISSUE_19",
    "FLAG_REBOUND_STUDY",
    "OperatorMigration",
    "OperatorPolicy",
    "OperatorReference",
    "OpeningFillBasis",
    "ResistanceSellRule",
    "operator_migration",
    "operator_reference_for_version",
    "operator_transition_allowed",
    "resolve_operator_reference",
    "select_operator_reference",
]
