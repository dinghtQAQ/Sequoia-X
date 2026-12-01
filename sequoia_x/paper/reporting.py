"""纸面日常诊断和冻结复核；不执行收益显著性检验。"""

from collections import Counter
from datetime import date, datetime, time

from sequoia_x.research.entry_allocation import cash_amount

from .models import (
    CoverageEvent,
    PaperAlert,
    PaperConfig,
    PaperDay,
    PaperDeviation,
    PaperEvent,
    PaperLot,
    PaperReport,
    PaperReview,
    PaperStarted,
)
from .settlement import ZERO


def _mature(
    days: tuple[PaperDay, ...],
    session_index: dict[date, int],
) -> tuple[tuple[PaperLot, ...], int]:
    mature = []
    early = 0
    for day in days:
        for lot in day.lots:
            if lot.closed_on != day.session:
                continue
            start = session_index.get(lot.acquired_on)
            if start is not None and session_index[day.session] - start >= 60:
                mature.append(lot)
            else:
                early += 1
    return tuple(mature), early


def _observed_events(days: tuple[PaperDay, ...], mature: int) -> dict[CoverageEvent, int]:
    orders = [result for day in days for result in day.orders if not day.excluded_submission]
    return {
        "mature_trade": mature,
        "partial_fill": sum(result.status == "partial" for result in orders),
        "unfilled_order": sum(result.status == "unfilled" for result in orders),
        "blocked_exit": sum(
            result.order.terms.side == "sell"
            and result.status in ("unfilled", "rejected", "partial")
            for result in orders
        ),
        "manual_cancellation": sum(result.status == "cancelled" for result in orders),
        "corporate_action": sum(len(day.actions) for day in days),
    }


def _difference(paper: float | None, historical: float | None) -> float | None:
    return paper - historical if paper is not None and historical is not None else None


