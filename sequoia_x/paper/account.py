"""按市场时点登记计划、申报和收盘对账。"""

import json
import sqlite3
from bisect import bisect_left, bisect_right
from collections.abc import Callable
from dataclasses import replace
from datetime import date, datetime, time
from functools import partial
from hashlib import sha256
from pathlib import Path
from typing import Literal

from sequoia_x.planning.approval import ApprovedStrategy, resolve_exit, resolve_plan_strategy
from sequoia_x.planning.daily import (
    MARKET_ZONE,
    OPENING_AUCTION_START,
    PRE_DAY_LIMIT_PLANNER,
    PRE_TARGET_OPERATOR_PLANNER,
    generate_plan,
    is_pre_target_operator_plan,
    planner_fingerprint,
)
from sequoia_x.planning.models import DailyPlan, MarketSnapshot, PlanRequest
from sequoia_x.planning.operator_selection import (
    FLAG_OPERATOR_CANDIDATES,
    FLAG_REBOUND,
    FLAG_REBOUND_STUDY,
    OpeningFillBasis,
    OperatorReference,
    operator_transition_allowed,
    select_operator_reference,
)
from sequoia_x.planning.revisions import frozen_order_conflicts, signal_input_id
from sequoia_x.planning.store import PlanStore
from sequoia_x.research.dataset import audit_dataset
from sequoia_x.research.entry_allocation import cash_amount
from sequoia_x.research.registry import ResearchRegistry
from sequoia_x.research.statistics import BaselineReport, implementation_fingerprint

from .flag_exits import (
    adjust_exit_targets,
    close_exit_targets,
    initialize_exit_targets,
    project_exit_targets,
)
from .journal import PaperJournal
from .models import (
    PaperAlert,
    PaperBaseline,
    PaperCancellation,
    PaperCancellationDraft,
    PaperCloseDraft,
    PaperConfig,
    PaperDay,
    PaperEvent,
    PaperExclusion,
    PaperFallbackExitTargets,
    PaperLot,
    PaperOrder,
    PaperReport,
    PaperReview,
    PaperStarted,
    PaperSubmission,
    PaperSubmissionDraft,
)
from .reporting import summarize
from .settlement import (
    ZERO,
    ReconciliationError,
    account_orders,
    account_snapshot,
    adjust_lots,
    initialize_lot_exit_state,
    outstanding,
    restore_unlisted_shares,
    settle,
    submission_gaps,
    uncovered_reason,
)

CLOSE = time(15)
# 24c31c2 的历史已批准入口在此版本保持相同的订单契约。
_PRE_REBOUND_PLANNER = "46deca21564a9ce002d03f664a834d1d72f19f030f183ff62e67ad8d6ddb8216"


def _market_now() -> datetime:
    return datetime.now(MARKET_ZONE)


def _started(events: tuple[PaperEvent, ...]) -> PaperStarted:
    if not events or not isinstance(events[0], PaperStarted):
        raise ValueError("须先初始化独立纸面账户")
    return events[0]


def _config(events: tuple[PaperEvent, ...]) -> PaperConfig:
    return _started(events).config


def _days(events: tuple[PaperEvent, ...]) -> tuple[PaperDay, ...]:
    return tuple(item for item in events if isinstance(item, PaperDay))


def _submission(events: tuple[PaperEvent, ...], session: date) -> PaperSubmission | None:
    return next(
        (
            event
            for event in events
            if isinstance(event, PaperSubmission) and event.session == session
        ),
        None,
    )


def _submission_input_matches(
    submission: PaperSubmission,
    input_id: str | None,
    report_sha: str | None,
    report_file_sha256: str | None,
) -> bool:
    return (
        submission.input_id == input_id
        and submission.plan_report_sha256 == report_sha
        and submission.plan_report_file_sha256 == report_file_sha256
    )


def _observation_reasons(
    market: MarketSnapshot,
    config: PaperConfig,
    session: date,
    now: datetime,
) -> tuple[str, ...]:
    snapshot = market.snapshot
    manifest = snapshot.manifest
    as_of = market.as_of.astimezone(MARKET_ZONE)
    reasons = []
    if not (
        session == manifest.end == manifest.as_of == as_of.date()
        and session in snapshot.calendar
        and CLOSE <= as_of.time()
        and as_of <= now
    ):
        reasons.append("收盘行情的市场日期、时效或截止时间不符")
    if any(bar.date > session for bar in snapshot.bars):
        reasons.append("收盘行情包含未来交易日行情")
    if not any(day > session for day in snapshot.calendar):
        reasons.append("缺少下一市场交易日")
    if market.sync_failures:
        reasons.append("单股同步失败：" + ",".join(market.sync_failures))
    if config.input_kind == "prospective" and manifest.evidence_kind != "observed":
        reasons.append("前瞻纸面账户需要实际观察的市场数据")
    audit = audit_dataset(snapshot)
    if not audit.replay_eligible:
        reasons.extend(audit.reasons)
    return tuple(reasons)


def _session_data_id(market: MarketSnapshot, on: date) -> str:
    snapshot = market.snapshot
    payload = [
        [item.model_dump(mode="json") for item in snapshot.bars if item.date == on],
        [item.model_dump(mode="json") for item in snapshot.states if item.effective_date == on],
        [item.model_dump(mode="json") for item in snapshot.actions if item.ex_date == on],
    ]
    return "sha256:" + sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()


def _actions_for(market: MarketSnapshot, on: date, lots: tuple[PaperLot, ...]) -> tuple[str, ...]:
    symbols = {lot.symbol for lot in lots if lot.quantity}
    return tuple(
        action.action_id
        for action in market.snapshot.actions
        if action.ex_date == on and action.symbol in symbols
    )


