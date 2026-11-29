"""研究排序只比较预先登记的简单规则；合成行情不构成收益证据。"""

from datetime import date, timedelta
from math import inf
from typing import Literal

import pytest

from sequoia_x.research.dataset import DailyBar, DatasetSnapshot
from sequoia_x.research.replay import Signal


def _snapshot(bars: tuple[DailyBar, ...]) -> DatasetSnapshot:
    calendar = tuple(sorted({bar.date for bar in bars}))
    return DatasetSnapshot.model_validate(
        {
            "manifest": {
                "source": "synthetic-ranking-example",
                "source_version": "1",
                "universe_id": "synthetic-ranking-universe",
                "symbols": tuple(sorted({bar.symbol for bar in bars})),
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
        }
    )


def _bar(
    symbol: str,
    session: date,
    *,
    available_on: date | None = None,
    open_price: float | None = 10,
    high: float | None = 12,
    low: float | None = 9,
    close: float | None = 11,
    volume: float | None = 100,
    status: Literal["trading", "suspended", "missing", "anomalous"] = "trading",
    price_basis: Literal["raw", "back_adjusted", "forward_adjusted"] = "raw",
) -> DailyBar:
    return DailyBar(
        symbol=symbol,
        date=session,
        available_on=available_on or session,
        open=open_price,
        high=high,
        low=low,
        close=close,
        volume=volume,
        status=status,
        price_basis=price_basis,
    )


def test_ranking_features_use_only_signal_day_raw_bars_known_at_signal_date() -> None:
    from sequoia_x.research.ranking import (
        RANKING_RULES,
        SIGNAL_RANKING_RULES,
        ranking_features,
    )

    first = date(2024, 1, 2)
    second = first + timedelta(days=1)
    signals = (
        Signal(symbol="AAA", signal_date=first),
        Signal(symbol="AAA", signal_date=second),
        Signal(symbol="BBB", signal_date=first),
        Signal(symbol="CCC", signal_date=first),
        Signal(symbol="DDD", signal_date=first),
        Signal(symbol="EEE", signal_date=first),
        Signal(symbol="FFF", signal_date=first),
        Signal(symbol="GGG", signal_date=first),
    )
    sample = _snapshot(
        (
            _bar("AAA", first, close=11, volume=100),
            _bar("AAA", second, open_price=20, close=24, high=25, low=19, volume=50),
            _bar("BBB", first, available_on=second),
            _bar("CCC", first, status="suspended"),
            _bar("DDD", first, price_basis="back_adjusted"),
            _bar("FFF", first, high=8, low=9),
            _bar("GGG", first, volume=None),
        )
    )

    values = ranking_features(sample, signals)

    assert RANKING_RULES == (
        "turnover_desc",
        "intraday_strength_desc",
        "intraday_range_asc",
    )
    assert SIGNAL_RANKING_RULES == (
        "ma_relative_volume_desc",
        "flag_consolidation_10d_asc",
    )
    all_rules = RANKING_RULES + SIGNAL_RANKING_RULES
    assert set(values) == {signal.signal_id for signal in signals}
    assert all(set(features) == set(all_rules) for features in values.values())
    assert {
        rule: values[signals[0].signal_id][rule] for rule in RANKING_RULES
    } == {
        "turnover_desc": 1100,
        "intraday_strength_desc": pytest.approx(0.1),
        "intraday_range_asc": pytest.approx(12 / 9 - 1),
    }
    assert {
        rule: values[signals[1].signal_id][rule] for rule in RANKING_RULES
    } == {
        "turnover_desc": 1200,
        "intraday_strength_desc": pytest.approx(0.2),
        "intraday_range_asc": pytest.approx(25 / 19 - 1),
    }
    assert all(
        value is None
        for signal in signals[2:6]
        for value in values[signal.signal_id].values()
    )
    assert {
        rule: values[signals[6].signal_id][rule] for rule in RANKING_RULES
    } == {
        "turnover_desc": 1100,
        "intraday_strength_desc": pytest.approx(0.1),
        "intraday_range_asc": None,
    }
    assert {
        rule: values[signals[7].signal_id][rule] for rule in RANKING_RULES
    } == {
        "turnover_desc": None,
        "intraday_strength_desc": pytest.approx(0.1),
        "intraday_range_asc": pytest.approx(12 / 9 - 1),
    }
    assert all(
        values[signal.signal_id][rule] is None
        for signal in signals
        for rule in SIGNAL_RANKING_RULES
    )


def test_ranking_features_reject_non_finite_values_without_dropping_candidates() -> None:
    from sequoia_x.research.ranking import ranking_features

    session = date(2024, 1, 2)
    valid = _snapshot((_bar("AAA", session),))
    invalid = DailyBar.model_construct(
        symbol="AAA",
        date=session,
        available_on=session,
        open=inf,
        high=inf,
        low=0,
        close=inf,
        volume=inf,
        status="trading",
        price_basis="raw",
        indicator_open=None,
        indicator_high=None,
        indicator_low=None,
        indicator_close=None,
        indicator_available_on=None,
    )
    sample = valid.model_copy(update={"bars": (invalid,)})
    signal = Signal(symbol="AAA", signal_date=session)

    values = ranking_features(sample, (signal,))

    assert set(values[signal.signal_id]) == {
        "turnover_desc",
        "intraday_strength_desc",
        "intraday_range_asc",
        "ma_relative_volume_desc",
        "flag_consolidation_10d_asc",
    }
    assert all(value is None for value in values[signal.signal_id].values())


def test_signal_ranking_features_score_only_matching_strategy_features() -> None:
    from sequoia_x.research.ranking import SIGNAL_RANKING_RULES, ranking_features

    session = date(2024, 1, 2)
    later = session + timedelta(days=1)
    signals = (
        Signal(
            symbol="AAA",
            signal_date=session,
            strategy="ma",
            features={"vol_ma20": 80},
        ),
        Signal(
            symbol="BBB",
            signal_date=session,
            strategy="flag",
            features={"consolidation_ratio": 1.08},
        ),
        Signal(
            symbol="CCC",
            signal_date=session,
            strategy="flag",
            features={"consolidation_ratio": 0.99},
        ),
        Signal(
            symbol="DDD",
            signal_date=session,
            strategy="ma",
            features={"vol_ma20": 100},
        ),
        Signal(
            symbol="EEE",
            signal_date=session,
            strategy="flag",
            features={"consolidation_ratio": 1.05},
        ),
        Signal.model_construct(
            symbol="FFF",
            signal_date=session,
            strategy="ma",
            features={"vol_ma20": inf},
        ),
        Signal.model_construct(
            symbol="GGG",
            signal_date=session,
            strategy="flag",
            features={"consolidation_ratio": inf},
        ),
        Signal(
            symbol="HHH",
            signal_date=session,
            strategy="ma",
            features={"vol_ma20": 0},
        ),
    )
    sample = _snapshot(
        (
            _bar("AAA", session, volume=160),
            _bar("BBB", session),
            _bar("CCC", session),
            _bar("DDD", session, volume=0),
            _bar("EEE", session, available_on=later),
            _bar("FFF", session),
            _bar("GGG", session),
            _bar("HHH", session),
        )
    )

    values = ranking_features(sample, signals)

    assert SIGNAL_RANKING_RULES == (
        "ma_relative_volume_desc",
        "flag_consolidation_10d_asc",
    )
    assert values[signals[0].signal_id]["ma_relative_volume_desc"] == 2
    assert values[signals[0].signal_id]["flag_consolidation_10d_asc"] is None
    assert values[signals[1].signal_id]["flag_consolidation_10d_asc"] == 1.08
    assert values[signals[1].signal_id]["ma_relative_volume_desc"] is None
    assert values[signals[2].signal_id]["flag_consolidation_10d_asc"] is None
    assert values[signals[3].signal_id]["ma_relative_volume_desc"] is None
    assert values[signals[4].signal_id]["flag_consolidation_10d_asc"] is None
    assert values[signals[5].signal_id]["ma_relative_volume_desc"] is None
    assert values[signals[6].signal_id]["flag_consolidation_10d_asc"] is None
    assert values[signals[7].signal_id]["ma_relative_volume_desc"] is None


def test_signal_ranking_features_do_not_score_after_snapshot_cutoff() -> None:
    from sequoia_x.research.ranking import SIGNAL_RANKING_RULES, ranking_features

    first = date(2024, 1, 2)
    later = first + timedelta(days=1)
    signals = (
        Signal(
            symbol="AAA",
            signal_date=later,
            strategy="ma",
            features={"vol_ma20": 100},
        ),
        Signal(
            symbol="BBB",
            signal_date=later,
            strategy="flag",
            features={"consolidation_ratio": 1.05},
        ),
    )
    sample = _snapshot((_bar("AAA", later), _bar("BBB", later)))
    sample = sample.model_copy(
        update={
            "manifest": sample.manifest.model_copy(
                update={"start": first, "end": first, "as_of": first}
            )
        }
    )

    values = ranking_features(sample, signals)

    assert all(
        values[signal.signal_id][rule] is None
        for signal in signals
        for rule in SIGNAL_RANKING_RULES
    )


def test_ranking_features_exclude_bars_after_snapshot_end_or_as_of() -> None:
    from sequoia_x.research.ranking import ranking_features

    start = date(2024, 1, 2)
    end = start
    as_of = start + timedelta(days=1)
    after_as_of = as_of + timedelta(days=1)
    signals = (
        Signal(symbol="AAA", signal_date=start),
        Signal(symbol="AAA", signal_date=as_of),
        Signal(symbol="AAA", signal_date=after_as_of),
    )
    sample = _snapshot(
        (
            _bar("AAA", start),
            _bar("AAA", as_of),
            _bar("AAA", after_as_of),
        )
    )
    sample = sample.model_copy(
        update={
            "manifest": sample.manifest.model_copy(
                update={"start": start, "end": end, "as_of": as_of}
            )
        }
    )

    values = ranking_features(sample, signals)

    assert values[signals[0].signal_id]["turnover_desc"] == 1100
    assert all(
        value is None
        for signal in signals[1:]
        for value in values[signal.signal_id].values()
    )


def test_build_ranking_policy_ranks_each_registered_rule_with_baseline_fallback() -> None:
    from pydantic import ValidationError

    from sequoia_x.research.portfolio import PortfolioPolicy
    from sequoia_x.research.ranking import RANKING_RULES, build_ranking_policy

    session = date(2024, 1, 2)
    signals = (
        Signal(symbol="DDD", signal_date=session),
        Signal(symbol="CCC", signal_date=session),
        Signal(symbol="BBB", signal_date=session),
        Signal(symbol="AAA", signal_date=session),
    )
    features = {
        signals[0].signal_id: {
            "turnover_desc": 20,
            "intraday_strength_desc": 0.2,
            "intraday_range_asc": None,
        },
        signals[1].signal_id: {
            "turnover_desc": 10,
            "intraday_strength_desc": None,
            "intraday_range_asc": 0.1,
        },
        signals[2].signal_id: {
            "turnover_desc": 40,
            "intraday_strength_desc": 0.3,
            "intraday_range_asc": 0.2,
        },
        signals[3].signal_id: {
            "turnover_desc": 20,
            "intraday_strength_desc": 0.4,
            "intraday_range_asc": 0.3,
        },
    }
    neutral = PortfolioPolicy(daily_entry_slots=2, selection="symbol_order", seed=7)
    expected = {
        "turnover_desc": ("BBB", "AAA", "DDD", "CCC"),
        "intraday_strength_desc": ("AAA", "BBB", "DDD", "CCC"),
        "intraday_range_asc": ("CCC", "BBB", "AAA", "DDD"),
    }

    for rule in RANKING_RULES:
        policy = build_ranking_policy(neutral, signals, features, rule)

        ordered = policy.ordered_signals(tuple(reversed(signals)), session)
        assert tuple(signal.symbol for signal in ordered) == expected[rule]
        assert policy.daily_entry_slots == neutral.daily_entry_slots
        assert policy.selection == neutral.selection
        assert policy.seed == neutral.seed
        assert policy.rule == rule
        assert policy.policy_id != neutral.policy_id
        with pytest.raises(ValidationError):
            policy.rule = "turnover_desc"  # type: ignore[misc]

    turnover_policy = build_ranking_policy(neutral, signals, features, "turnover_desc")
    range_policy = build_ranking_policy(neutral, signals, features, "intraday_range_asc")
    assert turnover_policy.policy_id != range_policy.policy_id
    reordered_features = {
        **features,
        signals[2].signal_id: {
            **features[signals[2].signal_id],
            "turnover_desc": 10,
        },
        signals[3].signal_id: {
            **features[signals[3].signal_id],
            "turnover_desc": 100,
        },
    }
    reordered = build_ranking_policy(neutral, signals, reordered_features, "turnover_desc")
    assert reordered.ordered_signals(signals, session)[0].symbol == "AAA"
    assert reordered.policy_id != turnover_policy.policy_id
    no_candidates = build_ranking_policy(neutral, (), {}, "turnover_desc")
    assert no_candidates.ordered_signals((), session) == []
    assert no_candidates.ordered_signals((), session + timedelta(days=1)) == []
    with pytest.raises(ValueError, match="规则"):
        build_ranking_policy(neutral, signals, features, "unknown")


def test_flag_shortlist_rules_rank_by_their_registered_signal_day_scores() -> None:
    from sequoia_x.research.portfolio import PortfolioPolicy
    from sequoia_x.research.ranking import build_ranking_policy, ranking_features

    session = date(2024, 1, 2)
    signals = (
        Signal(
            symbol="AAA",
            signal_date=session,
            strategy="flag",
            features={"consolidation_ratio": 1.2},
        ),
        Signal(
            symbol="BBB",
            signal_date=session,
            strategy="flag",
            features={"consolidation_ratio": 1.05},
        ),
        Signal(
            symbol="CCC",
            signal_date=session,
            strategy="flag",
            features={"consolidation_ratio": 1.1},
        ),
        Signal(
            symbol="DDD",
            signal_date=session,
            strategy="flag",
            features={"consolidation_ratio": 1.01},
        ),
    )
    sample = _snapshot(
        (
            _bar("AAA", session, open_price=10, high=14, low=9, close=13),
            _bar("BBB", session, open_price=10, high=12, low=10, close=10),
            _bar("CCC", session, open_price=10, high=11, low=11, close=12),
        )
    )
    neutral = PortfolioPolicy(daily_entry_slots=1, selection="symbol_order", seed=7)
    features = ranking_features(sample, signals)
    expected = {
        "intraday_strength_desc": ("AAA", "CCC", "BBB", "DDD"),
        "intraday_range_asc": ("CCC", "BBB", "AAA", "DDD"),
        "flag_consolidation_10d_asc": ("BBB", "CCC", "AAA", "DDD"),
    }

    for rule, symbols in expected.items():
        policy = build_ranking_policy(neutral, signals, features, rule)
        ordered = policy.ordered_signals(signals, session)
        assert tuple(signal.symbol for signal in ordered) == symbols


def test_ranking_policy_uses_neutral_order_for_ties_and_missing_scores() -> None:
    from sequoia_x.research.portfolio import PortfolioPolicy
    from sequoia_x.research.ranking import RANKING_RULES, build_ranking_policy

    session = date(2024, 1, 2)
    signals = tuple(
        Signal(symbol=symbol, signal_date=session) for symbol in ("AAA", "BBB", "CCC", "DDD")
    )
    neutral = PortfolioPolicy(daily_entry_slots=1, selection="seeded_shuffle", seed=73)
    baseline = neutral.ordered_signals(signals, session)
    baseline_ids = tuple(signal.signal_id for signal in baseline)
    features = {
        signal.signal_id: {rule: None for rule in RANKING_RULES}
        for signal in signals
    }

    for rule in RANKING_RULES:
        policy = build_ranking_policy(neutral, signals, features, rule)

        ordered = policy.ordered_signals(signals, session)

        assert tuple(signal.signal_id for signal in ordered) == baseline_ids


def test_signal_ranking_policy_ranks_matching_strategy_and_rejects_cross_use() -> None:
    from sequoia_x.research.portfolio import PortfolioPolicy
    from sequoia_x.research.ranking import (
        RANKING_RULES,
        SIGNAL_RANKING_RULES,
        build_ranking_policy,
    )

    session = date(2024, 1, 2)
    ma_signals = tuple(
        Signal(symbol=symbol, signal_date=session, strategy="ma")
        for symbol in ("AAA", "BBB", "CCC")
    )
    flag_signals = tuple(
        Signal(symbol=symbol, signal_date=session, strategy="flag")
        for symbol in ("AAA", "BBB", "CCC")
    )
    all_rules = RANKING_RULES + SIGNAL_RANKING_RULES
    features = {
        signal.signal_id: {rule: 0 for rule in all_rules}
        for signal in (*ma_signals, *flag_signals)
    }
    features[ma_signals[0].signal_id]["ma_relative_volume_desc"] = 1.2
    features[ma_signals[1].signal_id]["ma_relative_volume_desc"] = 2.5
    features[ma_signals[2].signal_id]["ma_relative_volume_desc"] = None
    features[flag_signals[0].signal_id]["flag_consolidation_10d_asc"] = 1.12
    features[flag_signals[1].signal_id]["flag_consolidation_10d_asc"] = 1.03
    features[flag_signals[2].signal_id]["flag_consolidation_10d_asc"] = None
    neutral = PortfolioPolicy(daily_entry_slots=1, selection="symbol_order", seed=7)

    def matching_features(candidates: tuple[Signal, ...]) -> dict:
        return {signal.signal_id: features[signal.signal_id] for signal in candidates}

    ma_policy = build_ranking_policy(
        neutral, ma_signals, matching_features(ma_signals), "ma_relative_volume_desc"
    )
    flag_policy = build_ranking_policy(
        neutral,
        flag_signals,
        matching_features(flag_signals),
        "flag_consolidation_10d_asc",
    )

    assert [signal.symbol for signal in ma_policy.ordered_signals(ma_signals, session)] == [
        "BBB",
        "AAA",
        "CCC",
    ]
    assert [signal.symbol for signal in flag_policy.ordered_signals(flag_signals, session)] == [
        "BBB",
        "AAA",
        "CCC",
    ]
    with pytest.raises(ValueError, match="ma_relative_volume_desc"):
        build_ranking_policy(
            neutral,
            flag_signals,
            matching_features(flag_signals),
            "ma_relative_volume_desc",
        )
    with pytest.raises(ValueError, match="flag_consolidation_10d_asc"):
        build_ranking_policy(
            neutral,
            ma_signals,
            matching_features(ma_signals),
            "flag_consolidation_10d_asc",
        )
    mixed = (*ma_signals[:2], flag_signals[0])
    with pytest.raises(ValueError, match="ma_relative_volume_desc"):
        build_ranking_policy(
            neutral,
            mixed,
            matching_features(mixed),
            "ma_relative_volume_desc",
        )
    with pytest.raises(ValueError, match="ma_relative_volume_desc"):
        ma_policy.ordered_signals(flag_signals, session)


def test_rankings_are_separate_per_signal_date_and_leave_empty_days_empty() -> None:
    from sequoia_x.research.portfolio import PortfolioPolicy
    from sequoia_x.research.ranking import RANKING_RULES, build_ranking_policy

    first = date(2024, 1, 2)
    second = first + timedelta(days=1)
    empty = second + timedelta(days=1)
    signals = (
        Signal(symbol="AAA", signal_date=first),
        Signal(symbol="BBB", signal_date=first),
        Signal(symbol="AAA", signal_date=second),
        Signal(symbol="BBB", signal_date=second),
    )
    features = {
        signals[0].signal_id: {rule: 1 for rule in RANKING_RULES},
        signals[1].signal_id: {rule: 2 for rule in RANKING_RULES},
        signals[2].signal_id: {rule: 2 for rule in RANKING_RULES},
        signals[3].signal_id: {rule: 1 for rule in RANKING_RULES},
    }
    neutral = PortfolioPolicy(daily_entry_slots=1, selection="symbol_order", seed=7)

    policy = build_ranking_policy(neutral, signals, features, "turnover_desc")

    assert [signal.symbol for signal in policy.ordered_signals(signals[:2], first)] == [
        "BBB",
        "AAA",
    ]
    assert [signal.symbol for signal in policy.ordered_signals(signals[2:], second)] == [
        "AAA",
        "BBB",
    ]
    assert policy.ordered_signals((), empty) == []


def test_ranking_policy_rejects_missing_extra_and_duplicate_signal_ids() -> None:
    from sequoia_x.research.portfolio import PortfolioPolicy
    from sequoia_x.research.ranking import RANKING_RULES, build_ranking_policy

    session = date(2024, 1, 2)
    signals = tuple(
        Signal(symbol=symbol, signal_date=session) for symbol in ("AAA", "BBB", "CCC")
    )
    features = {
        signal.signal_id: {rule: float(index) for rule in RANKING_RULES}
        for index, signal in enumerate(signals)
    }
    neutral = PortfolioPolicy(daily_entry_slots=2, selection="symbol_order", seed=7)
    policy = build_ranking_policy(neutral, signals, features, "turnover_desc")

    with pytest.raises(ValueError, match="缺少"):
        policy.ordered_signals(signals[:-1], session)
    extra = Signal(symbol="DDD", signal_date=session)
    with pytest.raises(ValueError, match="额外"):
        policy.ordered_signals((*signals, extra), session)
    with pytest.raises(ValueError, match="重复"):
        policy.ordered_signals((*signals, signals[0]), session)
    with pytest.raises(ValueError, match="缺少"):
        policy.ordered_signals(signals, session + timedelta(days=1))
    with pytest.raises(ValueError, match="缺少"):
        policy.ordered_signals((), session)
    with pytest.raises(ValueError, match="重复"):
        build_ranking_policy(neutral, (*signals, signals[0]), features, "turnover_desc")
    with pytest.raises(ValueError, match="额外"):
        build_ranking_policy(
            neutral,
            signals,
            {**features, "unknown-signal-id": {rule: 1 for rule in RANKING_RULES}},
            "turnover_desc",
        )


def test_ranked_configuration_is_rejected_by_production_portfolio_policy() -> None:
    from pydantic import ValidationError

    from sequoia_x.research.portfolio import PortfolioPolicy
    from sequoia_x.research.ranking import RANKING_RULES, build_ranking_policy

    session = date(2024, 1, 2)
    signal = Signal(symbol="AAA", signal_date=session)
    neutral = PortfolioPolicy(daily_entry_slots=1, selection="symbol_order", seed=7)
    features = {signal.signal_id: {rule: None for rule in RANKING_RULES}}
    ranked = build_ranking_policy(neutral, (signal,), features, "turnover_desc")

    with pytest.raises(ValidationError, match="Extra inputs are not permitted"):
        PortfolioPolicy.model_validate(ranked.model_dump())


def test_ranking_changes_the_limited_account_slot_without_changing_candidates(
    tmp_path,
    protocol_data: dict,
) -> None:
    from sequoia_x.research.portfolio import PortfolioPolicy, run_portfolio
    from sequoia_x.research.ranking import build_ranking_policy, ranking_features
    from tests.research.test_portfolio import _execution, _frozen, _sample

    sample = _sample(
        symbols=("AAA", "BBB"),
        changes={(0, "BBB"): {"volume": 200000}},
    )
    signals = (
        Signal(symbol="BBB", signal_date=sample.calendar[0]),
        Signal(symbol="AAA", signal_date=sample.calendar[0]),
    )
    execution = _execution()
    neutral = PortfolioPolicy(daily_entry_slots=1, selection="symbol_order", seed=7)
    ranked = build_ranking_policy(
        neutral,
        signals,
        ranking_features(sample, signals),
        "turnover_desc",
    )
    neutral_dir = tmp_path / "neutral"
    ranked_dir = tmp_path / "ranked"
    neutral_dir.mkdir()
    ranked_dir.mkdir()
    neutral_frozen = _frozen(neutral_dir, protocol_data, sample, execution, neutral)
    ranked_frozen = _frozen(ranked_dir, protocol_data, sample, execution, ranked)

    neutral_result = run_portfolio(
        sample, neutral_frozen, execution, neutral, signals=signals
    )
    ranked_result = run_portfolio(
        sample, ranked_frozen, execution, ranked, signals=signals
    )

    neutral_entry = next(trade for trade in neutral_result.trades if trade.entry_date)
    ranked_entry = next(trade for trade in ranked_result.trades if trade.entry_date)
    assert neutral_entry.symbol == "AAA"
    assert ranked_entry.symbol == "BBB"
    assert tuple(signal.signal_id for signal in ranked_result.signals) == tuple(
        signal.signal_id for signal in signals
    )
    assert {trade.signal_id for trade in ranked_result.trades} == {
        signal.signal_id for signal in signals
    }
    assert len(ranked_result.orders) == len(signals)

    with pytest.raises(ValueError, match="selection_policy"):
        run_portfolio(sample, neutral_frozen, execution, ranked, signals=signals)


@pytest.mark.parametrize(
    ("strategy", "rule", "signal_features"),
    (
        (
            "ma",
            "ma_relative_volume_desc",
            {
                "AAA": {"vol_ma20": 100000},
                "BBB": {"vol_ma20": 100000},
            },
        ),
        (
            "flag",
            "flag_consolidation_10d_asc",
            {
                "AAA": {"consolidation_ratio": 1.2},
                "BBB": {"consolidation_ratio": 1.05},
            },
        ),
    ),
)
def test_signal_ranking_changes_the_limited_account_slot(
    tmp_path,
    protocol_data: dict,
    strategy: Literal["ma", "flag"],
    rule: str,
    signal_features: dict[str, dict[str, float]],
) -> None:
    from sequoia_x.research.portfolio import PortfolioPolicy, run_portfolio
    from sequoia_x.research.ranking import build_ranking_policy, ranking_features
    from tests.research.test_portfolio import _execution, _frozen, _sample

    sample = _sample(
        symbols=("AAA", "BBB"),
        changes={(0, "BBB"): {"volume": 200000}},
    )
    signals = (
        Signal(
            symbol="BBB",
            signal_date=sample.calendar[0],
            strategy=strategy,
            features=signal_features["BBB"],
        ),
        Signal(
            symbol="AAA",
            signal_date=sample.calendar[0],
            strategy=strategy,
            features=signal_features["AAA"],
        ),
    )
    execution = _execution()
    neutral = PortfolioPolicy(daily_entry_slots=1, selection="symbol_order", seed=7)
    ranked = build_ranking_policy(
        neutral,
        signals,
        ranking_features(sample, signals),
        rule,
    )
    neutral_dir = tmp_path / "neutral"
    ranked_dir = tmp_path / "ranked"
    neutral_dir.mkdir()
    ranked_dir.mkdir()
    neutral_frozen = _frozen(neutral_dir, protocol_data, sample, execution, neutral)
    ranked_frozen = _frozen(ranked_dir, protocol_data, sample, execution, ranked)

    neutral_result = run_portfolio(
        sample, neutral_frozen, execution, neutral, signals=signals
    )
    ranked_result = run_portfolio(
        sample, ranked_frozen, execution, ranked, signals=signals
    )

    neutral_entry = next(trade for trade in neutral_result.trades if trade.entry_date)
    ranked_entry = next(trade for trade in ranked_result.trades if trade.entry_date)
    assert neutral_entry.symbol == "AAA"
    assert ranked_entry.symbol == "BBB"
    assert tuple(signal.signal_id for signal in ranked_result.signals) == tuple(
        signal.signal_id for signal in signals
    )
