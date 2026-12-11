"""独立纸面账户、运行结果及有时点的账本记录。"""

from datetime import date, datetime
from decimal import Decimal
from typing import Annotated, Literal

from pydantic import Field, SerializerFunctionWrapHandler, model_serializer, model_validator

from sequoia_x.planning.models import AccountSnapshot, ConditionalOrder, DailyPlan
from sequoia_x.planning.operator_selection import OpeningFillBasis, OperatorReference
from sequoia_x.research.dataset import DailyBar, SecurityState
from sequoia_x.research.protocol import DateWindow, FrozenModel
from sequoia_x.research.replay import (
    DividendReceivable,
    ExecutionPolicy,
    FillAttempt,
    TargetMatching,
)
from sequoia_x.research.statistics import AccountStatistics

Money = Annotated[Decimal, Field(decimal_places=2)]
ExitTargetTier = Literal["lower", "upper"]
CoverageEvent = Literal[
    "mature_trade",
    "partial_fill",
    "unfilled_order",
    "blocked_exit",
    "manual_cancellation",
    "corporate_action",
]


class PaperConfig(FrozenModel):
    account_id: str
    study_id: str
    first_session: date
    initial_cash: Money = Field(gt=0)
    input_kind: Literal["prospective", "synthetic_fixture"] = "prospective"
    review_dates: tuple[date, ...] = Field(min_length=1)
    required_events: tuple[CoverageEvent, ...] = Field(
        default=("mature_trade", "partial_fill", "unfilled_order", "blocked_exit"),
        min_length=1,
    )
    minimum_mature_signal_dates: int | None = Field(default=None, ge=1)
    target_matching: TargetMatching = "open_only"
    day30_reduce: bool = False
    opening_fill_basis: OpeningFillBasis = "daily_range"
    operator_version: str | None = None

    @model_serializer(mode="wrap")
    def archive_payload(self, serialize: SerializerFunctionWrapHandler) -> dict:
        payload = serialize(self)
        if not self.day30_reduce:
            payload.pop("day30_reduce", None)
        if self.target_matching == "open_only":
            payload.pop("target_matching", None)
        if self.operator_version is None:
            payload.pop("operator_version", None)
        if self.opening_fill_basis == "daily_range":
            payload.pop("opening_fill_basis", None)
        return payload

    @model_validator(mode="after")
    def review_calendar(self) -> "PaperConfig":
        if (
            tuple(sorted(set(self.review_dates))) != self.review_dates
            or self.review_dates[0] <= self.first_session
        ):
            raise ValueError("复核日期须晚于首日、唯一且递增")
        if len(set(self.required_events)) != len(self.required_events):
            raise ValueError("所需事件覆盖不能重复")
        return self


class PaperBaseline(FrozenModel):
    evidence_kind: Literal["historical_simulation"] = "historical_simulation"
    strategy_version: str
    protocol_id: str
    experiment_id: str
    report_id: str
    report_sha256: str
    report_file_sha256: str | None
    research_fingerprint: str
    historical_snapshot_id: str
    universe_id: str
    historical_window: DateWindow
    research_data_cutoff: date
    adopted_at: datetime
    selection_policy_id: str
    execution: ExecutionPolicy
    holding_sessions: Literal[60]
    initial_capital: Money
    research_review_schedule: str
    historical_metrics: AccountStatistics


class PaperOrder(FrozenModel):
    order_id: str
    item_id: str
    symbol: str
    signal_id: str
    signal_date: date
    strategy_version: str
    terms: ConditionalOrder
    reasons: tuple[str, ...]
    exit_target_tier: ExitTargetTier | None = None

    @model_serializer(mode="wrap")
    def archive_payload(self, serialize: SerializerFunctionWrapHandler) -> dict:
        payload = serialize(self)
        if self.exit_target_tier is None:
            payload.pop("exit_target_tier", None)
        return payload

    @model_validator(mode="after")
    def target_tier_only_for_sells(self) -> "PaperOrder":
        if self.exit_target_tier is not None and self.terms.side != "sell":
            raise ValueError("止盈档位只适用于卖单")
        return self


class PaperOrderResult(FrozenModel):
    order: PaperOrder
    status: Literal["rejected", "unfilled", "partial", "filled", "cancelled", "excluded"]
    reasons: tuple[str, ...]
    market_bar: DailyBar | None
    market_state: SecurityState | None
    fill: FillAttempt | None = None
    released_cash: Money = Decimal(0)


class PaperExitTarget(FrozenModel):
    limit_price: Money = Field(gt=0)
    remaining_quantity: int = Field(ge=0, multiple_of=100)
    unrounded_price: Decimal | None = Field(default=None, gt=0)

    @model_serializer(mode="wrap")
    def archive_payload(self, serialize: SerializerFunctionWrapHandler) -> dict:
        payload = serialize(self)
        if self.unrounded_price is None:
            payload.pop("unrounded_price", None)
        return payload


