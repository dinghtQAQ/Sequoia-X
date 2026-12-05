"""Issue #19 exit-rule replay contracts; all market inputs here are synthetic."""

import hashlib
import json
from datetime import date, timedelta
from pathlib import Path

import pytest

from sequoia_x.research.dataset import DatasetSnapshot
from sequoia_x.research.exit_portfolio import ExitEvent, run_exit_portfolio
from sequoia_x.research.exit_rules import ExitRule, ExitRuleBinding, exit_trigger
from sequoia_x.research.portfolio import (
    PortfolioCorporateAction,
    PortfolioFill,
    PortfolioPolicy,
    PortfolioResult,
    run_portfolio,
)
from sequoia_x.research.protocol import ResearchProtocol
from sequoia_x.research.registry import ResearchRegistry
from sequoia_x.research.replay import ExecutionPolicy, FeeSchedule, Signal
from tools.evaluate_issue19 import _exit_event_diagnostics, risk_warning_limit_diagnostic

ROOT = Path(__file__).resolve().parents[2]
PLAN_PATH = ROOT / "examples" / "research_issue19_exits.json"
PLAN_SHA256 = "c31e2c5e04dd798df08fff45482f3838f7b0ef30c7d34540a2b9707c72243177"


def _sample(
    sessions=70,
    symbols=("AAA",),
    changes=None,
    state_defaults=None,
    state_changes=None,
    actions=(),
    start=date(2024, 1, 1),
):
    calendar = tuple(start + timedelta(days=index) for index in range(sessions))
    bars = []
    states = []
    for index, session in enumerate(calendar):
        for symbol in symbols:
            bar = {
                "symbol": symbol,
                "date": session,
                "available_on": session,
                "open": 10,
                "high": 10,
                "low": 10,
                "close": 10,
                "volume": 100000,
                "status": "trading",
                "price_basis": "raw",
            }
            bar.update((changes or {}).get((index, symbol), {}))
            bars.append(bar)
            state = {
                "symbol": symbol,
                "effective_date": session,
                "available_on": session,
                "listed": True,
                "suspended": False,
                "is_st": False,
                "board": "SSE_MAIN",
                "lot_size": 100,
                "limit_rule": "bounded",
                "limit_up": 11,
                "limit_down": 9,
            }
            state.update(state_defaults or {})
            state.update((state_changes or {}).get((index, symbol), {}))
            states.append(state)
    return DatasetSnapshot.model_validate(
        {
            "manifest": {
                "source": "synthetic-issue19-exit",
                "source_version": "1",
                "universe_id": "synthetic-issue19-universe",
                "symbols": symbols,
                "start": calendar[0],
                "end": calendar[-1],
                "as_of": calendar[-1],
                "evidence_kind": "synthetic",
                "universe_complete": True,
                "states_complete": True,
                "actions_complete": True,
                "calendar_complete": True,
            },
            "calendar": calendar,
            "bars": bars,
            "states": states,
            "actions": actions,
        }
    )


def _execution(*, slippage_bps=0):
    return ExecutionPolicy(
        fees=(
            FeeSchedule(
                effective_from=date(2000, 1, 1),
                commission_rate=0,
                min_commission=0,
                stamp_tax_rate=0,
                transfer_fee_rate=0,
            ),
        ),
        max_order_quantity=1_000_000,
        slippage_bps=slippage_bps,
        max_volume_participation=1,
        volume_model="daily_volume_upper_bound",
    )


def _frozen(
    tmp_path,
    protocol_data,
    sample,
    execution,
    selection,
    *,
    exit_rule=None,
    capital=10000,
    max_positions=1,
    max_position_fraction=0.6,
    data_cutoff=None,
):
    values = {
        **protocol_data,
        "data_cutoff": data_cutoff or protocol_data["data_cutoff"],
        "data_snapshot_id": sample.snapshot_id,
        "universe": sample.manifest.universe_id,
        "trading": {
            **protocol_data["trading"],
            "initial_capital": capital,
            "max_position_fraction": max_position_fraction,
            "max_positions": max_positions,
            "repeat_signal_policy": "ignore_while_open",
            "entry_order_time": "next_session_open_limit",
            "fees": [f"execution_policy:{execution.policy_id}"],
            "capacity": f"selection_policy:{selection.policy_id}",
        },
    }
    return ResearchRegistry(tmp_path / "protocol.sqlite").freeze(
        ResearchProtocol.model_validate(values)
    )


