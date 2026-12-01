"""从公开计划入口到独立纸面账本；所有行情及正向批准仅为功能样例。"""

from datetime import datetime, time, timedelta
from decimal import Decimal

import pytest

from sequoia_x.planning.store import PlanStore
from sequoia_x.research.registry import ResearchRegistry
from tests import test_planning
from tests.test_planning import ON, ZONE, market_for

approved_example = test_planning.approved_example


class Clock:
    def __init__(self, on=ON, hour=18):
        self.set(on, hour)

    def set(self, on, hour, minute=0):
        self.now = datetime.combine(on, time(hour, minute), ZONE)

    def __call__(self):
        return self.now


def paper_market(**kwargs):
    # Existing planner gate is exercised with a controlled observed-branch input.
    # The account labels every result synthetic_fixture.
    return market_for(**kwargs)


def test_unapproved_close_freezes_plan_and_pauses_paper_submission(tmp_path):
    from sequoia_x.paper import PaperAccount, PaperConfig

    clock = Clock()
    account = PaperAccount(tmp_path / "paper.sqlite", clock=clock)
    config = PaperConfig(
        account_id="paper-only",
        study_id="ma-baseline",
        first_session=ON,
        initial_cash=100000,
        input_kind="synthetic_fixture",
        review_dates=(ON + timedelta(days=70),),
    )
    account.start(config)
    plans = PlanStore(tmp_path / "plans.sqlite")
    registry = ResearchRegistry(tmp_path / "registry.sqlite")

    closing = account.close(plans, registry, paper_market())
    frozen = plans.get(closing.plan_id)
    assert closing.status == "paused"
    assert closing.cash == Decimal("100000.00")
    assert closing.orders == ()
    assert frozen.plan.status == "no_approved_strategy"
    assert frozen.plan.account.evidence_kind == "paper_trading"
    assert frozen.plan.account.account_id == "paper-only"

    clock.set(ON + timedelta(days=1), 9)
    stopped = account.submit(plans, registry, paper_market())
    assert stopped.kind == "alert"
    assert stopped.code == "blocked_close_plan"
    assert not any(item.kind == "submission" for item in account.history())
    assert account.close(plans, registry, paper_market(), session=ON) == closing


def following(market, changes=None, *, state_changes=None, next_gap=1):
    """逐日加入新行情，前一轮输入保持不变。"""
    from sequoia_x.planning.models import MarketSnapshot
    from sequoia_x.research.dataset import DailyBar, DatasetSnapshot

    old = market.snapshot
    on = next(day for day in old.calendar if day > old.manifest.end)
    next_session = on + timedelta(days=next_gap)
    states, bars, rules = [], [], []
    for symbol in old.manifest.symbols:
        previous = next(rule for rule in market.next_session_rules if rule.symbol == symbol)
        state = previous.model_copy(
            update={"available_on": on, **(state_changes or {}).get(symbol, {})}
        )
        states.append(state)
        changes_for_symbol = (changes or {}).get(symbol, {})
        if state.suspended:
            bars.append(DailyBar(symbol=symbol, date=on, available_on=on, status="suspended"))
        else:
            values = {
                "open": 15,
                "low": 14.9,
                "high": 15.3,
                "close": 15.2,
                "volume": 4000,
                **changes_for_symbol,
            }
            bars.append(DailyBar(symbol=symbol, date=on, available_on=on, **values))
        rules.append(state.model_copy(update={"effective_date": next_session, "suspended": False}))
    snapshot = DatasetSnapshot(
        manifest=old.manifest.model_copy(update={"end": on, "as_of": on}),
        calendar=(*old.calendar, next_session),
        bars=(*old.bars, *bars),
        states=(*old.states, *states),
        actions=old.actions,
    )
    return MarketSnapshot(
        snapshot=snapshot,
        as_of=datetime.combine(on, time(18), ZONE),
        sync_failures=(),
        next_session_rules=tuple(rules),
        rules_source=market.rules_source,
    )


def test_frozen_submission_books_partial_fill_and_preserves_unmatched_order(
    tmp_path,
    approved_example,
):
    from sequoia_x.paper import PaperAccount, PaperConfig

    clock = Clock()
    account = PaperAccount(tmp_path / "paper.sqlite", clock=clock)
    account.start(
        PaperConfig(
            account_id="paper-only",
            study_id="ma-baseline",
            first_session=ON,
            initial_cash=100000,
            input_kind="synthetic_fixture",
            review_dates=(ON + timedelta(days=70),),
        )
    )
    plans = PlanStore(tmp_path / "plans.sqlite")
    registry, report = approved_example
    market = paper_market()
    first = account.close(plans, registry, market, report=report)
    close_plan = plans.get(first.plan_id)

    clock.set(ON + timedelta(days=1), 9)
    sent = account.submit(plans, registry, market, report=report)
    assert sent.kind == "submission", sent
    assert sent.close_plan_id == close_plan.plan_id
    assert plans.get(sent.plan_id).parent_id == close_plan.plan_id
    assert [order.symbol for order in sent.orders] == ["600001", "600002"]
    assert [order.terms.planned_quantity for order in sent.orders] == [1700, 1700]

    observed = following(
        market,
        {
            "600001": {"volume": 250},
            "600002": {"open": 17.6, "high": 17.6},
        },
    )
    clock.set(ON + timedelta(days=1), 18)
    closing = account.close(plans, registry, observed, report=report)
    assert closing.kind == "day"
    assert closing.submission_plan_id == sent.plan_id
    a, b = closing.orders
    assert a.status == "partial"
    assert a.fill.quantity == 200
    assert a.fill.price == 15
    assert a.fill.commission == 1
    assert a.fill.cash_delta == -3001
    assert "entry_remainder_expired" in a.reasons
    assert b.status == "unfilled" and b.fill.reason == "open_at_limit_up"
    assert closing.cash == Decimal("96999.00")
    assert closing.nav == Decimal("100039.00")
    assert closing.account.positions[0].quantity == 200
    assert closing.account.positions[0].available_quantity == 0
    assert closing.lots[0].exit_preview_reason == "t_plus_one"
    assert plans.get(first.plan_id) == close_plan


