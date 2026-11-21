"""按市场时点登记计划、申报和收盘对账。"""

import json
import sqlite3
from collections.abc import Callable
from datetime import date, datetime, time
from hashlib import sha256
from pathlib import Path
from typing import Literal

from sequoia_x.planning.approval import ApprovedStrategy, resolve_strategy
from sequoia_x.planning.daily import MARKET_ZONE, OPENING_AUCTION_START, generate_plan
from sequoia_x.planning.models import DailyPlan, MarketSnapshot, PlanRequest
from sequoia_x.planning.store import PlanStore
from sequoia_x.research.dataset import audit_dataset
from sequoia_x.research.entry_allocation import cash_amount
from sequoia_x.research.registry import ResearchRegistry
from sequoia_x.research.statistics import BaselineReport, implementation_fingerprint

from .journal import PaperJournal
from .models import (
    PaperAlert,
    PaperBaseline,
    PaperCancellation,
    PaperConfig,
    PaperDay,
    PaperEvent,
    PaperExclusion,
    PaperLot,
    PaperOrder,
    PaperReport,
    PaperReview,
    PaperStarted,
    PaperSubmission,
)
from .reporting import summarize
from .settlement import (
    ZERO,
    ReconciliationError,
    account_orders,
    account_snapshot,
    adjust_lots,
    outstanding,
    settle,
)

CLOSE = time(15)


def _market_now() -> datetime:
    return datetime.now(MARKET_ZONE)


def _config(events: tuple[PaperEvent, ...]) -> PaperConfig:
    if not events or not isinstance(events[0], PaperStarted):
        raise ValueError("须先初始化独立纸面账户")
    return events[0].config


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


def _signal_input_id(market: MarketSnapshot, on: date, next_session: date) -> str:
    # A pre-open revision may add verified facts about the next auction.
    snapshot = market.snapshot
    signal_input = snapshot.model_copy(
        update={
            "calendar": tuple(day for day in snapshot.calendar if day <= next_session),
            "states": tuple(state for state in snapshot.states if state.effective_date <= on),
            "actions": tuple(action for action in snapshot.actions if action.ex_date <= on),
        }
    )
    identity = (signal_input.snapshot_id, market.as_of.isoformat())
    return "sha256:" + sha256(json.dumps(identity).encode()).hexdigest()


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