class PaperExitTargets(FrozenModel):
    method: Literal["resistance_60_75_95"] = "resistance_60_75_95"
    reference_price: Decimal = Field(gt=0)
    lower: PaperExitTarget
    upper: PaperExitTarget
    # None 表示此批次买入时未启用第 30 日检查。
    day30_lower_filled: bool | None = None
    day30_decided_on: date | None = None
    reduction_remaining: int = Field(default=0, ge=0, multiple_of=100)

    @model_serializer(mode="wrap")
    def archive_payload(self, serialize: SerializerFunctionWrapHandler) -> dict:
        payload = serialize(self)
        if self.day30_lower_filled is None:
            payload.pop("day30_lower_filled", None)
        if self.day30_decided_on is None:
            payload.pop("day30_decided_on", None)
        if not self.reduction_remaining:
            payload.pop("reduction_remaining", None)
        return payload

    @property
    def remaining_quantity(self) -> int:
        return self.lower.remaining_quantity + self.upper.remaining_quantity

    def tier(self, name: ExitTargetTier) -> PaperExitTarget:
        return self.lower if name == "lower" else self.upper

    @model_validator(mode="after")
    def ordered_prices(self) -> "PaperExitTargets":
        if self.reduction_remaining > self.remaining_quantity or (
            self.reduction_remaining and self.day30_decided_on is None
        ) or (self.day30_decided_on is not None and self.day30_lower_filled is None):
            raise ValueError("减仓余量与已冻结决定或持仓数量不符")
        if not self.reference_price < self.lower.limit_price < self.upper.limit_price:
            raise ValueError("止盈参考价、下档限价和上档限价须严格递增")
        return self


class PaperFallbackExitTargets(FrozenModel):
    """无合法目标价时单独保存参考买入价和弱势减仓状态。"""

    reason: str = Field(min_length=1)
    raw_reference_price: Decimal = Field(gt=0)
    reference_price: Decimal = Field(gt=0)
    day30_lower_filled: bool | None = None
    day30_decided_on: date | None = None
    reduction_remaining: int = Field(default=0, ge=0, multiple_of=100)

    @model_serializer(mode="wrap")
    def archive_payload(self, serialize: SerializerFunctionWrapHandler) -> dict:
        payload = serialize(self)
        if self.day30_lower_filled is None:
            payload.pop("day30_lower_filled", None)
        if self.day30_decided_on is None:
            payload.pop("day30_decided_on", None)
        if not self.reduction_remaining:
            payload.pop("reduction_remaining", None)
        return payload

    @model_validator(mode="after")
    def reduction_state(self) -> "PaperFallbackExitTargets":
        if (
            self.reduction_remaining and self.day30_decided_on is None
        ) or (
            self.day30_decided_on is not None and self.day30_lower_filled is None
        ):
            raise ValueError("无目标价减仓余量缺少已冻结的第 30 日决定")
        return self


class PaperShareRelease(FrozenModel):
    listed_on: date
    quantity: int = Field(gt=0)


class PaperLot(FrozenModel):
    signal_id: str
    symbol: str
    strategy_version: str
    signal_date: date
    acquired_on: date
    quantity: int = Field(ge=0)
    entry_cash: Money
    exit_cash: Money = Decimal(0)
    distributions: Money = Decimal(0)
    costs: Money = Decimal(0)
    market_value: Money = Decimal(0)
    price: float | None = None
    price_as_of: date | None = None
    valuation_status: Literal["current", "stale", "unreliable"] = "unreliable"
    receivables: tuple[DividendReceivable, ...] = ()
    closed_on: date | None = None
    unavailable_to_exit: int = 0
    exit_preview_reason: str | None = None
    exit_targets: PaperExitTargets | None = None
    exit_target_fallback_reason: str | None = Field(default=None, min_length=1)
    exit_target_fallback: PaperFallbackExitTargets | None = None
    unlisted_shares: tuple[PaperShareRelease, ...] = ()

    @model_serializer(mode="wrap")
    def archive_payload(self, serialize: SerializerFunctionWrapHandler) -> dict:
        payload = serialize(self)
        if self.exit_targets is None:
            payload.pop("exit_targets", None)
        if self.exit_target_fallback_reason is None:
            payload.pop("exit_target_fallback_reason", None)
        if self.exit_target_fallback is None:
            payload.pop("exit_target_fallback", None)
        if not self.unlisted_shares:
            payload.pop("unlisted_shares", None)
        return payload

    @model_validator(mode="after")
    def target_quantity_matches_position(self) -> "PaperLot":
        if sum(release.quantity for release in self.unlisted_shares) > self.quantity or any(
            release.listed_on <= self.acquired_on for release in self.unlisted_shares
        ):
            raise ValueError("待上市股份与持仓批次不一致")
        if (
            self.exit_targets is not None
            and (
                self.exit_targets.remaining_quantity != self.quantity
                or self.exit_target_fallback_reason is not None
            )
        ):
            raise ValueError("两档止盈余量合计须等于持仓数量，且不能同时登记回退")
        if self.exit_target_fallback is not None:
            if (
                self.exit_targets is not None
                or self.exit_target_fallback_reason not in (None, self.exit_target_fallback.reason)
                or self.exit_target_fallback.reduction_remaining > self.quantity
            ):
                raise ValueError("无目标价退出状态与持仓或回退原因不一致")
        return self

    def sellable_quantity(self, session: date) -> int:
        if session <= self.acquired_on:
            return 0
        return self.quantity - sum(
            release.quantity for release in self.unlisted_shares if release.listed_on > session
        )

    @property
    def position_id(self) -> str:
        # Historical replay creates lots by signal date, then by symbol.
        return f"{self.acquired_on}:{self.symbol}:{self.signal_id}"

    @property
    def net_pnl(self) -> Decimal | None:
        if self.closed_on is None:
            return None
        return self.exit_cash + self.distributions - self.entry_cash