def ready_run(tmp_path, approved_example, **changes):
    from sequoia_x.paper import PaperAccount, PaperConfig

    clock = Clock()
    account = PaperAccount(tmp_path / "paper.sqlite", clock=clock)
    account.start(
        PaperConfig(
            **(
                {
                    "account_id": "paper-only",
                    "study_id": "ma-baseline",
                    "first_session": ON,
                    "initial_cash": 100000,
                    "input_kind": "synthetic_fixture",
                    "review_dates": (ON + timedelta(days=70),),
                }
                | changes
            ),
        )
    )
    plans = PlanStore(tmp_path / "plans.sqlite")
    registry, report = approved_example
    market = paper_market()
    first = account.close(plans, registry, market, report=report)
    assert first.kind == "day"
    return account, clock, plans, registry, report, market


def test_approved_close_from_pre_rebound_planner_can_still_submit(
    tmp_path, approved_example, monkeypatch
):
    from sequoia_x.planning import daily

    with monkeypatch.context() as before_upgrade:
        before_upgrade.setattr(
            daily,
            "planner_fingerprint",
            lambda: "46deca21564a9ce002d03f664a834d1d72f19f030f183ff62e67ad8d6ddb8216",
        )
        account, clock, plans, registry, report, market = ready_run(tmp_path, approved_example)
    clock.set(ON + timedelta(days=1), 9)
    sent = account.submit(plans, registry, market, report=report)
    assert sent.kind == "submission"
    assert len(sent.orders) == 2
    assert sent.baseline_report_id == report.report_id
    assert "operator_reference_id" not in sent.model_dump()


def test_manual_order_cancellation_is_retained_without_resizing_other_orders(
    tmp_path,
    approved_example,
):
    account, clock, plans, registry, report, market = ready_run(tmp_path, approved_example)
    on = ON + timedelta(days=1)
    clock.set(on, 9)
    sent = account.submit(plans, registry, market, report=report)
    assert sent.kind == "submission"
    first, cancelled = sent.orders

    clock.set(on, 9, 10)
    intervention = account.cancel(cancelled.order_id, actor="operator-A", reason="人工停止本单")
    assert intervention.kind == "cancellation"
    assert (
        account.cancel(cancelled.order_id, actor="operator-A", reason="人工停止本单")
        == intervention
    )

    clock.set(on, 18)
    observed = following(market)
    closing = account.close(plans, registry, observed, report=report)
    assert closing.kind == "day"
    a, b = closing.orders
    assert a.order == first and a.fill.quantity == 1700
    assert b.order == cancelled and b.status == "cancelled" and b.fill is None
    assert b.released_cash == Decimal("29922.99")
    assert closing.cash == Decimal("74497.45")
    assert closing.account.positions[0].quantity == 1700
    assert [event.kind for event in account.history()].count("cancellation") == 1


def test_prospective_account_cannot_be_reopened_with_simulated_time(tmp_path):
    import pytest

    from sequoia_x.paper import PaperAccount, PaperConfig

    today = datetime.now(ZONE).date()
    path = tmp_path / "prospective.sqlite"
    config = PaperConfig(
        account_id="prospective",
        study_id="ma-baseline",
        first_session=today,
        initial_cash=100000,
        review_dates=(today + timedelta(days=75),),
    )
    with pytest.raises(ValueError, match="时钟"):
        PaperAccount(path, clock=Clock(today)).start(config)
    PaperAccount(path).start(config)
    reopened = PaperAccount(path, clock=Clock())
    with pytest.raises(ValueError, match="时钟"):
        reopened.close(
            PlanStore(tmp_path / "plans.sqlite"),
            ResearchRegistry(tmp_path / "registry.sqlite"),
            None,
        )


