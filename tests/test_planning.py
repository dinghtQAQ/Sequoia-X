"""公开计划边界的受控样例；observed 标签用于分支测试，绝非真实收益证据。"""

import json
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from sequoia_x.planning.daily import generate_plan
from sequoia_x.planning.models import AccountSnapshot, MarketSnapshot, PlanRequest
from sequoia_x.research.dataset import CorporateAction, DatasetSnapshot
from sequoia_x.research.registry import ResearchRegistry

ZONE = ZoneInfo("Asia/Shanghai")
ON = date(2031, 1, 6)


def request_for(on=ON, **changes):
    return PlanRequest(
        study_id="ma-baseline",
        signal_date=on,
        data_cutoff=datetime.combine(on, datetime.min.time(), ZONE).replace(hour=18),
        **changes,
    )


def freeze_registry_clock(monkeypatch, finished_at):
    class ControlledDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return finished_at.astimezone(tz) if tz else finished_at.replace(tzinfo=None)

    monkeypatch.setattr("sequoia_x.research.registry.datetime", ControlledDateTime)


def market_for(*, signal=True, sessions=65, symbols=("600001", "600002"), rules=True):
    days = tuple(ON - timedelta(days=sessions - i - 1) for i in range(sessions))
    bars, states, next_rules = [], [], []
    for symbol in symbols:
        prices = [10] * (sessions - 6) + [9] * 5 + [16 if signal else 9]
        for i, (day, price) in enumerate(zip(days, prices)):
            bars.append(
                dict(
                    symbol=symbol,
                    date=day,
                    available_on=day,
                    open=price,
                    high=price,
                    low=price,
                    close=price,
                    volume=30000 if i == sessions - 1 else 10000,
                )
            )
            states.append(
                dict(
                    symbol=symbol,
                    effective_date=day,
                    available_on=day,
                    listed=True,
                    suspended=False,
                    is_st=False,
                    board="SSE_MAIN",
                    lot_size=100,
                    limit_rule="bounded",
                    limit_up=20,
                    limit_down=1,
                )
            )
        next_rules.append(
            {
                **states[-1],
                "effective_date": ON + timedelta(days=1),
                "limit_up": 17.60,
                "limit_down": 14.40,
            }
        )
    snapshot = DatasetSnapshot.model_validate(
        dict(
            manifest=dict(
                source="controlled-NOT-empirical",
                source_version="daily-fixture-v1",
                universe_id="controlled-three-symbols",
                symbols=symbols,
                start=days[0],
                end=ON,
                as_of=ON,
                evidence_kind="observed",
                universe_complete=True,
                states_complete=True,
                actions_complete=True,
                calendar_complete=True,
            ),
            calendar=(*days, ON + timedelta(days=1)),
            bars=bars,
            states=states,
        )
    )
    return MarketSnapshot(
        snapshot=snapshot,
        as_of=request_for().data_cutoff,
        sync_failures=(),
        next_session_rules=tuple(next_rules) if rules else (),
        rules_source="controlled-next-session-rules" if rules else None,
    )


def account_for(**changes):
    return AccountSnapshot.model_validate(
        {
            "account_id": "test-account",
            "source": "explicit-functional-fixture",
            "evidence_kind": "manual",
            "as_of": request_for().data_cutoff,
            "complete": True,
            "available_cash": 100000,
            "nav": 100000,
            "positions": (),
            "orders": (),
            **changes,
        }
    )


def test_missing_strategy_and_data_produce_a_visible_frozen_result(tmp_path):
    from sequoia_x.planning.store import PlanStore

    request = request_for()
    plan = generate_plan(
        ResearchRegistry(tmp_path / "research.sqlite"), request, market=None, account=None
    )
    store = PlanStore(tmp_path / "plans.sqlite")
    first = store.freeze(plan)
    assert first.plan.status == "no_approved_strategy"
    assert any("行情" in reason for reason in first.plan.reasons)
    assert any("持仓/订单" in reason for reason in first.plan.reasons)
    assert store.freeze(plan) == first
    assert store.get(first.plan_id) == first
    assert store.history(request.study_id, ON) == (first,)
    revised = store.freeze(
        plan.model_copy(
            update={
                "request": request_for(revision_reason="修订输入来源"),
            }
        )
    )
    assert revised.revision == 2 and revised.parent_id == first.plan_id
    assert store.get(first.plan_id) == first


@pytest.fixture(scope="module")
def approved_example(tmp_path_factory):
    # 复用 #14 的真实重放与统计正向链路，只运行一次，不 mock 研究模块。
    from tests.research.test_statistics import controlled_initial_report

    values = json.loads(Path("examples/research_protocol.json").read_text())
    values.update(
        study_id="ma-baseline",
        strategy_version="ma-v1",
        comparison_version="cash-control",
        final_test_status="untouched",
    )
    values["statistics"].update(
        confidence_level=0.95,
        power_target=0.8,
        family_id="ma-family-v1",
        family_members=["ma-v1", "ma-v2"],
        review_schedule="single-final",
        test_set_rule="single_final_use",
    )
    values["acceptance"].update(primary_return="portfolio_net_return")
    registry, report, _, _ = controlled_initial_report(
        tmp_path_factory.mktemp("daily-approved-controlled"),
        values,
    )
    assert report.decision.status == "adopted"
    return registry, report