def _binding(frozen, rule):
    return ExitRuleBinding(protocol_id=frozen.protocol_id, exit_rule=rule)


def _selection(**changes):
    values = {"daily_entry_slots": 1, "selection": "symbol_order", "seed": 7}
    values.update(changes)
    return PortfolioPolicy(**values)


def test_frozen_issue19_plan_hash_and_matrix_are_exact():
    content = PLAN_PATH.read_bytes()
    assert hashlib.sha256(content).hexdigest() == PLAN_SHA256
    plan = json.loads(content)
    assert plan["study_id"] == "issue19-exit-rules-v1"
    assert plan["family_size"] == plan["comparison_count"] == 16
    assert plan["account_count"] == 24
    assert [item["id"] for item in plan["exit_candidates"]] == [
        "fixed_40",
        "close_stop_8pct",
    ]
    assert plan["all_extra_exits_same_gate"] is True
    assert plan["adoption_recorded"] is False
    assert plan["risk_warning_limit_change"]["effective_date"] == "2026-07-06"
    assert plan["deployed_flag_rebound"]["live_observation_start"] == "2026-12-01"


def test_risk_warning_limit_diagnostic_uses_the_correct_prior_close():
    sample = _sample(
        sessions=8,
        start=date(2026, 7, 1),
        state_changes={
            (4, "AAA"): {
                "is_st": True,
                "limit_up": 10.5,
                "limit_down": 9.5,
            },
            (5, "AAA"): {
                "is_st": True,
                "limit_up": 11.0,
                "limit_down": 9.0,
            },
        },
    )

    diagnostic = risk_warning_limit_diagnostic(sample)

    assert diagnostic["prior_session"] == "2026-07-04"
    assert diagnostic["before_session"] == "2026-07-05"
    assert diagnostic["on_session"] == "2026-07-06"
    assert diagnostic["st_symbol_count"] == 1
    assert diagnostic["explicitly_widened_count"] == 1
    assert diagnostic["unchanged_or_not_widened_count"] == 0
    assert diagnostic["missing_or_unusable_count"] == 0


def test_exit_rule_requires_one_and_only_one_trigger():
    fixed = ExitRule(kind="fixed_sessions", fixed_sessions=40)
    stop = ExitRule(kind="close_stop", stop_loss_bps=800)
    assert fixed.policy_id != stop.policy_id
    assert fixed.priority == ("fixed_sessions", "holding_backstop")
    assert stop.priority == ("close_stop", "holding_backstop")
    with pytest.raises(ValueError):
        ExitRule(kind="fixed_sessions")
    with pytest.raises(ValueError):
        ExitRule(kind="close_stop", fixed_sessions=40, stop_loss_bps=800)
    with pytest.raises(ValueError):
        ExitRule(kind="close_stop", stop_loss_bps=0)


def test_close_trigger_uses_only_close_and_keeps_entry_day_order_for_next_session():
    rule = ExitRule(kind="close_stop", stop_loss_bps=800)
    stop = exit_trigger(
        rule, session_index=1, entry_index=1, close=9.10, entry_price=10
    )
    assert stop is not None and stop.reasons == ("close_stop",)
    assert exit_trigger(
        rule, session_index=1, entry_index=1, close=9.21, entry_price=10
    ) is None
    fixed = ExitRule(kind="fixed_sessions", fixed_sessions=40)
    due = exit_trigger(
        fixed, session_index=40, entry_index=1, close=None, entry_price=10
    )
    assert due is not None and due.reasons == ("fixed_sessions",)
    backstop = exit_trigger(
        rule, session_index=60, entry_index=1, close=10, entry_price=10
    )
    assert backstop is not None and backstop.reasons == ("holding_backstop",)