def _baseline(approved: ApprovedStrategy, report_file_sha256: str | None) -> PaperBaseline:
    report = approved.report
    protocol = approved.frozen.protocol
    schedule = protocol.statistics.review_schedule
    if schedule is None:
        raise ValueError("通过版本未冻结研究复核协议")
    return PaperBaseline(
        strategy_version=protocol.strategy_version,
        protocol_id=approved.frozen.protocol_id,
        experiment_id=report.experiment_id,
        report_id=report.report_id,
        report_sha256=sha256(report.model_dump_json().encode()).hexdigest(),
        report_file_sha256=report_file_sha256,
        research_fingerprint=report.implementation_fingerprint,
        historical_snapshot_id=report.data_snapshot_id,
        universe_id=protocol.universe,
        historical_window=protocol.final_test,
        research_data_cutoff=protocol.data_cutoff,
        adopted_at=report.decision.finished_at,
        selection_policy_id=approved.selection.policy_id,
        execution=approved.execution,
        holding_sessions=protocol.trading.holding_sessions,
        initial_capital=cash_amount(protocol.trading.initial_capital),
        research_review_schedule=schedule,
        historical_metrics=report.candidate,
    )


def _paper_reference(
    active: ApprovedStrategy | OperatorReference, report_file_sha256: str | None
) -> PaperBaseline | OperatorReference:
    if isinstance(active, OperatorReference):
        return active
    return _baseline(active, report_file_sha256)


def _paper_profile(
    config: PaperConfig,
    reference: PaperBaseline | OperatorReference | None,
) -> tuple[str, bool, OpeningFillBasis]:
    if isinstance(reference, OperatorReference) and reference in FLAG_OPERATOR_CANDIDATES:
        return (
            reference.target_matching,
            reference.day30_reduce,
            reference.opening_fill_basis,
        )
    return (
        config.target_matching,
        config.day30_reduce,
        config.opening_fill_basis,
    )


def _recover_candidate_exit(
    lot: PaperLot,
    days: tuple[PaperDay, ...],
    market: MarketSnapshot,
    session: date,
    reference: OperatorReference,
) -> PaperLot:
    """补记旧候选批次的退出状态，给下一份收盘计划使用。"""
    snapshot = market.snapshot
    acquired = bisect_left(snapshot.calendar, lot.acquired_on)
    assert reference.sell_rule is not None
    held = bisect_right(snapshot.calendar, session) - acquired
    if (
        not lot.quantity or lot.acquired_on == session
        or lot.strategy_version != reference.strategy_version
        or lot.exit_targets is not None or lot.exit_target_fallback is not None
        or lot.exit_target_fallback_reason is not None
        or held >= reference.sell_rule.backstop_sessions
    ):
        return lot

    history = tuple(day for day in days if day.session >= lot.acquired_on)
    if not history or history[0].session != lot.acquired_on:
        raise ReconciliationError(f"{lot.symbol}: 旧候选持仓缺少买入日流水")
    bought_day = history[0]
    fills = tuple(
        (result.order, result.fill) for result in bought_day.orders
        if result.order.signal_id == lot.signal_id and result.fill is not None
        and result.fill.side == "buy" and result.fill.quantity
    )
    if (
        len(fills) != 1 or bought_day.operator_reference != reference
        or fills[0][0].terms.rules is None or fills[0][1].price is None
    ):
        raise ReconciliationError(f"{lot.symbol}: 旧候选持仓缺少可核对的冻结买入成交")
    order, fill = fills[0]
    previous = None
    adjust = partial(adjust_exit_targets, reference=reference)
    for day in history:
        recorded = next((item for item in day.lots if item.signal_id == lot.signal_id), None)
        if recorded is None or _session_data_id(market, day.session) != day.session_data_id:
            raise ReconciliationError(f"{lot.symbol}: 旧候选持仓缺少可核对的 {day.session} 日结输入")
        if previous is None:
            if recorded.quantity != fill.quantity:
                raise ReconciliationError(f"{lot.symbol}: 旧候选买入日股数与实际成交不符")
            update = initialize_exit_targets(recorded, order, fill, snapshot, reference=reference)
            if isinstance(update, PaperFallbackExitTargets) and update.reason in {
                "insufficient_history", "missing_history", "invalid_history",
                "corporate_action_not_known_at_entry", "entry_date_outside_calendar",
            }:
                raise ReconciliationError(
                    f"{lot.symbol}: 旧候选买入时的目标输入无法核对 ({update.reason})"
                )
            previous = initialize_lot_exit_state(recorded, update, reference.day30_reduce)
        else:
            (adjusted,), _ = adjust_lots((previous,), snapshot, day.session, adjust_exit_targets=adjust)
            previous = _carry_recovered_exit(adjusted, recorded)
        previous, = close_exit_targets((previous,), snapshot, day.session, reference=reference)

    assert previous is not None
    (adjusted,), _ = adjust_lots((previous,), snapshot, session, adjust_exit_targets=adjust)
    return _carry_recovered_exit(adjusted, lot)


def _carry_recovered_exit(adjusted: PaperLot, recorded: PaperLot) -> PaperLot:
    if adjusted.quantity != recorded.quantity:
        raise ReconciliationError(f"{recorded.symbol}: 旧候选持仓股数变化无法核对退出状态")
    return recorded.model_copy(update={
        "exit_targets": adjusted.exit_targets,
        "exit_target_fallback_reason": adjusted.exit_target_fallback_reason,
        "exit_target_fallback": adjusted.exit_target_fallback,
    })


