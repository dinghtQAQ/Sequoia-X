import json
from datetime import date
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pytest

from sequoia_x.research.dataset import DailyBar, DatasetManifest, DatasetSnapshot, SecurityState
from sequoia_x.research.entry_rules import EntryRule
from sequoia_x.research.portfolio import (
    PortfolioCoverage,
    PortfolioFill,
    PortfolioMetrics,
    PortfolioOrder,
    PortfolioResult,
)
from sequoia_x.research.protocol import DateWindow
from sequoia_x.research.replay import Signal
from tools import evaluate_issue18 as original
from tools import evaluate_issue18_buy_points as buy_points
from tools.evaluate_issue15 import ref
from tools.evaluate_issue17 import verify_plan_input


def test_buy_points_have_a_separate_frozen_24_pair_family():
    old_content, _ = verify_plan_input(
        original.ROOT / "examples" / original.PLAN_NAME, original.PLAN_SHA256
    )
    new_content, _ = verify_plan_input(
        original.ROOT / "examples" / buy_points.PLAN_NAME, buy_points.PLAN_SHA256
    )
    old, new = json.loads(old_content), json.loads(new_content)
    original.validate_plan(old)
    buy_points.validate_plan(new)
    assert len(original.comparison_specs(old)) == 16
    cases = buy_points.comparison_specs(new)
    assert len(cases) == len(set(cases)) == 24
    assert new["account_count"] == 32 and new["family_size"] == 24
    assert {case.kind for case in cases} == {
        "next_open_limit_minus_2pct",
        "next_open_limit_plus_2pct",
        "rebound_close",
    }
    for key in (
        "baseline_sha256",
        "source_seal_sha256",
        "window",
        "expected_sessions",
        "strategies",
        "cash_models",
        "account_terms",
        "cost_scenarios",
        "thresholds",
        "resampling",
        "confidence_level",
    ):
        assert new[key] == old[key]
    with pytest.raises(ValueError):
        original.validate_plan(new)
    with pytest.raises(ValueError):
        buy_points.validate_plan(old)
    new["entry_candidates"][1] = new["entry_candidates"][0]
    with pytest.raises(ValueError, match="24 distinct comparisons"):
        buy_points.validate_plan(new)


def test_replay_rejects_changed_plan_bytes_before_creating_an_output(tmp_path, monkeypatch):
    frozen = original.ROOT / "examples" / buy_points.PLAN_NAME
    plan_path = tmp_path / "examples" / buy_points.PLAN_NAME
    plan_path.parent.mkdir()
    plan_path.write_bytes(frozen.read_bytes() + b"\n")
    monkeypatch.setattr(original, "ROOT", tmp_path)
    output = tmp_path / "output"
    with pytest.raises(ValueError, match="Frozen input SHA256 mismatch"):
        buy_points.evaluate(tmp_path, output)
    assert not output.exists()


def _bar(session: date, *, open_: float, low: float) -> DailyBar:
    return DailyBar(
        symbol="600000",
        date=session,
        available_on=session,
        open=open_,
        high=11.0,
        low=low,
        close=10.0,
        volume=10_000,
    )


def _state(session: date) -> SecurityState:
    return SecurityState(
        symbol="600000",
        effective_date=session,
        available_on=session,
        listed=True,
        suspended=False,
        is_st=False,
        board="SSE_MAIN",
        limit_rule="bounded",
        limit_up=11.0,
        limit_down=9.0,
    )


def test_low_only_touch_is_distinct_from_an_opening_at_the_buy_point():
    session = date(2026, 1, 5)
    bar = _bar(session, open_=10.30, low=9.75)
    state = _state(session)
    touch = buy_points.opening_price_diagnostic(Decimal("9.80"), session, bar, state)
    opening = buy_points.opening_price_diagnostic(
        Decimal("9.80"), session, bar.model_copy(update={"open": 9.80}), state
    )
    assert touch["classification"] == "intraday_only"
    assert touch["daily_bar_covered"] is True
    assert touch["opening_at_or_below_buy_limit"] is False
    assert touch["opening_price_cny"] == 10.30
    assert touch["diagnostic_daily_low_cny"] == 9.75
    assert opening["classification"] == "open_at_or_below_limit"
    assert opening["opening_at_or_below_buy_limit"] is True