def test_verified_rule_deviation_can_exclude_batch_and_preserve_next_day(
    tmp_path,
    approved_example,
):
    account, clock, plans, registry, report, market = ready_run(tmp_path, approved_example)
    on = ON + timedelta(days=1)
    clock.set(on, 9)
    sent = account.submit(plans, registry, market, report=report)
    assert sent.kind == "submission"
    observed = following(market, state_changes={"600002": {"limit_up": 17.7}})

    clock.set(on, 18)
    fault = account.close(plans, registry, observed, report=report)
    assert fault.kind == "alert" and fault.code == "reconciliation_failed"
    assert len([event for event in account.history() if event.kind == "day"]) == 1
    exclusion = account.exclude_batch(
        on, input_id=observed.snapshot_id, actor="operator-A", reason="确认该日规则来源不一致"
    )
    assert exclusion.kind == "exclusion"
    assert exclusion.submission_plan_id == sent.plan_id
    closing = account.close(plans, registry, observed, report=report)
    assert closing.kind == "day" and closing.excluded_submission and closing.status == "paused"
    assert [result.status for result in closing.orders] == ["excluded", "excluded"]
    assert closing.account.positions == () and closing.cash == Decimal("100000")
    assert account.close(plans, registry, observed, report=report) == closing

    clock.set(on + timedelta(days=1), 9)
    assert account.submit(plans, registry, observed, report=report).kind == "submission"


def test_diagnostics_exclude_immature_lots_and_freeze_scheduled_review(
    tmp_path,
    approved_example,
):
    import pytest

    review_on = ON + timedelta(days=2)
    account, clock, plans, registry, report, market = ready_run(
        tmp_path,
        approved_example,
        review_dates=(review_on, review_on + timedelta(days=70)),
        minimum_mature_signal_dates=2,
    )
    trading_on = ON + timedelta(days=1)
    clock.set(trading_on, 9)
    assert account.submit(plans, registry, market, report=report).kind == "submission"
    market = following(
        market,
        {
            "600001": {"volume": 250},
            "600002": {"open": 17.6, "high": 17.6},
        },
    )
    clock.set(trading_on, 18)
    closing = account.close(plans, registry, market, report=report)
    assert closing.kind == "day"

    daily = account.report()
    assert daily.evidence_status == "insufficient_evidence"
    assert daily.input_kind == "synthetic_fixture"
    assert daily.sessions_since_first_entry == 1
    assert daily.mature_trades == 0
    assert daily.net_win_rate is None and daily.net_expectancy is None
    assert daily.open_positions == 1 and daily.open_market_value == Decimal("3040.00")
    assert daily.historical_reference.report_id == report.report_id
    assert daily.deviation.comparison_kind == "unpaired_descriptive"
    assert daily.deviation.net_win_rate is None
    with pytest.raises(ValueError, match="复核日期"):
        account.review()

    clock.set(review_on, 18)
    reviewed = account.review()
    assert reviewed.kind == "review"
    assert reviewed.report.unsettled_session == review_on
    assert reviewed.report.evidence_status == "insufficient_evidence"
    assert reviewed.report.minimum_mature_signal_dates == 2
    assert "mature_trade" in reviewed.report.missing_required_events
    assert account.close(plans, registry, following(market), report=report).kind == "day"
    assert account.review() == reviewed
    assert account.report().unsettled_session is None


def test_cli_starts_an_isolated_account_and_reports_collection_status(tmp_path):
    import json
    import subprocess
    import sys

    from sequoia_x.paper import PaperConfig

    today = datetime.now(ZONE).date()
    config = PaperConfig(
        account_id="cli-paper",
        study_id="ma-baseline",
        first_session=today,
        initial_cash=100000,
        review_dates=(today + timedelta(days=90),),
    )
    config_path = tmp_path / "account.json"
    config_path.write_text(config.model_dump_json(), encoding="utf8")
    command = [
        sys.executable,
        "-m",
        "sequoia_x.paper",
        "--paper-store",
        str(tmp_path / "paper.sqlite"),
    ]
    started = subprocess.run(
        [*command, "init", str(config_path)],
        check=True,
        capture_output=True,
        text=True,
    )
    assert json.loads(started.stdout)["config"]["account_id"] == "cli-paper"
    shown = subprocess.run([*command, "report"], check=True, capture_output=True, text=True)
    report = json.loads(shown.stdout)
    assert report["observed_sessions"] == 0
    assert report["evidence_status"] == "insufficient_evidence"
    assert report["historical_reference"] is None
    assert {item.name for item in tmp_path.iterdir()} == {"account.json", "paper.sqlite"}


def test_valid_market_retry_is_atomic_and_concurrent_runs_reuse_one_close(
    tmp_path,
    approved_example,
):
    from concurrent.futures import ThreadPoolExecutor

    from sequoia_x.paper import PaperAccount

    account, clock, plans, registry, report, market = ready_run(tmp_path, approved_example)
    day = ON + timedelta(days=1)
    clock.set(day, 9)
    original = account.submit(plans, registry, market, report=report)
    assert original.kind == "submission"
    assert account.submit(plans, registry, market, report=report) == original
    changed = market.model_copy(update={"rules_source": "changed"})
    assert account.submit(plans, registry, changed, report=report).code == "already_submitted"

    clock.set(day, 18)
    bad = following(market, state_changes={"600002": {"limit_up": 17.7}})
    assert account.close(plans, registry, bad, report=report).code == "reconciliation_failed"
    valid = following(market, {"600001": {"volume": 250}})

    def reconcile(_):
        reopened = PaperAccount(tmp_path / "paper.sqlite", clock=clock)
        return reopened.close(plans, registry, valid, report=report)

    with ThreadPoolExecutor(max_workers=4) as workers:
        results = list(workers.map(reconcile, range(4)))
    assert all(result == results[0] for result in results)
    assert results[0].kind == "day"
    assert len([event for event in account.history() if event.kind == "day"]) == 2
    assert results[0].cash == Decimal("71496.45")
    assert sorted(lot.quantity for lot in results[0].lots) == [200, 1700]
    refused = account.close(plans, registry, bad, report=report)
    assert refused.code == "already_reconciled"