def test_t_plus_one_and_fixed_40_exit_next_open(tmp_path, protocol_data):
    rule = ExitRule(kind="fixed_sessions", fixed_sessions=40)
    sample = _sample(sessions=70)
    execution = _execution()
    selection = _selection()
    frozen = _frozen(
        tmp_path,
        protocol_data,
        sample,
        execution,
        selection,
        exit_rule=rule,
    )
    signal = Signal(symbol="AAA", signal_date=sample.calendar[0])

    result = run_exit_portfolio(
        sample,
        frozen,
        execution,
        selection,
        exit_rule=rule,
        binding=_binding(frozen, rule),
        signals=(signal,),
    )

    trade = result.account.trades[0]
    assert trade.entry_date == sample.calendar[1]
    assert trade.exit_date == sample.calendar[41]
    assert result.events[0].trigger_date == sample.calendar[40]
    assert result.events[0].scheduled_for == sample.calendar[41]
    assert result.events[0].holding_sessions == 40
    assert all(
        fill.side != "sell" or fill.session != sample.calendar[1]
        for fill in result.account.fills
    )


def test_stop_trigger_on_entry_close_sells_only_next_session(tmp_path, protocol_data):
    rule = ExitRule(kind="close_stop", stop_loss_bps=800)
    sample = _sample(
        sessions=8,
        changes={(1, "AAA"): {"close": 9.1, "low": 9.0}},
    )
    execution = _execution()
    selection = _selection()
    frozen = _frozen(
        tmp_path,
        protocol_data,
        sample,
        execution,
        selection,
        exit_rule=rule,
    )
    signal = Signal(symbol="AAA", signal_date=sample.calendar[0])

    result = run_exit_portfolio(
        sample,
        frozen,
        execution,
        selection,
        exit_rule=rule,
        binding=_binding(frozen, rule),
        signals=(signal,),
    )

    assert result.events[0].trigger_date == sample.calendar[1]
    assert result.events[0].reasons == ("close_stop",)
    assert result.account.trades[0].exit_date == sample.calendar[2]
    assert all(
        fill.side != "sell"
        or (fill.session is not None and fill.session > sample.calendar[1])
        for fill in result.account.fills
    )


def test_stop_and_60_session_backstop_on_the_same_close_create_one_order(
    tmp_path, protocol_data
):
    rule = ExitRule(kind="close_stop", stop_loss_bps=800)
    sample = _sample(
        sessions=70,
        changes={(60, "AAA"): {"close": 9.1, "low": 9.0}},
    )
    execution = _execution()
    selection = _selection()
    frozen = _frozen(
        tmp_path,
        protocol_data,
        sample,
        execution,
        selection,
        exit_rule=rule,
    )
    signal = Signal(symbol="AAA", signal_date=sample.calendar[0])

    result = run_exit_portfolio(
        sample,
        frozen,
        execution,
        selection,
        exit_rule=rule,
        binding=_binding(frozen, rule),
        signals=(signal,),
    )

    assert result.events[0].reasons == ("close_stop", "holding_backstop")
    sell_orders = [order for order in result.account.orders if order.side == "sell"]
    assert len(sell_orders) == 1
    assert result.account.trades[0].exit_date == sample.calendar[61]


@pytest.mark.parametrize(
    ("blocked_change", "blocked_state", "expected_reason"),
    [
        (
            {"open": 9.0, "high": 9.0, "low": 9.0, "close": 9.0},
            {},
            "open_at_limit_down",
        ),
        (
            {"status": "suspended", "volume": 0},
            {"suspended": True},
            "not_tradable",
        ),
    ],
)
def test_stop_sale_retries_after_limit_down_or_suspension(
    tmp_path,
    protocol_data,
    blocked_change,
    blocked_state,
    expected_reason,
):
    rule = ExitRule(kind="close_stop", stop_loss_bps=800)
    sample = _sample(
        sessions=8,
        changes={
            (1, "AAA"): {"close": 9.1, "low": 9.0},
            (2, "AAA"): blocked_change,
        },
        state_changes={(2, "AAA"): blocked_state},
    )
    execution = _execution()
    selection = _selection()
    frozen = _frozen(
        tmp_path,
        protocol_data,
        sample,
        execution,
        selection,
        exit_rule=rule,
    )
    signal = Signal(symbol="AAA", signal_date=sample.calendar[0])

    result = run_exit_portfolio(
        sample,
        frozen,
        execution,
        selection,
        exit_rule=rule,
        binding=_binding(frozen, rule),
        signals=(signal,),
    )

    trade = result.account.trades[0]
    assert trade.exit_date == sample.calendar[3]
    assert trade.exit_reasons and expected_reason in trade.exit_reasons[0]
    assert any(
        order.side == "sell" and order.attempt_count >= 2 for order in result.account.orders
    )


