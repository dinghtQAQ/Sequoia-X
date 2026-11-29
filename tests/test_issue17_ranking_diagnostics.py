"""#17 排序诊断：只读完整账本的公开 seam。"""

from __future__ import annotations

import importlib.util
import json
import math
from datetime import date, timedelta
from pathlib import Path

import pytest

from sequoia_x.research.portfolio import (
    PortfolioPolicy,
    PortfolioResult,
    PortfolioTrade,
    run_portfolio,
)
from sequoia_x.research.replay import Signal
from tests.research.conftest import protocol_data
from tests.research.test_portfolio import _execution, _frozen, _sample

ROOT = Path(__file__).resolve().parents[1]
TOOL = ROOT / "tools/issue17_ranking_diagnostics.py"
DAYS = tuple(date(2024, 1, 1) + timedelta(days=index) for index in range(6))


def _load_tool():
    spec = importlib.util.spec_from_file_location("issue17_ranking_diagnostics_test", TOOL)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


TOOL_MODULE = _load_tool()


class _RankedPolicy(PortfolioPolicy):
    rule: str
    ascending: bool
    scores: dict[str, float | None]

    def ordered_signals(self, signals, session):
        control = super().ordered_signals(signals, session)
        positions = {signal.signal_id: index for index, signal in enumerate(control)}

        def key(signal):
            value = self.scores.get(signal.signal_id)
            missing = value is None or not math.isfinite(value)
            signed = 0.0 if missing else (-value if not self.ascending else value)
            return (missing, signed, positions[signal.signal_id])

        return sorted(control, key=key)


def _ranked_policy(
    neutral: PortfolioPolicy, rule: str, ascending: bool, features
) -> _RankedPolicy:
    def score(signal_id: str) -> float | None:
        value = features.get(signal_id, {}).get(rule)
        return value if value is not None and math.isfinite(value) else None

    return _RankedPolicy(
        daily_entry_slots=neutral.daily_entry_slots,
        selection=neutral.selection,
        seed=neutral.seed,
        rule=rule,
        ascending=ascending,
        scores={signal_id: score(signal_id) for signal_id in features},
    )


def _trade(
    signal: Signal,
    status: str,
    net_return: float | None = None,
    quantity: int = 100,
) -> PortfolioTrade:
    index = DAYS.index(signal.signal_date)
    net_pnl = None if net_return is None else net_return * 1_000
    return PortfolioTrade(
        trade_id="lot:" + signal.signal_id,
        signal_id=signal.signal_id,
        episode_id=None,
        symbol=signal.symbol,
        strategy="ma",
        signal_date=signal.signal_date,
        entry_date=None if status == "unfilled" else DAYS[index + 1],
        exit_date=DAYS[-1] if status == "closed" else None,
        status=status,
        entry_quantity=0 if status == "unfilled" else quantity,
        remaining_quantity=quantity if status == "open" else 0,
        entry_cash=0 if status == "unfilled" else quantity * 10,
        exit_cash=0 if net_return is None else quantity * 10 * (1 + net_return),
        distributions=0,
        total_costs=0,
        net_pnl=net_pnl,
        net_return=net_return,
        unrealized_pnl=0,
    )


def _account(
    template: PortfolioResult,
    policy: PortfolioPolicy,
    signals: tuple[Signal, ...],
    trades: tuple[PortfolioTrade, ...],
    days: tuple[date, ...] = DAYS,
) -> PortfolioResult:
    return template.model_copy(
        update={
            "selection_policy_id": policy.policy_id,
            "signals": signals,
            "trades": trades,
            "daily_nav": template.daily_nav[: len(days)],
        }
    )


@pytest.fixture
def template(tmp_path):
    sample = _sample(sessions=6)
    execution = _execution()
    policy = PortfolioPolicy(daily_entry_slots=2, selection="symbol_order", seed=7)
    frozen = _frozen(
        tmp_path,
        getattr(protocol_data, "__wrapped__")(),
        sample,
        execution,
        policy,
    )
    return run_portfolio(sample, frozen, execution, policy, signals=())


