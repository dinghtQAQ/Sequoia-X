"""公开 FLAG 反弹入口的受控数据，日期用于核对启用边界。"""

import json
import subprocess
import sys
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from pathlib import Path

import pytest

import sequoia_x.paper.account as paper_account_module
from sequoia_x.paper import PaperAccount, PaperConfig
from sequoia_x.paper.models import PaperAlert, PaperDay, PaperSubmission
from sequoia_x.planning.daily import generate_plan
from sequoia_x.planning.models import MarketSnapshot, PlanRequest
from sequoia_x.planning.operator_selection import (
    FLAG_REBOUND_CANDIDATE_SELECTION_DATE,
    FLAG_REBOUND_CANDIDATE_VERSION,
    FLAG_REBOUND_CLOSE_CANDIDATE,
    FLAG_REBOUND_CLOSE_V2,
)
from sequoia_x.planning.reporting import render_plan
from sequoia_x.planning.store import PlanStore
from sequoia_x.research.dataset import (
    CorporateAction,
    DailyBar,
    DatasetManifest,
    DatasetSnapshot,
    SecurityState,
)
from sequoia_x.research.flag import replay_flag_signals
from sequoia_x.research.registry import ResearchRegistry
from tests.test_paper import Clock
from tests.test_planning import ZONE, account_for

START = date(2026, 12, 1)
STUDY = "flag-rebound"
UNIVERSE = (
    "frozen-cache-SSE_MAIN:c653f220de5b8f8008a40dc65bd5be84cb9f8b8e03ec014d26f33eafe2baec5b"
)
SYMBOL = "600001"
CALENDAR = tuple(
    day
    for offset in range(-77, 100)
    if (day := START + timedelta(days=offset)).weekday() < 5
)
SIGNAL = CALENDAR.index(START)
ROOT = Path(__file__).parents[1]


def market_for(index: int, **bar_changes) -> MarketSnapshot:
    on = CALENDAR[index]
    calendar = CALENDAR[:index + 2]
    states = tuple(
        SecurityState(
            symbol=SYMBOL, effective_date=day, available_on=min(day, on),
            listed=True, suspended=False, is_st=False, board="SSE_MAIN",
            limit_rule="bounded", limit_up=20, limit_down=9,
        )
        for day in calendar
    )
    bars = []
    for i, day in enumerate(calendar[:-1]):
        low = 10 if i < SIGNAL - 30 else 17.5
        values = {
            "open": low + 0.01, "high": low + 1, "low": low, "close": low + 0.01,
            "volume": 100 if i == SIGNAL else 10000,
        }
        if i == index:
            values.update(bar_changes)
        bars.append(DailyBar(symbol=SYMBOL, date=day, available_on=day, **values))
    return MarketSnapshot(
        snapshot=DatasetSnapshot(
            manifest=DatasetManifest(
                source="controlled", source_version="fixture-v1", universe_id=UNIVERSE,
                symbols=(SYMBOL,), start=calendar[0], end=on, as_of=on,
                evidence_kind="observed", universe_complete=True, states_complete=True,
                actions_complete=True, calendar_complete=True,
            ),
            calendar=calendar,
            bars=tuple(bars),
            states=states[:-1],
        ),
        as_of=datetime.combine(on, time(18), ZONE),
        sync_failures=(),
        next_session_rules=states[-1:],
        rules_source="controlled-rules",
    )


def advance(market: MarketSnapshot, **bar_changes) -> MarketSnapshot:
    index = CALENDAR.index(market.snapshot.manifest.end) + 1
    following = market_for(index, **bar_changes)
    return following.model_copy(
        update={
            "snapshot": following.snapshot.model_copy(
                update={"bars": (*market.snapshot.bars, following.snapshot.bars[-1])}
            )
        }
    )


def daily_plan(market: MarketSnapshot, **kwargs):
    return generate_plan(
        None,
        PlanRequest(study_id=STUDY, signal_date=market.as_of.date(), data_cutoff=market.as_of),
        market=market,
        account=account_for(as_of=market.as_of),
        **kwargs,
    )