@pytest.mark.parametrize(
    ("change", "expected_reason", "covered"),
    [
        ("missing_bar", "missing_daily_bar", False),
        ("late_bar", "unusable_daily_bar", False),
        ("adjusted_bar", "unusable_daily_bar", False),
        ("missing_state", "unverified_or_nontradable_daily_state", True),
        ("unknown_bounds", "unverified_or_nontradable_daily_state", True),
        ("suspended", "unverified_or_nontradable_daily_state", True),
        ("invalid_low", "daily_bar_inconsistent_with_verified_state", True),
    ],
)
def test_invalid_or_unavailable_daily_evidence_cannot_count_as_a_touch(
    change, expected_reason, covered
):
    session = date(2026, 1, 5)
    bar = _bar(session, open_=10.30, low=9.75)
    state = _state(session)
    bars = {
        "missing_bar": None,
        "late_bar": bar.model_copy(update={"available_on": date(2026, 1, 6)}),
        "adjusted_bar": bar.model_copy(update={"price_basis": "back_adjusted"}),
        "invalid_low": bar.model_copy(update={"low": 8.75}),
    }
    states = {
        "missing_state": None,
        "unknown_bounds": state.model_copy(update={"limit_rule": "unknown"}),
        "suspended": state.model_copy(update={"suspended": True}),
    }
    result = buy_points.opening_price_diagnostic(
        Decimal("9.80"), session, bars.get(change, bar), states.get(change, state)
    )
    assert result["classification"] == "unobservable"
    assert result["unobservable_reason"] == expected_reason
    assert result["daily_bar_covered"] is covered
    assert result["opening_at_or_below_buy_limit"] is None


def test_price_coverage_keeps_opening_limit_up_separate():
    session = date(2026, 1, 5)
    bar = _bar(session, open_=11.0, low=9.75)
    state = _state(session)
    result = buy_points.opening_price_diagnostic(Decimal("11.00"), session, bar, state)
    assert result["classification"] == "open_at_or_below_limit"
    assert result["opening_locked_up"] is True
    result = buy_points.opening_price_diagnostic(Decimal("8.90"), session, bar, state)
    assert result["classification"] == "never_reached"
    assert result["buy_limit_in_exchange_band"] is False