def _order_batch(plan: DailyPlan, on: date) -> tuple[PaperOrder, ...]:
    result = []
    for item in plan.items:
        terms = item.order
        if terms is None:
            continue
        if (
            item.signal_id is None
            or item.strategy_version is None
            or terms.session != on
            or terms.valid_until != on
        ):
            raise ReconciliationError("订单缺少信号、策略或该 DAY 批次的有效期")
        result.append(
            PaperOrder(
                order_id=f"{on}:{terms.side}:{item.signal_id}",
                item_id=item.item_id,
                symbol=item.symbol,
                signal_id=item.signal_id,
                signal_date=item.signal_date,
                strategy_version=item.strategy_version,
                terms=terms,
                reasons=item.reasons,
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

    def _check_archives(self, plans: PlanStore, registry: ResearchRegistry) -> None:
        if self._journal.path.resolve() in (plans.path.resolve(), registry.path.resolve()):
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
            started = PaperStarted(recorded_at=now, config=config)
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
        registry: ResearchRegistry,
        market: MarketSnapshot | None,
        *,
        report: BaselineReport | None = None,
        report_file_sha256: str | None = None,
        session: date | None = None,
        input_errors: tuple[str, ...] = (),
    ) -> PaperDay | PaperAlert:
        self._check_archives(plans, registry)
        with self._journal.write() as (connection, events):
            config = _config(events)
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

            baseline = last.baseline if last else None
            if baseline and baseline.research_fingerprint != implementation_fingerprint():
                return alert(
                    "execution_implementation_changed",
                    ("当前研究执行实现与冻结对照指纹不一致",),
                )
            if baseline and market.snapshot.manifest.universe_id != baseline.universe_id:
                return alert("observed_universe_mismatch", ("收盘行情股票池与冻结对照不一致",))
            prior_lots = outstanding(last.lots) if last else ()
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
                account = settle(
                    opening_cash,
                    prior_lots,
                    submitted.orders if submitted else (),
                    market.snapshot,
                    on,
                    baseline.execution if baseline else None,
                    cancellations=cancellations,
                    excluded=exclusion is not None,
                )
            except ReconciliationError as error:
                return alert("reconciliation_failed", (str(error),))

            snapshot = account_snapshot(
                config,
                now,
                account.lots,
                account_orders(account.orders, on),
                account.cash,
                account.nav,
            )
            data_errors = list(input_errors)
            data_errors.extend(
                f"{lot.symbol}：持仓估值不可靠"
                for lot in account.lots
                if lot.quantity and lot.valuation_status == "unreliable"
            )
            plan = None
            day_reasons = []
            if now.date() == on:
                request = PlanRequest(study_id=config.study_id, signal_date=on, data_cutoff=now)
                approved, _ = resolve_strategy(registry, request, report)
                reference = None
                if approved:
                    reference = _baseline(approved, report_file_sha256)
                    if cash_amount(approved.frozen.protocol.trading.initial_capital) != cash_amount(
                        config.initial_cash
                    ):
                        data_errors.append("纸面起始资金与通过版本不一致")
                    if config.first_session <= reference.research_data_cutoff:
                        data_errors.append("纸面观察与历史研究数据窗口重叠")
                    if baseline and reference != baseline:
                        data_errors.append("通过版本或报告与本账户冻结对照不一致")
                plan = plans.freeze(
                    generate_plan(
                        registry,
                        request,
                        market=market,
                        account=snapshot,
                        report=report,
                        report_file_sha256=report_file_sha256,
                        input_errors=tuple(data_errors),
                    )
                )
                if baseline is None and plan.plan.status in ("ready", "no_candidates"):
                    baseline = reference
                day_reasons.extend(plan.plan.reasons)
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
                status="paused" if day_reasons else "reconciled",
                reasons=tuple(day_reasons),
                input_id=market.snapshot_id,
                signal_input_id=_signal_input_id(market, on, next_session),
                session_data_id=_session_data_id(market, on),
                market_snapshot_id=market.snapshot.snapshot_id,
                market_as_of=market.as_of,
                cash=account.cash,
                nav=account.nav,
                market_value=account.market_value,
                receivables_value=account.receivables_value,
                costs=account.costs,
                account=snapshot,
                baseline=baseline,
                plan_id=plan.plan_id if plan else None,
                submission_plan_id=submitted.plan_id if submitted else None,
                excluded_submission=exclusion is not None,
                orders=account.orders,
                lots=account.lots,
                actions=account.actions,
            )
            self._journal.append(connection, result)
            return result

    def submit(
        self,
        plans: PlanStore,
        registry: ResearchRegistry,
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
            existing = _submission(events, on)
            if existing:
                if (
                    existing.input_id == input_id
                    and existing.baseline_report_file_sha256 == report_file_sha256
                    and report is not None
                    and existing.baseline_report_sha256
                    == sha256(report.model_dump_json().encode()).hexdigest()
                ):
                    return existing
                return alert("already_submitted", ("该会话的申报已经冻结，不能替换",))
            if now.time() >= OPENING_AUCTION_START:
                return alert("late_submission", ("已到开盘集合竞价，不能补录事前申报",))
            days = _days(events)
            last = days[-1] if days else None
            if last is None or last.next_session != on or last.plan_id is None:
                return alert("missing_close_plan", ("缺少与该会话相连的已登记收盘计划",))
            close_plan = plans.get(last.plan_id)
            if close_plan.plan.status not in ("ready", "no_candidates") or last.baseline is None:
                return alert("blocked_close_plan", close_plan.plan.reasons or ("没有冻结通过版本",))
            if input_errors:
                return alert("invalid_submission_input", input_errors)
            if market is None:
                return alert("missing_submission_input", ("缺少申报前核对输入",))
            if (
                market.sync_failures
                or _signal_input_id(market, last.session, on) != last.signal_input_id
            ):
                return alert("changed_signal_input", ("申报输入改变了收盘已冻结的信号行情或日历",))
            if close_plan.plan.plan_id != last.plan_id or close_plan.plan.account != last.account:
                return alert("close_account_mismatch", ("冻结计划未使用该日纸面账户快照",))
            request = PlanRequest(
                study_id=config.study_id,
                signal_date=last.session,
                data_cutoff=now,
                revision_reason="纸面申报前核对",
            )
            approved, reasons = resolve_strategy(registry, request, report)
            if approved is None:
                return alert("approval_unavailable", reasons)
            if _baseline(approved, report_file_sha256) != last.baseline:
                return alert("baseline_mismatch", ("申报对照与收盘冻结对照不一致",))
            prior_lots = outstanding(last.lots)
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
                opening, actions = adjust_lots(prior_lots, market.snapshot, on)
            except ReconciliationError as error:
                return alert("pre_auction_reconciliation_failed", (str(error),))
            pre_nav = last.nav - sum((action.withholding_tax for action in actions), ZERO)
            if pre_nav <= ZERO:
                return alert("invalid_pre_open_nav", ("申报前持仓调整后的净值无效",))
            opening_account = account_snapshot(
                config, now, opening, last.account.orders, last.cash, pre_nav
            )
            plan = generate_plan(
                registry,
                request,
                market=market,
                account=last.account,
                submission_account=opening_account,
                report=report,
                report_file_sha256=report_file_sha256,
            )
            if plan.status not in ("ready", "no_candidates"):
                return alert("blocked_submission_plan", plan.reasons)
            if plan.planner_fingerprint != close_plan.plan.planner_fingerprint:
                return alert("planner_implementation_changed", ("收盘后计划实现指纹已变化",))
            if _candidates(plan) != _candidates(close_plan.plan):
                return alert("changed_frozen_candidates", ("盘前修订不能更改收盘候选与入场请求",))
            try:
                orders = _order_batch(plan, on)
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
            frozen = plans.freeze(plan)
            persisted = self._now(config)
            if persisted.date() != on or persisted.time() >= OPENING_AUCTION_START:
                return self._alerts(connection, events, persisted, on, "submit", input_id)(
                    "late_submission",
                    ("申报未能在开盘集合竞价前持久登记",),
                )
            if input_id is None:
                raise ReconciliationError("申报缺少输入指纹")
            record = PaperSubmission(
                recorded_at=persisted,
                session=on,
                close_plan_id=last.plan_id,
                plan_id=frozen.plan_id,
                input_id=input_id,
                baseline_report_id=last.baseline.report_id,
                baseline_report_sha256=last.baseline.report_sha256,
                baseline_report_file_sha256=last.baseline.report_file_sha256,
                account=opening_account,
                orders=orders,
                action_ids=_actions_for(market, on, prior_lots),
            )
            self._journal.append(connection, record)
            return record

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
            self._journal.append(connection, intent)
            return intent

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