def _known_case(template):
    signals = tuple(
        Signal(symbol=symbol, signal_date=DAYS[index])
        for symbol, index in (
            ("AAA", 0),
            ("BBB", 0),
            ("CCC", 0),
            ("DDD", 0),
            ("EEE", 1),
            ("FFF", 1),
            ("GGG", 2),
            ("HHH", 2),
        )
    )
    a, b, c, d, e, f, g, h = signals
    rules = ("turnover_desc", "intraday_strength_desc", "intraday_range_asc")
    values = {
        a.signal_id: (10, 0.01, 0.02),
        b.signal_id: (20, 0.02, 0.03),
        c.signal_id: (30, 0.03, 0.04),
        d.signal_id: (None, 0.04, 0.05),
        e.signal_id: (5, -0.01, 0.05),
        f.signal_id: (15, 0.04, 0.06),
        g.signal_id: (None, 0.0, 0.1),
        h.signal_id: (None, -0.02, 0.2),
    }
    features = {
        signal_id: dict(zip(rules, row)) for signal_id, row in values.items()
    }
    neutral = PortfolioPolicy(daily_entry_slots=2, selection="symbol_order", seed=7)
    ranked = _ranked_policy(neutral, "turnover_desc", False, features)
    baseline = _account(
        template,
        neutral,
        signals,
        (
            _trade(a, "closed", 0.0),
            _trade(b, "open"),
            _trade(c, "closed", 0.2),
            _trade(d, "unfilled"),
            _trade(e, "closed", -0.03),
            _trade(f, "closed", 0.1),
            _trade(g, "closed", 0.05),
            _trade(h, "open"),
        ),
    )
    candidate = _account(
        template,
        ranked,
        signals,
        (
            _trade(a, "closed", -0.1),
            _trade(b, "closed", 0.1),
            _trade(c, "closed", 0.2),
            _trade(d, "open"),
            _trade(e, "closed", -0.05),
            _trade(f, "closed", 0.1),
            _trade(g, "closed", 0.05),
            _trade(h, "closed", -0.05),
        ),
    )
    return baseline, candidate, neutral, ranked, features


def test_known_accounts_report_compact_groups_correlation_top_k_and_exposure(template):
    baseline, candidate, neutral, ranked, features = _known_case(template)

    report = TOOL_MODULE.ranking_diagnostics(
        baseline, candidate, neutral, ranked, features, "turnover_desc"
    )

    groups = report["groups"]["by_group"]
    assert (groups["top_k_scored"]["pool_signal_count"], groups["remaining_scored"][
        "pool_signal_count"
    ], groups["unscored"]["pool_signal_count"]) == (4, 1, 3)
    assert groups["top_k_scored"]["baseline"]["closed_trades"] == 3
    assert groups["top_k_scored"]["baseline"]["average_denominator"] == 3
    assert groups["top_k_scored"]["baseline"]["average_net_return_after_costs"] == pytest.approx(
        0.09
    )
    assert groups["remaining_scored"]["baseline"][
        "average_net_return_after_costs"
    ] == pytest.approx(0.0)
    assert groups["unscored"]["baseline"]["average_net_pnl_after_costs"] == pytest.approx(50.0)
    assert groups["top_k_scored"]["candidate"]["closed_trades"] == 4
    assert groups["top_k_scored"]["candidate"]["average_net_return_after_costs"] == pytest.approx(
        0.35 / 4
    )
    assert groups["remaining_scored"]["candidate"]["average_net_pnl_after_costs"] == pytest.approx(
        -100.0
    )
    assert groups["unscored"]["candidate"]["closed_trades"] == 2
    assert groups["unscored"]["candidate"]["average_net_pnl_after_costs"] == pytest.approx(0.0)
    assert len(groups["top_k_scored"]["candidate"]["example_trade_ids"]) == 2

    correlation = report["rank_correlation"]
    assert correlation["estimate"] == pytest.approx(1.0)
    assert correlation["display"] != "NA"
    assert correlation["eligible_dates"] == 2
    assert correlation["signal_dates"] == 3
    assert correlation["coverage"] == pytest.approx(2 / 3)
    assert correlation["closed_trades_used"] == 5
    assert correlation["trade_coverage"] == pytest.approx(5 / 7)
    assert correlation["tied_score_dates"] == 0
    assert correlation["missing_reason_counts"] == {
        "fewer_than_two_scored_closed_trades": 1
    }

    top_k = report["top_k"]
    assert top_k["summary"]["signal_dates"] == 3
    assert top_k["summary"]["competitive_dates"] == 1
    assert top_k["summary"]["changed_head_dates"] == 1
    assert top_k["summary"]["overlap_count"] == 5
    assert top_k["summary"]["head_slots"] == 6
    assert top_k["summary"]["mean_head_overlap_fraction"] == pytest.approx(5 / 6)
    assert top_k["summary"]["competitive_mean_head_overlap_fraction"] == pytest.approx(0.5)
    assert top_k["actual"]["candidate"]["closed_trades_in_neutral_head"] == 6
    assert top_k["actual"]["baseline"]["filled_entries_in_ranked_head"] == 6
    entries = top_k["entry_comparison"]
    assert entries["baseline_only"]["count"] == 0
    assert entries["candidate_only"] == {
        "count": 1,
        "entries": [
            {
                "signal_id": candidate.signals[3].signal_id,
                "symbol": "DDD",
                "signal_date": DAYS[0].isoformat(),
                "entry_quantity": 100,
            }
        ],
    }

    exposure = report["exposure"]["features"]
    assert set(exposure) == {
        "turnover_desc",
        "intraday_strength_desc",
        "intraday_range_asc",
    }
    assert exposure["turnover_desc"]["baseline"]["entered_signal_count"] == 7
    assert exposure["turnover_desc"]["baseline"]["covered"] == 5
    assert exposure["turnover_desc"]["baseline"]["coverage"] == pytest.approx(5 / 7)
    assert exposure["turnover_desc"]["baseline"]["mean"] == pytest.approx(16.0)
    assert exposure["turnover_desc"]["candidate"]["covered"] == 5
    assert exposure["turnover_desc"]["candidate"]["coverage"] == pytest.approx(5 / 8)
    assert exposure["turnover_desc"]["candidate"]["mean"] == pytest.approx(16.0)
    assert exposure["turnover_desc"]["change"] == pytest.approx(0.0)
    assert exposure["intraday_strength_desc"]["baseline"]["mean"] == pytest.approx(0.01)
    assert exposure["intraday_strength_desc"]["candidate"]["mean"] == pytest.approx(0.11 / 8)
    assert report["exposure"]["industry"] is None
    assert report["exposure"]["market_cap"] is None
    assert report["exposure"]["unavailable_reasons"]["industry"]
    assert report["exposure"]["unavailable_reasons"]["market_cap"]
    assert "选择性" in report["notes"]
    json.dumps(report, allow_nan=False)