def test_diagnostic_links_both_cost_ledgers_and_keeps_no_order_signals(tmp_path, monkeypatch):
    signal_date = date(2026, 1, 2)
    confirmation = date(2026, 1, 5)
    attempt_date = date(2026, 1, 6)
    signals = (
        Signal(symbol="600000", signal_date=signal_date),
        Signal(symbol="600001", signal_date=signal_date),
        Signal(symbol="600002", signal_date=signal_date),
        Signal(symbol="600003", signal_date=attempt_date),
        Signal(symbol="600004", signal_date=signal_date),
        Signal(symbol="600005", signal_date=signal_date),
    )
    snapshot = DatasetSnapshot(
        manifest=DatasetManifest(
            source="test",
            source_version="test",
            universe_id="test",
            start=signal_date,
            end=attempt_date,
            as_of=attempt_date,
            symbols=tuple(signal.symbol for signal in signals),
            evidence_kind="synthetic",
        ),
        calendar=(signal_date, confirmation, attempt_date),
        bars=(
            _bar(attempt_date, open_=10.30, low=9.75),
            _bar(attempt_date, open_=11.0, low=9.75).model_copy(update={"symbol": "600004"}),
        ),
        states=(
            _state(attempt_date),
            _state(attempt_date).model_copy(update={"symbol": "600004"}),
        ),
    )
    rule = EntryRule(kind="breakout_close")  # The incoming A rule is replaced only at observation.

    def observe(self, rule, *, symbol, signal_date, through):
        if symbol in ("600000", "600004", "600005"):
            cap = Decimal("11.00") if symbol == "600004" else Decimal("9.80")
            return SimpleNamespace(
                status="triggered",
                reason=None,
                resolved_on=confirmation,
                trigger_date=confirmation,
                buy_limit=cap,
                trigger_bar=_bar(confirmation, open_=9.80, low=9.60),
                trigger_state=_state(confirmation),
            )
        status, reason, resolved_on = {
            "600001": ("cancelled", "entry_rule_no_trigger", confirmation),
            "600002": ("cancelled", "entry_rule_missing_bar", confirmation),
            "600003": ("cutoff", "entry_rule_replay_cutoff", attempt_date),
        }[symbol]
        return SimpleNamespace(
            status=status,
            reason=reason,
            resolved_on=resolved_on,
            trigger_date=None,
            trigger_bar=None,
            trigger_state=None,
        )

    monkeypatch.setattr(buy_points.EntryRuleObserver, "observe", observe)
    record = buy_points.make_slice_diagnostics(tmp_path, snapshot, _test_account(signals, ()))
    comparisons = {}
    for cost, touch_reason, touch_attempted in (
        ("original", "open_above_buy_limit", True),
        ("2x", "max_positions_pre_auction", False),
    ):
        orders = (
            _test_order(signals[0], confirmation, attempt_date, touch_reason, touch_attempted),
            _test_order(signals[1], confirmation, None, "entry_rule_no_trigger"),
            _test_order(signals[2], confirmation, None, "entry_rule_missing_bar"),
            _test_order(signals[3], attempt_date, None, "entry_rule_replay_cutoff"),
            _test_order(signals[4], confirmation, attempt_date, "open_at_limit_up", True),
            _test_order(signals[5], confirmation, attempt_date, "missing_bar_or_state", True),
        )
        fills = tuple(
            PortfolioFill(
                order_id=order.order_id,
                trade_id=order.trade_id,
                signal_id=order.signal_id,
                symbol=order.symbol,
                side="buy",
                session=order.scheduled_for,
                requested_quantity=100,
                submitted_quantity=100,
                reason=order.reason,
            )
            for order in orders
            if order.attempt_count
        )
        account = _test_account(signals, orders, fills)
        ledger_path = tmp_path / f"{cost}.json"
        ledger_path.write_text(account.model_dump_json())
        comparison = {"cost_id": cost, "candidate": {"artifacts": {"account": ref(ledger_path)}}}
        comparisons[cost] = comparison
        record("rebound_close", rule, account, comparison)

    diagnostic = comparisons["original"]["buy_point_diagnostics"]
    assert diagnostic == comparisons["2x"]["buy_point_diagnostics"]
    report = json.loads(Path(diagnostic["artifact"]["path"]).read_text())
    assert list(report["cost_account_ledgers"]) == ["original", "2x"]
    assert [row["signal_id"] for row in report["signals"]] == [s.signal_id for s in signals]
    touch, no_trigger, unavailable, cutoff, locked, no_open = report["signals"]
    assert touch["buy_limit_cny"] == "9.80"
    assert touch["trigger_date"] == confirmation.isoformat()
    assert touch["intended_attempt_date"] == attempt_date.isoformat()
    assert touch["classification"] == "intraday_only"
    assert touch["accounts"]["original"]["filled_quantity"] == 0
    assert touch["accounts"]["original"]["opening_attempt"]["reason"] == "open_above_buy_limit"
    assert touch["accounts"]["2x"]["order_reason"] == "max_positions_pre_auction"
    assert touch["accounts"]["2x"]["opening_attempt"] is None
    assert no_trigger["classification"] == "no_trigger"
    assert unavailable["classification"] == "observation_unavailable"
    assert cutoff["classification"] == "cutoff"
    assert locked["opening_locked_up"] is True
    assert locked["accounts"]["original"]["filled_quantity"] == 0
    assert locked["accounts"]["original"]["opening_attempt"]["reason"] == "open_at_limit_up"
    assert no_open["classification"] == "unobservable"
    assert no_open["daily_bar_present"] is False