def test_stop_gap_through_reference_uses_actual_next_open_not_stop_price(
    tmp_path, protocol_data
):
    rule = ExitRule(kind="close_stop", stop_loss_bps=800)
    sample = _sample(
        sessions=6,
        changes={
            (1, "AAA"): {"close": 9.1, "low": 9.0},
            (2, "AAA"): {"open": 8.8, "high": 8.9, "low": 8.7, "close": 8.8},
        },
        state_changes={(2, "AAA"): {"limit_up": 10.0, "limit_down": 8.5}},
    )
    execution = _execution()
    selection = _selection()
    frozen = _frozen(
        tmp_path,
        protocol_data,
        sample,
        execution,
        selection,
        exit_rule=rule,
    )
    signal = Signal(symbol="AAA", signal_date=sample.calendar[0])

    result = run_exit_portfolio(
        sample,
        frozen,
        execution,
        selection,
        exit_rule=rule,
        binding=_binding(frozen, rule),
        signals=(signal,),
    )

    trade = result.account.trades[0]
    assert trade.exit_date == sample.calendar[2]
    assert result.account.fills[-1].price == 8.8
    assert trade.exit_cash < 6000


@pytest.mark.parametrize(
    ("bar_change", "state_change"),
    [
        ({"close": 9.1, "low": 9.0}, {"limit_down": 9.3}),
        (
            {"open": 9.0, "high": 9.0, "low": 9.0, "close": 9.1},
            {"limit_down": 8.5},
        ),
        ({"close": 9.1, "low": 9.0}, {"limit_rule": "unknown"}),
    ],
)
def test_stop_does_not_fire_from_unverifiable_close(
    tmp_path, protocol_data, bar_change, state_change
):
    rule = ExitRule(kind="close_stop", stop_loss_bps=800)
    sample = _sample(
        sessions=8,
        changes={(2, "AAA"): bar_change},
        state_changes={(2, "AAA"): state_change},
    )
    execution = _execution()
    selection = _selection()
    frozen = _frozen(
        tmp_path,
        protocol_data,
        sample,
        execution,
        selection,
        exit_rule=rule,
    )
    signal = Signal(symbol="AAA", signal_date=sample.calendar[0])

    result = run_exit_portfolio(
        sample,
        frozen,
        execution,
        selection,
        exit_rule=rule,
        binding=_binding(frozen, rule),
        signals=(signal,),
    )

    assert result.events == ()
    assert result.account.trades[0].status == "open"


def test_early_exit_releases_cash_for_a_later_batch_not_the_same_auction(
    tmp_path, protocol_data
):
    rule = ExitRule(kind="close_stop", stop_loss_bps=800)
    sample = _sample(
        sessions=10,
        symbols=("AAA", "BBB", "CCC"),
        changes={(1, "AAA"): {"close": 9.1, "low": 9.0}},
    )
    execution = _execution()
    selection = _selection()
    frozen = _frozen(
        tmp_path,
        protocol_data,
        sample,
        execution,
        selection,
        exit_rule=rule,
        max_positions=2,
    )
    signals = (
        Signal(symbol="AAA", signal_date=sample.calendar[0]),
        Signal(symbol="BBB", signal_date=sample.calendar[1]),
        Signal(symbol="CCC", signal_date=sample.calendar[2]),
    )

    result = run_exit_portfolio(
        sample,
        frozen,
        execution,
        selection,
        exit_rule=rule,
        binding=_binding(frozen, rule),
        signals=signals,
    )

    by_symbol = {trade.symbol: trade for trade in result.account.trades}
    assert by_symbol["AAA"].exit_date == sample.calendar[2]
    assert by_symbol["BBB"].entry_date == sample.calendar[2]
    assert by_symbol["BBB"].entry_quantity == 400
    assert by_symbol["CCC"].entry_date == sample.calendar[3]
    assert by_symbol["CCC"].entry_quantity == 500
    assert by_symbol["BBB"].entry_quantity < 800