def test_entry_comparison_uses_completed_entries_by_signal(template):
    _, candidate_base, neutral, ranked, features = _known_case(template)
    signals = candidate_base.signals
    a, b, c, d, e, f, g, h = signals
    baseline = _account(
        template,
        neutral,
        signals,
        (
            _trade(a, "closed", 0.1),
            _trade(b, "closed", 0.1),
            _trade(c, "closed", 0.1),
            _trade(d, "closed", 0.1),
            _trade(e, "open"),
            _trade(f, "unfilled"),
            _trade(g, "unfilled"),
            _trade(h, "unfilled"),
        ),
    )
    candidate = _account(
        template,
        ranked,
        signals,
        (
            _trade(a, "closed", 0.1),
            _trade(b, "closed", 0.1),
            _trade(c, "closed", 0.1),
            _trade(d, "unfilled"),
            _trade(e, "closed", -0.05, quantity=200),
            _trade(f, "closed", 0.1),
            _trade(g, "unfilled"),
            _trade(h, "unfilled"),
        ),
    )

    report = TOOL_MODULE.ranking_diagnostics(
        baseline, candidate, neutral, ranked, features, "turnover_desc"
    )

    entries = report["top_k"]["entry_comparison"]
    assert entries["baseline_entry_signal_count"] == 5
    assert entries["candidate_entry_signal_count"] == 5
    assert entries["common_entry_signal_count"] == 4
    assert entries["unchanged_quantity_signal_count"] == 3
    assert entries["baseline_only"] == {
        "count": 1,
        "entries": [
            {
                "signal_id": d.signal_id,
                "symbol": "DDD",
                "signal_date": DAYS[0].isoformat(),
                "entry_quantity": 100,
            }
        ],
    }
    assert entries["candidate_only"] == {
        "count": 1,
        "entries": [
            {
                "signal_id": f.signal_id,
                "symbol": "FFF",
                "signal_date": DAYS[1].isoformat(),
                "entry_quantity": 100,
            }
        ],
    }
    assert entries["quantity_changes"] == {
        "count": 1,
        "entries": [
            {
                "signal_id": e.signal_id,
                "symbol": "EEE",
                "signal_date": DAYS[1].isoformat(),
                "baseline_entry_quantity": 100,
                "candidate_entry_quantity": 200,
                "entry_quantity_delta": 100,
            }
        ],
    }
    json.dumps(report, allow_nan=False)


