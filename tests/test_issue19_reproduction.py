"""Reproduction identity and evidence-compaction contracts for Issue #19."""

import copy
import json
from pathlib import Path

import pytest

from sequoia_x.research.exit_portfolio import run_exit_portfolio
from sequoia_x.research.exit_rules import ExitRule
from sequoia_x.research.portfolio import run_portfolio
from sequoia_x.research.replay import Signal
from tests.research.conftest import protocol_data as _protocol_data_fixture
from tests.research.test_issue19_exit_rules import (
    _binding,
    _execution,
    _frozen,
    _sample,
    _selection,
)
from tools.evaluate_issue19 import (
    REVISION_PATH,
    _capital_release,
    compact_summary,
    result_evidence,
    validate_revision,
)


@pytest.fixture
def protocol_data():
    return _protocol_data_fixture.__wrapped__()


def _minimal_summary() -> dict:
    account = {
        "strategy_version": "ma-v1+issue19-min-original-fixed_40",
        "protocol_id": "candidate-protocol",
        "data_snapshot_id": "sha256:snapshot",
        "execution_policy_id": "execution",
        "selection_policy_id": "selection",
        "initial_capital_cny": 100000,
        "window": {"start": "2025-01-01", "end": "2026-11-06"},
        "metrics": {
            "portfolio_net_return": 0.1,
            "annualized_net_return": 0.05,
            "net_win_rate": 0.5,
            "net_expectancy": 10,
            "max_drawdown": 0.1,
            "open_exposure": 0.2,
            "total_costs": 100,
        },
        "coverage": {
            "total_sessions": 446,
            "raw_signal_count": 2,
            "signal_dates": ["2025-01-02"],
            "accepted_entry_orders": 2,
            "filled_entries": 1,
            "unfilled_entries": 1,
            "closed_trade_count": 1,
            "open_lots": 0,
            "stale_valuation_dates": [],
        },
        "data_evidence_kind": "observed",
        "data_qualified": False,
        "execution_qualified": False,
        "qualification_reasons": ["coverage"],
        "execution_reasons": [],
        "exit_rule": {"kind": "fixed_sessions", "fixed_sessions": 40},
        "exit_policy_id": "rule",
        "exit_event_count": 1,
        "open_at_end": {
            "market_value_cny": 0,
            "receivables_value_cny": 0,
            "nav_cny": 110000,
            "lots": [],
        },
        "cash_outcomes": {"ending_cash_cny": 110000},
        "tail_risk": {"worst_single_trade_net_pnl": -1},
        "known_gap_exposure": {"has_exposure": False},
        "stop_skips": [],
        "artifacts": {"account": {"path": "/private/tmp/a/account.json"}},
    }
    return {
        "schema_version": 1,
        "study_id": "issue19-exit-rules-v1",
        "evidence_kind": "exploratory_historical_simulation",
        "baseline_id": "B0-20261115-v1",
        "window": {"start": "2025-01-01", "end": "2026-11-06"},
        "session_count": 446,
        "historical_exposure": {
            "prior": [],
            "current_run": [],
            "note": "synthetic",
        },
        "plan": {"sha256": "c31e2c5e"},
        "input_binding": {
            "identity_sha256": "input-identity",
            "plan_sha256": "c31e2c5e",
            "revision_sha256": "revision",
        },
        "comparisons": [
            {
                "cash_model": "min",
                "strategy": "ma",
                "cost_id": "original",
                "kind": "fixed_40",
                "baseline": copy.deepcopy(account),
                "candidate": copy.deepcopy(account),
                "delta_candidate_minus_baseline": {"portfolio_net_return": 0.01},
                "tail_risk_delta": {},
                "capital_release": {"early_exit_count": 1, "details": []},
                "adjusted_intervals": {"candidate_win_rate": {"lower": 0.4}},
                "necessary_conditions": {"maximum_drawdown": {"passed": True}},
                "eligibility": {"confirmation_eligible": False},
                "positive_net_gain": True,
                "conclusion": "evidence insufficient",
                "reasons": ["exploratory"],
                "exit_event_diagnostics": [],
            }
        ],
        "cost_pressure_checks": [],
        "reference_gates": {"formal_confirmation_possible": False},
        "risk_warning_limit_change": {"on_session": "2026-07-06"},
        "known_gap_exposure": {"has_exposure": False},
        "deployed_flag_rebound_interaction": {"formal_confirmation": "optional skipped"},
        "source_limitations": [],
        "known_dataset_gaps": [],
        "eligibility": {"confirmation_eligible": False},
        "joint_power": None,
        "joint_power_reason": "synthetic",
        "confirmation_status": "not formally confirmed",
        "evidence_status": {
            "historical_simulation": "produced",
            "paper_trading": "none",
            "live_fills": "none",
        },
        "adoption_recorded": False,
        "conclusion": "evidence insufficient",
        "runtime": {"out": "/private/tmp/run-a", "now": "2026-12-05T00:00:00Z"},
    }