def test_flag_waits_without_reserving_cash_or_creating_an_order(tmp_path):
    market = market_for(SIGNAL)
    request = PlanRequest(study_id=STUDY, signal_date=START, data_cutoff=market.as_of)
    registry = ResearchRegistry(tmp_path / "research.sqlite")
    plan = generate_plan(
        registry, request, market=market, account=account_for(as_of=market.as_of)
    )

    assert plan.status == "ready"
    assert plan.strategy_version == "flag-rebound-close-v1"
    assert plan.evidence_kind == "operator_selected"
    assert plan.report_id is None and plan.research_fingerprint is None
    assert plan.operator_reference is not None
    assert plan.operator_reference.source_issue == "https://github.com/dinghtQAQ/Sequoia-X/issues/18"
    assert plan.operator_reference.effective_from == START
    (signal,) = replay_flag_signals(market.snapshot, through=START).signals
    (candidate,) = plan.items
    assert candidate.signal_id == signal.signal_id
    assert candidate.signal_date == START
    assert candidate.entry_observation is not None
    assert candidate.entry_observation.status == "waiting"
    assert candidate.order is None
    assert not registry.decisions(STUDY)


def test_cli_explicitly_freezes_the_candidate_combination(tmp_path):
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "sequoia_x.planning",
            "generate",
            "--study-id",
            STUDY,
            "--date",
            FLAG_REBOUND_CANDIDATE_SELECTION_DATE.isoformat(),
            "--cutoff",
            f"{FLAG_REBOUND_CANDIDATE_SELECTION_DATE.isoformat()}T18:00:00+08:00",
            "--operator-version",
            FLAG_REBOUND_CANDIDATE_VERSION,
            "--store",
            str(tmp_path / "plans.sqlite"),
            "--json",
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    plan = json.loads(result.stdout)["plan"]
    assert plan["request"]["operator_version"] == FLAG_REBOUND_CANDIDATE_VERSION
    assert plan["request"]["target_matching"] == "day_strict"
    assert plan["operator_reference"] == FLAG_REBOUND_CLOSE_CANDIDATE.model_dump(mode="json")


def test_explicit_old_version_keeps_the_callers_target_matching():
    market = market_for(SIGNAL + 4)
    plan = generate_plan(
        None,
        PlanRequest(
            study_id=STUDY,
            signal_date=market.as_of.date(),
            data_cutoff=market.as_of,
            target_matching="day_strict",
            operator_version=FLAG_REBOUND_CLOSE_V2.strategy_version,
        ),
        market=market,
        account=account_for(as_of=market.as_of),
    )

    assert plan.request.target_matching == "day_strict"
    assert plan.operator_reference == FLAG_REBOUND_CLOSE_V2


def test_paper_config_explicitly_selects_the_candidate_and_old_payload_stays_old(tmp_path):
    first = FLAG_REBOUND_CANDIDATE_SELECTION_DATE
    clock = Clock(first)
    account = PaperAccount(tmp_path / "paper.sqlite", clock=clock)
    config = PaperConfig(
        account_id="flag-candidate",
        study_id=STUDY,
        first_session=first,
        initial_cash=Decimal("100000.00"),
        input_kind="synthetic_fixture",
        review_dates=(first + timedelta(days=29),),
        operator_version=FLAG_REBOUND_CANDIDATE_VERSION,
    )

    started = account.start(config)

    assert started.operator_reference == FLAG_REBOUND_CLOSE_CANDIDATE
    assert started.config.operator_version == FLAG_REBOUND_CANDIDATE_VERSION
    assert started.operator_reference.opening_fill_basis == "open_known"
    legacy = PaperConfig(
        account_id="flag-old",
        study_id=STUDY,
        first_session=START,
        initial_cash=Decimal("100000.00"),
        input_kind="synthetic_fixture",
        review_dates=(START + timedelta(days=29),),
    )
    assert "operator_version" not in legacy.model_dump()
    assert "opening_fill_basis" not in legacy.model_dump()


@pytest.mark.parametrize(
    ("operator_version", "expected_basis"),
    [
        (None, "daily_range"),
        (FLAG_REBOUND_CANDIDATE_VERSION, "open_known"),
    ],
)
def test_paper_passes_the_frozen_opening_fill_basis_to_settlement(
    tmp_path,
    monkeypatch,
    operator_version,
    expected_basis,
):
    first = (
        FLAG_REBOUND_CANDIDATE_SELECTION_DATE
        if operator_version
        else START
    )
    account = PaperAccount(tmp_path / "paper.sqlite", clock=Clock(first))
    account.start(
        PaperConfig(
            account_id="flag-fill-basis",
            study_id=STUDY,
            first_session=first,
            initial_cash=Decimal("100000.00"),
            input_kind="synthetic_fixture",
            review_dates=(first + timedelta(days=29),),
            operator_version=operator_version,
        )
    )
    seen = {}

    class SettlementProbe(Exception):
        pass

    def probe(*args, **kwargs):
        seen["opening_fill_basis"] = kwargs["opening_fill_basis"]
        raise SettlementProbe

    monkeypatch.setattr(paper_account_module, "settle", probe)
    market = market_for(CALENDAR.index(first))
    with pytest.raises(SettlementProbe):
        account.close(PlanStore(tmp_path / "plans.sqlite"), None, market)

    assert seen["opening_fill_basis"] == expected_basis