def test_empty_ledgers_report_nulls_na_and_zero_denominators(template):
    neutral = PortfolioPolicy(daily_entry_slots=2, selection="symbol_order", seed=7)
    ranked = _ranked_policy(neutral, "turnover_desc", False, {})
    baseline = _account(template, neutral, (), ())
    candidate = _account(template, ranked, (), ())

    report = TOOL_MODULE.ranking_diagnostics(
        baseline, candidate, neutral, ranked, {}, "turnover_desc"
    )

    for group in report["groups"]["by_group"].values():
        assert group["pool_signal_count"] == 0
        for account in ("baseline", "candidate"):
            assert group[account]["closed_trades"] == 0
            assert group[account]["average_denominator"] == 0
            assert group[account]["average_net_return_after_costs"] is None
            assert group[account]["average_net_pnl_after_costs"] is None
    assert report["rank_correlation"]["estimate"] is None
    assert report["rank_correlation"]["display"] == "NA"
    assert report["rank_correlation"]["coverage"] is None
    assert report["top_k"]["summary"]["signal_dates"] == 0
    assert report["top_k"]["summary"]["mean_head_overlap_fraction"] is None
    assert report["exposure"]["features"]["turnover_desc"]["baseline"] == {
        "entered_signal_count": 0,
        "covered": 0,
        "coverage": None,
        "mean": None,
    }
    json.dumps(report, allow_nan=False)


def test_ties_use_average_ranks_and_invalid_values_are_unscored(template):
    signals = tuple(
        Signal(symbol=symbol, signal_date=DAYS[0])
        for symbol in ("AAA", "BBB", "CCC", "DDD")
    )
    a, b, c, d = signals
    features = {
        a.signal_id: {
            "turnover_desc": 10,
            "intraday_strength_desc": 0.1,
            "intraday_range_asc": None,
        },
        b.signal_id: {
            "turnover_desc": 10,
            "intraday_strength_desc": None,
            "intraday_range_asc": 0.2,
        },
        c.signal_id: {
            "turnover_desc": None,
            "intraday_strength_desc": 0.0,
            "intraday_range_asc": 0.3,
        },
        d.signal_id: {
            "turnover_desc": float("inf"),
            "intraday_strength_desc": 0.0,
            "intraday_range_asc": 0.4,
        },
    }
    neutral = PortfolioPolicy(daily_entry_slots=2, selection="symbol_order", seed=7)
    ranked = _ranked_policy(neutral, "turnover_desc", False, features)
    candidate = _account(
        template,
        ranked,
        signals,
        (
            _trade(a, "closed", 0.2),
            _trade(b, "closed", -0.1),
            _trade(c, "closed", 0.3),
            _trade(d, "closed", 0.4),
        ),
    )
    baseline = _account(template, neutral, signals, ())

    report = TOOL_MODULE.ranking_diagnostics(
        baseline,
        candidate,
        neutral,
        ranked,
        features,
        "turnover_desc",
    )

    assert report["groups"]["by_group"]["top_k_scored"]["pool_signal_count"] == 2
    assert report["groups"]["by_group"]["unscored"]["pool_signal_count"] == 2
    assert report["rank_correlation"]["estimate"] is None
    assert report["rank_correlation"]["display"] == "NA"
    assert report["rank_correlation"]["tied_score_dates"] == 1
    assert report["rank_correlation"]["missing_reason_counts"] == {"constant_rank": 1}
    assert report["exposure"]["features"]["turnover_desc"]["candidate"][
        "coverage"
    ] == pytest.approx(0.5)
    json.dumps(report, allow_nan=False)