class PaperAction(FrozenModel):
    signal_id: str
    symbol: str
    quantity_before: int
    quantity_after: int
    cash_delta: Money
    distribution_accrual: Money
    withholding_tax: Money
    events: tuple[str, ...]


class PaperStarted(FrozenModel):
    kind: Literal["started"] = "started"
    recorded_at: datetime
    config: PaperConfig
    operator_reference: OperatorReference | None = None

    @model_serializer(mode="wrap")
    def archive_payload(self, serialize: SerializerFunctionWrapHandler) -> dict:
        payload = serialize(self)
        if self.operator_reference is None:
            payload.pop("operator_reference", None)
        return payload


class PaperAlert(FrozenModel):
    kind: Literal["alert"] = "alert"
    status: Literal["paused"] = "paused"
    recorded_at: datetime
    session: date
    stage: Literal["close", "submit", "cancel"]
    code: str
    reasons: tuple[str, ...] = Field(min_length=1)
    input_id: str | None = None


class PaperSubmission(FrozenModel):
    kind: Literal["submission"] = "submission"
    exit_only: bool = False
    status: Literal["registered", "paused"] = "registered"
    execution_gaps: tuple[str, ...] = ()
    recorded_at: datetime
    session: date
    close_plan_id: str
    plan_id: str
    input_id: str
    baseline_report_id: str | None
    plan_report_sha256: str | None
    plan_report_file_sha256: str | None
    account: AccountSnapshot
    orders: tuple[PaperOrder, ...]
    action_ids: tuple[str, ...]
    operator_reference_id: str | None = None

    @model_serializer(mode="wrap")
    def archive_payload(self, serialize: SerializerFunctionWrapHandler) -> dict:
        payload = serialize(self)
        if self.operator_reference_id is None:
            payload.pop("operator_reference_id", None)
        return payload

    @model_validator(mode="after")
    def validate_reference(self) -> "PaperSubmission":
        if self.operator_reference_id is not None:
            if any(
                value is not None
                for value in (
                    self.baseline_report_id, self.plan_report_sha256, self.plan_report_file_sha256
                )
            ):
                raise ValueError("用户选用申报不能绑定历史研究报告")
        elif self.baseline_report_id is None or self.plan_report_sha256 is None:
            raise ValueError("纸面申报缺少冻结的策略来源")
        return self


class PaperSubmissionDraft(FrozenModel):
    kind: Literal["submission_draft"] = "submission_draft"
    recorded_at: datetime
    submission: PaperSubmission
    plan: DailyPlan


class PaperCancellation(FrozenModel):
    kind: Literal["cancellation"] = "cancellation"
    recorded_at: datetime
    session: date
    order_id: str
    actor: str
    reason: str


class PaperCancellationDraft(FrozenModel):
    kind: Literal["cancellation_draft"] = "cancellation_draft"
    recorded_at: datetime
    cancellation: PaperCancellation


class PaperExclusion(FrozenModel):
    kind: Literal["exclusion"] = "exclusion"
    recorded_at: datetime
    session: date
    input_id: str
    submission_plan_id: str
    actor: str
    reason: str