def paper_run(tmp_path, *, first_index=SIGNAL, **config):
    first = CALENDAR[first_index]
    clock = Clock(first)
    account = PaperAccount(tmp_path / "paper.sqlite", clock=clock)
    account.start(
        PaperConfig(
            **config,
            account_id="flag-operator",
            study_id=STUDY,
            first_session=first,
            initial_cash=Decimal("100000.00"),
            input_kind="synthetic_fixture",
            review_dates=(first + timedelta(days=29),),
        )
    )
    return account, clock, PlanStore(tmp_path / "plans.sqlite")


def test_paper_uses_operator_reference_and_ignores_pre_account_signals(tmp_path):
    account, clock, plans = paper_run(tmp_path, first_index=SIGNAL + 1)
    initial = account.report()
    assert initial.operator_reference is not None
    assert initial.historical_reference is None and initial.deviation is None
    market = market_for(SIGNAL + 1, close=18.023)
    closing = account.close(plans, None, market)
    assert isinstance(closing, PaperDay), closing
    assert closing.status == "reconciled", closing.reasons
    assert closing.baseline is None
    assert closing.operator_reference is not None
    assert closing.plan_id is not None
    plan = plans.get(closing.plan_id).plan
    assert plan.operator_reference == closing.operator_reference
    assert all(item.signal_id is None for item in plan.items)

    clock.set(CALENDAR[SIGNAL + 2], 9)
    submission = account.submit(plans, None, market)
    assert isinstance(submission, PaperSubmission), submission
    assert submission.orders == ()
    assert submission.operator_reference_id == closing.operator_reference.strategy_fingerprint
    assert submission.baseline_report_id is None
    result = account.report()
    assert result.operator_reference == closing.operator_reference
    assert result.historical_reference is None and result.deviation is None


def test_flag_entry_expires_after_three_market_sessions_and_has_a_launch_date():
    before = daily_plan(market_for(SIGNAL - 1, volume=100))
    assert before.strategy_version is None and before.status == "no_approved_strategy"

    plan = daily_plan(market_for(SIGNAL + 3))
    (candidate,) = plan.items
    assert candidate.entry_observation is not None
    assert candidate.entry_observation.status == "cancelled"
    assert candidate.entry_observation.reason == "entry_rule_no_trigger"
    assert candidate.entry_observation.resolved_on == CALENDAR[SIGNAL + 3]
    assert candidate.order is None

    later = daily_plan(market_for(SIGNAL + 4, close=18.02))
    assert later.status == "no_candidates"


@pytest.mark.parametrize("input_gap", ["late_bar", "missing_bar", "late_state", "ex_date"])
def test_bad_observation_does_not_make_a_later_close_eligible(input_gap):
    market = market_for(SIGNAL + 2, close=18.02)
    missing_on = CALENDAR[SIGNAL + 1]
    update = {}
    if input_gap == "late_bar":
        update["bars"] = tuple(
            row.model_copy(update={"available_on": market.as_of.date()})
            if row.date == missing_on else row
            for row in market.snapshot.bars
        )
    elif input_gap == "missing_bar":
        update["bars"] = tuple(row for row in market.snapshot.bars if row.date != missing_on)
    elif input_gap == "late_state":
        update["states"] = tuple(
            state.model_copy(update={"available_on": market.as_of.date()})
            if state.effective_date == missing_on else state
            for state in market.snapshot.states
        )
    else:
        update["actions"] = (
            CorporateAction(symbol=SYMBOL, ex_date=missing_on, available_on=START),
        )
    snapshot = market.snapshot.model_copy(update=update)
    plan = daily_plan(market.model_copy(update={"snapshot": snapshot}))
    if input_gap == "ex_date":
        observation = plan.items[0].entry_observation
        assert observation is not None and observation.reason == "entry_rule_ex_date"
    else:
        assert plan.status == "data_unavailable"
    assert all(item.order is None for item in plan.items)