def _can_exit_original(
    registry: ResearchRegistry,
    request: PlanRequest,
    baseline: PaperBaseline,
    approved: ApprovedStrategy,
    lots: tuple[PaperLot, ...],
) -> bool:
    latest = approved.frozen.protocol
    if (
        latest.strategy_version == baseline.strategy_version
        or latest.universe != baseline.universe_id
        or not any(lot.quantity for lot in lots)
    ):
        return False
    original, _ = resolve_exit(registry, request, baseline.strategy_version)
    return bool(
        original
        and original.frozen.protocol_id == baseline.protocol_id
        and original.experiment_id == baseline.experiment_id
        and original.report_id == baseline.report_id
        and original.execution == baseline.execution
    )


def _usable_plan(plan: DailyPlan, exit_only: bool) -> bool:
    if exit_only:
        # The existing planner bars mixed entries and verifies the old position exits.
        return plan.status == "data_unavailable" and plan.reasons == (
            "账户含其他策略版本的持仓/挂单，未独立验证共享资金联合策略",
        )
    return plan.status in ("ready", "no_candidates")


def _candidates(plan: DailyPlan) -> tuple[tuple, ...]:
    """申报只允许补齐预知规则及分配，不回填信号或盘前改变请求。"""
    return tuple(
        (
            item.item_id,
            item.symbol,
            item.signal_id,
            item.signal_date,
            item.strategy_version,
            item.features,
            item.raw_close,
            item.raw_close_date,
            item.ordering_basis,
            item.entry_observation,
            (
                item.order.trigger,
                item.order.requested_quantity,
                item.order.cash_budget,
                item.order.close_reserved_cash,
            )
            if item.order
            else None,
        )
        for item in plan.items
        if item.kind == "candidate"
    )


def _retain_close_candidates(plan: DailyPlan, close: DailyPlan) -> DailyPlan:
    items = [item for item in plan.items if item.kind != "candidate"]
    for candidate in close.items:
        if candidate.kind != "candidate":
            continue
        if candidate.order is not None:
            candidate = candidate.model_copy(
                update={
                    "state": "invalidated",
                    "reasons": (*candidate.reasons, "盘前通过版本变化，仅允许原持仓退出"),
                    "order": candidate.order.model_copy(
                        update={
                            "planned_quantity": 0,
                            "submission_reserved_cash": 0.0,
                        }
                    ),
                }
            )
        items.append(candidate)
    return plan.model_copy(update={"items": tuple(items), "ordering_basis": close.ordering_basis})


def _order_batch(
    plan: DailyPlan,
    on: date,
    reference: PaperBaseline | OperatorReference,
    lots: tuple[PaperLot, ...],
    *,
    exit_only: bool,
) -> tuple[PaperOrder, ...]:
    result = []
    positions = {lot.signal_id: lot for lot in lots}
    for item in plan.items:
        terms = item.order
        if terms is None:
            continue
        if exit_only and item.kind == "candidate":
            if terms.planned_quantity:
                raise ReconciliationError("仅处理原持仓退出时不能申报入场")
            continue

        if (
            item.signal_id is None
            or item.strategy_version is None
            or terms.session != on
            or terms.valid_until != on
        ):
            raise ReconciliationError("订单缺少信号、策略或该 DAY 批次的有效期")
        expected_version = reference.strategy_version
        if isinstance(reference, PaperBaseline):
            source_matches = (
                item.protocol_id == reference.protocol_id
                and item.experiment_id == reference.experiment_id
                and item.report_id == reference.report_id
            )
        else:
            source_matches = plan.operator_reference == reference
            if terms.side == "buy":
                observation = item.entry_observation
                source_matches = bool(
                    source_matches
                    and observation
                    and observation.resolved_on == plan.request.signal_date
                    and observation.buy_limit is not None
                    and observation.buy_limit == getattr(terms, "strategy_buy_limit", None)
                )
            elif item.strategy_version != expected_version:
                lot = positions.get(item.signal_id)
                if (
                    operator_transition_allowed(FLAG_REBOUND, reference)
                    and lot
                    and lot.symbol == item.symbol
                    and lot.signal_date == item.signal_date
                    and lot.strategy_version == FLAG_REBOUND.strategy_version
                    and terms.target_tier is None
                ):
                    expected_version = lot.strategy_version
        if (
            not source_matches
            or item.strategy_version != expected_version
            or item.execution_policy_id != reference.execution.policy_id
            or (exit_only and terms.side != "sell")
        ):
            raise ReconciliationError("申报批次的订单与纸面账户的冻结策略契约不一致")
        order_id = f"{on}:{terms.side}:{item.signal_id}"
        if terms.target_tier:
            order_id += f":{terms.target_tier}"
        result.append(
            PaperOrder(
                order_id=order_id,
                item_id=item.item_id,
                symbol=item.symbol,
                signal_id=item.signal_id,
                signal_date=item.signal_date,
                strategy_version=item.strategy_version,
                terms=terms,
                reasons=item.reasons,
                exit_target_tier=terms.target_tier,
            )
        )
    if len({order.order_id for order in result}) != len(result):
        raise ReconciliationError("同一信号的申报订单重复")
    return tuple(result)


