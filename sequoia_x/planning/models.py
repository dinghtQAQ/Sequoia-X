"""每日计划的输入与冻结输出；价格是申报条件，不是成交承诺。"""

from datetime import date, datetime
from decimal import Decimal
from hashlib import sha256
from typing import Literal

from pydantic import (
    Field,
    SerializerFunctionWrapHandler,
    field_validator,
    model_serializer,
    model_validator,
)

from sequoia_x.research.dataset import DatasetManifest, DatasetSnapshot, SecurityState
from sequoia_x.research.protocol import FrozenModel
from sequoia_x.research.replay import Signal, TargetMatching

from .operator_selection import OperatorReference

SELL_FEE_RULE = (
    "单笔卖出所得不足以支付费用时，差额由冻结买单后本批共用的现金按撮合顺序支付"
)
TargetTier = Literal["lower", "upper"]


class PlanRequest(FrozenModel):
    study_id: str
    signal_date: date
    data_cutoff: datetime
    revision_reason: str = "日常计算"
    observation_start: date | None = None
    target_matching: TargetMatching = "open_only"
    operator_version: str | None = None

    @model_serializer(mode="wrap")
    def archive_payload(self, serialize: SerializerFunctionWrapHandler) -> dict:
        payload = serialize(self)
        if self.target_matching == "open_only":
            payload.pop("target_matching", None)
        if self.observation_start is None:
            payload.pop("observation_start", None)
        if self.operator_version is None:
            payload.pop("operator_version", None)
        return payload

    @field_validator("data_cutoff")
    @classmethod
    def zoned(cls, value: datetime) -> datetime:
        if value.utcoffset() is None:
            raise ValueError("数据截止必须带时区")
        return value


class MarketSnapshot(FrozenModel):
    snapshot: DatasetSnapshot
    as_of: datetime
    sync_failures: tuple[str, ...]
    next_session_rules: tuple[SecurityState, ...] = ()
    rules_source: str | None = None
    rules_as_of: datetime | None = None

    @field_validator("sync_failures")
    @classmethod
    def ordered_failures(cls, values: tuple[str, ...]) -> tuple[str, ...]:
        return tuple(sorted(set(values)))

    @field_validator("next_session_rules")
    @classmethod
    def ordered_rules(cls, values: tuple[SecurityState, ...]) -> tuple[SecurityState, ...]:
        return tuple(sorted(values, key=lambda rule: (rule.effective_date, rule.symbol)))

    @field_validator("as_of")
    @classmethod
    def zoned(cls, value: datetime) -> datetime:
        return PlanRequest.zoned(value)

    @field_validator("rules_as_of")
    @classmethod
    def zoned_rules(cls, value: datetime | None) -> datetime | None:
        return PlanRequest.zoned(value) if value is not None else None

    @model_validator(mode="after")
    def unique_rules(self) -> "MarketSnapshot":
        keys = [(rule.symbol, rule.effective_date) for rule in self.next_session_rules]
        if len(set(keys)) != len(keys):
            raise ValueError("下一交易日的申报规则不能重复")
        if self.next_session_rules and not self.rules_source:
            raise ValueError("申报规则须提供可追踪来源")
        return self

    @property
    def snapshot_id(self) -> str:
        exclude = {"rules_as_of"} if self.rules_as_of is None else set()
        return "sha256:" + sha256(self.model_dump_json(exclude=exclude).encode()).hexdigest()


class TargetExitTier(FrozenModel):
    price: float = Field(gt=0, allow_inf_nan=False)
    remaining_quantity: int = Field(ge=0)
    unrounded_price: Decimal | None = Field(default=None, gt=0)

    @model_serializer(mode="wrap")
    def archive_payload(self, serialize: SerializerFunctionWrapHandler) -> dict:
        payload = serialize(self)
        if self.unrounded_price is None:
            payload.pop("unrounded_price", None)
        return payload

    @field_validator("price")
    @classmethod
    def valid_tick(cls, value: float) -> float:
        if value != round(value, 2):
            raise ValueError("目标卖价必须精确到分")
        return value


class TargetExitProjection(FrozenModel):
    lower: TargetExitTier | None = None
    upper: TargetExitTier | None = None
    fallback_reason: str | None = Field(default=None, min_length=1)
    reference_price: float | None = Field(default=None, gt=0, allow_inf_nan=False)
    exact_reference_price: Decimal | None = Field(default=None, gt=0)

    reduction_remaining: int = Field(default=0, ge=0, multiple_of=100)

    @model_serializer(mode="wrap")
    def archive_payload(self, serialize: SerializerFunctionWrapHandler) -> dict:
        payload = serialize(self)
        if not self.reduction_remaining:
            payload.pop("reduction_remaining", None)
        if self.reference_price is None:
            payload.pop("reference_price", None)
        if self.exact_reference_price is None:
            payload.pop("exact_reference_price", None)
        return payload

    @model_validator(mode="after")
    def complete(self) -> "TargetExitProjection":
        if self.fallback_reason:
            if self.lower is not None or self.upper is not None:
                raise ValueError("回退的持仓不能同时提供目标档位")
            if self.reduction_remaining and self.reference_price is None:
                raise ValueError("回退持仓的减仓余量须同时提供参考买入价")
        elif self.lower is None or self.upper is None or self.lower.price >= self.upper.price:
            raise ValueError("须提供按目标价升序的两档卖出状态")
        elif self.reduction_remaining > (
            self.lower.remaining_quantity + self.upper.remaining_quantity
        ):
            raise ValueError("减仓余量不能超过两档余量之和")
        elif self.reference_price is not None and self.reference_price >= self.lower.price:
            raise ValueError("目标卖价须高于买入参考价")
        return self