def test_two_signals_for_same_security_keep_original_ids_on_common_trigger():
    waiting = market_for(SIGNAL + 1, volume=100)
    (first, second) = replay_flag_signals(waiting.snapshot).signals
    confirming = advance(waiting, close=18.023)
    plan = daily_plan(confirming)
    assert [item.signal_id for item in plan.items] == sorted((first.signal_id, second.signal_id))
    assert {item.signal_date for item in plan.items} == {START, CALENDAR[SIGNAL + 1]}
    assert {
        item.entry_observation.resolved_on if item.entry_observation else None
        for item in plan.items
    } == {CALENDAR[SIGNAL + 2]}
    first_in_order, second_in_order = plan.items
    assert first_in_order.order is not None
    assert first_in_order.order.strategy_buy_limit == 18.02
    assert first_in_order.order.planned_quantity == 1100
    assert first_in_order.order.submission_reserved_cash == 19828.15
    assert second_in_order.order is None
    assert second_in_order.reasons == ("已有待触发订单，忽略重复信号",)


def test_daily_text_shows_distinct_cap_and_effective_limit(tmp_path):
    confirming = market_for(SIGNAL + 1, close=18.023)
    (rule,) = confirming.next_session_rules
    lower_exchange_cap = confirming.model_copy(
        update={"next_session_rules": (rule.model_copy(update={"limit_up": 18.0}),)}
    )
    plan = daily_plan(lower_exchange_cap)
    report = render_plan(PlanStore(tmp_path / "store.sqlite").freeze(plan))
    assert "首次反弹确认" in report
    assert "策略买入上限：18.02 元" in report
    assert "有效报单价：18.00 元 | 申报：11 手" in report
    assert f"申报日：{CALENDAR[SIGNAL + 2]}" in report


def test_next_session_ex_date_ends_the_buy_opportunity():
    confirming = market_for(SIGNAL + 1, close=18.023)
    action = CorporateAction(
        symbol=SYMBOL, ex_date=CALENDAR[SIGNAL + 2], available_on=confirming.as_of.date()
    )
    snapshot = confirming.snapshot.model_copy(update={"actions": (action,)})
    plan = daily_plan(confirming.model_copy(update={"snapshot": snapshot}))
    (item,) = plan.items
    assert item.state == "invalidated"
    assert item.order is not None and item.order.planned_quantity == 0
    assert item.order.strategy_buy_limit == 18.02
    assert item.reasons == ("申报日有已知除权除息，关闭本次买入机会",)


def test_flag_position_exits_after_60_sessions_from_fill():
    order_index = SIGNAL + 2
    market = market_for(order_index + 59)
    marked = account_for(
        as_of=market.as_of,
        available_cash=98000,
        positions=(
            dict(
                position_id="open-rebound-lot",
                symbol=SYMBOL,
                strategy_version="flag-rebound-close-v1",
                signal_id="original-flag",
                signal_date=START,
                acquired_on=CALENDAR[order_index],
                quantity=100,
                available_quantity=100,
            ),
        ),
    )
    plan = generate_plan(
        None,
        PlanRequest(study_id=STUDY, signal_date=market.as_of.date(), data_cutoff=market.as_of),
        market=market, account=marked,
    )
    position = next(item for item in plan.items if item.kind == "position")
    assert position.signal_date == START and position.holding_sessions == 60
    assert position.state == "pending_exit"
    assert position.order is not None and position.order.side == "sell"
    assert position.order.session == CALENDAR[order_index + 60]
    assert position.order.planned_quantity == 100