def test_opening_cutoff_prevents_post_observation_submission(tmp_path, approved_example):
    account, clock, plans, registry, report, market = ready_run(tmp_path, approved_example)
    on = ON + timedelta(days=1)
    clock.set(on, 9, 15)
    refused = account.submit(plans, registry, market, report=report)
    assert refused.kind == "alert" and refused.code == "late_submission"
    clock.set(on, 18)
    assert account.submit(plans, registry, market, report=report) == refused
    after = account.close(plans, registry, following(market), report=report)
    assert after.kind == "day" and after.status == "paused"
    assert after.orders == () and after.account.positions == ()
    assert after.cash == Decimal("100000.00")
    assert account.report().missing_submissions == (on,)


def test_64_session_paper_ledger_agrees_with_frozen_research_mechanics(
    tmp_path,
    approved_example,
):
    from sequoia_x.planning.approval import resolve_strategy
    from sequoia_x.research.portfolio import run_portfolio
    from sequoia_x.research.protocol import DateWindow, ResearchProtocol
    from sequoia_x.research.replay import Signal

    account, clock, plans, registry, report, market = ready_run(
        tmp_path,
        approved_example,
        minimum_mature_signal_dates=1,
    )
    first = account.history()[-1]
    assert first.kind == "day" and first.plan_id
    frozen_plan = plans.get(first.plan_id)
    selected = [item for item in frozen_plan.plan.items if item.signal_id]
    signals = tuple(
        Signal(symbol=item.symbol, signal_date=item.signal_date, features=dict(item.features))
        for item in selected
    )
    assert [signal.signal_id for signal in signals] == [item.signal_id for item in selected]
    approved, reasons = resolve_strategy(registry, frozen_plan.plan.request, report)
    assert approved, reasons
    daily_nav = [first.nav]
    for count in range(1, 64):
        day = next(on for on in market.snapshot.calendar if on > market.snapshot.manifest.end)
        clock.set(day, 9)
        sent = account.submit(plans, registry, market, report=report)
        assert sent.kind == "submission", sent
        quotes = {}
        if count == 1:
            quotes = {
                "600001": {"open": 16, "close": 16, "high": 16.1, "volume": 250},
                "600002": {"open": 17.6, "high": 17.6},
            }
        elif count == 61:
            quotes = {"600001": {"open": 14.4, "low": 14.4}}
        elif count in (62, 63):
            price = 16.8 if count == 62 else 16.95
            quotes = {"600001": {"open": price, "close": price, "high": 17.0, "volume": 100}}
        market = following(market, quotes, next_gap=3 if count == 4 else 1)
        clock.set(day, 18)
        closing = account.close(plans, registry, market, report=report)
        assert closing.kind == "day", closing
        daily_nav.append(closing.nav)
        if count == 60:
            at_maturity_boundary = account.report()
            assert at_maturity_boundary.sessions_since_first_entry == 60
            assert (
                at_maturity_boundary.mature_trades == 0 and at_maturity_boundary.open_positions == 1
            )
            assert not any(order.order.terms.side == "sell" for order in closing.orders)
        elif count == 61:
            assert closing.orders[0].fill.reason == "open_at_limit_down"
            assert closing.lots[0].quantity == 200
        elif count == 62:
            assert closing.orders[0].fill.quantity == 100
            assert closing.lots[0].quantity == 100
    final = account.report()
    assert final.observed_sessions == 64
    assert final.verified_execution_sessions == 63
    assert final.open_positions == 0 and final.mature_trades == 1
    assert final.nav == Decimal("100172.00") and final.total_costs == Decimal("3.00")
    assert final.net_win_rate == 1.0 and final.net_expectancy == 172
    assert (
        final.portfolio_net_return == 0.00172 and final.evidence_status == "insufficient_evidence"
    )
    assert final.event_coverage_met and final.minimum_mature_signal_dates_met
    assert final.effective_sample_status == "not_established"
    assert not final.collection_threshold_met and final.mature_signal_dates == (ON,)
    assert plans.get(first.plan_id) == frozen_plan

    # Controlled replay with the same trading and execution/selection contract on fixture data.
    snapshot = market.snapshot.model_copy(
        update={
            "manifest": market.snapshot.manifest.model_copy(update={"evidence_kind": "synthetic"})
        }
    )
    protocol = ResearchProtocol.model_validate(
        approved.frozen.protocol.model_dump()
        | {
            "study_id": "paper-mechanics",
            "data_snapshot_id": snapshot.snapshot_id,
            "data_cutoff": day,
            "final_test_status": "unknown",
        }
    )
    comparison = ResearchRegistry(tmp_path / "mechanics.sqlite").freeze(protocol)
    replay = run_portfolio(
        snapshot,
        comparison,
        approved.execution,
        approved.selection,
        signals=signals,
        benchmark={on: 100 for on in snapshot.calendar},
        window=DateWindow(start=ON, end=day),
    )
    assert tuple(float(value) for value in daily_nav) == tuple(
        item.nav for item in replay.daily_nav
    )
    assert final.total_costs == Decimal(str(replay.metrics.total_costs))
    assert final.net_expectancy == replay.metrics.net_expectancy