class PaperDay(FrozenModel):
    kind: Literal["day"] = "day"
    evidence_kind: Literal["paper_trading"] = "paper_trading"
    input_kind: Literal["prospective", "synthetic_fixture"]
    recorded_at: datetime
    session: date
    next_session: date
    status: Literal["reconciled", "paused"]
    reasons: tuple[str, ...]
    input_id: str
    signal_input_id: str
    session_data_id: str
    market_snapshot_id: str
    market_as_of: datetime
    cash: Money
    nav: Money
    costs: Money
    market_value: Money
    receivables_value: Money
    account: AccountSnapshot
    baseline: PaperBaseline | None
    plan_id: str | None
    submission_plan_id: str | None
    excluded_submission: bool = False
    exit_only: bool = False
    execution_gaps: tuple[str, ...] = ()
    orders: tuple[PaperOrderResult, ...]
    lots: tuple[PaperLot, ...]
    actions: tuple[PaperAction, ...]
    operator_reference: OperatorReference | None = None

    @model_serializer(mode="wrap")
    def archive_payload(self, serialize: SerializerFunctionWrapHandler) -> dict:
        payload = serialize(self)
        if self.operator_reference is None:
            payload.pop("operator_reference", None)
        return payload

    @property
    def strategy_reference(self) -> PaperBaseline | OperatorReference | None:
        return self.baseline or self.operator_reference


class PaperCloseDraft(FrozenModel):
    kind: Literal["close_draft"] = "close_draft"
    recorded_at: datetime
    day: PaperDay
    plan: DailyPlan | None


class PaperDeviation(FrozenModel):
    comparison_kind: Literal["unpaired_descriptive"] = "unpaired_descriptive"
    equal_elapsed_calendar_days: bool
    net_win_rate: float | None
    net_expectancy: float | None
    portfolio_net_return: float | None
    limitation: str = "两个窗口的描述性差值，市场阶段、观察时长与样本构成须另核对。"


class PaperReport(FrozenModel):
    evidence_kind: Literal["paper_trading"] = "paper_trading"
    evidence_status: Literal["insufficient_evidence"] = "insufficient_evidence"
    input_kind: Literal["prospective", "synthetic_fixture"]
    account_id: str
    recorded_at: datetime
    initial_cash: Money
    start: date
    end: date | None
    observed_sessions: int
    verified_execution_sessions: int
    unsettled_session: date | None
    paused_sessions: tuple[date, ...]
    late_observations: tuple[date, ...]
    missing_submissions: tuple[date, ...]
    excluded_sessions: tuple[date, ...]
    execution_gap_sessions: dict[date, tuple[str, ...]]
    alert_counts: dict[str, int]
    latest_alert: PaperAlert | None
    market_as_of: datetime | None
    sessions_since_first_entry: int
    holding_sessions_required: Literal[60] = 60
    mature_trades: int
    mature_signal_dates: tuple[date, ...]
    early_closures: int
    winning_trades: int
    losing_trades: int
    breakeven_trades: int
    net_win_rate: float | None
    net_expectancy: float | None
    portfolio_net_return: float | None
    cash: Money
    nav: Money
    total_costs: Money
    open_positions: int
    open_market_value: Money
    unsettled_receivables: Money
    open_exposure: float | None
    unexitable_exposure: float | None
    open_lots: tuple[PaperLot, ...]
    historical_reference: PaperBaseline | None
    deviation: PaperDeviation | None
    observed_events: dict[CoverageEvent, int]
    missing_required_events: tuple[CoverageEvent, ...]
    minimum_mature_signal_dates: int | None
    event_coverage_met: bool
    minimum_mature_signal_dates_met: bool | None
    collection_threshold_met: Literal[False] = False
    effective_sample_status: Literal["not_established"] = "not_established"
    reviewed_dates: tuple[date, ...]
    missed_review_dates: tuple[date, ...]
    next_review_date: date | None
    evidence_gaps: tuple[str, ...]
    assumption: str = "按已冻结限价、费用、滑点及日成交量上界模拟开盘；无法验证实盘排队和撮合。"
    operator_reference: OperatorReference | None = None

    @model_serializer(mode="wrap")
    def archive_payload(self, serialize: SerializerFunctionWrapHandler) -> dict:
        payload = serialize(self)
        if self.operator_reference is None:
            payload.pop("operator_reference", None)
        return payload


class PaperReview(FrozenModel):
    kind: Literal["review"] = "review"
    recorded_at: datetime
    session: date
    report: PaperReport


PaperEvent = Annotated[
    PaperStarted
    | PaperAlert
    | PaperSubmission
    | PaperSubmissionDraft
    | PaperCancellation
    | PaperCancellationDraft
    | PaperExclusion
    | PaperDay
    | PaperCloseDraft
    | PaperReview,
    Field(discriminator="kind"),
]