@pytest.mark.parametrize(
    ("case", "fill_reason"),
    [
        ("open_above_limit", "open_above_buy_limit"),
        ("limit_up", "open_at_limit_up"),
        ("missing_quote", "not_tradable"),
    ],
)
def test_paper_capped_day_order_releases_cash_without_retry(tmp_path, case, fill_reason):
    account, clock, plans = paper_run(tmp_path)
    first = market_for(SIGNAL)
    day = account.close(plans, None, first)
    assert isinstance(day, PaperDay)
    signal, = replay_flag_signals(first.snapshot).signals
    confirm_date, order_date, after = CALENDAR[SIGNAL + 1:SIGNAL + 4]

    clock.set(confirm_date, 9)
    observation_batch = account.submit(plans, None, first)
    assert isinstance(observation_batch, PaperSubmission) and observation_batch.orders == ()
    clock.set(confirm_date, 18)
    confirming = advance(first, close=18.023)
    no_rules = confirming.model_copy(update={"next_session_rules": (), "rules_source": None})
    confirmed = account.close(plans, None, no_rules)
    assert isinstance(confirmed, PaperDay)
    assert confirmed.plan_id is not None
    frozen = plans.get(confirmed.plan_id)
    (item,) = frozen.plan.items
    assert item.signal_id == signal.signal_id and item.signal_date == START
    assert item.order is not None
    assert item.order.strategy_buy_limit == 18.02
    assert item.order.session == order_date and item.order.planned_quantity == 0

    clock.set(order_date, 9)
    altered = advance(first, close=18.123)
    rejected = account.submit(plans, None, altered)
    assert isinstance(rejected, PaperAlert) and rejected.code == "changed_signal_input"
    submitted = account.submit(plans, None, confirming)
    assert isinstance(submitted, PaperSubmission), submitted
    (order,) = submitted.orders
    assert order.signal_id == signal.signal_id and order.terms.limit_price == 18.02
    assert order.terms.strategy_buy_limit == 18.02
    assert order.terms.session == order.terms.valid_until == order_date
    assert order.terms.planned_quantity == 1100
    assert plans.get(submitted.close_plan_id) == frozen
    assert frozen.plan.operator_reference is not None
    assert submitted.operator_reference_id == frozen.plan.operator_reference.strategy_fingerprint

    if case == "open_above_limit":
        executed = advance(confirming, open=18.21, close=18.1)
    elif case == "limit_up":
        executed = advance(confirming, open=20, high=20, close=20)
    else:
        nominal = advance(confirming)
        snapshot = nominal.snapshot
        executed = nominal.model_copy(
            update={
                "snapshot": snapshot.model_copy(
                    update={
                        "bars": snapshot.bars[:-1],
                        "states": (
                            *snapshot.states[:-1],
                            snapshot.states[-1].model_copy(update={"suspended": True}),
                        ),
                    }
                )
            }
        )
    clock.set(order_date, 18)
    if case == "missing_quote":
        missing = account.close(plans, None, None)
        assert isinstance(missing, PaperAlert) and missing.code == "observation_unavailable"
        snapshot = executed.snapshot
        unverified_state = snapshot.states[-1].model_copy(update={"suspended": False})
        unknown = executed.model_copy(
            update={
                "snapshot": snapshot.model_copy(
                    update={"states": (*snapshot.states[:-1], unverified_state)}
                )
            }
        )
        missing = account.close(plans, None, unknown)
        assert isinstance(missing, PaperAlert) and missing.code == "invalid_observation"
    outcome = account.close(plans, None, executed)
    assert isinstance(outcome, PaperDay), outcome
    (attempt,) = outcome.orders
    assert attempt.status == "unfilled"
    assert attempt.fill is not None and attempt.fill.reason == fill_reason
    assert attempt.released_cash == Decimal("19828.15")
    assert outcome.cash == Decimal("100000.00") and not outcome.lots

    clock.set(after, 9)
    next_batch = account.submit(plans, None, executed)
    assert isinstance(next_batch, PaperSubmission) and next_batch.orders == ()
    history = PaperAccount(tmp_path / "paper.sqlite", clock=clock).history()
    assert submitted in history and outcome in history


def test_main_flag_rebound_does_not_require_a_research_registry(tmp_path):
    root = Path(__file__).resolve().parents[1]
    market = market_for(SIGNAL)
    snapshot_path = tmp_path / "market.json"
    snapshot_path.write_text(market.model_dump_json(), encoding="utf8")
    account_path = tmp_path / "account.json"
    account_path.write_text(account_for(as_of=market.as_of).model_dump_json(), encoding="utf8")
    registry_path = tmp_path / "unused.sqlite"
    result = subprocess.run(
        [
            sys.executable, str(root / "main.py"), "--study-id", STUDY,
            "--date", START.isoformat(), "--market", str(snapshot_path),
            "--account", str(account_path), "--store", str(tmp_path / "daily.sqlite"),
            "--registry", str(registry_path), "--json",
        ],
        cwd=tmp_path,
        check=True,
        capture_output=True,
        text=True,
    )
    assert not registry_path.exists()
    assert json.loads(result.stdout)["plan"]["evidence_kind"] == "operator_selected"