def test_approved_b0_uses_neutral_order_raw_prices_and_conditional_limits(approved_example):
    registry, report = approved_example
    plan = generate_plan(
        registry, request_for(), market=market_for(), account=account_for(), report=report
    )
    assert plan.status == "ready", plan.reasons
    candidates = [item for item in plan.items if item.kind == "candidate"]
    assert [item.symbol for item in candidates] == ["600001", "600002"]
    assert [item.state for item in candidates] == ["pending_entry", "pending_entry"]
    first = candidates[0]
    assert first.raw_close == 16 and first.raw_close_date == ON
    assert first.signal_date == ON and first.strategy_version == "ma-v1"
    assert first.ranking_score is None and "中性" in first.ordering_basis
    assert first.order.minimum_price == 14.4
    assert first.order.maximum_price == first.order.limit_price == 17.6
    assert first.order.planned_quantity == 1700
    assert first.order.actual_fill_price is None
    assert first.order.valid_until == ON + timedelta(days=1)
    assert first.max_position_fraction == 0.3
    assert (
        generate_plan(
            registry, request_for(), market=market_for(), account=account_for(), report=report
        ).plan_id
        == plan.plan_id
    )


def test_close_cash_estimate_does_not_consume_unused_submission_budget(approved_example):
    registry, report = approved_example
    market = market_for(symbols=("600001", "600002", "600003"))
    market = market.model_copy(
        update={
            "next_session_rules": (
                market.next_session_rules[0].model_copy(update={"limit_up": 20.00}),
                market.next_session_rules[1].model_copy(
                    update={"limit_down": 9, "limit_up": 11.99}
                ),
                market.next_session_rules[2],
            )
        }
    )
    account = account_for(
        available_cash=30000,
        nav=66666.67,
        positions=(position_for(market, quantity=2000, held_sessions=59) | {"symbol": "600003"},),
    )
    plan = generate_plan(registry, request_for(), market=market, account=account, report=report)
    assert plan.status == "ready", plan.reasons
    a, b = (item.order for item in plan.items if item.kind == "candidate" and item.order)
    assert [a.planned_quantity, b.planned_quantity] == [900, 1000]
    assert [a.cash_budget, b.cash_budget] == [20000, 20000]
    assert [a.close_reserved_cash, b.close_reserved_cash] == [20000, 10000]
    assert [a.submission_reserved_cash, b.submission_reserved_cash] == [18001.8, 11991.2]
    assert a.actual_fill_price is b.actual_fill_price is None