def test_range_ascending_negates_scores_for_correlation(template):
    signals = tuple(
        Signal(symbol=symbol, signal_date=DAYS[0])
        for symbol in ("AAA", "BBB", "CCC")
    )
    a, b, c = signals
    features = {
        a.signal_id: {
            "turnover_desc": 3,
            "intraday_strength_desc": 0.1,
            "intraday_range_asc": 0.01,
        },
        b.signal_id: {
            "turnover_desc": 2,
            "intraday_strength_desc": 0.2,
            "intraday_range_asc": 0.02,
        },
        c.signal_id: {
            "turnover_desc": 1,
            "intraday_strength_desc": 0.3,
            "intraday_range_asc": 0.03,
        },
    }
    neutral = PortfolioPolicy(daily_entry_slots=2, selection="symbol_order", seed=7)
    ranked = _ranked_policy(neutral, "intraday_range_asc", True, features)
    account = _account(
        template,
        ranked,
        signals,
        (
            _trade(a, "closed", 0.2),
            _trade(b, "closed", 0.1),
            _trade(c, "closed", -0.1),
        ),
    )
    baseline = _account(template, neutral, signals, ())

    report = TOOL_MODULE.ranking_diagnostics(
        baseline,
        account,
        neutral,
        ranked,
        features,
        "intraday_range_asc",
    )

    assert report["rank_correlation"]["estimate"] == pytest.approx(1.0)


def test_signal_features_do_not_change_legacy_exposure_summary(template):
    from sequoia_x.research.ranking import RANKING_RULES

    baseline, candidate, neutral, ranked, features = _known_case(template)
    legacy = TOOL_MODULE.ranking_diagnostics(
        baseline, candidate, neutral, ranked, features, "turnover_desc"
    )
    extended = {
        signal_id: {
            **values,
            "ma_relative_volume_desc": float(index + 1),
            "flag_consolidation_10d_asc": 1 + index / 100,
        }
        for index, (signal_id, values) in enumerate(features.items())
    }

    report = TOOL_MODULE.ranking_diagnostics(
        baseline, candidate, neutral, ranked, extended, "turnover_desc"
    )

    assert RANKING_RULES == (
        "turnover_desc",
        "intraday_strength_desc",
        "intraday_range_asc",
    )
    assert set(report["exposure"]["features"]) == set(RANKING_RULES)
    assert report == legacy


@pytest.mark.parametrize(
    ("rule", "ascending", "direction"),
    (
        ("ma_relative_volume_desc", False, "descending"),
        ("flag_consolidation_10d_asc", True, "ascending"),
    ),
)
def test_signal_rule_diagnostics_use_registered_direction(
    template, rule: str, ascending: bool, direction: str
):
    from sequoia_x.research.ranking import RANKING_RULES

    baseline, candidate, neutral, _, features = _known_case(template)
    extended = {
        signal_id: {
            **values,
            "ma_relative_volume_desc": float(index + 1),
            "flag_consolidation_10d_asc": 1 + index / 100,
        }
        for index, (signal_id, values) in enumerate(features.items())
    }
    ranked = _ranked_policy(neutral, rule, ascending, extended)
    candidate = candidate.model_copy(update={"selection_policy_id": ranked.policy_id})

    report = TOOL_MODULE.ranking_diagnostics(
        baseline,
        candidate,
        neutral,
        ranked,
        extended,
        rule,
    )

    assert report["rule"] == rule
    assert report["direction"] == direction
    assert set(report["exposure"]["features"]) == set(RANKING_RULES + (rule,))
    assert report["exposure"]["features"][rule]["baseline"]["covered"] == 7


def test_rejects_unsupported_rule_and_policy_pool_or_calendar_mismatch(template):
    baseline, candidate, neutral, ranked, features = _known_case(template)

    with pytest.raises(ValueError, match="rule"):
        TOOL_MODULE.ranking_diagnostics(
            baseline, candidate, neutral, ranked, features, "unknown_desc"
        )

    smaller = PortfolioPolicy(daily_entry_slots=1, selection="symbol_order", seed=7)
    smaller_candidate = candidate.model_copy(update={"selection_policy_id": smaller.policy_id})
    with pytest.raises(ValueError, match="daily_entry_slots"):
        TOOL_MODULE.ranking_diagnostics(
            baseline, smaller_candidate, neutral, smaller, features, "turnover_desc"
        )

    missing_pool = candidate.model_copy(update={"signals": candidate.signals[:-1]})
    with pytest.raises(ValueError, match="signal pool"):
        TOOL_MODULE.ranking_diagnostics(
            baseline, missing_pool, neutral, ranked, features, "turnover_desc"
        )

    shorter_calendar = _account(
        template, ranked, candidate.signals, candidate.trades, DAYS[:-1]
    )
    with pytest.raises(ValueError, match="calendar"):
        TOOL_MODULE.ranking_diagnostics(
            baseline, shorter_calendar, neutral, ranked, features, "turnover_desc"
        )
