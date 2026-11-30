"""Entry-rule research behavior at the shared portfolio seam."""

from datetime import date, datetime, timedelta

import pytest
from pydantic import ValidationError


def _sample(
    sessions: int = 8,
    symbols: tuple[str, ...] = ("AAA",),
    *,
    changes: dict[tuple[int, str], dict] | None = None,
    state_changes: dict[tuple[int, str], dict] | None = None,
    omit_bars: set[tuple[int, str]] | None = None,
    omit_states: set[tuple[int, str]] | None = None,
    actions: tuple[dict, ...] = (),
):
    from sequoia_x.research.dataset import DatasetSnapshot

    calendar = tuple(date(2024, 1, 1) + timedelta(days=index) for index in range(sessions))
    bars = []
    states = []
    for index, session in enumerate(calendar):
        for symbol in symbols:
            if (index, symbol) not in (omit_bars or set()):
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
            if (index, symbol) not in (omit_states or set()):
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
                state.update((state_changes or {}).get((index, symbol), {}))
                states.append(state)
    return DatasetSnapshot.model_validate(
        {
            "manifest": {
                "source": "synthetic-entry-rule-example",
                "source_version": "1",
                "universe_id": "synthetic-entry-rule-universe",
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


def _execution():
    from sequoia_x.research.replay import ExecutionPolicy, FeeSchedule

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
        slippage_bps=0,
        max_volume_participation=1,
        volume_model="daily_volume_upper_bound",
    )


def _frozen(
    protocol_data: dict,
    sample,
    execution,
    selection,
    *,
    entry_order_time: str,
    fees: tuple[str, ...] | None = None,
):
    from sequoia_x.research.protocol import FrozenProtocol, ResearchProtocol

    values = {
        **protocol_data,
        "data_snapshot_id": sample.snapshot_id,
        "universe": sample.manifest.universe_id,
        "trading": {
            **protocol_data["trading"],
            "initial_capital": 10000,
            "max_position_fraction": 0.6,
            "max_positions": 2,
            "repeat_signal_policy": "ignore_while_open",
            "entry_order_time": entry_order_time,
            "fees": fees
            if fees is not None
            else (f"execution_policy:{execution.policy_id}",),
            "capacity": f"selection_policy:{selection.policy_id}",
        },
    }
    return FrozenProtocol(
        protocol_id="test-entry-rule",
        revision=1,
        parent_id=None,
        frozen_at=datetime.fromisoformat("2024-01-01T00:00:00+00:00"),
        protocol=ResearchProtocol.model_validate(values),
    )


def _policy():
    from sequoia_x.research.portfolio import PortfolioPolicy

    return PortfolioPolicy(daily_entry_slots=1, selection="symbol_order", seed=7)


def test_entry_rule_fingerprint_is_stable_and_contract_is_narrow() -> None:
    from sequoia_x.research.entry_rules import EntryRule

    breakout = EntryRule(kind="breakout_close")
    pullback = EntryRule(kind="pullback_close")
    explicit_pullback = EntryRule(kind="pullback_close", pullback_bps=200)

    assert breakout.wait_sessions == 3
    assert breakout.pullback_bps is None
    assert pullback.pullback_bps == 200
    assert pullback == explicit_pullback
    assert breakout.policy_id == EntryRule(kind="breakout_close").policy_id
    assert breakout.policy_id != pullback.policy_id
    assert breakout.entry_order_time == (
        f"next_session_open_limit entry_rule:{breakout.policy_id}"
    )
    with pytest.raises(ValidationError):
        EntryRule.model_validate({"kind": "breakout_close", "wait_sessions": 2})
    with pytest.raises(ValidationError):
        EntryRule(kind="breakout_close", pullback_bps=200)
    with pytest.raises(ValidationError):
        EntryRule(kind="pullback_close", pullback_bps=None)


def test_same_signal_has_distinct_baseline_breakout_and_pullback_entry_dates(
    protocol_data: dict,
) -> None:
    from sequoia_x.research.entry_portfolio import run_entry_portfolio
    from sequoia_x.research.entry_rules import EntryRule
    from sequoia_x.research.portfolio import run_portfolio
    from sequoia_x.research.replay import Signal

    sample = _sample(
        sessions=66,
        changes={
            (0, "AAA"): {"open": 10, "high": 10.5, "low": 9.5, "close": 10},
            (1, "AAA"): {"open": 10, "high": 10.7, "low": 9.9, "close": 10.5},
            (2, "AAA"): {"open": 10.1, "high": 10.8, "low": 10, "close": 10.6},
            (3, "AAA"): {"open": 10, "high": 10.1, "low": 9.7, "close": 9.8},
        },
    )
    execution = _execution()
    selection = _policy()
    signal = Signal(symbol="AAA", signal_date=sample.calendar[0])
    breakout = EntryRule(kind="breakout_close")
    pullback = EntryRule(kind="pullback_close")
    baseline = run_portfolio(
        sample,
        _frozen(
            protocol_data,
            sample,
            execution,
            selection,
            entry_order_time="next_session_open_limit",
        ),
        execution,
        selection,
        signals=(signal,),
    )
    breakout_result = run_entry_portfolio(
        sample,
        _frozen(
            protocol_data,
            sample,
            execution,
            selection,
            entry_order_time=breakout.entry_order_time,
        ),
        execution,
        selection,
        signals=(signal,),
        entry_rule=breakout,
    )
    pullback_result = run_entry_portfolio(
        sample,
        _frozen(
            protocol_data,
            sample,
            execution,
            selection,
            entry_order_time=pullback.entry_order_time,
        ),
        execution,
        selection,
        signals=(signal,),
        entry_rule=pullback,
    )

    baseline_trade, breakout_trade, pullback_trade = (
        result.trades[0] for result in (baseline, breakout_result, pullback_result)
    )
    assert baseline_trade.entry_date == sample.calendar[1]
    assert breakout_trade.entry_date == sample.calendar[3]
    assert pullback_trade.entry_date == sample.calendar[4]
    assert (baseline_trade.exit_date, breakout_trade.exit_date, pullback_trade.exit_date) == (
        sample.calendar[61],
        sample.calendar[63],
        sample.calendar[64],
    )
    assert (
        baseline_trade.entry_quantity,
        breakout_trade.entry_quantity,
        pullback_trade.entry_quantity,
    ) == (500, 500, 500)

    baseline_order = next(order for order in baseline.orders if order.side == "buy")
    breakout_order = next(order for order in breakout_result.orders if order.side == "buy")
    pullback_order = next(order for order in pullback_result.orders if order.side == "buy")
    assert baseline_order.created_on == sample.calendar[0]
    assert baseline_order.requested_quantity == 600
    assert breakout_order.created_on == sample.calendar[2]
    assert breakout_order.requested_quantity == 500
    assert breakout_order.scheduled_for == sample.calendar[3]
    assert pullback_order.created_on == sample.calendar[3]
    assert pullback_order.requested_quantity == 600
    assert pullback_order.scheduled_for == sample.calendar[4]

    for result in (baseline, breakout_result, pullback_result):
        assert result.signals == (signal,)
        assert sum(order.side == "buy" for order in result.orders) == 1
        assert result.trades[0].signal_id == signal.signal_id
        assert result.trades[0].signal_date == signal.signal_date
        assert result.trades[0].status == "closed"

    assert [day.frozen_cash for day in breakout_result.daily_nav[:2]] == [0, 0]
    assert breakout_result.daily_nav[2].frozen_cash == 6000
    assert [day.frozen_cash for day in pullback_result.daily_nav[:3]] == [0, 0, 0]
    assert pullback_result.daily_nav[3].frozen_cash == 6000
    assert not any(
        fill.side == "buy" and fill.session in (sample.calendar[1], sample.calendar[2])
        for fill in breakout_result.fills
    )


def test_pullback_uses_exact_98_percent_boundary_at_tick_prices(protocol_data: dict) -> None:
    from sequoia_x.research.entry_portfolio import run_entry_portfolio
    from sequoia_x.research.entry_rules import EntryRule
    from sequoia_x.research.replay import Signal

    sample = _sample(
        sessions=8,
        changes={
            (0, "AAA"): {"open": 10.01, "high": 10.05, "low": 9.95, "close": 10.01},
            (1, "AAA"): {"open": 9.82, "high": 9.83, "low": 9.80, "close": 9.81},
            (2, "AAA"): {"open": 9.81, "high": 9.81, "low": 9.79, "close": 9.80},
        },
    )
    execution = _execution()
    selection = _policy()
    rule = EntryRule(kind="pullback_close")

    result = run_entry_portfolio(
        sample,
        _frozen(
            protocol_data,
            sample,
            execution,
            selection,
            entry_order_time=rule.entry_order_time,
        ),
        execution,
        selection,
        signals=(Signal(symbol="AAA", signal_date=sample.calendar[0]),),
        entry_rule=rule,
    )

    order = next(order for order in result.orders if order.side == "buy")
    assert result.daily_nav[1].frozen_cash == 0
    assert order.created_on == sample.calendar[2]
    assert order.scheduled_for == sample.calendar[3]
    assert result.trades[0].entry_date == sample.calendar[3]


def test_waiting_reserves_no_slot_and_later_trigger_uses_that_slot(
    protocol_data: dict,
) -> None:
    from sequoia_x.research.entry_portfolio import run_entry_portfolio
    from sequoia_x.research.entry_rules import EntryRule
    from sequoia_x.research.replay import Signal

    sample = _sample(
        sessions=8,
        symbols=("AAA", "BBB"),
        changes={
            (0, "AAA"): {"open": 10, "high": 10.5, "low": 9.5, "close": 10},
            (1, "AAA"): {"open": 10, "high": 10.5, "low": 10, "close": 10.4},
            (2, "AAA"): {"open": 10, "high": 10.5, "low": 10, "close": 10.4},
            (3, "AAA"): {"open": 10, "high": 10.5, "low": 10, "close": 10.4},
            (1, "BBB"): {"open": 10, "high": 10, "low": 10, "close": 10},
            (2, "BBB"): {"open": 10.1, "high": 10.8, "low": 10, "close": 10.6},
        },
    )
    execution = _execution()
    selection = _policy()
    rule = EntryRule(kind="breakout_close")
    signals = (
        Signal(symbol="AAA", signal_date=sample.calendar[0]),
        Signal(symbol="BBB", signal_date=sample.calendar[1]),
    )

    result = run_entry_portfolio(
        sample,
        _frozen(
            protocol_data,
            sample,
            execution,
            selection,
            entry_order_time=rule.entry_order_time,
        ),
        execution,
        selection,
        signals=signals,
        entry_rule=rule,
    )

    abc_trade, bbb_trade = result.trades
    assert result.daily_nav[1].frozen_cash == 0
    assert result.daily_nav[2].frozen_cash == 6000
    assert abc_trade.entry_date is None
    assert bbb_trade.entry_date == sample.calendar[3]
    assert len([order for order in result.orders if order.side == "buy"]) == 2
    assert next(
        order for order in result.orders if order.signal_id == abc_trade.signal_id
    ).reason == "entry_rule_no_trigger"


def test_last_calendar_date_trigger_stays_pending_without_a_next_auction(
    protocol_data: dict,
) -> None:
    from sequoia_x.research.entry_portfolio import run_entry_portfolio
    from sequoia_x.research.entry_rules import EntryRule
    from sequoia_x.research.replay import Signal

    sample = _sample(
        sessions=4,
        changes={
            (0, "AAA"): {"open": 10, "high": 10.5, "low": 9.5, "close": 10},
            (1, "AAA"): {"open": 10, "high": 10.5, "low": 10, "close": 10.4},
            (2, "AAA"): {"open": 10, "high": 10.5, "low": 10, "close": 10.4},
            (3, "AAA"): {"open": 10.1, "high": 10.8, "low": 10, "close": 10.6},
        },
    )
    execution = _execution()
    selection = _policy()
    rule = EntryRule(kind="breakout_close")

    result = run_entry_portfolio(
        sample,
        _frozen(
            protocol_data,
            sample,
            execution,
            selection,
            entry_order_time=rule.entry_order_time,
        ),
        execution,
        selection,
        signals=(Signal(symbol="AAA", signal_date=sample.calendar[0]),),
        entry_rule=rule,
    )

    order = next(order for order in result.orders if order.side == "buy")
    assert order.status == "pending"
    assert order.reason == "next_session_day"
    assert order.created_on == sample.calendar[-1]
    assert order.scheduled_for is None
    assert order.requested_quantity == 500
    assert order.filled_quantity == order.submitted_quantity == order.attempt_count == 0
    assert result.daily_nav[-1].frozen_cash == 6000
    assert result.fills == ()
    assert result.trades[0].entry_date is None


@pytest.mark.parametrize(
    ("case", "reason"),
    [
        ("missing_bar", "entry_rule_missing_bar"),
        ("late_bar", "entry_rule_late_bar"),
        ("invalid_bar", "entry_rule_invalid_bar"),
        ("missing_state", "entry_rule_missing_state"),
        ("late_state", "entry_rule_late_state"),
        ("invalid_state", "entry_rule_invalid_state"),
    ],
)
def test_first_missing_late_or_invalid_observation_cancels(
    protocol_data: dict,
    case: str,
    reason: str,
) -> None:
    from sequoia_x.research.entry_portfolio import run_entry_portfolio
    from sequoia_x.research.entry_rules import EntryRule
    from sequoia_x.research.replay import Signal

    changes = {
        (0, "AAA"): {"open": 10, "high": 10.5, "low": 9.5, "close": 10},
        (1, "AAA"): {"open": 10.4, "high": 10.6, "low": 10.3, "close": 10.55},
    }
    state_changes = {}
    omit_bars = set()
    omit_states = set()
    if case == "missing_bar":
        omit_bars.add((1, "AAA"))
    elif case == "late_bar":
        changes[(1, "AAA")]["available_on"] = date(2024, 1, 3)
    elif case == "invalid_bar":
        changes[(1, "AAA")]["price_basis"] = "back_adjusted"
    elif case == "missing_state":
        omit_states.add((1, "AAA"))
    elif case == "late_state":
        state_changes[(1, "AAA")] = {"available_on": date(2024, 1, 3)}
    elif case == "invalid_state":
        state_changes[(1, "AAA")] = {"suspended": True}
    sample = _sample(
        sessions=5,
        changes=changes,
        state_changes=state_changes,
        omit_bars=omit_bars,
        omit_states=omit_states,
    )
    execution = _execution()
    selection = _policy()
    rule = EntryRule(kind="breakout_close")

    result = run_entry_portfolio(
        sample,
        _frozen(
            protocol_data,
            sample,
            execution,
            selection,
            entry_order_time=rule.entry_order_time,
        ),
        execution,
        selection,
        signals=(Signal(symbol="AAA", signal_date=sample.calendar[0]),),
        entry_rule=rule,
    )

    order = next(order for order in result.orders if order.side == "buy")
    assert order.reason == reason
    assert order.created_on == sample.calendar[1]
    assert order.scheduled_for is None
    assert (
        order.requested_quantity,
        order.submitted_quantity,
        order.filled_quantity,
        order.attempt_count,
    ) == (0, 0, 0, 0)
    assert result.daily_nav[0].frozen_cash == result.daily_nav[1].frozen_cash == 0
    assert result.fills == ()
    assert result.trades[0].entry_date is None


@pytest.mark.parametrize("field", ["open", "high", "low", "close"])
def test_observation_bar_outside_known_limits_cancels(
    protocol_data: dict,
    field: str,
) -> None:
    from sequoia_x.research.entry_portfolio import run_entry_portfolio
    from sequoia_x.research.entry_rules import EntryRule
    from sequoia_x.research.replay import Signal

    bars = {
        "open": {"open": 11.01, "high": 11.2, "low": 9.5, "close": 10.6},
        "high": {"open": 10, "high": 11.2, "low": 9.5, "close": 10.6},
        "low": {"open": 10, "high": 10.8, "low": 8.99, "close": 10.6},
        "close": {"open": 10, "high": 11.1, "low": 9.5, "close": 11.01},
    }
    sample = _sample(
        sessions=5,
        changes={
            (0, "AAA"): {"open": 10, "high": 10.5, "low": 9.5, "close": 10},
            (1, "AAA"): bars[field],
        },
    )
    execution = _execution()
    selection = _policy()
    rule = EntryRule(kind="breakout_close")

    result = run_entry_portfolio(
        sample,
        _frozen(
            protocol_data,
            sample,
            execution,
            selection,
            entry_order_time=rule.entry_order_time,
        ),
        execution,
        selection,
        signals=(Signal(symbol="AAA", signal_date=sample.calendar[0]),),
        entry_rule=rule,
    )

    order = next(order for order in result.orders if order.side == "buy")
    assert order.reason == "entry_rule_invalid_bar"
    assert order.created_on == sample.calendar[1]
    assert order.scheduled_for is None
    assert result.fills == ()
    assert result.trades[0].entry_date is None


def test_signal_day_bar_outside_known_limits_cancels_before_wait(
    protocol_data: dict,
) -> None:
    from sequoia_x.research.entry_portfolio import run_entry_portfolio
    from sequoia_x.research.entry_rules import EntryRule
    from sequoia_x.research.replay import Signal

    sample = _sample(
        sessions=5,
        changes={
            (0, "AAA"): {"open": 10, "high": 11.2, "low": 9.5, "close": 11.01},
        },
    )
    execution = _execution()
    selection = _policy()
    rule = EntryRule(kind="breakout_close")

    result = run_entry_portfolio(
        sample,
        _frozen(
            protocol_data,
            sample,
            execution,
            selection,
            entry_order_time=rule.entry_order_time,
        ),
        execution,
        selection,
        signals=(Signal(symbol="AAA", signal_date=sample.calendar[0]),),
        entry_rule=rule,
    )

    order = next(order for order in result.orders if order.side == "buy")
    assert order.reason == "entry_rule_invalid_bar"
    assert order.created_on == sample.calendar[0]
    assert order.scheduled_for is None
    assert result.fills == ()


@pytest.mark.parametrize(
    "state_change",
    [
        {"limit_rule": "unknown", "limit_up": None, "limit_down": None},
        {"limit_up": None},
        {"limit_down": None},
        {"limit_up": None, "limit_down": None},
    ],
)
def test_observation_state_without_verified_limits_cancels(
    protocol_data: dict,
    state_change: dict,
) -> None:
    from sequoia_x.research.entry_portfolio import run_entry_portfolio
    from sequoia_x.research.entry_rules import EntryRule
    from sequoia_x.research.replay import Signal

    sample = _sample(
        sessions=5,
        changes={
            (0, "AAA"): {"open": 10, "high": 10.5, "low": 9.5, "close": 10},
            (1, "AAA"): {"open": 10.1, "high": 10.8, "low": 10, "close": 10.6},
        },
        state_changes={(1, "AAA"): state_change},
    )
    execution = _execution()
    selection = _policy()
    rule = EntryRule(kind="breakout_close")

    result = run_entry_portfolio(
        sample,
        _frozen(
            protocol_data,
            sample,
            execution,
            selection,
            entry_order_time=rule.entry_order_time,
        ),
        execution,
        selection,
        signals=(Signal(symbol="AAA", signal_date=sample.calendar[0]),),
        entry_rule=rule,
    )

    order = next(order for order in result.orders if order.side == "buy")
    assert order.reason == "entry_rule_invalid_state"
    assert order.created_on == sample.calendar[1]
    assert order.scheduled_for is None
    assert result.fills == ()
    assert result.trades[0].entry_date is None


def test_signal_day_unknown_limit_rule_cancels_before_wait(protocol_data: dict) -> None:
    from sequoia_x.research.entry_portfolio import run_entry_portfolio
    from sequoia_x.research.entry_rules import EntryRule
    from sequoia_x.research.replay import Signal

    sample = _sample(
        sessions=5,
        changes={
            (0, "AAA"): {"open": 10, "high": 10.5, "low": 9.5, "close": 10},
        },
        state_changes={
            (0, "AAA"): {"limit_rule": "unknown", "limit_up": None, "limit_down": None},
        },
    )
    execution = _execution()
    selection = _policy()
    rule = EntryRule(kind="breakout_close")

    result = run_entry_portfolio(
        sample,
        _frozen(
            protocol_data,
            sample,
            execution,
            selection,
            entry_order_time=rule.entry_order_time,
        ),
        execution,
        selection,
        signals=(Signal(symbol="AAA", signal_date=sample.calendar[0]),),
        entry_rule=rule,
    )

    order = next(order for order in result.orders if order.side == "buy")
    assert order.reason == "entry_rule_invalid_state"
    assert order.created_on == sample.calendar[0]
    assert order.scheduled_for is None
    assert result.fills == ()


def test_close_at_legal_limit_up_is_valid_observation(protocol_data: dict) -> None:
    from sequoia_x.research.entry_portfolio import run_entry_portfolio
    from sequoia_x.research.entry_rules import EntryRule
    from sequoia_x.research.replay import Signal

    sample = _sample(
        sessions=5,
        changes={
            (0, "AAA"): {"open": 10, "high": 10.5, "low": 9.5, "close": 10},
            (1, "AAA"): {"open": 10.8, "high": 11, "low": 10.5, "close": 11},
        },
    )
    execution = _execution()
    selection = _policy()
    rule = EntryRule(kind="breakout_close")

    result = run_entry_portfolio(
        sample,
        _frozen(
            protocol_data,
            sample,
            execution,
            selection,
            entry_order_time=rule.entry_order_time,
        ),
        execution,
        selection,
        signals=(Signal(symbol="AAA", signal_date=sample.calendar[0]),),
        entry_rule=rule,
    )

    order = next(order for order in result.orders if order.side == "buy")
    assert order.created_on == sample.calendar[1]
    assert order.scheduled_for == sample.calendar[2]
    assert result.trades[0].entry_date == sample.calendar[2]
    assert not order.reason.startswith("entry_rule_")


def test_unbounded_no_limit_state_is_valid_for_observation(protocol_data: dict) -> None:
    from sequoia_x.research.entry_portfolio import run_entry_portfolio
    from sequoia_x.research.entry_rules import EntryRule
    from sequoia_x.research.protocol import DateWindow
    from sequoia_x.research.replay import Signal

    sample = _sample(
        sessions=4,
        changes={
            (0, "AAA"): {"open": 10, "high": 10.5, "low": 9.5, "close": 10},
            (1, "AAA"): {"open": 10.1, "high": 10.8, "low": 10, "close": 10.6},
        },
        state_changes={
            (0, "AAA"): {"limit_rule": "unbounded", "limit_up": None, "limit_down": None},
            (1, "AAA"): {"limit_rule": "unbounded", "limit_up": None, "limit_down": None},
        },
    )
    execution = _execution()
    selection = _policy()
    rule = EntryRule(kind="breakout_close")

    result = run_entry_portfolio(
        sample,
        _frozen(
            protocol_data,
            sample,
            execution,
            selection,
            entry_order_time=rule.entry_order_time,
        ),
        execution,
        selection,
        signals=(Signal(symbol="AAA", signal_date=sample.calendar[0]),),
        entry_rule=rule,
        window=DateWindow(start=sample.calendar[0], end=sample.calendar[1]),
    )

    order = next(order for order in result.orders if order.side == "buy")
    assert order.status == "pending"
    assert order.created_on == sample.calendar[1]
    assert order.scheduled_for == sample.calendar[2]
    assert order.requested_quantity > 0
    assert result.fills == ()
    assert not order.reason.startswith("entry_rule_")


def test_replay_window_cutoff_is_distinct_from_no_trigger(protocol_data: dict) -> None:
    from sequoia_x.research.entry_portfolio import run_entry_portfolio
    from sequoia_x.research.entry_rules import EntryRule
    from sequoia_x.research.protocol import DateWindow
    from sequoia_x.research.replay import Signal

    sample = _sample(
        sessions=5,
        changes={
            (0, "AAA"): {"open": 10, "high": 10.5, "low": 9.5, "close": 10},
            (1, "AAA"): {"open": 10, "high": 10.5, "low": 10, "close": 10.4},
        },
    )
    execution = _execution()
    selection = _policy()
    rule = EntryRule(kind="breakout_close")

    result = run_entry_portfolio(
        sample,
        _frozen(
            protocol_data,
            sample,
            execution,
            selection,
            entry_order_time=rule.entry_order_time,
        ),
        execution,
        selection,
        signals=(Signal(symbol="AAA", signal_date=sample.calendar[0]),),
        entry_rule=rule,
        window=DateWindow(start=sample.calendar[0], end=sample.calendar[1]),
    )

    order = next(order for order in result.orders if order.side == "buy")
    assert order.reason == "entry_rule_replay_cutoff"
    assert order.created_on == sample.calendar[1]
    assert order.scheduled_for is None
    assert result.trades[0].entry_date is None


def test_known_ex_date_before_trigger_cancels_the_wait(protocol_data: dict) -> None:
    from sequoia_x.research.entry_portfolio import run_entry_portfolio
    from sequoia_x.research.entry_rules import EntryRule
    from sequoia_x.research.replay import Signal

    sample = _sample(
        sessions=5,
        changes={
            (0, "AAA"): {"open": 10, "high": 10.5, "low": 9.5, "close": 10},
            (1, "AAA"): {"open": 10, "high": 10.5, "low": 10, "close": 10.4},
            (2, "AAA"): {"open": 10.2, "high": 10.9, "low": 10.1, "close": 10.8},
        },
        actions=(
            {
                "symbol": "AAA",
                "ex_date": date(2024, 1, 3),
                "available_on": date(2024, 1, 2),
            },
        ),
    )
    execution = _execution()
    selection = _policy()
    rule = EntryRule(kind="breakout_close")

    result = run_entry_portfolio(
        sample,
        _frozen(
            protocol_data,
            sample,
            execution,
            selection,
            entry_order_time=rule.entry_order_time,
        ),
        execution,
        selection,
        signals=(Signal(symbol="AAA", signal_date=sample.calendar[0]),),
        entry_rule=rule,
    )

    order = next(order for order in result.orders if order.side == "buy")
    assert order.reason == "entry_rule_ex_date"
    assert order.created_on == sample.calendar[2]
    assert order.scheduled_for is None
    assert result.trades[0].entry_date is None


def test_future_ex_date_announcement_does_not_rewrite_observed_trigger(
    protocol_data: dict,
) -> None:
    from sequoia_x.research.entry_portfolio import run_entry_portfolio
    from sequoia_x.research.entry_rules import EntryRule
    from sequoia_x.research.replay import Signal

    sample = _sample(
        sessions=5,
        changes={
            (0, "AAA"): {"open": 10, "high": 10.5, "low": 9.5, "close": 10},
            (1, "AAA"): {"open": 10.1, "high": 10.8, "low": 10, "close": 10.6},
        },
        actions=(
            {
                "symbol": "AAA",
                "ex_date": date(2024, 1, 3),
                "available_on": date(2024, 1, 4),
            },
        ),
    )
    execution = _execution()
    selection = _policy()
    rule = EntryRule(kind="breakout_close")

    result = run_entry_portfolio(
        sample,
        _frozen(
            protocol_data,
            sample,
            execution,
            selection,
            entry_order_time=rule.entry_order_time,
        ),
        execution,
        selection,
        signals=(Signal(symbol="AAA", signal_date=sample.calendar[0]),),
        entry_rule=rule,
    )

    order = next(order for order in result.orders if order.side == "buy")
    assert order.status == "filled"
    assert not order.reason.startswith("entry_rule_")
    assert order.created_on == sample.calendar[1]
    assert order.scheduled_for == sample.calendar[2]
    assert result.trades[0].entry_date == sample.calendar[2]
    assert not any(order.reason == "entry_rule_ex_date" for order in result.orders)


def test_up_limit_opening_gets_one_day_attempt_and_no_retry(protocol_data: dict) -> None:
    from sequoia_x.research.entry_portfolio import run_entry_portfolio
    from sequoia_x.research.entry_rules import EntryRule
    from sequoia_x.research.replay import Signal

    sample = _sample(
        sessions=6,
        changes={
            (0, "AAA"): {"open": 10, "high": 10.5, "low": 9.5, "close": 10},
            (1, "AAA"): {"open": 10.1, "high": 10.8, "low": 10, "close": 10.6},
            (2, "AAA"): {"open": 11, "high": 11, "low": 11, "close": 11},
        },
    )
    execution = _execution()
    selection = _policy()
    rule = EntryRule(kind="breakout_close")

    result = run_entry_portfolio(
        sample,
        _frozen(
            protocol_data,
            sample,
            execution,
            selection,
            entry_order_time=rule.entry_order_time,
        ),
        execution,
        selection,
        signals=(Signal(symbol="AAA", signal_date=sample.calendar[0]),),
        entry_rule=rule,
    )

    order = next(order for order in result.orders if order.side == "buy")
    assert order.status == "unfilled"
    assert order.attempt_count == 1
    assert order.reason.startswith("open_at_limit_up")
    assert result.fills[0].quantity == 0
    assert result.trades[0].entry_date is None
    assert len([item for item in result.orders if item.side == "buy"]) == 1


def test_candidate_and_baseline_protocol_order_times_cannot_be_swapped(
    protocol_data: dict,
) -> None:
    from sequoia_x.research.entry_portfolio import run_entry_portfolio
    from sequoia_x.research.entry_rules import EntryRule
    from sequoia_x.research.portfolio import run_portfolio
    from sequoia_x.research.replay import Signal

    sample = _sample()
    execution = _execution()
    selection = _policy()
    rule = EntryRule(kind="breakout_close")
    signal = Signal(symbol="AAA", signal_date=sample.calendar[0])

    with pytest.raises(ValueError, match="订单时点"):
        run_entry_portfolio(
            sample,
            _frozen(
                protocol_data,
                sample,
                execution,
                selection,
                entry_order_time="next_session_open_limit",
            ),
            execution,
            selection,
            signals=(signal,),
            entry_rule=rule,
        )
    with pytest.raises(ValueError, match="订单时点"):
        run_portfolio(
            sample,
            _frozen(
                protocol_data,
                sample,
                execution,
                selection,
                entry_order_time=rule.entry_order_time,
            ),
            execution,
            selection,
            signals=(signal,),
        )
    with pytest.raises(ValueError, match="订单时点"):
        run_entry_portfolio(
            sample,
            _frozen(
                protocol_data,
                sample,
                execution,
                selection,
                entry_order_time="next_session_open_limit entry_rule:not-this-rule",
            ),
            execution,
            selection,
            signals=(signal,),
            entry_rule=rule,
        )


def test_entry_fee_binding_requires_a_complete_tuple_item(protocol_data: dict) -> None:
    from sequoia_x.research.entry_portfolio import run_entry_portfolio
    from sequoia_x.research.entry_rules import EntryRule
    from sequoia_x.research.replay import Signal

    sample = _sample()
    execution = _execution()
    selection = _policy()
    rule = EntryRule(kind="breakout_close")
    signal = Signal(symbol="AAA", signal_date=sample.calendar[0])

    exact = _frozen(
        protocol_data,
        sample,
        execution,
        selection,
        entry_order_time=rule.entry_order_time,
        fees=(f"execution_policy:{execution.policy_id}",),
    )
    result = run_entry_portfolio(
        sample,
        exact,
        execution,
        selection,
        signals=(signal,),
        entry_rule=rule,
    )
    assert result.signals == (signal,)

    embedded = _frozen(
        protocol_data,
        sample,
        execution,
        selection,
        entry_order_time=rule.entry_order_time,
        fees=(f"evidence note execution_policy:{execution.policy_id}",),
    )
    with pytest.raises(ValueError, match="execution_policy"):
        run_entry_portfolio(
            sample,
            embedded,
            execution,
            selection,
            signals=(signal,),
            entry_rule=rule,
        )