def test_preopen_rules_complete_reservations_without_changing_the_close_candidate(
    tmp_path,
    approved_example,
):
    from sequoia_x.paper import PaperAccount, PaperConfig

    clock = Clock()
    account = PaperAccount(tmp_path / "pending.sqlite", clock=clock)
    account.start(
        PaperConfig(
            account_id="paper-only",
            study_id="ma-baseline",
            first_session=ON,
            initial_cash=100000,
            input_kind="synthetic_fixture",
            review_dates=(ON + timedelta(days=70),),
        )
    )
    plans = PlanStore(tmp_path / "plans.sqlite")
    registry, report = approved_example
    market = paper_market()
    close_market = market.model_copy(update={"next_session_rules": (), "rules_source": None})
    first = account.close(plans, registry, close_market, report=report)
    assert first.kind == "day"
    archived = plans.get(first.plan_id)
    candidates = [item for item in archived.plan.items if item.signal_id]
    assert [candidate.state for candidate in candidates] == ["candidate", "candidate"]
    on = ON + timedelta(days=1)
    clock.set(on, 9)
    checked = market.model_copy(update={"rules_as_of": clock.now})
    sent = account.submit(plans, registry, checked, report=report)
    assert sent.kind == "submission", sent
    assert [order.signal_id for order in sent.orders] == [item.signal_id for item in candidates]
    assert [order.terms.planned_quantity for order in sent.orders] == [1700, 1700]
    assert plans.get(first.plan_id) == archived


def test_changed_known_preopen_rule_alerts_without_changing_the_close_plan(
    tmp_path,
    approved_example,
):
    from sequoia_x.paper.models import PaperAlert

    account, clock, plans, registry, report, market = ready_run(tmp_path, approved_example)
    closing = account.history()[-1]
    close_plan = plans.get(closing.plan_id)
    on = closing.next_session
    clock.set(on, 9)
    for conflict in ({"limit_up": 17.7}, {"lot_size": 200}):
        conflicted = market.model_copy(
            update={
                "rules_as_of": clock.now,
                "next_session_rules": tuple(
                    rule.model_copy(update=conflict) if rule.symbol == "600002" else rule
                    for rule in market.next_session_rules
                ),
            }
        )

        rejected = account.submit(plans, registry, conflicted, report=report)
        assert isinstance(rejected, PaperAlert) and rejected.stage == "submit"
        assert plans.get(closing.plan_id) == close_plan
        assert not any(
            event.kind in ("submission_draft", "submission") for event in account.history()
        )

    accepted = account.submit(
        plans,
        registry,
        market.model_copy(update={"rules_as_of": clock.now}),
        report=report,
    )
    assert accepted.kind == "submission"
    assert plans.get(closing.plan_id) == close_plan


def test_submission_cutoff_is_verified_after_the_original_batch_is_persisted(
    tmp_path,
    approved_example,
):
    from sequoia_x.paper import PaperAccount

    account, clock, plans, registry, report, market = ready_run(tmp_path, approved_example)
    on = ON + timedelta(days=1)
    before = datetime.combine(on, time(9, 14), ZONE)
    cutoff = datetime.combine(on, time(9, 15), ZONE)
    times = iter((before, before, cutoff))
    deadline_account = PaperAccount(tmp_path / "paper.sqlite", clock=lambda: next(times))
    refused = deadline_account.submit(plans, registry, market, report=report)
    assert refused.kind == "alert" and refused.code == "late_submission"
    assert any(event.kind == "submission_draft" for event in account.history())
    assert not any(event.kind == "submission" for event in account.history())

    clock.set(on, 18)
    altered = market.model_copy(update={"rules_source": "different-after-deadline"})
    assert account.submit(plans, registry, altered, report=report).code == "late_submission"
    closing = account.close(plans, registry, following(market), report=report)
    assert closing.kind == "day" and closing.orders == ()
    assert closing.cash == Decimal("100000.00")