def test_fixed_60_reproduces_the_original_portfolio_account(tmp_path, protocol_data):
    rule = ExitRule(kind="fixed_sessions", fixed_sessions=60)
    sample = _sample(
        sessions=70,
        changes={(61, "AAA"): {"open": 11, "high": 11, "low": 11, "close": 11}},
    )
    execution = _execution()
    selection = _selection()
    baseline_frozen = _frozen(
        tmp_path, protocol_data, sample, execution, selection
    )
    candidate_frozen = _frozen(
        tmp_path,
        protocol_data,
        sample,
        execution,
        selection,
        exit_rule=rule,
    )
    signal = Signal(symbol="AAA", signal_date=sample.calendar[0])

    baseline = run_portfolio(
        sample,
        baseline_frozen,
        execution,
        selection,
        signals=(signal,),
    )
    candidate = run_exit_portfolio(
        sample,
        candidate_frozen,
        execution,
        selection,
        exit_rule=rule,
        binding=_binding(candidate_frozen, rule),
        signals=(signal,),
    ).account

    assert candidate.daily_nav == baseline.daily_nav
    assert candidate.fills == baseline.fills
    assert candidate.trades == baseline.trades
    assert candidate.metrics == baseline.metrics
    assert candidate.coverage == baseline.coverage


def test_production_entry_does_not_import_the_exit_research_path():
    for relative in ("main.py", "sequoia_x/planning/daily.py", "sequoia_x/paper/account.py"):
        text = (ROOT / relative).read_text()
        assert "exit_portfolio" not in text
        assert "issue19" not in text
        assert "ExitRule" not in text


def test_production_fingerprint_matches_the_pre_issue19_baseline():
    from sequoia_x.research.protocol import TradingPolicy
    from sequoia_x.research.statistics import implementation_fingerprint

    assert "exit_rule_id" not in TradingPolicy.model_fields
    assert implementation_fingerprint() == (
        "ca844f1f7c74d85303e77b9024af4e8600b8b3977f4d0e7ae2b19a6cfccff731"
    )


def test_exit_binding_sidecar_must_match_the_frozen_protocol(tmp_path, protocol_data):
    rule = ExitRule(kind="close_stop", stop_loss_bps=800)
    sample = _sample(sessions=8)
    execution = _execution()
    selection = _selection()
    frozen = _frozen(
        tmp_path,
        protocol_data,
        sample,
        execution,
        selection,
        exit_rule=rule,
    )
    signal = Signal(symbol="AAA", signal_date=sample.calendar[0])

    with pytest.raises(ValueError, match="sidecar"):
        run_exit_portfolio(
            sample,
            frozen,
            execution,
            selection,
            exit_rule=rule,
            binding=ExitRuleBinding(protocol_id="wrong-protocol", exit_rule=rule),
            signals=(signal,),
        )