class AccountPosition(FrozenModel):
    position_id: str
    symbol: str
    strategy_version: str
    signal_id: str
    signal_date: date
    acquired_on: date
    quantity: int = Field(gt=0)
    available_quantity: int = Field(ge=0)
    target_exit: TargetExitProjection | None = None

    @model_serializer(mode="wrap")
    def archive_payload(self, serialize: SerializerFunctionWrapHandler) -> dict:
        payload = serialize(self)
        if self.target_exit is None:
            payload.pop("target_exit", None)
        return payload

    @model_validator(mode="after")
    def consistent(self) -> "AccountPosition":
        if self.available_quantity > self.quantity or self.signal_date >= self.acquired_on:
            raise ValueError("持仓可卖数量或信号/入场日期不一致")
        target = self.target_exit
        if target and target.lower and target.upper and (
            target.lower.remaining_quantity + target.upper.remaining_quantity > self.quantity
        ):
            raise ValueError("目标卖出档位余量超过持仓")
        return self


class AccountOrder(FrozenModel):
    order_id: str
    symbol: str
    strategy_version: str
    signal_id: str
    signal_date: date
    side: Literal["buy", "sell"]
    valid_on: date
    quantity: int = Field(gt=0)
    cash_budget: float | None = Field(default=None, ge=0)
    status: Literal["pending", "cancelled", "filled", "expired"]
    target_tier: TargetTier | None = None

    @model_serializer(mode="wrap")
    def archive_payload(self, serialize: SerializerFunctionWrapHandler) -> dict:
        payload = serialize(self)
        if self.target_tier is None:
            payload.pop("target_tier", None)
        return payload

    @model_validator(mode="after")
    def dates(self) -> "AccountOrder":
        if self.signal_date >= self.valid_on:
            raise ValueError("订单有效日必须晚于收盘信号日")
        if self.target_tier is not None and self.side != "sell":
            raise ValueError("目标档位只适用于卖单")
        return self


class AccountSnapshot(FrozenModel):
    account_id: str
    source: str
    evidence_kind: Literal["manual", "paper_trading", "real_fills"]
    as_of: datetime
    complete: bool = False
    available_cash: float = Field(ge=0)
    nav: float = Field(gt=0)
    positions: tuple[AccountPosition, ...]
    orders: tuple[AccountOrder, ...]

    @field_validator("positions")
    @classmethod
    def ordered_positions(cls, values: tuple[AccountPosition, ...]) -> tuple[AccountPosition, ...]:
        return tuple(sorted(values, key=lambda position: position.position_id))

    @field_validator("orders")
    @classmethod
    def ordered_orders(cls, values: tuple[AccountOrder, ...]) -> tuple[AccountOrder, ...]:
        return tuple(sorted(values, key=lambda order: order.order_id))

    @field_validator("as_of")
    @classmethod
    def zoned(cls, value: datetime) -> datetime:
        return PlanRequest.zoned(value)

    @model_validator(mode="after")
    def unique_records(self) -> "AccountSnapshot":
        for records, name in ((self.positions, "position_id"), (self.orders, "order_id")):
            values = [getattr(item, name) for item in records]
            if len(set(values)) != len(values):
                raise ValueError(f"账户快照 {name} 不能重复")
        signal_ids = [position.signal_id for position in self.positions]
        if len(set(signal_ids)) != len(signal_ids):
            raise ValueError("同一信号的持仓须合并部分成交，不能重复导入")
        return self

    @property
    def snapshot_id(self) -> str:
        return "sha256:" + sha256(self.model_dump_json().encode()).hexdigest()


