from datetime import date
from statistics import stdev

import pytest

from sequoia_x.research.entry_portfolio import run_entry_portfolio
from sequoia_x.research.entry_rules import EntryRule
from sequoia_x.research.flag_low_volatility import FlagLowVol20dPolicy
from sequoia_x.research.replay import Signal
from tests.research.test_entry_rules import _execution, _frozen, _policy, _sample


def low_vol_policy():
    return FlagLowVol20dPolicy(**_policy().model_dump(), rule="low_vol_20d_asc")


def test_score_uses_21_market_closes_and_only_actions_known_on_the_original_signal_day():
    sample = _sample(
        sessions=23,
        changes={
            **{(index, "AAA"): {"close": 4.5} for index in range(5, 20)},
            (20, "AAA"): {"close": 5.4},
            (21, "AAA"): {"close": 100},
        },
        actions=(
            {
                "symbol": "AAA",
                "ex_date": date(2024, 1, 6),
                "available_on": date(2024, 1, 21),
                "share_multiplier": 2,
                "cash_per_share": 1,
                "pay_date": date(2024, 1, 25),
            },
            {
                "symbol": "AAA",
                "ex_date": date(2024, 1, 6),
                "available_on": date(2024, 1, 22),
                "share_multiplier": 2,
            },
            {
                "symbol": "AAA",
                "ex_date": date(2024, 1, 22),
                "available_on": date(2024, 1, 21),
                "share_multiplier": 2,
            },
        ),
    )
    early = Signal(symbol="AAA", signal_date=sample.calendar[19], strategy="flag")
    signal = Signal(symbol="AAA", signal_date=sample.calendar[20], strategy="flag")
    policy = low_vol_policy()
    bound = policy.bind(sample, (early, signal))
    assert bound.score(early.signal_id) is None
    assert bound.score(signal.signal_id) == pytest.approx(stdev([0.0] * 19 + [0.2]))
    assert bound.policy_id == policy.policy_id
    assert bound.ordered_signals((early, signal), sample.calendar[22]) == [signal, early]


@pytest.mark.parametrize(
    "bar_changes",
    [
        {"status": "suspended"},
        {"volume": 0},
        {"close": None},
        {"price_basis": "forward_adjusted"},
        {"available_on": date(2024, 1, 22)},
        None,
    ],
)
def test_one_unusable_session_is_not_skipped_in_favor_of_an_older_close(bar_changes):
    sample = _sample(
        sessions=24,
        changes={(8, "AAA"): bar_changes} if bar_changes is not None else {},
        omit_bars={(8, "AAA")} if bar_changes is None else set(),
    )
    signal = Signal(symbol="AAA", signal_date=sample.calendar[20], strategy="flag")
    assert low_vol_policy().bind(sample, (signal,)).score(signal.signal_id) is None


def test_missing_and_equal_scores_use_code_then_signal_id_and_respect_snapshot_cutoff():
    sample = _sample(sessions=24, symbols=("AAA", "BBB"), omit_bars={(8, "BBB")})
    sample = sample.model_copy(
        update={"manifest": sample.manifest.model_copy(
            update={"end": sample.calendar[21], "as_of": sample.calendar[21]}
        )}
    )
    tied = tuple(
        Signal(symbol="AAA", signal_date=sample.calendar[20], episode_id=episode, strategy="flag")
        for episode in ("a", "b")
    )
    missing = Signal(symbol="BBB", signal_date=sample.calendar[20], strategy="flag")
    late = Signal(symbol="AAA", signal_date=sample.calendar[22], strategy="flag")
    policy = low_vol_policy().bind(sample, (missing, *tied, late))
    assert [policy.score(s.signal_id) for s in (*tied, late, missing)] == [0.0, 0.0, None, None]
    assert policy.ordered_signals((missing, *tied[::-1], late), sample.calendar[22]) == [
        *sorted(tied, key=lambda s: s.signal_id), late, missing
    ]
    with pytest.raises(ValueError, match="晚于确认日"):
        policy.ordered_signals((late,), sample.calendar[21])