def test_market_calendar_cannot_insert_a_past_holding_session(tmp_path, approved_example):
    from sequoia_x.research.dataset import DatasetSnapshot

    account, clock, plans, registry, report, market = ready_run(tmp_path, approved_example)
    bought_on = ON + timedelta(days=1)
    clock.set(bought_on, 9)
    assert account.submit(plans, registry, market, report=report).kind == "submission"
    market = following(market, next_gap=3)
    clock.set(bought_on, 18)
    assert account.close(plans, registry, market, report=report).kind == "day"

    next_session = bought_on + timedelta(days=3)
    clock.set(next_session, 9)
    assert account.submit(plans, registry, market, report=report).kind == "submission"
    market = following(market)
    clock.set(next_session, 18)
    assert account.close(plans, registry, market, report=report).kind == "day"

    on = next_session + timedelta(days=1)
    clock.set(on, 9)
    assert account.submit(plans, registry, market, report=report).kind == "submission"
    observed = following(market)
    snapshot = observed.snapshot
    inserted = bought_on + timedelta(days=1)
    snapshot = DatasetSnapshot(
        manifest=snapshot.manifest,
        calendar=(*snapshot.calendar, inserted),
        bars=(
            *snapshot.bars,
            *(
                bar.model_copy(update={"date": inserted, "available_on": inserted})
                for bar in snapshot.bars
                if bar.date == bought_on
            ),
        ),
        states=(
            *snapshot.states,
            *(
                state.model_copy(update={"effective_date": inserted, "available_on": inserted})
                for state in snapshot.states
                if state.effective_date == bought_on
            ),
        ),
        actions=snapshot.actions,
    )
    clock.set(on, 18)
    inconsistent = observed.model_copy(update={"snapshot": snapshot})
    stopped = account.close(plans, registry, inconsistent, report=report)
    assert stopped.kind == "alert" and stopped.code == "changed_holding_calendar"
    assert account.close(plans, registry, observed, report=report).kind == "day"


def test_close_publication_retry_cannot_choose_alternate_observation(tmp_path, approved_example):
    import pytest

    from sequoia_x.paper import PaperAccount, PaperConfig

    class InterruptedPlanStore(PlanStore):
        def freeze(self, plan):
            super().freeze(plan)
            raise OSError("plan publication interrupted")

    clock = Clock()
    account = PaperAccount(tmp_path / "paper.sqlite", clock=clock)
    account.start(
        PaperConfig(
            account_id="paper-only",
            study_id="ma-baseline",
            first_session=ON,
            initial_cash=100000,
            input_kind="synthetic_fixture",
            review_dates=(ON + timedelta(days=70),),
        )
    )
    registry, report = approved_example
    market = paper_market()
    archive = tmp_path / "plans.sqlite"
    with pytest.raises(OSError, match="interrupted"):
        account.close(InterruptedPlanStore(archive), registry, market, report=report)
    plans = PlanStore(archive)
    (frozen,) = plans.history("ma-baseline", ON)
    assert frozen.plan.status == "ready"
    altered = account.close(plans, registry, paper_market(signal=False), report=report)
    assert altered.kind == "alert" and altered.code == "already_staged_close"
    recovered = account.close(plans, registry, market, report=report)
    assert recovered.kind == "day" and recovered.plan_id == frozen.plan_id
    assert plans.history("ma-baseline", ON) == (frozen,)


def test_missing_preopen_rule_pauses_affected_security_and_execution_coverage(
    tmp_path,
    approved_example,
):
    account, clock, plans, registry, report, market = ready_run(tmp_path, approved_example)
    on = ON + timedelta(days=1)
    clock.set(on, 9)
    market_with_gap = market.model_copy(
        update={"next_session_rules": market.next_session_rules[:1]}
    )
    sent = account.submit(plans, registry, market_with_gap, report=report)
    assert sent.kind == "submission" and sent.status == "paused"
    assert [order.terms.planned_quantity for order in sent.orders] == [1700, 0]
    assert any(
        event.kind == "alert" and event.code == "incomplete_session_rules"
        for event in account.history()
    )

    clock.set(on, 18)
    closing = account.close(plans, registry, following(market), report=report)
    assert closing.kind == "day" and closing.status == "paused"
    assert [result.status for result in closing.orders] == ["filled", "rejected"]
    report = account.report()
    assert report.verified_execution_sessions == 0 and on in report.execution_gap_sessions


@pytest.mark.parametrize("arrives_pre_open", [False, True])
def test_old_position_exits_under_its_own_contract_after_new_approval(
    tmp_path,
    approved_example,
    arrives_pre_open,
):
    from tests.test_planning import upgrade_contract

    account, clock, plans, registry, original_report, market = ready_run(
        tmp_path,
        approved_example,
    )
    upgraded_path = tmp_path / "reviewed-upgrade"
    upgraded_path.mkdir()
    for count in range(1, 61):
        on = ON + timedelta(days=count)
        clock.set(on, 9)
        assert account.submit(plans, registry, market, report=original_report).kind == "submission"
        changes = {}
        if count == 1:
            changes = {
                "600001": {"volume": 100},
                "600002": {"open": 17.6, "high": 17.6},
            }
        elif 55 <= count <= 59:
            changes["600002"] = {"close": 14.9}
        elif count == 60:
            changes["600002"] = {"close": 17.5, "high": 17.5, "volume": 8000}
        observed = following(market, changes)
        clock.set(on, 18)
        if count == 60 and not arrives_pre_open:
            registry, next_report = upgrade_contract(upgraded_path, approved_example)
        else:
            next_report = original_report
        closing = account.close(plans, registry, observed, report=next_report)
        assert closing.kind == "day"
        market = observed

    assert closing.exit_only is (not arrives_pre_open)
    assert closing.baseline.report_id == original_report.report_id
    on = ON + timedelta(days=61)
    clock.set(on, 9)
    original_close = plans.get(closing.plan_id)
    if arrives_pre_open:
        registry, next_report = upgrade_contract(upgraded_path, approved_example)
        candidate = next(
            item
            for item in original_close.plan.items
            if item.kind == "candidate" and item.signal_id
        )
        assert candidate.order.planned_quantity > 0
    booked = account.submit(plans, registry, market, report=next_report)
    assert booked.kind == "submission", booked
    assert account.submit(plans, registry, market, report=next_report) == booked
    assert len(booked.orders) == 1
    order = booked.orders[0]
    assert order.terms.side == "sell" and order.strategy_version == "ma-v1"
    actual_plan = plans.get(booked.plan_id).plan
    assert actual_plan.strategy_version == "ma-v2"
    item = next(item for item in actual_plan.items if item.item_id == order.item_id)
    assert item.report_id == original_report.report_id
    assert booked.exit_only
    assert plans.get(original_close.plan_id) == original_close
    if arrives_pre_open:
        retained = next(item for item in actual_plan.items if item.signal_id == candidate.signal_id)
        assert retained.symbol == candidate.symbol and retained.features == candidate.features
        assert retained.display_order == candidate.display_order
        assert retained.order.trigger == candidate.order.trigger
        assert retained.order.planned_quantity == 0 and retained.state == "invalidated"
        assert any("盘前" in reason for reason in retained.reasons)

    clock.set(on, 18)
    observed = following(market)
    closed = account.close(plans, registry, observed, report=next_report)
    assert closed.kind == "day" and not closed.exit_only
    assert closed.orders[0].fill.quantity == 100
    assert closed.account.positions == ()
    assert account.report().historical_reference.report_id == original_report.report_id
    clock.set(on + timedelta(days=1), 9)
    assert (
        account.submit(plans, registry, observed, report=next_report).code == "blocked_close_plan"
    )