def test_result_evidence_ignores_paths_and_clock_metadata():
    first = _minimal_summary()
    second = _minimal_summary()
    second["runtime"] = {"out": "/private/tmp/run-b", "now": "2026-12-06T00:00:00Z"}
    second["input_binding"]["path"] = "/private/tmp/run-b/inputs.json"
    second["comparisons"][0]["baseline"]["artifacts"] = {
        "account": {"path": "/private/tmp/run-b/account.json"}
    }
    second["comparisons"][0]["candidate"]["artifacts"] = {
        "account": {"path": "/private/tmp/run-b/candidate.json"}
    }

    assert result_evidence(first) == result_evidence(second)
    assert result_evidence(first)["sha256"] == result_evidence(second)["sha256"]


def test_compact_summary_drops_paths_and_large_signal_date_lists(tmp_path: Path):
    summary = _minimal_summary()
    evidence = result_evidence(summary)
    summary["result_evidence"] = evidence
    path = tmp_path / "summary.json"
    path.write_text(json.dumps(summary), encoding="utf8")

    compact = compact_summary(path)

    assert compact["result_evidence"]["sha256"] == evidence["sha256"]
    assert "signal_dates" not in compact["comparisons"][0]["baseline"]["coverage"]
    assert "artifacts" not in compact["comparisons"][0]["baseline"]
    assert "path" not in compact["full_summary"]


def test_revision_keeps_frozen_parameters_and_records_prior_evidence():
    revision = json.loads(REVISION_PATH.read_text(encoding="utf8"))
    assert revision["prior_plan"]["sha256"] == (
        "c31e2c5e04dd798df08fff45482f3838f7b0ef30c7d34540a2b9707c72243177"
    )
    assert revision["prior_defect_evidence"]["summary_sha256"] == (
        "d85d88bedf5d3a2eb7d093a89e7546e0094694cfb7407cc635cd58accb426f1d"
    )
    assert revision["unchanged"]["fixed_sessions"] == 40
    assert revision["unchanged"]["stop_loss_bps"] == 800
    assert revision["unchanged"]["window"] == {
        "start": "2025-01-01",
        "end": "2026-11-06",
    }
    assert revision["unchanged"]["thresholds"]["maximum_drawdown"] == 0.2
    assert revision["unchanged"]["resampling"] == {
        "block_sessions": 90,
        "resamples": 20000,
        "seed": 20261130,
    }
    validate_revision(revision)


def test_capital_release_reports_exit_and_next_session_cash(tmp_path, protocol_data):
    rule = ExitRule(kind="fixed_sessions", fixed_sessions=40)
    sample = _sample(sessions=70)
    execution = _execution()
    selection = _selection()
    baseline_frozen = _frozen(tmp_path, protocol_data, sample, execution, selection)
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

    release = _capital_release(baseline, candidate, ())
    detail = release["details"][0]

    assert detail["cash_on_exit_session_cny"] is not None
    assert detail["available_cash_on_exit_session_cny"] is not None
    assert detail["frozen_cash_on_exit_session_cny"] is not None
    assert detail["cash_on_next_session_cny"] is not None
    assert detail["available_cash_on_next_session_cny"] is not None
    assert detail["frozen_cash_on_next_session_cny"] is not None


def test_revision_path_is_repository_relative():
    assert REVISION_PATH.is_file()
    assert REVISION_PATH.parent == Path(__file__).resolve().parents[1] / "examples"