@pytest.mark.parametrize(
    (
        "start",
        "capital",
        "entry_open",
        "post_action_close",
        "post_action_bounds",
        "cash_per_share",
    ),
    [
        (
            date(2025, 5, 16),
            10000,
            21.56,
            14.86,
            {"limit_up": 16, "limit_down": 13},
            0.171,
        ),
        (
            date(2026, 4, 8),
            30000,
            124.95,
            113.70,
            {"limit_up": 130, "limit_down": 100},
            1.62,
        ),
    ],
)
def test_split_and_cash_dividend_do_not_trigger_a_false_stop(
    tmp_path,
    protocol_data,
    start,
    capital,
    entry_open,
    post_action_close,
    post_action_bounds,
    cash_per_share,
):
    """603067/605117: a 1.4x split plus cash must not look like an 8% loss."""
    rule = ExitRule(kind="close_stop", stop_loss_bps=800)
    sample = _sample(
        sessions=8,
        start=start,
        changes={
            (1, "AAA"): {
                "open": entry_open,
                    "high": entry_open + 0.20,
                    "low": entry_open - 0.20,
                "close": entry_open + 0.02,
            },
            (2, "AAA"): {
                "open": post_action_close,
                "high": post_action_close + 0.10,
                "low": post_action_close - 0.10,
                "close": post_action_close,
            },
        },
            state_defaults=(
                {"limit_up": 25.87, "limit_down": 17.25}
                if entry_open == 21.56
                else {"limit_up": entry_open * 1.2, "limit_down": entry_open * 0.8}
            ),
        state_changes={(2, "AAA"): post_action_bounds},
        actions=(
            {
                "symbol": "AAA",
                "ex_date": start + timedelta(days=2),
                "available_on": start,
                "share_multiplier": 1.4,
                "cash_per_share": cash_per_share,
                "withholding_tax_per_share": cash_per_share * 0.1,
                "pay_date": start + timedelta(days=2),
            },
        ),
    )
    execution = _execution(slippage_bps=10)
    selection = _selection()
    frozen = _frozen(
        tmp_path,
        protocol_data,
        sample,
        execution,
        selection,
        exit_rule=rule,
        capital=capital,
        max_position_fraction=1.0,
        data_cutoff=date(2026, 12, 31),
    )
    signal = Signal(symbol="AAA", signal_date=sample.calendar[0])

    result = run_exit_portfolio(
        sample,
        frozen,
        execution,
        selection,
        exit_rule=rule,
        binding=_binding(frozen, rule),
        signals=(signal,),
    )

    assert result.events == ()
    assert result.account.trades[0].status == "open"
    assert result.stop_skips == ()


def test_cash_dividend_adjusts_the_stop_reference(tmp_path, protocol_data):
    rule = ExitRule(kind="close_stop", stop_loss_bps=800)
    start = date(2025, 1, 6)
    sample = _sample(
        sessions=8,
        start=start,
        changes={
            (2, "AAA"): {
                "open": 8.80,
                "high": 8.90,
                "low": 8.70,
                "close": 8.80,
            },
        },
        state_changes={(2, "AAA"): {"limit_up": 10, "limit_down": 8.5}},
        actions=(
            {
                "symbol": "AAA",
                "ex_date": start + timedelta(days=2),
                "available_on": start,
                "cash_per_share": 0.5,
                "pay_date": start + timedelta(days=2),
            },
        ),
    )
    execution = _execution()
    selection = _selection()
    frozen = _frozen(
        tmp_path,
        protocol_data,
        sample,
        execution,
        selection,
        exit_rule=rule,
        data_cutoff=date(2026, 12, 31),
    )
    signal = Signal(symbol="AAA", signal_date=sample.calendar[0])

    result = run_exit_portfolio(
        sample,
        frozen,
        execution,
        selection,
        exit_rule=rule,
        binding=_binding(frozen, rule),
        signals=(signal,),
    )

    assert result.events == ()
    assert result.account.trades[0].status == "open"