def test_interrupted_submission_preserves_the_batch_even_before_cutoff(tmp_path, approved_example):
    import pytest

    from sequoia_x.paper import PaperAccount

    account, clock, plans, registry, report, market = ready_run(tmp_path, approved_example)
    on = ON + timedelta(days=1)
    clock.set(on, 9)
    calls = 0

    def interrupted_clock():
        nonlocal calls
        calls += 1
        if calls > 2:
            raise OSError("interrupted after draft persisted")
        return clock.now

    interrupted = PaperAccount(tmp_path / "paper.sqlite", clock=interrupted_clock)
    with pytest.raises(OSError, match="after draft"):
        interrupted.submit(plans, registry, market, report=report)
    (draft,) = [event for event in account.history() if event.kind == "submission_draft"]
    altered = market.model_copy(update={"rules_source": "replacement-before-auction"})
    assert account.submit(plans, registry, altered, report=report).code == "already_staged"
    sent = account.submit(plans, registry, market, report=report)
    assert sent.kind == "submission" and sent.plan_id == draft.submission.plan_id
    assert [order.order_id for order in sent.orders] == [
        order.order_id for order in draft.submission.orders
    ]


def test_recovery_keeps_previous_unsupported_holding_in_execution_report(
    tmp_path, approved_example
):
    account, clock, plans, registry, report, market = ready_run(tmp_path, approved_example)
    first_trade = ON + timedelta(days=1)
    clock.set(first_trade, 9)
    assert account.submit(plans, registry, market, report=report).kind == "submission"
    clock.set(first_trade, 18)
    market = following(market)
    assert account.close(plans, registry, market, report=report).kind == "day"

    gap_on = first_trade + timedelta(days=1)
    clock.set(gap_on, 9)
    assert account.submit(plans, registry, market, report=report).kind == "submission"
    market = following(market, state_changes={"600001": {"board": "UNVERIFIED"}})
    clock.set(gap_on, 18)
    affected = account.close(plans, registry, market, report=report)
    assert affected.kind == "day" and affected.status == "paused"
    assert "600001:holding:unsupported_or_unverified_board" in affected.execution_gaps

    recovered_on = gap_on + timedelta(days=1)
    clock.set(recovered_on, 18)
    observed = following(market, state_changes={"600001": {"board": "SSE_MAIN"}})
    recovered = account.close(plans, registry, observed, report=report)
    assert recovered.kind == "day" and not recovered.execution_gaps
    assert account.report().execution_gap_sessions[gap_on] == affected.execution_gaps
    assert account.report().verified_execution_sessions == 1