@pytest.mark.parametrize(
    ("verified_state", "opening", "fill_price", "strategy_cap", "order_cap", "eligible"),
    [
        pytest.param(False, 9.75, 9.76, "9.80", 9.80, False, id="unobservable"),
        pytest.param(True, 11.0, 11.0, "11.20", 11.0, False, id="locked-limit-up"),
        pytest.param(True, 9.75, 9.81, "9.80", 9.80, False, id="above-cap"),
        pytest.param(True, 10.30, 10.31, "11.20", 11.0, True, id="clipped-cap"),
    ],
)
def test_filled_ledger_requires_eligible_opening_evidence(
    tmp_path, monkeypatch, verified_state, opening, fill_price, strategy_cap, order_cap, eligible
):
    signal_date = date(2026, 1, 2)
    attempt_date = date(2026, 1, 5)
    signal = Signal(symbol="600000", signal_date=signal_date)
    snapshot = DatasetSnapshot(
        manifest=DatasetManifest(
            source="test",
            source_version="test",
            universe_id="test",
            start=signal_date,
            end=attempt_date,
            as_of=attempt_date,
            symbols=(signal.symbol,),
            evidence_kind="synthetic",
        ),
        calendar=(signal_date, attempt_date),
        bars=(_bar(attempt_date, open_=opening, low=9.70),),
        states=(_state(attempt_date),) if verified_state else (),
    )
    observation = SimpleNamespace(
        status="triggered",
        reason=None,
        resolved_on=signal_date,
        trigger_date=signal_date,
        buy_limit=Decimal(strategy_cap),
        trigger_bar=_bar(signal_date, open_=10.0, low=9.70),
        trigger_state=_state(signal_date),
    )
    monkeypatch.setattr(buy_points.EntryRuleObserver, "observe", lambda *args, **kw: observation)
    order = _test_order(signal, signal_date, attempt_date, "filled", attempted=True).model_copy(
        update={"filled_quantity": 100, "status": "filled", "limit_price": order_cap}
    )
    fill = PortfolioFill(
        order_id=order.order_id,
        trade_id=order.trade_id,
        signal_id=signal.signal_id,
        symbol=signal.symbol,
        side="buy",
        session=attempt_date,
        requested_quantity=100,
        submitted_quantity=100,
        quantity=100,
        price=fill_price,
        market_price=opening,
        limit_price=order_cap,
        reason="filled",
        status="filled",
    )
    account = _test_account((signal,), (order,), (fill,))
    record = buy_points.make_slice_diagnostics(tmp_path, snapshot, account)
    rule = EntryRule(kind="breakout_close")
    original = {"cost_id": "original", "candidate": {"artifacts": {}}}
    if not eligible:
        with pytest.raises(ValueError, match=r"filled an ineligible opening: buy:"):
            record("next_open_limit_plus_2pct", rule, account, original)
        return

    record("next_open_limit_plus_2pct", rule, account, original)
    stressed = {"cost_id": "2x", "candidate": {"artifacts": {}}}
    record("next_open_limit_plus_2pct", rule, account, stressed)
    path = Path(original["buy_point_diagnostics"]["artifact"]["path"])
    (row,) = json.loads(path.read_text())["signals"]
    assert row["classification"] == "open_at_or_below_limit"
    assert row["opening_locked_up"] is False
    assert row["buy_limit_cny"] == "11.20"
    assert row["accounts"]["original"]["order_limit_cny"] == 11.0
    assert row["accounts"]["original"]["opening_attempt"]["limit_price"] == 11.0
    assert row["accounts"]["original"]["filled_quantity"] == 100


def _test_account(signals, orders, fills=()):
    return PortfolioResult(
        protocol_id="test",
        data_snapshot_id="test",
        strategy_version="test",
        implementation_version="test",
        execution_policy_id="test",
        selection_policy_id="test",
        evidence_kind="synthetic",
        data_qualified=True,
        execution_qualified=True,
        execution_reasons=(),
        qualification_reasons=(),
        initial_capital=100_000,
        window=DateWindow(start=date(2026, 1, 2), end=date(2026, 1, 6)),
        signals=signals,
        daily_nav=(),
        orders=orders,
        fills=fills,
        trades=(),
        benchmark=(),
        metrics=PortfolioMetrics(),
        coverage=PortfolioCoverage(
            total_sessions=3,
            raw_signal_count=len(signals),
            signal_dates=tuple(sorted({signal.signal_date for signal in signals})),
            accepted_entry_orders=0,
            filled_entries=0,
            unfilled_entries=len(signals),
            closed_trade_count=0,
            open_lots=0,
            stale_valuation_dates=(),
        ),
    )


def _test_order(signal, created, scheduled, reason, attempted=False):
    return PortfolioOrder(
        order_id="buy:" + signal.signal_id,
        trade_id="trade:" + signal.signal_id,
        signal_id=signal.signal_id,
        episode_id=None,
        symbol=signal.symbol,
        side="buy",
        created_on=created,
        scheduled_for=scheduled,
        requested_quantity=100 if attempted else 0,
        filled_quantity=0,
        submitted_quantity=100 if attempted else 0,
        frozen_cash=0,
        status="unfilled" if attempted else "rejected",
        reason=reason,
        attempt_count=int(attempted),
    )