def test_exit_diagnostics_use_the_actual_fill_not_an_unfilled_retry(
    tmp_path, protocol_data
):
    rule = ExitRule(kind="close_stop", stop_loss_bps=800)
    start = date(2025, 1, 6)
    sample = _sample(
        sessions=8,
        start=start,
        changes={
            (2, "AAA"): {
                "open": 9.50,
                "high": 9.60,
                "low": 8.90,
                "close": 9.00,
            },
            (3, "AAA"): {
                "open": 9.00,
                "high": 9.00,
                "low": 9.00,
                "close": 9.00,
            },
            (4, "AAA"): {
                "open": 8.80,
                "high": 8.90,
                "low": 8.70,
                "close": 8.80,
            },
        },
        state_changes={
            (3, "AAA"): {"limit_up": 10, "limit_down": 9.00},
            (4, "AAA"): {"limit_up": 10, "limit_down": 8.00},
        },
    )
    execution = _execution()
    selection = _selection()
    frozen = _frozen(
        tmp_path,
        protocol_data,
        sample,
        execution,
        selection,
        exit_rule=rule,
        data_cutoff=date(2026, 12, 31),
    )
    signal = Signal(symbol="AAA", signal_date=sample.calendar[0])

    result = run_exit_portfolio(
        sample,
        frozen,
        execution,
        selection,
        exit_rule=rule,
        binding=_binding(frozen, rule),
        signals=(signal,),
    )

    diagnostic = _exit_event_diagnostics(result.account, result.events)[0]
    assert diagnostic["trigger_date"] == sample.calendar[2].isoformat()
    assert diagnostic["scheduled_for"] == sample.calendar[3].isoformat()
    assert diagnostic["actual_fill_date"] == sample.calendar[4].isoformat()
    assert diagnostic["actual_fill_price"] == 8.80
    assert diagnostic["retry_count"] == 1
    assert diagnostic["retry_reasons"][0]["session"] == sample.calendar[3].isoformat()
    assert diagnostic["retry_reasons"][0]["status"] == "unfilled"
    assert "limit_down" in diagnostic["retry_reasons"][0]["reason"]
    assert diagnostic["reference_to_actual_fill_gap"] == 8.80 / 10.00 - 1


def test_exit_diagnostics_mark_a_split_between_trigger_and_fill_as_incomparable():
    trigger = date(2025, 1, 8)
    fill = date(2025, 1, 9)
    event = ExitEvent(
        order_id="sell:AAA",
        trade_id="lot:AAA",
        signal_id="AAA",
        symbol="AAA",
        entry_date=date(2025, 1, 2),
        entry_index=0,
        trigger_date=trigger,
        trigger_index=5,
        holding_sessions=5,
        reasons=("close_stop",),
        trigger_reason="close_stop",
        close_price=6.43,
        entry_fill_price=10.0,
        stop_reference_price=10.0,
        stop_reference_method="actual_entry_fill_price",
        stop_reference_actions=(),
        stop_threshold=9.2,
        scheduled_for=trigger,
        backstop_sessions=40,
    )
    account = PortfolioResult.model_construct(
        fills=(
            PortfolioFill(
                order_id="sell:AAA",
                trade_id="lot:AAA",
                signal_id="AAA",
                session=fill,
                symbol="AAA",
                side="sell",
                requested_quantity=140,
                price=6.43,
                quantity=140,
                status="filled",
                reason="filled",
            ),
        ),
        corporate_actions=(
            PortfolioCorporateAction(
                trade_id="lot:AAA",
                signal_id="AAA",
                symbol="AAA",
                date=fill,
                quantity_before=100,
                quantity_after=140,
                cash_delta=0,
                distribution_accrual=0,
                withholding_tax=0,
                receivables_value=0,
                events=(),
                reasons=(),
            ),
        ),
    )

    diagnostic = _exit_event_diagnostics(account, (event,))[0]

    assert diagnostic["actual_fill_date"] == fill.isoformat()
    assert diagnostic["reference_to_actual_fill_gap"] is None
    assert diagnostic["reference_to_actual_fill_gap_reason"] == (
        "corporate_action_changed_share_basis_between_trigger_and_fill"
    )