def test_report_and_mock_bark_share_the_same_frozen_date_and_full_content(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from sequoia_x.core.config import Settings
    from sequoia_x.notify.bark import BarkNotifier
    from sequoia_x.planning.reporting import render_plan
    from sequoia_x.planning.store import PlanStore

    plan = generate_plan(
        ResearchRegistry(tmp_path / "registry.sqlite"), request_for(), market=None, account=None
    )
    frozen = PlanStore(tmp_path / "plans.sqlite").freeze(plan)
    sent = []

    def post(url, **kwargs):
        sent.append(json.loads(kwargs["data"]))
        return SimpleNamespace(status_code=200, json=lambda: {"code": 200})

    monkeypatch.setattr("requests.post", post)
    notifier = BarkNotifier(Settings(bark_key="mock-only", _env_file=None))
    assert notifier.send_plan(frozen)
    assert sent[0]["body"] == render_plan(frozen)
    assert "2031-01-06" in sent[0]["body"]
    assert frozen.plan_id in sent[0]["body"]
    assert "无通过策略" in sent[0]["body"]


def test_cli_and_default_daily_entry_freeze_blocked_status_without_notifications(tmp_path):
    import subprocess
    import sys

    arguments = [
        "--study-id",
        "ma-baseline",
        "--date",
        str(ON),
        "--cutoff",
        request_for().data_cutoff.isoformat(),
        "--registry",
        str(tmp_path / "registry.sqlite"),
        "--store",
        str(tmp_path / "plans.sqlite"),
        "--json",
    ]
    generated = subprocess.run(
        [sys.executable, "-m", "sequoia_x.planning", "generate", *arguments],
        check=True,
        capture_output=True,
        text=True,
    )
    first = json.loads(generated.stdout)
    daily = subprocess.run(
        [sys.executable, "main.py", *arguments], check=True, capture_output=True, text=True
    )
    assert json.loads(daily.stdout) == first
    assert first["plan"]["status"] == "no_approved_strategy"
    loaded = subprocess.run(
        [
            sys.executable,
            "-m",
            "sequoia_x.planning",
            "show",
            first["plan_id"],
            "--store",
            str(tmp_path / "plans.sqlite"),
            "--json",
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    assert json.loads(loaded.stdout) == first


def run_approved_generate(tmp_path, market_path, account_path, registry, report_path):
    import subprocess
    import sys
    from hashlib import sha256

    request = request_for()
    return subprocess.run(
        [
            sys.executable,
            "-m",
            "sequoia_x.planning",
            "generate",
            "--study-id",
            request.study_id,
            "--date",
            request.signal_date.isoformat(),
            "--cutoff",
            request.data_cutoff.isoformat(),
            "--market",
            str(market_path),
            "--account",
            str(account_path),
            "--registry",
            str(registry.path),
            "--report",
            str(report_path),
            "--report-sha256",
            sha256(report_path.read_bytes()).hexdigest(),
            "--store",
            str(tmp_path / "plans.sqlite"),
            "--json",
        ],
        check=True,
        capture_output=True,
        text=True,
    )


def test_cli_requires_explicit_sync_failures_and_accepts_an_explicit_empty_list(
    tmp_path, approved_example
):
    registry, report = approved_example
    market_values = market_for().model_dump(mode="json")
    assert market_values.pop("sync_failures") == []
    account_path = tmp_path / "account.json"
    account_path.write_text(account_for().model_dump_json(), encoding="utf8")
    report_path = tmp_path / "report.json"
    report_path.write_text(report.model_dump_json(), encoding="utf8")

    explicit_path = tmp_path / "market-explicit-empty.json"
    explicit_path.write_text(
        json.dumps({**market_values, "sync_failures": []}),
        encoding="utf8",
    )
    explicit = json.loads(
        run_approved_generate(
            tmp_path,
            explicit_path,
            account_path,
            registry,
            report_path,
        ).stdout
    )
    assert explicit["plan"]["status"] == "ready", explicit["plan"]["reasons"]

    missing_path = tmp_path / "market-missing-sync-failures.json"
    missing_path.write_text(json.dumps(market_values), encoding="utf8")
    missing = json.loads(
        run_approved_generate(
            tmp_path,
            missing_path,
            account_path,
            registry,
            report_path,
        ).stdout
    )
    assert missing["plan"]["status"] == "data_unavailable"
    assert any(
        "行情输入不可用" in reason and "sync_failures" in reason
        for reason in missing["plan"]["reasons"]
    )


@pytest.mark.parametrize(
    "case, reason",
    [
        ("sync_failure", "同步失败"),
        ("stale", "过期"),
        ("before_close", "收盘"),
        ("holiday", "交易日"),
        ("missing_bar", "缺少"),
        ("unverified_prices", "复权"),
        ("incomplete_coverage", "覆盖"),
        ("missing_account", "持仓/订单"),
        ("stale_account", "账户快照"),
        ("warmup", "预热"),
    ],
)
def test_data_failures_never_become_today_entries(approved_example, case, reason):
    registry, report = approved_example
    market, account, request = market_for(), account_for(), request_for()
    if case == "sync_failure":
        market = market.model_copy(update={"sync_failures": ("600001",)})
    elif case == "stale":
        market = market.model_copy(update={"as_of": market.as_of - timedelta(days=1)})
    elif case == "before_close":
        request = request.model_copy(update={"data_cutoff": request.data_cutoff.replace(hour=14)})
    elif case == "holiday":
        market = market.model_copy(
            update={
                "snapshot": market.snapshot.model_copy(
                    update={
                        "calendar": tuple(day for day in market.snapshot.calendar if day != ON),
                    }
                )
            }
        )
    elif case == "missing_bar":
        market = market.model_copy(
            update={
                "snapshot": market.snapshot.model_copy(
                    update={
                        "bars": tuple(
                            bar
                            for bar in market.snapshot.bars
                            if not (bar.symbol == "600001" and bar.date == ON)
                        ),
                    }
                )
            }
        )
    elif case == "unverified_prices":
        market = market.model_copy(
            update={
                "snapshot": market.snapshot.model_copy(
                    update={
                        "manifest": market.snapshot.manifest.model_copy(
                            update={
                                "indicator_price_basis": "unverified_adjusted",
                            }
                        ),
                    }
                )
            }
        )
    elif case == "incomplete_coverage":
        market = market.model_copy(
            update={
                "snapshot": market.snapshot.model_copy(
                    update={
                        "manifest": market.snapshot.manifest.model_copy(
                            update={"universe_complete": False}
                        ),
                    }
                )
            }
        )
    elif case == "missing_account":
        account = None
    elif case == "stale_account":
        account = account.model_copy(update={"as_of": account.as_of - timedelta(days=1)})
    else:
        market = market_for(sessions=20)
    plan = generate_plan(registry, request, market=market, account=account, report=report)
    assert plan.status == "data_unavailable", plan.reasons
    assert any(reason in value for value in plan.reasons)
    assert all(item.order is None for item in plan.items)
    assert not any(item.state == "pending_entry" for item in plan.items)
    if case == "sync_failure":
        assert next(item for item in plan.items if item.symbol == "600001").signal_id is None
    elif case in ("stale", "before_close", "holiday", "unverified_prices", "missing_bar"):
        assert all(item.signal_id is None for item in plan.items if item.symbol == "600001")


def test_no_candidates_and_suspension_are_distinct_from_data_failure(approved_example):
    registry, report = approved_example
    market = market_for(signal=False)
    plan = generate_plan(
        registry, request_for(), market=market, account=account_for(), report=report
    )
    assert plan.status == "no_candidates"
    assert len(plan.items) == 2 and all(item.reasons for item in plan.items)
    suspended = market.model_dump(mode="json")
    for bar in suspended["snapshot"]["bars"]:
        if bar["date"] == str(ON):
            bar["status"], bar["volume"] = "suspended", 0
    for state in suspended["snapshot"]["states"]:
        if state["effective_date"] == str(ON):
            state["suspended"] = True
    plan = generate_plan(
        registry,
        request_for(),
        market=MarketSnapshot.model_validate(suspended),
        account=account_for(),
        report=report,
    )
    assert plan.status == "no_candidates"
    assert all(item.signal_id is None and item.order is None for item in plan.items)
    assert all("停牌" in item.reasons[0] for item in plan.items)


@pytest.mark.parametrize(
    "change",
    [
        "failed",
        "exploratory",
        "fingerprint",
        "other_family",
        "parameters",
        "b0_version",
    ],
)
def test_unverified_reports_cannot_enable_a_plan(approved_example, change):
    registry, report = approved_example
    values = report.model_dump(mode="json")
    if change in ("failed", "exploratory"):
        values["decision"]["status"] = "not_adopted" if change == "failed" else "exploratory"
    elif change == "fingerprint":
        values["implementation_fingerprint"] = "modified-implementation"
    elif change == "other_family":
        values["strategy_family"] = "flag"
    elif change == "b0_version":
        values["b0_version"] = "tampered-version"
    else:
        values["frozen_parameters_json"] = "{}"
    plan = generate_plan(
        registry,
        request_for(),
        market=market_for(),
        account=account_for(),
        report=type(report).model_validate(values),
    )
    assert plan.status == "no_approved_strategy"
    assert all(item.order is None for item in plan.items)


def test_next_session_rules_must_be_known_before_cutoff(approved_example):
    registry, report = approved_example
    market = market_for(rules=False)
    plan = generate_plan(
        registry, request_for(), market=market, account=account_for(), report=report
    )
    assert all(item.state == "candidate" for item in plan.items)
    assert all(
        item.order.limit_price is None and item.order.planned_quantity == 0 for item in plan.items
    )
    market = market_for()
    market = market.model_copy(
        update={
            "next_session_rules": tuple(
                rule.model_copy(update={"available_on": ON + timedelta(days=1)})
                for rule in market.next_session_rules
            )
        }
    )
    plan = generate_plan(
        registry, request_for(), market=market, account=account_for(), report=report
    )
    assert all(item.order.limit_price is None for item in plan.items)


def test_next_session_rules_and_current_cash_resolve_the_frozen_candidates(
    tmp_path, approved_example
):
    from sequoia_x.planning.store import PlanStore

    registry, report = approved_example
    market = market_for()
    b_rule = market.next_session_rules[1]
    close_market = market.model_copy(update={"next_session_rules": (b_rule,)})
    closing_account = account_for(available_cash=40000)
    close = generate_plan(
        registry, request_for(), market=close_market, account=closing_account, report=report
    )
    assert [item.state for item in close.items] == ["candidate", "candidate"]
    assert [item.order.planned_quantity for item in close.items] == [0, 0]
    assert "前序候选" in close.items[1].reasons[0]
    store = PlanStore(tmp_path / "plans.sqlite")
    first = store.freeze(close)

    session = b_rule.effective_date
    cutoff = datetime.combine(session, datetime.min.time(), ZONE).replace(hour=9)
    request = request_for().model_copy(update={"data_cutoff": cutoff})
    rules = (
        market.next_session_rules[0].model_copy(update={"is_st": True, "available_on": session}),
        b_rule,
    )
    open_market = market.model_copy(update={"rules_as_of": cutoff, "next_session_rules": rules})
    current_account = account_for(as_of=cutoff, available_cash=9000)
    revised = generate_plan(
        registry,
        request,
        market=open_market,
        account=closing_account,
        submission_account=current_account,
        report=report,
    )
    assert revised.status == "ready", revised.reasons
    a, b = revised.items
    assert a.state == "invalidated" and a.order.planned_quantity == 0
    assert b.state == "pending_entry" and b.order.planned_quantity == 500
    assert b.order.cash_budget == 30000 and b.order.close_reserved_cash == 10000
    assert b.order.submission_reserved_cash == 8801
    second = store.freeze(revised)
    assert second.parent_id == first.plan_id and revised.request.signal_date == ON
    assert store.get(first.plan_id) == first and store.get(second.plan_id) == second

    late = request.model_copy(update={"data_cutoff": cutoff.replace(minute=15)})
    rejected = generate_plan(
        registry,
        late,
        market=open_market,
        account=closing_account,
        submission_account=current_account,
        report=report,
    )
    assert rejected.status == "data_unavailable"
    assert all(item.order is None for item in rejected.items)


@pytest.mark.parametrize("is_st", [False, True])
def test_unaffected_candidate_does_not_wait_for_earlier_rules(approved_example, is_st):
    registry, report = approved_example
    market = market_for()
    known_rule = market.next_session_rules[1].model_copy(update={"is_st": is_st})
    market = market.model_copy(update={"next_session_rules": (known_rule,)})
    plan = generate_plan(
        registry, request_for(), market=market, account=account_for(), report=report
    )
    first, second = plan.items
    assert first.state == "candidate"
    if is_st:
        assert second.state == "invalidated" and second.order.planned_quantity == 0
        assert "风险警示" in second.reasons[0]
    else:
        assert second.state == "pending_entry" and second.order.planned_quantity == 1700


@pytest.mark.parametrize("st_index", [0, 1])
def test_guaranteed_cash_release_can_resolve_candidate_after_unknown_rules(
    approved_example, st_index
):
    registry, report = approved_example
    market = market_for(symbols=("600001", "600002", "600003"))
    st_rule = market.next_session_rules[st_index].model_copy(update={"is_st": True})
    market = market.model_copy(
        update={"next_session_rules": (st_rule, market.next_session_rules[2])}
    )
    account = account_for(available_cash=75000)
    plan = generate_plan(registry, request_for(), market=market, account=account, report=report)
    assert plan.items[st_index].state == "invalidated"
    assert plan.items[1 - st_index].state == "candidate"
    third = plan.items[2]
    assert third.order.close_reserved_cash == 15000
    assert third.state == "pending_entry" and third.order.planned_quantity == 1700


@pytest.mark.parametrize("known_at_close", [False, True])
def test_pre_open_split_preserves_holding_value_for_account_checks(
    approved_example, known_at_close
):
    registry, report = approved_example
    market = market_for(symbols=("600001", "600003"))
    session = ON + timedelta(days=1)
    cutoff = datetime.combine(session, datetime.min.time(), ZONE).replace(hour=9)
    split = CorporateAction(
        symbol="600003",
        ex_date=session,
        available_on=ON if known_at_close else session,
        share_multiplier=2,
    )
    market = market.model_copy(
        update={"snapshot": market.snapshot.model_copy(update={"actions": (split,)})}
    )
    position = position_for(market, quantity=1000, held_sessions=59) | {"symbol": "600003"}
    closing = account_for(available_cash=84000, positions=(position,))
    current = account_for(
        as_of=cutoff,
        available_cash=84000,
        positions=(position | {"quantity": 2000, "available_quantity": 2000},),
    )
    request = request_for().model_copy(update={"data_cutoff": cutoff})
    if not known_at_close:
        unverified = generate_plan(
            registry,
            request,
            market=market,
            account=closing,
            submission_account=current,
            report=report,
        )
        assert unverified.status == "data_unavailable"
        assert any("除权除息记录" in reason for reason in unverified.reasons)
        market = market.model_copy(update={"rules_as_of": cutoff})
    plan = generate_plan(
        registry,
        request,
        market=market,
        account=closing,
        submission_account=current,
        report=report,
    )
    assert plan.status == "ready", plan.reasons
    entry = next(
        item for item in plan.items if item.kind == "candidate" and item.symbol == "600001"
    )
    assert entry.state == "pending_entry" and entry.order.planned_quantity == 1700


def position_for(market, *, held_sessions=60, version="ma-v1", quantity=100, **changes):
    acquired = [day for day in market.snapshot.calendar if day <= ON][-held_sessions]
    return dict(
        position_id="held-1",
        symbol="600001",
        strategy_version=version,
        signal_id="held-signal",
        signal_date=acquired - timedelta(days=1),
        acquired_on=acquired,
        quantity=quantity,
        available_quantity=quantity,
        **changes,
    )


@pytest.mark.parametrize("held, state", [(59, "holding"), (60, "pending_exit")])
def test_holding_count_and_existing_positions_do_not_create_duplicate_entries(
    approved_example, held, state
):
    registry, report = approved_example
    market = market_for()
    account = account_for(
        available_cash=90000, positions=(position_for(market, held_sessions=held),)
    )
    plan = generate_plan(registry, request_for(), market=market, account=account, report=report)
    held_item = next(item for item in plan.items if item.kind == "position")
    screened = next(
        item for item in plan.items if item.kind == "candidate" and item.symbol == "600001"
    )
    assert held_item.state == state and held_item.holding_sessions == held
    assert screened.state == "invalidated" and "重复信号" in screened.reasons[0]
    if held == 60:
        assert held_item.order.side == "sell" and held_item.order.limit_price == 14.4
        assert held_item.order.planned_quantity == 100
        assert held_item.exit_not_before == ON + timedelta(days=1)
    else:
        assert held_item.order is None


def due_positions(market):
    return (
        position_for(market, quantity=100),
        {
            **position_for(market, quantity=100),
            "position_id": "held-2",
            "signal_id": "held-signal-2",
            "symbol": "600002",
        },
    )


def rendered_plan(tmp_path, plan):
    from sequoia_x.planning.reporting import render_plan
    from sequoia_x.planning.store import PlanStore

    return render_plan(PlanStore(tmp_path / "plans.sqlite").freeze(plan))


def test_shared_sell_fee_deficit_cash_is_measured_after_known_same_batch_buy_freeze(
    tmp_path, approved_example
):
    registry, report = approved_example
    market = market_for(symbols=("600001", "600002", "600003"))
    account = account_for(
        available_cash=60000,
        nav=100000,
        positions=due_positions(market),
    )

    plan = generate_plan(registry, request_for(), market=market, account=account, report=report)

    assert plan.status == "ready", plan.reasons
    entry = next(
        item for item in plan.items if item.kind == "candidate" and item.symbol == "600003"
    )
    assert entry.state == "pending_entry"
    assert entry.order is not None
    reserved = entry.order.submission_reserved_cash
    assert reserved is not None and reserved > 0
    assert plan.shared_sell_fee_deficit_cash == pytest.approx(
        account.available_cash - reserved
    )
    for item in plan.items:
        if item.kind != "position":
            continue
        assert item.order is not None
        assert item.order.side == "sell" and item.order.cash_budget == 0

    text = rendered_plan(tmp_path, plan)
    assert text.count("本批卖出费用差额共用现金（仅扣已知本批买单）") == 1
    assert f"{plan.shared_sell_fee_deficit_cash:.2f}" in text
    assert "资金预算：不适用" not in text
    assert (
        "单笔卖出所得不足以支付费用时，差额由冻结买单后本批共用的现金按撮合顺序支付"
        in text
    )


def test_shared_sell_fee_deficit_cash_is_not_called_final_with_unresolved_buys(
    tmp_path, approved_example
):
    registry, report = approved_example
    market = market_for(symbols=("600001", "600002", "600003"))
    market = market.model_copy(update={"next_session_rules": market.next_session_rules[:2]})
    account = account_for(
        available_cash=60000,
        nav=100000,
        positions=due_positions(market),
    )

    plan = generate_plan(registry, request_for(), market=market, account=account, report=report)

    assert plan.status == "ready", plan.reasons
    entry = next(
        item for item in plan.items if item.kind == "candidate" and item.symbol == "600003"
    )
    assert entry.state == "candidate"
    text = rendered_plan(tmp_path, plan)
    assert "尚有待核实买单，金额不是最终余额" in text


def test_sell_submission_remains_possible_before_auction_fee_and_fill_are_known(
    approved_example,
):
    registry, report = approved_example
    market = market_for()
    account = account_for(
        available_cash=0,
        nav=3200,
        positions=due_positions(market),
    )

    plan = generate_plan(registry, request_for(), market=market, account=account, report=report)

    assert plan.status == "ready", plan.reasons
    assert plan.shared_sell_fee_deficit_cash == 0
    sells = []
    for item in plan.items:
        if item.kind != "position":
            continue
        assert item.order is not None
        sells.append(item.order)
    assert [order.planned_quantity for order in sells] == [100, 100]
    assert all(
        any(
            "单笔卖出所得不足以支付费用时，差额由冻结买单后本批共用的现金按撮合顺序支付"
            in reason
            for reason in order.invalidation
        )
        for order in sells
    )


def test_pending_orders_are_tracked_without_reissuing_and_expired_orders_remain_visible(
    approved_example,
):
    registry, report = approved_example
    market = market_for()
    order = dict(
        order_id="account-order",
        symbol="600001",
        strategy_version="ma-v1",
        signal_id="earlier-signal",
        signal_date=ON - timedelta(days=1),
        side="buy",
        valid_on=ON + timedelta(days=1),
        quantity=100,
        cash_budget=2000,
        status="pending",
    )
    plan = generate_plan(
        registry, request_for(), market=market, account=account_for(orders=(order,)), report=report
    )
    assert plan.items[0].kind == "order" and plan.items[0].state == "pending_entry"
    assert plan.items[0].order is None
    assert (
        next(
            item for item in plan.items if item.kind == "candidate" and item.symbol == "600001"
        ).state
        == "invalidated"
    )
    order["valid_on"] = ON
    plan = generate_plan(
        registry, request_for(), market=market, account=account_for(orders=(order,)), report=report
    )
    assert plan.items[0].state == "invalidated"
    assert "有效期已过" in plan.items[0].reasons[0]


def test_separately_approved_strategies_cannot_be_assumed_to_share_capital(approved_example):
    registry, report = approved_example
    market = market_for()
    plan = generate_plan(
        registry,
        request_for(),
        market=market,
        report=report,
        account=account_for(positions=(position_for(market, version="flag-v1"),)),
    )
    assert plan.status == "data_unavailable"
    assert any("共享资金联合策略" in reason for reason in plan.reasons)
    assert all(item.order is None for item in plan.items)


def test_plan_archive_detects_tampering(tmp_path):
    import sqlite3

    from sequoia_x.planning.store import PlanStore

    store = PlanStore(tmp_path / "plans.sqlite")
    frozen = store.freeze(
        generate_plan(
            ResearchRegistry(tmp_path / "registry.sqlite"), request_for(), market=None, account=None
        )
    )
    with sqlite3.connect(store.path) as connection:
        connection.execute("UPDATE plans SET payload = replace(payload, '日常计算', '事后改写')")
    with pytest.raises(ValueError, match="完整性"):
        store.get(frozen.plan_id)


def test_archive_reads_a_buy_plan_frozen_before_allocation_fields(tmp_path):
    import sqlite3
    from hashlib import sha256

    from sequoia_x.planning.reporting import render_plan
    from sequoia_x.planning.store import PlanStore

    payload = (Path(__file__).parent / "fixtures/daily-plan-v1.json").read_text()
    plan_id = json.loads(payload)["plan_id"]
    store = PlanStore(tmp_path / "plans.sqlite")
    with sqlite3.connect(store.path) as connection:
        connection.execute(
            "INSERT INTO plans (plan_id, payload, digest) VALUES (?, ?, ?)",
            (plan_id, payload, sha256(payload.encode()).hexdigest()),
        )
    frozen = store.get(plan_id)
    assert frozen.plan.plan_id == plan_id
    assert frozen.plan.items[0].order.planned_quantity == 900
    assert frozen.plan.shared_sell_fee_deficit_cash is None
    assert "资金预算：10000.00" in render_plan(frozen)
    assert "收盘预留" not in render_plan(frozen)


def upgrade_contract(
    tmp_path,
    approved_example,
    *,
    independent=False,
    failure_reason=None,
):
    """手工扩展登记契约只验证版本切换，绝非第二份真实收益确认。"""
    from shutil import copyfile

    from sequoia_x.research.experiments import EvaluationEvidence
    from sequoia_x.research.protocol import ResearchProtocol

    original, report = approved_example
    copyfile(original.path, tmp_path / "registry.sqlite")
    registry = ResearchRegistry(tmp_path / "registry.sqlite")
    values = registry.get_protocol(report.protocol_id).protocol.model_dump(mode="json")
    values.update(
        strategy_version="ma-v2",
        comparison_version="ma-v1",
        comparison_role="approved_strategy",
        data_cutoff="2030-12-31",
        final_test={"start": "2030-07-01", "end": "2030-12-31"},
    )
    values["acceptance"]["minimum_win_rate_delta"] = 0
    if independent:
        values["trading"]["repeat_signal_policy"] = "independent_signal_lots"
    frozen = registry.freeze(ResearchProtocol.model_validate(values))
    parameters = json.loads(report.frozen_parameters_json)
    parameters["statistics_plan"]["comparison"] = parameters["statistics_plan"]["candidate"].copy()
    parameters["statistics_plan"]["candidate"].update(
        protocol_id=frozen.protocol_id,
        strategy_version="ma-v2",
    )
    run = registry.start_experiment(
        frozen.protocol_id,
        parameters=parameters,
        stage="final_test",
        purpose="confirmation",
        evidence_kind="historical_simulation",
    )
    evidence = report.decision.evidence.model_dump(mode="json")
    comparison = evidence["candidate"].copy()
    comparison["portfolio_net_return"] -= 0.05
    evidence.update(
        experiment_id=run.experiment_id,
        protocol_id=frozen.protocol_id,
        evaluation_window=run.used_window.model_dump(mode="json"),
        candidate_version="ma-v2",
        comparison_version="ma-v1",
        comparison=comparison,
        net_return_delta={"estimate": 0.05, "lower": 0.01, "upper": 0.09},
        net_win_rate_delta={"estimate": 0, "lower": 0, "upper": 0},
        report_id="hand-constructed-upgrade-contract-NOT-market-evidence",
    )
    if failure_reason:
        decision = registry.finish_experiment(
            run.experiment_id,
            failure_reason=failure_reason,
        )
    else:
        decision = registry.finish_experiment(
            run.experiment_id,
            evidence=EvaluationEvidence.model_validate(evidence),
        )
    expected_status = "insufficient_evidence" if failure_reason else "adopted"
    assert decision.status == expected_status, decision.reasons
    upgrade = report.model_copy(
        update={
            "decision": decision,
            "experiment_id": run.experiment_id,
            "protocol_id": frozen.protocol_id,
            "frozen_parameters_json": run.parameters_json,
            "report_id": evidence["report_id"],
            "b0_version": "ma-v2",
        }
    )
    return registry, upgrade


def test_version_switch_preserves_original_exit_contract_and_blocks_mixed_entries(
    tmp_path,
    approved_example,
):
    _, report = approved_example
    registry, upgrade = upgrade_contract(tmp_path, approved_example)
    market = market_for()
    plan = generate_plan(
        registry,
        request_for(),
        market=market,
        report=upgrade,
        account=account_for(available_cash=90000, positions=(position_for(market),)),
    )
    assert plan.strategy_version == "ma-v2" and plan.status == "data_unavailable"
    held = next(item for item in plan.items if item.kind == "position")
    assert held.strategy_version == "ma-v1" and held.protocol_id == report.protocol_id
    assert held.report_id == report.report_id and held.order.side == "sell"
    assert held.order.limit_price == 14.4
    assert all(item.order is None for item in plan.items if item.kind == "candidate")


def test_historical_plan_is_stable_after_later_adoption_and_switches_after_cutoff(
    tmp_path,
    monkeypatch,
    approved_example,
):
    from sequoia_x.planning.store import PlanStore

    original, report = approved_example
    request = request_for()
    market = market_for()
    account = account_for()
    historical = generate_plan(
        original,
        request,
        market=market,
        account=account,
        report=report,
    )
    assert historical.status == "ready", historical.reasons
    assert historical.strategy_version == "ma-v1"

    store = PlanStore(tmp_path / "plans.sqlite")
    frozen = store.freeze(historical)
    freeze_registry_clock(
        monkeypatch,
        request.data_cutoff.astimezone(ZONE) + timedelta(minutes=30),
    )
    registry, upgrade = upgrade_contract(tmp_path, approved_example)

    replay = generate_plan(
        registry,
        request,
        market=market,
        account=account,
        report=report,
    )
    assert replay.status == "ready", replay.reasons
    assert replay.plan_id == historical.plan_id
    assert store.freeze(replay) == frozen
    assert store.history(request.study_id, ON) == (frozen,)

    future_report_at_historical_cutoff = generate_plan(
        registry,
        request,
        market=market,
        account=account,
        report=upgrade,
    )
    assert future_report_at_historical_cutoff.status == "no_approved_strategy"
    assert future_report_at_historical_cutoff.strategy_version is None

    future_request = request.model_copy(
        update={"data_cutoff": request.data_cutoff.astimezone(ZONE) + timedelta(hours=1)}
    )
    switched = generate_plan(
        registry,
        future_request,
        market=market,
        account=account,
        report=upgrade,
    )
    assert switched.status == "ready", switched.reasons
    assert switched.strategy_version == "ma-v2"
    switched_frozen = store.freeze(switched)
    assert switched_frozen.plan.strategy_version == "ma-v2"
    assert switched_frozen.revision == 2
    assert switched_frozen.parent_id == frozen.plan_id

    old_report_after_switch = generate_plan(
        registry,
        future_request,
        market=market,
        account=account,
        report=report,
    )
    assert old_report_after_switch.status == "no_approved_strategy"
    assert old_report_after_switch.strategy_version is None


def test_missing_report_keeps_historical_unapproved_reason_known_at_cutoff(
    tmp_path,
    monkeypatch,
    approved_example,
):
    _, report = approved_example
    freeze_registry_clock(
        monkeypatch,
        datetime(2026, 11, 28, 18, 0, tzinfo=ZONE),
    )
    registry, _ = upgrade_contract(
        tmp_path,
        approved_example,
        failure_reason="历史模拟样本不足，不能生成上线计划",
    )
    protocol = registry.get_protocol(report.protocol_id)

    def record_exploration(reason, evidence_kind, finished_at):
        run = registry.start_experiment(
            protocol.protocol_id,
            parameters={"controlled_reason": reason},
            stage="train",
            purpose="exploration",
            evidence_kind=evidence_kind,
        )
        freeze_registry_clock(monkeypatch, finished_at)
        decision = registry.finish_experiment(run.experiment_id, failure_reason=reason)
        assert decision.status == "exploratory"

    record_exploration(
        "纸面交易结论不得进入历史计划原因",
        "paper_trading",
        datetime(2026, 11, 28, 18, 15, tzinfo=ZONE),
    )
    record_exploration(
        "截止之后的历史模拟结论不得进入计划原因",
        "historical_simulation",
        datetime(2026, 11, 28, 19, 15, tzinfo=ZONE),
    )
    request = request_for().model_copy(
        update={"data_cutoff": datetime(2026, 11, 28, 19, 0, tzinfo=ZONE)}
    )

    plan = generate_plan(registry, request, market=None, account=None)

    assert plan.status == "no_approved_strategy"
    assert any("历史模拟样本不足" in reason for reason in plan.reasons)
    assert all("未提供已通过版本的完整研究报告" not in reason for reason in plan.reasons)
    assert all("纸面交易结论" not in reason for reason in plan.reasons)
    assert all("截止之后的历史模拟结论" not in reason for reason in plan.reasons)


@pytest.mark.parametrize("held_quantity, pending_budget", [(1875, 0), (1000, 14000)])
def test_independent_lots_respect_existing_symbol_exposure_and_pending_budgets(
    tmp_path,
    approved_example,
    held_quantity,
    pending_budget,
):
    registry, report = upgrade_contract(tmp_path, approved_example, independent=True)
    market = market_for()
    orders = ()
    if pending_budget:
        orders = (
            dict(
                order_id="existing-buy",
                symbol="600001",
                strategy_version="ma-v2",
                signal_id="earlier-entry",
                signal_date=ON - timedelta(days=1),
                side="buy",
                valid_on=ON + timedelta(days=1),
                quantity=500,
                cash_budget=pending_budget,
                status="pending",
            ),
        )
    account = account_for(
        available_cash=70000,
        positions=(
            position_for(
                market,
                version="ma-v2",
                quantity=held_quantity,
                held_sessions=59,
            ),
        ),
        orders=orders,
    )
    plan = generate_plan(registry, request_for(), market=market, account=account, report=report)
    candidate = next(
        item for item in plan.items if item.kind == "candidate" and item.symbol == "600001"
    )
    assert plan.status == "ready", plan.reasons
    assert candidate.state == "invalidated" and candidate.order.planned_quantity == 0
    assert candidate.order.submission_reserved_cash == 0
    assert "单仓上限" in candidate.reasons[0]


def test_independent_exit_orders_cover_only_their_own_signal_and_quantity(
    tmp_path, approved_example
):
    registry, report = upgrade_contract(tmp_path, approved_example, independent=True)
    market = market_for()
    first = position_for(market, version="ma-v2", quantity=200)
    second = {**first, "position_id": "held-2", "signal_id": "second-lot"}
    sell = dict(
        order_id="existing-sell",
        symbol="600001",
        strategy_version="ma-v2",
        signal_id=first["signal_id"],
        signal_date=first["signal_date"],
        side="sell",
        valid_on=ON + timedelta(days=1),
        quantity=100,
        status="pending",
    )
    plan = generate_plan(
        registry,
        request_for(),
        market=market,
        report=report,
        account=account_for(available_cash=90000, positions=(first, second), orders=(sell,)),
    )
    positions = {item.signal_id: item for item in plan.items if item.kind == "position"}
    assert plan.status == "ready", plan.reasons
    assert positions[first["signal_id"]].order.planned_quantity == 100
    assert positions[second["signal_id"]].order.planned_quantity == 200