def summarize(
    config: PaperConfig,
    events: tuple[PaperEvent, ...],
    now: datetime,
    *,
    reviewing: date | None = None,
) -> PaperReport:
    days = tuple(event for event in events if isinstance(event, PaperDay))
    alerts = tuple(event for event in events if isinstance(event, PaperAlert))
    last = days[-1] if days else None
    initial = cash_amount(config.initial_cash)
    nav = last.nav if last else initial
    baseline = last.baseline if last else None
    first = events[0] if events else None
    operator = last.operator_reference if last else (
        first.operator_reference if isinstance(first, PaperStarted) else None
    )
    settle_next = last.next_session if last else config.first_session
    unsettled = settle_next if now >= datetime.combine(settle_next, time(15), now.tzinfo) else None
    open_lots = tuple(lot for lot in last.lots if lot.quantity) if last else ()
    session_index = {day.session: index for index, day in enumerate(days)}
    first_entry = min(
        (
            session_index[day.session]
            for day in days
            if any(lot.acquired_on == day.session for lot in day.lots)
        ),
        default=len(days),
    )
    mature, early = _mature(days, session_index)
    cohorts = tuple(sorted({lot.signal_date for lot in mature}))
    pnls = tuple(pnl for lot in mature if (pnl := lot.net_pnl) is not None)
    wins = sum(pnl > ZERO for pnl in pnls)
    losses = sum(pnl < ZERO for pnl in pnls)
    win_rate = wins / len(pnls) if pnls else None
    expectancy = float(sum(pnls, ZERO) / len(pnls)) if pnls else None
    portfolio_return = float(nav / initial - 1) if last else None
    market_value = last.market_value if last else ZERO
    receivables = last.receivables_value if last else ZERO
    unavailable = sum(
        (lot.market_value * lot.unavailable_to_exit / lot.quantity for lot in open_lots),
        ZERO,
    )
    deviation = None
    if baseline and last:
        historical = baseline.historical_metrics
        deviation = PaperDeviation(
            equal_elapsed_calendar_days=(
                last.session - config.first_session
                == baseline.historical_window.end - baseline.historical_window.start
            ),
            net_win_rate=_difference(win_rate, historical.net_win_rate),
            net_expectancy=_difference(expectancy, historical.net_expectancy),
            portfolio_net_return=_difference(portfolio_return, historical.portfolio_net_return),
        )
    paused = tuple(day.session for day in days if day.status == "paused")
    late = tuple(day.session for day in days if day.recorded_at.date() > day.session)
    excluded = tuple(day.session for day in days if day.excluded_submission)
    execution_gaps = {day.session: day.execution_gaps for day in days if day.execution_gaps}
    missing_submissions = tuple(day.session for day in days[1:] if day.submission_plan_id is None)
    observed = _observed_events(days, len(mature))
    missing_events: tuple[CoverageEvent, ...] = tuple(
        event for event in config.required_events if not observed[event]
    )
    minimum = config.minimum_mature_signal_dates
    incomplete = (
        not (baseline or operator)
        or bool(paused)
        or unsettled is not None
        or bool(early)
        or any(lot.valuation_status != "current" for lot in open_lots)
    )
    minimum_met = len(cohorts) >= minimum if minimum is not None else None
    gaps = ["尚未取得前瞻样本的依赖调整、有效样本及功效证据"]
    if baseline is None and operator is None:
        gaps.append("无可核对的已采用历史对照")
    if len(days) - first_entry < 60:
        gaps.append("自首笔入场起尚未观察满 60 个市场交易日")
    if not mature:
        gaps.append("没有满足持有期并完成平仓的信号批次")
    if minimum is None or len(cohorts) < minimum:
        gaps.append("未达到冻结的成熟信号日收集门槛或尚未设置门槛")
    if missing_events:
        gaps.append("未覆盖预先指定的运行事件")
    if incomplete:
        gaps.append("数据时效、执行或估值覆盖存在缺口")
    if config.input_kind == "synthetic_fixture":
        gaps.append("受控样例仅用于功能验证")
    review_dates = {event.session for event in events if isinstance(event, PaperReview)}
    if reviewing is not None:
        review_dates.add(reviewing)
    missed_review_dates = tuple(
        day for day in config.review_dates if day < now.date() and day not in review_dates
    )
    next_review = next(
        (day for day in config.review_dates if day >= now.date() and day not in review_dates),
        None,
    )
    return PaperReport(
        input_kind=config.input_kind,
        account_id=config.account_id,
        recorded_at=now,
        initial_cash=initial,
        start=config.first_session,
        end=last.session if last else None,
        observed_sessions=len(days),
        verified_execution_sessions=sum(
            day.submission_plan_id is not None
            and not day.excluded_submission
            and not day.execution_gaps
            and all(lot.valuation_status == "current" for lot in day.lots if lot.quantity)
            for day in days
        ),
        unsettled_session=unsettled,
        paused_sessions=paused,
        late_observations=late,
        missing_submissions=missing_submissions,
        excluded_sessions=excluded,
        execution_gap_sessions=execution_gaps,
        alert_counts=dict(Counter(alert.code for alert in alerts)),
        latest_alert=alerts[-1] if alerts else None,
        market_as_of=last.market_as_of if last else None,
        sessions_since_first_entry=len(days) - first_entry,
        mature_trades=len(mature),
        mature_signal_dates=cohorts,
        early_closures=early,
        winning_trades=wins,
        losing_trades=losses,
        breakeven_trades=len(pnls) - wins - losses,
        net_win_rate=win_rate,
        net_expectancy=expectancy,
        portfolio_net_return=portfolio_return,
        cash=last.cash if last else initial,
        nav=nav,
        total_costs=sum((day.costs for day in days), ZERO),
        open_positions=len(open_lots),
        open_market_value=market_value,
        unsettled_receivables=receivables,
        open_lots=open_lots,
        open_exposure=float((market_value + receivables) / nav) if last else None,
        unexitable_exposure=float(unavailable / nav) if last else None,
        historical_reference=baseline,
        operator_reference=operator,
        deviation=deviation,
        observed_events=observed,
        missing_required_events=missing_events,
        minimum_mature_signal_dates=minimum,
        event_coverage_met=not incomplete and not missing_events,
        minimum_mature_signal_dates_met=minimum_met,
        reviewed_dates=tuple(sorted(review_dates)),
        missed_review_dates=missed_review_dates,
        next_review_date=next_review,
        evidence_gaps=tuple(gaps),
    )