def test_exit_diagnostics_ignore_corporate_actions_from_other_lots():
    trigger = date(2025, 1, 8)
    fill = date(2025, 1, 9)
    event = ExitEvent(
        order_id="sell:AAA",
        trade_id="lot:AAA",
        signal_id="AAA",
        symbol="AAA",
        entry_date=date(2025, 1, 2),
        entry_index=0,
        trigger_date=trigger,
        trigger_index=5,
        holding_sessions=5,
        reasons=("close_stop",),
        trigger_reason="close_stop",
        close_price=6.43,
        entry_fill_price=10.0,
        stop_reference_price=10.0,
        stop_reference_method="actual_entry_fill_price",
        stop_reference_actions=(),
        stop_threshold=9.2,
        scheduled_for=trigger,
        backstop_sessions=40,
    )
    account = PortfolioResult.model_construct(
        fills=(
            PortfolioFill(
                order_id="sell:AAA",
                trade_id="lot:AAA",
                signal_id="AAA",
                side="sell",
                session=fill,
                symbol="AAA",
                requested_quantity=140,
                price=6.43,
                quantity=140,
                status="filled",
                reason="filled",
            ),
        ),
        corporate_actions=(
            PortfolioCorporateAction(
                trade_id="lot:OTHER",
                signal_id="AAA",
                symbol="AAA",
                date=fill,
                quantity_before=100,
                quantity_after=140,
                cash_delta=0,
                distribution_accrual=0,
                withholding_tax=0,
                receivables_value=0,
                events=(),
                reasons=(),
            ),
        ),
    )

    diagnostic = _exit_event_diagnostics(account, (event,))[0]

    assert diagnostic["reference_to_actual_fill_gap"] == 6.43 / 10.0 - 1
    assert diagnostic["reference_to_actual_fill_gap_reason"] is None


def test_unadapted_603826_action_disables_only_the_optional_stop(
    tmp_path, protocol_data
):
    rule = ExitRule(kind="close_stop", stop_loss_bps=800)
    start = date(2026, 7, 1)
    sample = _sample(
        sessions=70,
        start=start,
        symbols=("603826",),
        changes={
            (13, "603826"): {
                "open": 7.0,
                "high": 7.1,
                "low": 6.9,
                "close": 7.0,
            },
        },
        state_changes={(13, "603826"): {"limit_up": 8, "limit_down": 6.5}},
    )
    execution = _execution()
    selection = _selection()
    frozen = _frozen(
        tmp_path,
        protocol_data,
        sample,
        execution,
        selection,
        exit_rule=rule,
        data_cutoff=date(2026, 12, 31),
    )
    signal = Signal(symbol="603826", signal_date=sample.calendar[0])

    result = run_exit_portfolio(
        sample,
        frozen,
        execution,
        selection,
        exit_rule=rule,
        binding=_binding(frozen, rule),
        signals=(signal,),
    )

    assert [event.reasons for event in result.events] == [("holding_backstop",)]
    assert result.events[0].trigger_date == sample.calendar[60]
    assert result.account.trades[0].exit_date == sample.calendar[61]
    assert len(result.stop_skips) == 1
    assert "603826" in result.stop_skips[0].reason
    assert "2026-07-14" in result.stop_skips[0].reason


def test_stop_skips_a_corporate_action_that_was_not_known_by_the_session(
    tmp_path, protocol_data
):
    rule = ExitRule(kind="close_stop", stop_loss_bps=800)
    start = date(2025, 1, 6)
    sample = _sample(
        sessions=8,
        start=start,
        changes={
            (2, "AAA"): {
                "open": 8.80,
                "high": 8.90,
                "low": 8.70,
                "close": 8.80,
            },
        },
        state_changes={(2, "AAA"): {"limit_up": 10, "limit_down": 8.5}},
        actions=(
            {
                "symbol": "AAA",
                "ex_date": start + timedelta(days=2),
                "available_on": start + timedelta(days=5),
                "cash_per_share": 0.5,
                "pay_date": start + timedelta(days=6),
            },
        ),
    )
    execution = _execution()
    selection = _selection()
    frozen = _frozen(
        tmp_path,
        protocol_data,
        sample,
        execution,
        selection,
        exit_rule=rule,
    )
    signal = Signal(symbol="AAA", signal_date=sample.calendar[0])

    result = run_exit_portfolio(
        sample,
        frozen,
        execution,
        selection,
        exit_rule=rule,
        binding=_binding(frozen, rule),
        signals=(signal,),
    )

    assert result.events == ()
    assert result.account.trades[0].status == "open"
    assert any("not_known" in skip.reason for skip in result.stop_skips)