class PaperAccount:
    def __init__(self, path: str | Path, *, clock: Callable[[], datetime] | None = None) -> None:
        self._journal = PaperJournal(path)
        self._clock = clock

    def _now(self, config: PaperConfig) -> datetime:
        if self._clock is not None and config.input_kind != "synthetic_fixture":
            raise ValueError("前瞻纸面账户只使用运行环境的实际时钟")
        return PlanRequest.zoned((self._clock or _market_now)()).astimezone(MARKET_ZONE)

    def _check_archives(self, plans: PlanStore, registry: ResearchRegistry | None) -> None:
        ledger = self._journal.path.resolve()
        if ledger == plans.path.resolve() or (registry and ledger == registry.path.resolve()):
            raise ValueError("纸面账本必须与计划存档和研究登记簿分开")

    def start(self, config: PaperConfig) -> PaperStarted:
        with self._journal.write() as (connection, events):
            now = self._now(config)
            if events:
                first = events[0]
                if isinstance(first, PaperStarted) and first.config == config:
                    return first
                raise ValueError("纸面账户和复核日期已冻结")
            if now.date() > config.first_session:
                raise ValueError("首个市场会话不能回填")
            reference = None
            if config.study_id == FLAG_REBOUND_STUDY:
                reference = select_operator_reference(
                    config.first_session,
                    config.operator_version,
                )
                if reference is None:
                    if config.operator_version:
                        raise ValueError(
                            f"FLAG 用户选用版本尚未生效：{config.operator_version}"
                        )
                    raise ValueError(
                        f"FLAG 反弹纸面起始会话须自 {FLAG_REBOUND.effective_from} 起"
                    )
                if cash_amount(config.initial_cash) != cash_amount(
                    reference.trading.initial_capital
                ):
                    raise ValueError("FLAG 反弹纸面账户的起始资金须为 100000 元")
            elif config.operator_version is not None:
                raise ValueError("operator_version 只用于 flag-rebound 纸面账户")
            started = PaperStarted(recorded_at=now, config=config, operator_reference=reference)
            self._journal.append(connection, started)
            return started

    def history(self) -> tuple[PaperEvent, ...]:
        return self._journal.history()

    def _alerts(
        self,
        connection: sqlite3.Connection,
        events: tuple[PaperEvent, ...],
        now: datetime,
        session: date,
        stage: Literal["close", "submit", "cancel"],
        input_id: str | None,
    ) -> Callable[[str, tuple[str, ...]], PaperAlert]:
        def append(code: str, reasons: tuple[str, ...]) -> PaperAlert:
            alert = PaperAlert(
                recorded_at=now,
                session=session,
                stage=stage,
                input_id=input_id,
                code=code,
                reasons=reasons,
            )
            for existing in events:
                if isinstance(existing, PaperAlert) and existing == alert.model_copy(
                    update={"recorded_at": existing.recorded_at}
                ):
                    return existing
            self._journal.append(connection, alert)
            return alert

        return append

    def close(
        self,
        plans: PlanStore,
        registry: ResearchRegistry | None,
        market: MarketSnapshot | None,
        *,
        report: BaselineReport | None = None,
        report_file_sha256: str | None = None,
        session: date | None = None,
        input_errors: tuple[str, ...] = (),
    ) -> PaperDay | PaperAlert:
        self._check_archives(plans, registry)
        with self._journal.write() as (connection, events):
            started = _started(events)
            config = started.config
            now = self._now(config)
            on = session or now.date()
            days = _days(events)
            input_id = market.snapshot_id if market else None
            alert = self._alerts(connection, events, now, on, "close", input_id)

            existing = next((day for day in days if day.session == on), None)
            if existing:
                if existing.input_id == input_id:
                    return existing
                return alert("already_reconciled", ("已结算的观察不能替换",))
            for event in events:
                if isinstance(event, PaperCloseDraft) and event.day.session == on:
                    if event.day.input_id != input_id:
                        return alert("already_staged_close", ("收盘观察已持久登记，不能替换",))
                    return self._confirm_close(connection, events, config, plans, event)
            last = days[-1] if days else None
            expected = last.next_session if last else config.first_session
            if on != expected:
                return alert("unexpected_session", (f"下一待核对的市场会话为 {expected}",))
            if now < datetime.combine(on, CLOSE, MARKET_ZONE):
                return alert("close_too_early", ("尚未到本交易日收盘",))
            if market is None:
                return alert("observation_unavailable", ("缺少可核对收盘行情", *input_errors))
            reasons = _observation_reasons(market, config, on, now)
            if reasons:
                return alert("invalid_observation", reasons)
            if last and (
                last.session not in market.snapshot.calendar
                or next(day for day in market.snapshot.calendar if day > last.session) != on
                or _session_data_id(market, last.session) != last.session_data_id
            ):
                return alert(
                    "changed_observed_history", ("已记录行情、状态、公司行动或日历发生变化",)
                )

            frozen_reference = last.strategy_reference if last else started.operator_reference
            operator = frozen_reference if isinstance(frozen_reference, OperatorReference) else None
            target_matching, day30_reduce, opening_fill_basis = _paper_profile(
                config,
                frozen_reference,
            )
            if (
                isinstance(frozen_reference, PaperBaseline)
                and frozen_reference.research_fingerprint != implementation_fingerprint()
            ):
                return alert(
                    "execution_implementation_changed",
                    ("当前研究执行实现与冻结对照指纹不一致",),
                )
            if frozen_reference and (
                market.snapshot.manifest.universe_id != frozen_reference.universe_id
            ):
                return alert("observed_universe_mismatch", ("收盘行情股票池与冻结策略不一致",))
            prior_lots = outstanding(last.lots) if last else ()
            acquired = min(
                (lot.acquired_on for lot in prior_lots if lot.quantity),
                default=on,
            )
            recorded_holding_sessions = tuple(
                day.session for day in days if day.session >= acquired
            )
            observed_holding_sessions = tuple(
                day for day in market.snapshot.calendar if acquired <= day < on
            )
            if recorded_holding_sessions != observed_holding_sessions:
                return alert("changed_holding_calendar", ("持仓期间已登记的交易日历发生变化",))
            opening_cash = last.cash if last else cash_amount(config.initial_cash)
            submitted = _submission(events, on)
            exclusion = next(
                (
                    event
                    for event in events
                    if isinstance(event, PaperExclusion) and event.session == on
                ),
                None,
            )
            if exclusion and market.snapshot_id != exclusion.input_id:
                return alert("excluded_batch_input_changed", ("排除记录已绑定核实的收盘输入",))
            if (
                submitted
                and exclusion is None
                and submitted.action_ids != _actions_for(market, on, prior_lots)
            ):
                return alert("changed_corporate_actions", ("收盘公司行动与申报前可知记录不一致",))
            cancellations = {
                event.order_id
                for event in events
                if isinstance(event, PaperCancellation) and event.session == on
            }
            try:
                prior_lots = restore_unlisted_shares(prior_lots, days, market.snapshot, on)
                account = settle(
                    opening_cash,
                    prior_lots,
                    submitted.orders if submitted else (),
                    market.snapshot,
                    on,
                    frozen_reference.execution if frozen_reference else None,
                    cancellations=cancellations,
                    excluded=exclusion is not None,
                    initialize_exit_targets=(
                        partial(initialize_exit_targets, reference=operator)
                        if operator is not None and operator.sell_rule is not None
                        else None
                    ),
                    adjust_exit_targets=partial(adjust_exit_targets, reference=operator),
                    day30_reduce=day30_reduce,
                    opening_fill_basis=opening_fill_basis,
                )
                if operator is not None and operator in FLAG_OPERATOR_CANDIDATES:
                    account = replace(account, lots=tuple(
                        _recover_candidate_exit(lot, days, market, on, operator) for lot in account.lots
                    ))
            except ReconciliationError as error:
                return alert("reconciliation_failed", (str(error),))
            if config.study_id == FLAG_REBOUND_STUDY:
                account = replace(
                    account,
                    lots=close_exit_targets(account.lots, market.snapshot, on, reference=operator),
                )

            snapshot = account_snapshot(
                config,
                now,
                account.lots,
                account_orders(account.orders, on),
                account.cash,
                account.nav,
                project_exit_targets=project_exit_targets,
            )
            data_errors = list(input_errors)
            valuation_reasons = tuple(
                f"{lot.symbol}:{lot.signal_id}:valuation={lot.valuation_status}:price_as_of="
                f"{lot.price_as_of.isoformat() if lot.price_as_of else 'none'}"
                for lot in account.lots
                if lot.quantity and lot.valuation_status in ("stale", "unreliable")
            )
            if valuation_reasons:
                alert("holding_valuation_gap", valuation_reasons)
            data_errors.extend(
                f"{lot.symbol}：持仓估值不可靠"
                for lot in account.lots
                if lot.quantity and lot.valuation_status == "unreliable"
            )
            holding_gaps = tuple(
                f"{lot.symbol}:holding:{lot.exit_preview_reason}"
                for lot in account.lots
                if lot.quantity and uncovered_reason(lot.exit_preview_reason)
            )
            fill_gaps = tuple(
                f"{outcome.order.symbol}:{outcome.order.terms.side}:{outcome.fill.reason}"
                for outcome in account.orders
                if outcome.fill and uncovered_reason(outcome.fill.reason)
            )
            gaps = tuple(
                dict.fromkeys(
                    (*(submitted.execution_gaps if submitted else ()), *holding_gaps, *fill_gaps)
                )
            )
            data_errors.extend(f"持仓执行模型未覆盖：{gap}" for gap in holding_gaps)
            if holding_gaps or fill_gaps:
                alert("execution_coverage_gap", tuple(dict.fromkeys((*holding_gaps, *fill_gaps))))
            plan = None
            exit_only = False
            day_reasons = [f"执行覆盖缺口：{gap}" for gap in gaps]
            if now.date() == on:
                using_operator = config.study_id == FLAG_REBOUND_STUDY
                request = PlanRequest(
                    study_id=config.study_id,
                    target_matching=target_matching,
                    signal_date=on,
                    data_cutoff=now,
                    observation_start=config.first_session if using_operator else None,
                    operator_version=config.operator_version,
                )
                active, _ = resolve_plan_strategy(registry, request, report)
                reference = None
                known_transition = False
                if active:
                    reference = _paper_reference(active, report_file_sha256)
                    known_transition = (
                        isinstance(frozen_reference, OperatorReference)
                        and isinstance(reference, OperatorReference)
                        and operator_transition_allowed(frozen_reference, reference)
                    )
                    if frozen_reference and reference != frozen_reference and not known_transition:
                        exit_only = bool(
                            registry
                            and isinstance(frozen_reference, PaperBaseline)
                            and isinstance(active, ApprovedStrategy)
                            and _can_exit_original(
                                registry, request, frozen_reference, active, account.lots
                            )
                        )
                        if not exit_only:
                            data_errors.append("策略来源与本账户冻结契约不一致")
                    if frozen_reference is None and isinstance(reference, PaperBaseline):
                        if reference.initial_capital != cash_amount(config.initial_cash):
                            data_errors.append("纸面起始资金与通过版本不一致")
                        if config.first_session <= reference.research_data_cutoff:
                            data_errors.append("纸面观察与历史研究数据窗口重叠")
                previous_signal_plan = (
                    plans.get(last.plan_id).plan
                    if using_operator and last and last.plan_id else None
                )
                plan = generate_plan(
                    registry,
                    request,
                    market=market,
                    account=snapshot,
                    report=report,
                    report_file_sha256=report_file_sha256,
                    input_errors=tuple(data_errors),
                    previous_signal_plan=previous_signal_plan,
                )
                if (frozen_reference is None or known_transition) and plan.status in (
                    "ready", "no_candidates"
                ):
                    frozen_reference = reference
                day_reasons.extend(plan.reasons)
            else:
                day_reasons.append("迟到观察；未补发历史计划")
            if last and submitted is None:
                day_reasons.append("缺少该会话集合竞价前持久登记的申报")
            if exclusion:
                day_reasons.append("整批申报因核实的输入冲突列为执行缺口")
            next_session = next(day for day in market.snapshot.calendar if day > on)
            persisted = self._now(config)
            if plan and persisted.date() != on:
                plan = None
                day_reasons.append("日结跨过会话日期；未补发历史计划")
            result = PaperDay(
                input_kind=config.input_kind,
                recorded_at=persisted,
                session=on,
                next_session=next_session,
                status="paused" if day_reasons or valuation_reasons else "reconciled",
                reasons=tuple(dict.fromkeys((*day_reasons, *valuation_reasons))),
                input_id=market.snapshot_id,
                signal_input_id=signal_input_id(market, on, next_session),
                session_data_id=_session_data_id(market, on),
                market_snapshot_id=market.snapshot.snapshot_id,
                market_as_of=market.as_of,
                cash=account.cash,
                nav=account.nav,
                market_value=account.market_value,
                receivables_value=account.receivables_value,
                costs=account.costs,
                account=snapshot,
                baseline=frozen_reference if isinstance(frozen_reference, PaperBaseline) else None,
                operator_reference=(
                    frozen_reference if isinstance(frozen_reference, OperatorReference) else None
                ),
                plan_id=plan.plan_id if plan else None,
                submission_plan_id=submitted.plan_id if submitted else None,
                excluded_submission=exclusion is not None,
                exit_only=exit_only,
                execution_gaps=gaps,
                orders=account.orders,
                lots=account.lots,
                actions=account.actions,
            )
            draft = PaperCloseDraft(recorded_at=persisted, day=result, plan=plan)
            self._journal.append(connection, draft)

        with self._journal.write() as (connection, events):
            return self._confirm_close(connection, events, config, plans, draft)

    def _confirm_close(
        self,
        connection: sqlite3.Connection,
        events: tuple[PaperEvent, ...],
        config: PaperConfig,
        plans: PlanStore,
        draft: PaperCloseDraft,
    ) -> PaperDay:
        for day in _days(events):
            if day.session == draft.day.session:
                return day
        now = self._now(config)
        day = draft.day.model_copy(update={"recorded_at": now})
        if draft.plan is not None:
            if now.date() == day.session:
                archived = plans.freeze(draft.plan)
                if archived.plan_id != day.plan_id:
                    raise ReconciliationError("发布的计划与已持久登记内容不一致")
            else:
                day = day.model_copy(
                    update={
                        "plan_id": None,
                        "status": "paused",
                        "reasons": (*day.reasons, "迟到观察；未补发历史计划"),
                    }
                )
        self._journal.append(connection, day)
        return day

    def submit(
        self,
        plans: PlanStore,
        registry: ResearchRegistry | None,
        market: MarketSnapshot | None,
        *,
        report: BaselineReport | None = None,
        report_file_sha256: str | None = None,
        input_errors: tuple[str, ...] = (),
    ) -> PaperSubmission | PaperAlert:
        self._check_archives(plans, registry)
        with self._journal.write() as (connection, events):
            config = _config(events)
            now = self._now(config)
            on = now.date()
            input_id = market.snapshot_id if market else None
            alert = self._alerts(connection, events, now, on, "submit", input_id)
            using_operator = config.study_id == FLAG_REBOUND_STUDY
            if using_operator:
                report = None
                report_file_sha256 = None
            report_sha = sha256(report.model_dump_json().encode()).hexdigest() if report else None
            existing = _submission(events, on)
            if existing:
                if _submission_input_matches(existing, input_id, report_sha, report_file_sha256):
                    return existing
                return alert("already_submitted", ("该会话的申报已经冻结，不能替换",))
            if now.time() >= OPENING_AUCTION_START:
                return alert("late_submission", ("已到开盘集合竞价，不能补录事前申报",))
            for event in events:
                if isinstance(event, PaperSubmissionDraft) and event.submission.session == on:
                    draft = event.submission
                    if not _submission_input_matches(
                        draft, input_id, report_sha, report_file_sha256
                    ):
                        return alert(
                            "already_staged", ("已经持久保存原申报草案，不能选择其他输入",)
                        )
                    return self._confirm_submission(connection, events, config, plans, event)
            days = _days(events)
            last = days[-1] if days else None
            if last is None or last.next_session != on or last.plan_id is None:
                return alert("missing_close_plan", ("缺少与该会话相连的已登记收盘计划",))
            close_plan = plans.get(last.plan_id)
            frozen_reference = last.strategy_reference
            target_matching, _, _ = _paper_profile(config, frozen_reference)
            if frozen_reference is None or not _usable_plan(close_plan.plan, last.exit_only):
                return alert("blocked_close_plan", close_plan.plan.reasons or ("没有冻结策略",))
            if input_errors:
                return alert("invalid_submission_input", input_errors)
            if market is None:
                return alert("missing_submission_input", ("缺少申报前核对输入",))
            if market.sync_failures:
                return alert(
                    "submission_sync_failed", ("单股同步失败：" + ",".join(market.sync_failures),)
                )
            if signal_input_id(market, last.session, on) != last.signal_input_id:
                return alert("changed_signal_input", ("申报输入改变了收盘已冻结的信号行情或日历",))
            if close_plan.plan.plan_id != last.plan_id or close_plan.plan.account != last.account:
                return alert("close_account_mismatch", ("冻结计划未使用该日纸面账户快照",))
            request = PlanRequest(
                study_id=config.study_id,
                target_matching=target_matching,
                signal_date=last.session,
                data_cutoff=now,
                revision_reason="纸面申报前核对",
                observation_start=config.first_session if using_operator else None,
                operator_version=config.operator_version,
            )
            if is_pre_target_operator_plan(close_plan.plan) and frozen_reference == FLAG_REBOUND:
                active, reasons = FLAG_REBOUND, ()
            else:
                active, reasons = resolve_plan_strategy(registry, request, report)
            if active is None:
                return alert("approval_unavailable", reasons)
            prior_lots = outstanding(last.lots)
            reference = _paper_reference(active, report_file_sha256)
            exit_only = reference != frozen_reference
            if exit_only and not (
                registry
                and isinstance(frozen_reference, PaperBaseline)
                and isinstance(active, ApprovedStrategy)
                and _can_exit_original(registry, request, frozen_reference, active, prior_lots)
            ):
                return alert("baseline_mismatch", ("申报策略与收盘冻结策略不一致",))
            if last.exit_only and not exit_only:
                return alert("changed_plan_approval", ("通过报告与收盘冻结计划不一致",))
            if close_plan.plan.planner_fingerprint not in (
                planner_fingerprint(), PRE_DAY_LIMIT_PLANNER
            ) and not (
                (
                    isinstance(frozen_reference, PaperBaseline)
                    and close_plan.plan.planner_fingerprint
                    in (_PRE_REBOUND_PLANNER, PRE_TARGET_OPERATOR_PLANNER)
                )
                or (
                    frozen_reference == FLAG_REBOUND
                    and is_pre_target_operator_plan(close_plan.plan)
                )
            ):
                return alert("planner_implementation_changed", ("收盘后计划实现指纹已变化",))
            changed_exit_approval = exit_only and isinstance(reference, PaperBaseline) and (
                reference.report_sha256 != close_plan.plan.report_sha256
                or report_file_sha256 != close_plan.plan.report_file_sha256
            )
            rules_at = (market.rules_as_of or market.as_of).astimezone(MARKET_ZONE)
            held = {lot.symbol for lot in prior_lots if lot.quantity}
            if rules_at > now or any(
                action.symbol in held
                and action.ex_date == on
                and action.available_on > rules_at.date()
                for action in market.snapshot.actions
            ):
                return alert("future_submission_input", ("公司行动或申报规则在截止时间尚不可知",))
            try:
                prior_lots = restore_unlisted_shares(prior_lots, days, market.snapshot, on)
                operator = frozen_reference if isinstance(frozen_reference, OperatorReference) else None
                opening, actions = adjust_lots(
                    prior_lots, market.snapshot, on,
                    adjust_exit_targets=partial(adjust_exit_targets, reference=operator),
                )
            except ReconciliationError as error:
                return alert("pre_auction_reconciliation_failed", (str(error),))
            pre_nav = last.nav - sum((action.withholding_tax for action in actions), ZERO)
            if pre_nav <= ZERO:
                return alert("invalid_pre_open_nav", ("申报前持仓调整后的净值无效",))
            opening_account = account_snapshot(
                config, now, opening, last.account.orders, last.cash, pre_nav,
                project_exit_targets=project_exit_targets,
            )
            plan = generate_plan(
                registry,
                request,
                market=market,
                account=last.account,
                submission_account=opening_account,
                report=report,
                report_file_sha256=report_file_sha256,
                closing_plan=close_plan.plan,
            )
            if not _usable_plan(plan, exit_only):
                return alert("blocked_submission_plan", plan.reasons or ("申报计划未就绪",))
            if changed_exit_approval:
                plan = _retain_close_candidates(plan, close_plan.plan)
            conflicts = frozen_order_conflicts(close_plan.plan, plan)
            if conflicts:
                return alert("frozen_order_terms_conflict", conflicts)
            if _candidates(plan) != _candidates(close_plan.plan):
                return alert("changed_frozen_candidates", ("盘前修订不能更改收盘候选与入场请求",))
            try:
                orders = _order_batch(plan, on, frozen_reference, opening, exit_only=exit_only)
            except ReconciliationError as error:
                return alert("invalid_order_batch", (str(error),))
            if (
                sum(
                    (cash_amount(order.terms.submission_reserved_cash or 0) for order in orders),
                    ZERO,
                )
                > last.cash
            ):
                return alert("invalid_reserved_cash", ("事前冻结资金超过可用现金",))
            persisted = self._now(config)
            if persisted.date() != on or persisted.time() >= OPENING_AUCTION_START:
                return self._alerts(connection, events, persisted, on, "submit", input_id)(
                    "late_submission",
                    ("申报未能在开盘集合竞价前持久登记",),
                )
            if input_id is None:
                raise ReconciliationError("申报缺少输入指纹")
            gaps = submission_gaps(orders, opening, frozen_reference.execution)
            record = PaperSubmission(
                exit_only=exit_only,
                status="paused" if gaps else "registered",
                execution_gaps=gaps,
                recorded_at=persisted,
                session=on,
                close_plan_id=last.plan_id,
                plan_id=plan.plan_id,
                input_id=input_id,
                baseline_report_id=(
                    frozen_reference.report_id
                    if isinstance(frozen_reference, PaperBaseline) else None
                ),
                operator_reference_id=(
                    frozen_reference.strategy_fingerprint
                    if isinstance(frozen_reference, OperatorReference) else None
                ),
                plan_report_sha256=(
                    reference.report_sha256 if isinstance(reference, PaperBaseline) else None
                ),
                plan_report_file_sha256=report_file_sha256,
                account=opening_account,
                orders=orders,
                action_ids=_actions_for(market, on, prior_lots),
            )
            draft = PaperSubmissionDraft(recorded_at=persisted, submission=record, plan=plan)
            self._journal.append(connection, draft)

        # Only the original, already durable terms can be certified for this auction.
        with self._journal.write() as (connection, events):
            return self._confirm_submission(connection, events, config, plans, draft)

    def _confirm_submission(
        self,
        connection: sqlite3.Connection,
        events: tuple[PaperEvent, ...],
        config: PaperConfig,
        plans: PlanStore,
        draft: PaperSubmissionDraft,
    ) -> PaperSubmission | PaperAlert:
        submission = draft.submission
        existing = _submission(events, submission.session)
        if existing:
            return existing
        archived = plans.freeze(draft.plan)
        if archived.plan_id != submission.plan_id:
            raise ReconciliationError("发布的申报计划与已持久登记内容不一致")
        now = self._now(config)
        if now.date() != submission.session or now.time() >= OPENING_AUCTION_START:
            return self._alerts(
                connection,
                events,
                now,
                submission.session,
                "submit",
                submission.input_id,
            )(
                "late_submission",
                ("申报草案未能在集合竞价前确认已经持久登记",),
            )
        confirmed = submission.model_copy(update={"recorded_at": now})
        self._journal.append(connection, confirmed)
        if confirmed.execution_gaps:
            self._alerts(
                connection, events, now, submission.session, "submit", submission.input_id
            )(
                "incomplete_session_rules",
                confirmed.execution_gaps,
            )
        return confirmed

    def cancel(self, order_id: str, *, actor: str, reason: str) -> PaperCancellation | PaperAlert:
        """集合竞价前追加撤单，同批其他订单仍使用已冻结的申报条件。"""
        with self._journal.write() as (connection, events):
            config = _config(events)
            now = self._now(config)
            on = now.date()
            intent = PaperCancellation(
                recorded_at=now,
                session=on,
                order_id=order_id,
                actor=actor,
                reason=reason,
            )
            for event in events:
                if isinstance(event, PaperCancellation) and event.order_id == order_id:
                    if event.actor == intent.actor and event.reason == intent.reason:
                        return event
                    raise ValueError("已登记撤单的人工干预记录不能修改")
            submitted = _submission(events, on)
            if submitted is None or not any(
                order.order_id == order_id and order.terms.planned_quantity > 0
                for order in submitted.orders
            ):
                raise KeyError("该会话没有可撤销的已申报订单")
            if now.time() >= OPENING_AUCTION_START or now < submitted.recorded_at:
                return self._alerts(connection, events, now, on, "cancel", order_id)(
                    "late_cancellation",
                    ("已超过集合竞价前撤单截止",),
                )
            for event in events:
                if (
                    isinstance(event, PaperCancellationDraft)
                    and event.cancellation.order_id == order_id
                ):
                    draft = event.cancellation
                    if draft.actor != intent.actor or draft.reason != intent.reason:
                        raise ValueError("已登记撤单草案不能修改")
                    return self._confirm_cancellation(connection, events, config, draft)
            self._journal.append(
                connection,
                PaperCancellationDraft(recorded_at=now, cancellation=intent),
            )

        with self._journal.write() as (connection, events):
            return self._confirm_cancellation(connection, events, config, intent)

    def _confirm_cancellation(
        self,
        connection: sqlite3.Connection,
        events: tuple[PaperEvent, ...],
        config: PaperConfig,
        draft: PaperCancellation,
    ) -> PaperCancellation | PaperAlert:
        for event in events:
            if isinstance(event, PaperCancellation) and event.order_id == draft.order_id:
                return event
        now = self._now(config)
        if now.date() != draft.session or now.time() >= OPENING_AUCTION_START:
            return self._alerts(connection, events, now, draft.session, "cancel", draft.order_id)(
                "late_cancellation",
                ("撤单草案未能在集合竞价前确认已经持久登记",),
            )
        confirmed = draft.model_copy(update={"recorded_at": now})
        self._journal.append(connection, confirmed)
        return confirmed

    def exclude_batch(
        self,
        session: date,
        *,
        input_id: str,
        actor: str,
        reason: str,
    ) -> PaperExclusion:
        """保留核实冲突，整批标为执行缺口，随后仍用该行情对账。"""
        with self._journal.write() as (connection, events):
            config = _config(events)
            now = self._now(config)
            submitted = _submission(events, session)
            if submitted is None:
                raise ValueError("只能排除已经登记并存在输入冲突的申报批次")
            exclusion = PaperExclusion(
                recorded_at=now,
                session=session,
                input_id=input_id,
                submission_plan_id=submitted.plan_id,
                actor=actor,
                reason=reason,
            )
            for event in events:
                if isinstance(event, PaperExclusion) and event.session == session:
                    if event == exclusion.model_copy(update={"recorded_at": event.recorded_at}):
                        return event
                    raise ValueError("该批执行缺口记录已经冻结")
            if any(day.session == session for day in _days(events)):
                raise ValueError("不能排除已经完成的日结")
            if not any(
                isinstance(event, PaperAlert)
                and event.stage == "close"
                and event.session == session
                and event.input_id == input_id
                and event.code in ("reconciliation_failed", "changed_corporate_actions")
                for event in events
            ):
                raise ValueError("缺少与该输入指纹对应的收盘对账告警")
            self._journal.append(connection, exclusion)
            return exclusion

    def report(self) -> PaperReport:
        """从追加账本即时生成描述性指标；不会登记正式复核。"""
        events = self.history()
        config = _config(events)
        return summarize(config, events, self._now(config))

    def review(self) -> PaperReview:
        """在预先冻结的上海复核日期收盘后，登记一次当时已知的诊断结果。"""
        with self._journal.write() as (connection, events):
            config = _config(events)
            now = self._now(config)
            on = now.date()
            if on not in config.review_dates or now.time() < CLOSE:
                raise ValueError("仅在已冻结的复核日期收盘后登记复核")
            for event in events:
                if isinstance(event, PaperReview) and event.session == on:
                    return event
            report = summarize(config, events, now, reviewing=on)
            review = PaperReview(recorded_at=now, session=on, report=report)
            self._journal.append(connection, review)
            return review