def test_research_opt_in_ranks_same_confirmation_day_and_consumes_actual_slot(protocol_data):
    sample = _sample(
        sessions=25,
        symbols=("AAA", "BBB"),
        changes={
            (8, "AAA"): {"high": 10.5, "close": 10.5},
            (22, "AAA"): {"high": 10.4, "close": 10.4},
            (22, "BBB"): {"high": 10.4, "close": 10.4},
        },
    )
    rule = EntryRule(kind="rebound_close", wait_sessions=3, rebound_bps=200)
    signals = (
        Signal(symbol="AAA", signal_date=sample.calendar[20], strategy="flag"),
        Signal(symbol="BBB", signal_date=sample.calendar[21], strategy="flag"),
    )
    execution = _execution()
    for selection, winner, loser in (
        (_policy(), "AAA", "BBB"),
        (low_vol_policy(), "BBB", "AAA"),
    ):
        frozen = _frozen(
            protocol_data, sample, execution, selection, entry_order_time=rule.entry_order_time
        )
        result = run_entry_portfolio(
            sample, frozen, execution, selection, entry_rule=rule, signals=signals
        )
        buys = [order for order in result.orders if order.side == "buy"]
        assert [order.symbol for order in buys] == [winner, loser]
        assert buys[0].created_on == sample.calendar[22]
        assert buys[0].filled_quantity > 0
        assert buys[1].reason == "daily_entry_slots"
    old_protocol = _frozen(
        protocol_data, sample, execution, _policy(), entry_order_time=rule.entry_order_time
    )
    with pytest.raises(ValueError, match="selection_policy"):
        run_entry_portfolio(
            sample, old_protocol, execution, low_vol_policy(), entry_rule=rule, signals=signals
        )


@pytest.mark.parametrize(
    ("state_available_on", "expected_winner"),
    [
        (date(2024, 1, 9), "BBB"),
        (date(2024, 1, 21), "BBB"),
        (date(2024, 1, 22), "AAA"),
        (None, "AAA"),
    ],
)
def test_known_suspension_disqualifies_the_score_and_changes_the_research_slot(
    protocol_data, state_available_on, expected_winner
):
    sample = _sample(
        sessions=25,
        symbols=("AAA", "BBB"),
        changes={
            (8, "BBB"): {"high": 10.5, "close": 10.5},
            (22, "AAA"): {"high": 10.4, "close": 10.4},
            (22, "BBB"): {"high": 10.4, "close": 10.4},
        },
        state_changes={
            (8, "AAA"): {"suspended": True, "available_on": state_available_on}
        } if state_available_on is not None else {},
        omit_states={(8, "AAA")} if state_available_on is None else set(),
    )
    rule = EntryRule(kind="rebound_close", wait_sessions=3, rebound_bps=200)
    signals = (
        Signal(symbol="AAA", signal_date=sample.calendar[20], strategy="flag"),
        Signal(symbol="BBB", signal_date=sample.calendar[21], strategy="flag"),
    )
    policy = low_vol_policy()
    execution = _execution()
    frozen = _frozen(
        protocol_data, sample, execution, policy, entry_order_time=rule.entry_order_time
    )
    result = run_entry_portfolio(
        sample, frozen, execution, policy, entry_rule=rule, signals=signals
    )
    winner, skipped = [order for order in result.orders if order.side == "buy"]
    assert (winner.symbol, winner.created_on) == (expected_winner, sample.calendar[22])
    assert winner.filled_quantity > 0
    assert skipped.reason == "daily_entry_slots"

    scored = policy.bind(sample, signals)
    assert scored.score(signals[0].signal_id) == (None if expected_winner == "BBB" else 0.0)
    assert scored.score(signals[1].signal_id) == pytest.approx(
        stdev([10.5 / 10 - 1, 10 / 10.5 - 1] + [0.0] * 18)
    )