def test_stale_suspended_holding_pauses_execution_without_cancelling_other_orders(
    tmp_path,
    approved_example,
):
    account, clock, plans, registry, report, market = ready_run(tmp_path, approved_example)
    for count in range(1, 61):
        session = next(
            day for day in market.snapshot.calendar if day > market.snapshot.manifest.end
        )
        clock.set(session, 9)
        assert account.submit(plans, registry, market, report=report).kind == "submission"
        changes = (
            {
                "600001": {"volume": 1700},
                "600002": {"open": 15, "volume": 1700},
            }
            if count == 1
            else {}
        )
        market = following(market, changes)
        clock.set(session, 18)
        closing = account.close(plans, registry, market, report=report)
        assert closing.kind == "day", closing

    stale_on = next(day for day in market.snapshot.calendar if day > market.snapshot.manifest.end)
    clock.set(stale_on, 9)
    submission = account.submit(plans, registry, market, report=report)
    assert submission.kind == "submission"
    assert {(order.symbol, order.terms.side) for order in submission.orders} == {
        ("600001", "sell"),
        ("600002", "sell"),
    }
    verified_before_stale = account.report().verified_execution_sessions

    observed = following(
        market,
        {"600002": {"volume": 1700}},
        state_changes={"600001": {"suspended": True}},
    )
    clock.set(stale_on, 18)
    closing = account.close(plans, registry, observed, report=report)
    assert closing.kind == "day" and closing.status == "paused"
    stale_lot = next(lot for lot in closing.lots if lot.symbol == "600001" and lot.quantity)
    assert stale_lot.valuation_status == "stale"
    assert any(
        event.kind == "alert" and event.stage == "close" and event.session == stale_on
        for event in account.history()
    )
    assert any(
        result.order.symbol == "600002" and result.status == "filled"
        for result in closing.orders
    )

    diagnostic = account.report()
    assert diagnostic.verified_execution_sessions == verified_before_stale
    assert stale_on in diagnostic.paused_sessions
    assert diagnostic.latest_alert is not None
    assert diagnostic.latest_alert.session == stale_on
    assert any("valuation=stale" in reason for reason in diagnostic.latest_alert.reasons)


@pytest.mark.parametrize("conflict_option", ["--plan-store", "--registry"])
def test_cli_rejects_shared_new_store_paths_before_creating_databases(
    tmp_path, conflict_option
):
    import subprocess
    import sys

    shared = tmp_path / "shared.sqlite"
    other = tmp_path / "other.sqlite"
    command = [
        sys.executable,
        "-m",
        "sequoia_x.paper",
        "--paper-store",
        str(shared),
        "close",
        "--plan-store",
        str(shared if conflict_option == "--plan-store" else other),
        "--registry",
        str(shared if conflict_option == "--registry" else other),
    ]
    result = subprocess.run(command, capture_output=True, text=True)
    assert result.returncode == 1
    assert not shared.exists()
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("command_name", ["init", "history"])
def test_cli_rejects_existing_non_paper_database_without_changing_its_tables(
    tmp_path, command_name
):
    import sqlite3
    import subprocess
    import sys

    from sequoia_x.paper import PaperConfig

    path = tmp_path / "external.sqlite"
    with sqlite3.connect(path) as connection:
        connection.execute("CREATE TABLE external_data (value TEXT NOT NULL)")
        connection.execute("INSERT INTO external_data VALUES ('preserve me')")
    with sqlite3.connect(path) as connection:
        before = connection.execute(
            "SELECT type, name, sql FROM sqlite_master ORDER BY type, name"
        ).fetchall()

    command = [sys.executable, "-m", "sequoia_x.paper", "--paper-store", str(path)]
    if command_name == "init":
        today = datetime.now(ZONE).date()
        config = PaperConfig(
            account_id="cli-paper",
            study_id="ma-baseline",
            first_session=today,
            initial_cash=100000,
            review_dates=(today + timedelta(days=90),),
        )
        config_path = tmp_path / "config.json"
        config_path.write_text(config.model_dump_json(), encoding="utf8")
        command.extend(["init", str(config_path)])
    else:
        command.append("history")
    result = subprocess.run(command, capture_output=True, text=True)
    assert result.returncode == 1
    with sqlite3.connect(path) as connection:
        after = connection.execute(
            "SELECT type, name, sql FROM sqlite_master ORDER BY type, name"
        ).fetchall()
        assert connection.execute("SELECT value FROM external_data").fetchall() == [
            ("preserve me",)
        ]
    assert after == before


def test_legacy_single_table_journal_migrates_and_detects_a_lost_tail(tmp_path):
    import sqlite3
    from hashlib import sha256

    from sequoia_x.paper import PaperAccount, PaperConfig
    from sequoia_x.paper.models import PaperAlert, PaperStarted

    path = tmp_path / "legacy-paper.sqlite"
    today = datetime.now(ZONE).date()
    config = PaperConfig(
        account_id="legacy-paper",
        study_id="ma-baseline",
        first_session=today,
        initial_cash=100000,
        review_dates=(today + timedelta(days=90),),
    )
    started = PaperStarted(recorded_at=datetime.combine(today, time(8), ZONE), config=config)
    alert = PaperAlert(
        recorded_at=datetime.combine(today, time(9), ZONE),
        session=today,
        stage="submit",
        code="legacy_event",
        reasons=("保留旧事件",),
    )
    with sqlite3.connect(path) as connection:
        connection.execute(
            "CREATE TABLE paper_events ("
            "sequence INTEGER PRIMARY KEY, payload TEXT NOT NULL, digest TEXT NOT NULL UNIQUE)"
        )
        previous = ""
        rows = []
        for sequence, event in enumerate((started, alert), start=1):
            payload = event.model_dump_json()
            digest = sha256((previous + payload).encode()).hexdigest()
            rows.append((sequence, payload, digest))
            previous = digest
        connection.executemany(
            "INSERT INTO paper_events (sequence, payload, digest) VALUES (?, ?, ?)",
            rows,
        )

    account = PaperAccount(path)
    assert account.history() == (started, alert)
    with sqlite3.connect(path) as connection:
        connection.execute("DELETE FROM paper_events WHERE sequence = 2")
    with pytest.raises(ValueError, match="完整性"):
        account.history()