class ConditionalOrder(FrozenModel):
    side: Literal["buy", "sell"]
    session: date | None
    trigger: str
    valid_until: date | None
    minimum_price: float | None = None
    maximum_price: float | None = None
    limit_price: float | None = None
    strategy_buy_limit: float | None = Field(default=None, gt=0)
    rules_source: str | None = None
    rules: SecurityState | None = None
    requested_quantity: int = Field(ge=0)
    planned_quantity: int = Field(ge=0)
    cash_budget: float = Field(default=0, ge=0)
    actual_fill_price: None = None
    invalidation: tuple[str, ...]
    close_reserved_cash: float | None = Field(default=None, ge=0)
    submission_reserved_cash: float | None = Field(default=None, ge=0)
    target_tier: TargetTier | None = None
    target_price: float | None = Field(default=None, gt=0, allow_inf_nan=False)
    target_matching: TargetMatching = "open_only"

    day30_reduction: bool = False

    @model_serializer(mode="wrap")
    def archive_payload(self, serialize: SerializerFunctionWrapHandler) -> dict:
        payload = serialize(self)
        if not self.day30_reduction:
            payload.pop("day30_reduction", None)
        if self.target_matching == "open_only":
            payload.pop("target_matching", None)
        # 从旧档案读取时保留原先参与内容哈希的字段集合。
        for name in (
            "strategy_buy_limit", "close_reserved_cash", "submission_reserved_cash",
            "target_tier", "target_price",
        ):
            if payload.get(name) is None:
                payload.pop(name, None)
        return payload

    @model_validator(mode="after")
    def buy_limit_only_for_buys(self) -> "ConditionalOrder":
        if self.day30_reduction and (self.side != "sell" or self.target_tier is not None):
            raise ValueError("减仓单只适用于独立的开盘卖单")
        if self.target_matching != "open_only" and self.target_tier is None:
            raise ValueError("全天撮合只适用于目标卖单")
        if self.strategy_buy_limit is not None and self.side != "buy":
            raise ValueError("策略买入上限只适用于买单")
        if (self.target_tier is None) != (self.target_price is None) or (
            self.target_tier is not None and self.side != "sell"
        ):
            raise ValueError("目标卖单须同时提供目标档位和价格")
        return self


class FlagEntryObservation(FrozenModel):
    signal: Signal
    status: Literal["waiting", "confirmed", "cancelled"]
    resolved_on: date
    reason: str | None = None
    buy_limit: float | None = None


class PlanItem(FrozenModel):
    item_id: str
    kind: Literal["candidate", "position", "order"]
    symbol: str
    signal_date: date
    data_cutoff: datetime
    strategy_version: str | None
    protocol_id: str | None = None
    experiment_id: str | None = None
    report_id: str | None = None
    execution_policy_id: str | None = None
    display_order: int = Field(gt=0)
    ordering_basis: str
    ranking_score: None = None
    state: Literal["candidate", "pending_entry", "holding", "pending_exit", "invalidated"]
    reasons: tuple[str, ...]
    signal_id: str | None = None
    features: tuple[tuple[str, float], ...] = ()
    raw_close: float | None = None
    raw_close_date: date | None = None
    market_state: SecurityState | None = None
    order: ConditionalOrder | None = None
    exit_rule: str | None = None
    max_position_fraction: float | None = None
    holding_sessions: int | None = None
    exit_not_before: date | None = None
    entry_observation: FlagEntryObservation | None = None

    @model_serializer(mode="wrap")
    def archive_payload(self, serialize: SerializerFunctionWrapHandler) -> dict:
        payload = serialize(self)
        if self.entry_observation is None:
            payload.pop("entry_observation", None)
        return payload


class DailyPlan(FrozenModel):
    schema_version: Literal[1] = 1
    planner_version: Literal["daily-plan-v1"] = "daily-plan-v1"
    planner_fingerprint: str
    request: PlanRequest
    status: Literal["ready", "no_candidates", "data_unavailable", "no_approved_strategy"]
    reasons: tuple[str, ...]
    strategy_version: str | None
    strategy_family: Literal["ma", "flag"] | None
    protocol_id: str | None
    experiment_id: str | None
    report_id: str | None
    report_sha256: str | None
    report_file_sha256: str | None
    evidence_kind: str | None
    research_fingerprint: str | None
    execution_policy_id: str | None
    selection_policy_id: str | None
    market_snapshot_id: str | None
    market_input_id: str | None
    market_manifest: DatasetManifest | None
    market_as_of: datetime | None
    sync_failures: tuple[str, ...]
    account: AccountSnapshot | None
    account_snapshot_id: str | None
    next_session: date | None
    ordering_basis: str
    items: tuple[PlanItem, ...]
    limitations: tuple[str, ...] = (
        "条件申报价格不等于实际成交价；本计划不提交订单。",
        "未验证收益排序，展示顺序不代表收益优先级；不估计单股胜率或承诺收益。",
        "单策略研究通过不代表 MA/flag 共享资金联合策略通过。",
    )
    rules_as_of: datetime | None = None
    submission_account: AccountSnapshot | None = None
    shared_sell_fee_deficit_cash: float | None = Field(default=None, ge=0)
    operator_reference: OperatorReference | None = None
    signal_input_id: str | None = None
    previous_signal_plan_id: str | None = None
    target_exit_strategy_version: str | None = None

    @model_serializer(mode="wrap")
    def archive_payload(self, serialize: SerializerFunctionWrapHandler) -> dict:
        payload = serialize(self)
        for name in (
            "rules_as_of",
            "submission_account",
            "shared_sell_fee_deficit_cash",
            "operator_reference",
            "signal_input_id",
            "previous_signal_plan_id",
            "target_exit_strategy_version",
        ):
            if payload.get(name) is None:
                payload.pop(name, None)
        return payload

    @property
    def plan_id(self) -> str:
        return "sha256:" + sha256(self.model_dump_json().encode()).hexdigest()


class FrozenPlan(FrozenModel):
    plan_id: str
    revision: int = Field(gt=0)
    parent_id: str | None
    plan: DailyPlan
