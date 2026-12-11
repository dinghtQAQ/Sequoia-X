"""Entry-rule research behavior at the shared portfolio seam."""

from datetime import date, datetime, timedelta
from decimal import Decimal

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
    initial_capital: float = 10000,
    max_position_fraction: float = 0.6,
):
    from sequoia_x.research.protocol import FrozenProtocol, ResearchProtocol

    values = {
        **protocol_data,
        "data_snapshot_id": sample.snapshot_id,
        "universe": sample.manifest.universe_id,
        "trading": {
            **protocol_data["trading"],
            "initial_capital": initial_capital,
            "max_position_fraction": max_position_fraction,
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


def _replay_entry_rule(
    protocol_data, sample, rule, *, execution=None, selection=None, signals=None, window=None,
):
    from sequoia_x.research.entry_portfolio import run_entry_portfolio
    from sequoia_x.research.replay import Signal

    execution = execution or _execution()
    selection = selection or _policy()
    if signals is None:
        signals = (Signal(symbol="AAA", signal_date=sample.calendar[0]),)
    return run_entry_portfolio(
        sample,
        _frozen(
            protocol_data, sample, execution, selection, entry_order_time=rule.entry_order_time
        ),
        execution,
        selection,
        signals=signals,
        entry_rule=rule,
        window=window,
    )


def test_entry_rule_fingerprint_is_stable_and_contract_is_narrow() -> None:
    from sequoia_x.research.entry_rules import EntryRule

    breakout = EntryRule(kind="breakout_close")
    pullback = EntryRule(kind="pullback_close")
    explicit_pullback = EntryRule(kind="pullback_close", pullback_bps=200)

    assert breakout.wait_sessions == 3
    assert breakout.pullback_bps is None
    assert pullback.pullback_bps == 200
    assert pullback == explicit_pullback
    assert breakout.model_dump() == {
        "kind": "breakout_close", "wait_sessions": 3, "pullback_bps": None,
    }
    assert pullback.model_dump(mode="json") == {
        "kind": "pullback_close", "wait_sessions": 3, "pullback_bps": 200,
    }
    assert breakout.policy_id == "a16f8e83aeb2501c4cdb72a8ae54682f4282ba9ada4468a917c54d8fba232c80"
    assert pullback.policy_id == "b1634e9dfe2aea3dab62c89fceb741217d374174a3db336005f46d361caf0ab6"
    assert breakout.entry_order_time == (
        f"next_session_open_limit entry_rule:{breakout.policy_id}"
    )
    with pytest.raises(ValidationError):
        EntryRule.model_validate({"kind": "breakout_close", "wait_sessions": 2})
    with pytest.raises(ValidationError):
        EntryRule(kind="breakout_close", pullback_bps=200)
    with pytest.raises(ValidationError):
        EntryRule(kind="pullback_close", pullback_bps=None)


def test_next_open_limit_is_fixed_at_signal_close() -> None:
    from sequoia_x.research.entry_rules import EntryRule, EntryRuleObserver

    sample = _sample(changes={(1, "AAA"): {"open": 10.5, "high": 10.5, "low": 9.5}})
    signal_date, next_session = sample.calendar[:2]
    observer = EntryRuleObserver(sample)
    percent = EntryRule(kind="next_open_limit", wait_sessions=1, entry_offset_bps=-200)
    absolute = EntryRule(
        kind="next_open_limit", wait_sessions=1, limit_price_cny=Decimal("9.80")
    )
    upside = EntryRule(kind="next_open_limit", wait_sessions=1, entry_offset_bps=200)

    for rule, expected in (
        (percent, Decimal("9.80")),
        (absolute, Decimal("9.80")),
        (upside, Decimal("10.20")),
    ):
        known_at_close = observer.observe(
            rule, symbol="AAA", signal_date=signal_date, through=signal_date
        )
        assert known_at_close.status == "triggered"
        assert known_at_close.trigger_date == signal_date
        assert known_at_close.buy_limit == expected
        assert observer.observe(
            rule, symbol="AAA", signal_date=signal_date, through=next_session
        ) == known_at_close
    assert len({percent.policy_id, absolute.policy_id, upside.policy_id}) == 3
    restored = EntryRule.model_validate(absolute.model_dump(mode="json"))
    assert restored.policy_id == absolute.policy_id


def test_relative_limit_rounds_raw_signal_close_down_to_the_cent() -> None:
    from sequoia_x.research.entry_rules import EntryRule, EntryRuleObserver

    sample = _sample(changes={
        (0, "AAA"): {
            "high": 10.20, "close": 10.11,
            "indicator_open": 20, "indicator_high": 20.40,
            "indicator_low": 20, "indicator_close": 20.22,
        },
    })
    rule = EntryRule(kind="next_open_limit", wait_sessions=1, entry_offset_bps=-200)
    observation = EntryRuleObserver(sample).observe(
        rule, symbol="AAA", signal_date=sample.calendar[0], through=sample.calendar[0]
    )
    assert observation.buy_limit == Decimal("9.90")


@pytest.mark.parametrize(
    "limits",
    [
        {},
        {"entry_offset_bps": -200, "limit_price_cny": "9.80"},
        {"entry_offset_bps": -100},
        {"limit_price_cny": "9.801"},
        {"limit_price_cny": "0"},
        {"limit_price_cny": "-9.80"},
        {"limit_price_cny": "9.80", "rebound_bps": 200},
    ],
)
def test_fixed_limit_requires_one_valid_price_input(limits: dict) -> None:
    from sequoia_x.research.entry_rules import EntryRule

    with pytest.raises(ValidationError):
        EntryRule.model_validate({"kind": "next_open_limit", "wait_sessions": 1, **limits})


def test_fixed_limit_that_rounds_to_zero_is_cancelled_at_signal_close(protocol_data: dict) -> None:
    from sequoia_x.research.entry_rules import EntryRule, EntryRuleObserver

    sample = _sample(
        changes={(0, "AAA"): dict.fromkeys(("open", "high", "low", "close"), 0.01)},
        state_changes={(0, "AAA"): {
            "limit_rule": "unbounded", "limit_up": None, "limit_down": None,
        }},
    )
    rule = EntryRule(kind="next_open_limit", wait_sessions=1, entry_offset_bps=-200)
    observation = EntryRuleObserver(sample).observe(
        rule, symbol="AAA", signal_date=sample.calendar[0], through=sample.calendar[0]
    )
    result = _replay_entry_rule(protocol_data, sample, rule)
    (order,) = result.orders

    assert observation.status == "cancelled"
    assert observation.buy_limit is None
    assert observation.reason == order.reason == "entry_rule_invalid_buy_limit"
    assert order.created_on == sample.calendar[0]
    assert order.scheduled_for is None
    assert order.attempt_count == 0
    assert all(day.frozen_cash == 0 for day in result.daily_nav)


def test_rebound_freezes_the_first_close_at_least_two_percent_above_its_raw_low() -> None:
    from sequoia_x.research.entry_rules import EntryRule, EntryRuleObserver

    sample = _sample(
        changes={
            (1, "AAA"): {"low": 9.80, "close": 9.99},
            (2, "AAA"): {"low": 10, "high": 10.30, "close": 10.20},
            (3, "AAA"): {"low": 9.90, "high": 10.40, "close": 10.40},
        }
    )
    signal_date, first_day, confirmation, last_day = sample.calendar[:4]
    observer = EntryRuleObserver(sample)
    rule = EntryRule(kind="rebound_close", wait_sessions=3, rebound_bps=200)

    waiting = observer.observe(rule, symbol="AAA", signal_date=signal_date, through=first_day)
    assert waiting.status == "cutoff"
    assert waiting.reason == "entry_rule_replay_cutoff"
    assert waiting.buy_limit is None
    resolved = observer.observe(rule, symbol="AAA", signal_date=signal_date, through=last_day)
    assert resolved.status == "triggered"
    assert resolved.trigger_date == confirmation
    assert resolved.buy_limit == Decimal("10.20")


@pytest.mark.parametrize("use_absolute_price", [False, True])
@pytest.mark.parametrize(
    ("opening", "slippage_bps", "high", "price", "reason"),
    [
        (9.80, 0, 10, 9.80, "daily_volume_is_simulation_upper_bound"),
        (9.79, 10, 10, 9.80, "daily_volume_is_simulation_upper_bound"),
        (9.82, 0, 10, None, "open_above_buy_limit"),
        (9.79, 20, 10, None, "slipped_price_above_buy_limit"),
        (9.80, 10, 9.80, None, "slipped_price_above_buy_limit"),
    ],
)
def test_account_enforces_fixed_limit_at_the_open(
    protocol_data: dict,
    opening: float,
    slippage_bps: int,
    high: float,
    price: float | None,
    reason: str,
    use_absolute_price: bool,
) -> None:
    from sequoia_x.research.entry_rules import EntryRule

    sample = _sample(
        changes={
            (1, "AAA"): {"open": opening, "low": 9.50, "high": high, "close": opening},
            (2, "AAA"): {"open": 9.75, "low": 9.70},
        }
    )
    execution = _execution().model_copy(update={"slippage_bps": float(slippage_bps)})
    rule = (
        EntryRule(kind="next_open_limit", wait_sessions=1, limit_price_cny=Decimal("9.80"))
        if use_absolute_price
        else EntryRule(kind="next_open_limit", wait_sessions=1, entry_offset_bps=-200)
    )
    result = _replay_entry_rule(protocol_data, sample, rule, execution=execution)

    (order,) = result.orders
    (attempt,) = result.fills
    assert order.created_on == sample.calendar[0]
    assert order.scheduled_for == attempt.session == sample.calendar[1]
    assert order.limit_price == attempt.limit_price == 9.80
    assert order.attempt_count == 1
    assert order.requested_quantity == 600
    assert order.submitted_quantity == 600
    assert order.reserved_cash == 5880
    assert attempt.price == price
    assert attempt.reason == reason
    assert result.execution_qualified
    assert result.daily_nav[0].frozen_cash == 6000
    assert result.daily_nav[1].frozen_cash == 0
    assert result.daily_nav[1].cash == 10000 - (600 * price if price else 0)
    assert result.trades[0].entry_date == (sample.calendar[1] if price else None)


def test_entry_account_open_known_keeps_603277_fill_when_only_later_high_changes(
    protocol_data: dict,
) -> None:
    from sequoia_x.research.entry_portfolio import run_entry_portfolio
    from sequoia_x.research.entry_rules import EntryRule
    from sequoia_x.research.replay import FeeSchedule, Signal

    symbol = "603277"
    sample = _sample(
        sessions=3,
        symbols=(symbol,),
        changes={
            (0, symbol): {"open": 15.00, "high": 15.10, "low": 14.90, "close": 15.00},
            (1, symbol): {"open": 15.20, "low": 15.00, "close": 15.10},
        },
        state_changes={
            (0, symbol): {"limit_up": 17.11, "limit_down": 14.00},
            (1, symbol): {"limit_up": 17.11, "limit_down": 14.00},
        },
    )
    fee = FeeSchedule(
        effective_from=date(2000, 1, 1),
        commission_rate=0.0003,
        min_commission=5,
        stamp_tax_rate=0.0005,
        transfer_fee_rate=0.00001,
    )
    execution = _execution().model_copy(update={"fees": (fee,), "slippage_bps": 10})
    selection = _policy()
    rule = EntryRule(
        kind="next_open_limit",
        wait_sessions=1,
        limit_price_cny=Decimal("15.55"),
    )
    signal = Signal(symbol=symbol, signal_date=sample.calendar[0])

    def replay(high: float, opening_fill_basis: str | None):
        changed = sample.model_copy(
            update={
                "bars": tuple(
                    bar.model_copy(update={"high": high})
                    if bar.symbol == symbol and bar.date == sample.calendar[1]
                    else bar
                    for bar in sample.bars
                )
            }
        )
        frozen = _frozen(
            protocol_data,
            changed,
            execution,
            selection,
            entry_order_time=rule.entry_order_time,
            initial_capital=110000,
            max_position_fraction=0.2,
        )
        kwargs = {} if opening_fill_basis is None else {
            "opening_fill_basis": opening_fill_basis,
        }
        return run_entry_portfolio(
            changed,
            frozen,
            execution,
            selection,
            entry_rule=rule,
            signals=(signal,),
            **kwargs,
        )

    cold_original = replay(15.20, None)
    cold_later_high = replay(15.23, None)
    open_known_original = replay(15.20, "open_known")
    open_known_later_high = replay(15.23, "open_known")

    cold_attempt = cold_original.fills[0]
    assert cold_attempt.reason == "slipped_price_outside_observed_range"
    assert cold_attempt.quantity == 0
    assert cold_later_high.fills[0].quantity == 1400
    for result in (open_known_original, open_known_later_high):
        attempt = result.fills[0]
        assert attempt.quantity == 1400
        assert attempt.market_price == 15.2
        assert attempt.price == 15.22
        assert attempt.gross == 21308.0
        assert attempt.commission == 6.39
        assert attempt.transfer_fee == 0.21
        assert attempt.slippage_cost == 28.0
        assert attempt.cash_delta == -21314.60


@pytest.mark.parametrize(
    ("first_open", "first_reason", "first_release", "account_cash"),
    [
        (9.70, "daily_volume_is_simulation_upper_bound", 60.00, 249.90),
        (9.82, "open_above_buy_limit", 5885.06, 6074.96),
    ],
)
def test_limited_opening_batch_reserves_at_each_order_cap_with_fees(
    protocol_data: dict,
    first_open: float,
    first_reason: str,
    first_release: float,
    account_cash: float,
) -> None:
    from sequoia_x.research.entry_rules import EntryRule
    from sequoia_x.research.replay import Signal

    sample = _sample(
        symbols=("AAA", "BBB"),
        changes={
            (1, "AAA"): {"open": first_open, "low": 9.60},
            (1, "BBB"): {"open": 9.80, "low": 9.70},
            (2, "AAA"): {"open": 9.70, "low": 9.60},
        },
    )
    execution = _execution()
    fee = execution.fees[0].model_copy(update={
        "commission_rate": 0.0003, "min_commission": 5, "transfer_fee_rate": 0.00001,
    })
    execution = execution.model_copy(update={"fees": (fee,)})
    selection = _policy().model_copy(update={"daily_entry_slots": 2})
    signals = tuple(
        Signal(symbol=symbol, signal_date=sample.calendar[0]) for symbol in ("BBB", "AAA")
    )
    rule = EntryRule(kind="next_open_limit", wait_sessions=1, entry_offset_bps=-200)
    result = _replay_entry_rule(
        protocol_data, sample, rule, execution=execution, selection=selection, signals=signals,
    )
    first, second = result.orders
    first_fill, second_fill = result.fills

    assert [order.symbol for order in result.orders] == ["AAA", "BBB"]
    assert [order.requested_quantity for order in result.orders] == [600, 600]
    assert first.limit_price == first_fill.limit_price == 9.80
    assert first.submitted_quantity == first_fill.submitted_quantity == 600
    assert first.reserved_cash == first_fill.reserved_cash == 5885.06
    assert first.released_cash == first_fill.released_cash == first_release
    assert first_fill.reason == first_reason
    assert second.submitted_quantity == second_fill.submitted_quantity == 400
    assert second.reserved_cash == second_fill.reserved_cash == 3925.04
    assert second.released_cash == second_fill.released_cash == 0
    assert (second_fill.gross, second_fill.commission, second_fill.transfer_fee) == (3920, 5, 0.04)
    assert [order.attempt_count for order in result.orders] == [1, 1]
    assert all(fill.session == sample.calendar[1] for fill in result.fills)
    assert result.daily_nav[0].frozen_cash == 10000
    assert result.daily_nav[1].frozen_cash == 0
    assert result.daily_nav[1].cash == account_cash


@pytest.mark.parametrize(
    ("sample_options", "reason", "execution_qualified"),
    [
        (
            {
                "changes": {(1, "AAA"): {"open": 9.80, "high": 9.80, "low": 9.70, "close": 9.80}},
                "state_changes": {(1, "AAA"): {"limit_up": 9.80}},
            },
            "open_at_limit_up",
            True,
        ),
        (
            {"changes": {(1, "AAA"): {"open": 11, "high": 11, "low": 9.50}}},
            "open_at_limit_up",
            True,
        ),
        ({"state_changes": {(1, "AAA"): {"suspended": True}}}, "not_tradable", True),
        ({"omit_bars": {(1, "AAA")}}, "missing_bar_or_state", False),
        (
            {"omit_bars": {(1, "AAA")}, "omit_states": {(1, "AAA")}},
            "missing_bar_or_state",
            False,
        ),
        (
            {"state_changes": {(1, "AAA"): {"limit_down": 9.90, "is_st": True}}},
            "risk_warning_rules_not_supported",
            False,
        ),
        (
            {"state_changes": {(1, "AAA"): {"limit_down": 9.001}}},
            "unsupported_limit_price_tick",
            False,
        ),
        (
            {"state_changes": {(1, "AAA"): {"limit_up": 11.001}}},
            "unsupported_limit_price_tick",
            False,
        ),
        (
            {"state_changes": {(1, "AAA"): {"limit_rule": "unbounded"}}},
            "unsupported_unbounded_price_limit",
            False,
        ),
        (
            {"changes": {(1, "AAA"): {"open": 9.80, "low": 9.70, "close": None}}},
            "missing_execution_data",
            False,
        ),
        (
            {"changes": {(1, "AAA"): {"open": 9.80, "low": 9.70, "close": 9.60}}},
            "invalid_execution_data",
            False,
        ),
        (
            {"changes": {(1, "AAA"): {"open": 9.80, "low": 9.70, "close": 10.10}}},
            "invalid_execution_data",
            False,
        ),
    ],
)
def test_fixed_limit_preserves_exchange_and_data_rejections(
    protocol_data: dict, sample_options: dict, reason: str, execution_qualified: bool,
) -> None:
    from sequoia_x.research.entry_rules import EntryRule

    sample = _sample(**sample_options)
    rule = EntryRule(kind="next_open_limit", wait_sessions=1, entry_offset_bps=-200)
    result = _replay_entry_rule(protocol_data, sample, rule)
    (order,) = result.orders
    (attempt,) = result.fills

    assert order.limit_price == attempt.limit_price == (9.80 if order.submitted_quantity else None)
    assert order.attempt_count == 1
    assert attempt.symbol == order.symbol
    assert attempt.session == order.scheduled_for
    assert attempt.reason == reason
    assert attempt.quantity == 0
    assert order.released_cash == attempt.released_cash == order.reserved_cash
    assert result.execution_qualified == execution_qualified
    expected_reasons = () if execution_qualified else (f"{order.order_id}:{reason}",)
    assert result.execution_reasons == expected_reasons


def test_fixed_limit_below_exchange_minimum_is_never_submitted(protocol_data: dict) -> None:
    from sequoia_x.research.entry_rules import EntryRule

    sample = _sample(state_changes={(1, "AAA"): {"limit_down": 9.90}})
    rule = EntryRule(kind="next_open_limit", wait_sessions=1, entry_offset_bps=-200)
    result = _replay_entry_rule(protocol_data, sample, rule)
    (order,) = result.orders

    assert order.limit_price is None
    assert order.scheduled_for == sample.calendar[1]
    assert order.reason == "buy_limit_below_session_limit_down"
    assert order.submitted_quantity == order.attempt_count == 0
    assert result.fills == ()
    assert result.execution_qualified
    assert result.daily_nav[1].available_cash == 10000


def test_opening_order_and_fill_record_the_lower_exchange_cap(protocol_data: dict) -> None:
    from sequoia_x.research.entry_rules import EntryRule

    sample = _sample()
    rule = EntryRule(kind="next_open_limit", wait_sessions=1, limit_price_cny=Decimal("12.00"))
    result = _replay_entry_rule(protocol_data, sample, rule)
    (order,) = result.orders
    (attempt,) = result.fills

    assert order.order_type == "strategy_buy_limit"
    assert order.limit_price == attempt.limit_price == 11.00
    assert order.submitted_quantity == 500
    assert order.reserved_cash == 5500
    assert attempt.price == 10.00


def test_fixed_limit_is_pending_when_next_open_is_outside_replay(protocol_data: dict) -> None:
    from sequoia_x.research.entry_rules import EntryRule
    from sequoia_x.research.protocol import DateWindow

    sample = _sample()
    signal_date, next_session = sample.calendar[:2]
    rule = EntryRule(kind="next_open_limit", wait_sessions=1, entry_offset_bps=200)
    window = DateWindow(start=signal_date, end=signal_date)
    result = _replay_entry_rule(protocol_data, sample, rule, window=window)
    (order,) = result.orders

    assert order.created_on == signal_date
    assert order.scheduled_for == next_session
    assert order.status == "pending"
    assert order.limit_price == 10.20
    assert order.reason == "next_session_day"
    assert order.attempt_count == 0
    assert result.fills == ()


def test_final_rebound_close_keeps_pending_and_untriggered_orders_distinct(
    protocol_data: dict,
) -> None:
    from sequoia_x.research.entry_rules import EntryRule
    from sequoia_x.research.protocol import DateWindow
    from sequoia_x.research.replay import Signal

    sample = _sample(symbols=("AAA", "BBB"), changes={(3, "AAA"): {"low": 9.80}})
    signal_date, cutoff, next_session = (sample.calendar[index] for index in (0, 3, 4))
    rule = EntryRule(kind="rebound_close", wait_sessions=3, rebound_bps=200)
    signals = tuple(
        Signal(symbol=symbol, signal_date=signal_date) for symbol in ("AAA", "BBB")
    )
    window = DateWindow(start=signal_date, end=cutoff)
    result = _replay_entry_rule(protocol_data, sample, rule, signals=signals, window=window)
    orders = {order.symbol: order for order in result.orders}
    pending, untriggered = orders["AAA"], orders["BBB"]

    assert pending.created_on == cutoff
    assert (pending.status, pending.reason) == ("pending", "next_session_day")
    assert pending.scheduled_for == next_session
    assert pending.limit_price == 10.00
    assert pending.requested_quantity == 600
    assert pending.frozen_cash == 6000
    assert pending.attempt_count == 0
    assert (untriggered.status, untriggered.reason) == ("rejected", "entry_rule_no_trigger")
    assert untriggered.scheduled_for is None
    assert untriggered.limit_price is None
    assert untriggered.requested_quantity == untriggered.frozen_cash == 0
    assert result.fills == ()


@pytest.mark.parametrize(
    ("opening", "price", "reason"),
    [
        (10.20, 10.20, "daily_volume_is_simulation_upper_bound"),
        (10.30, None, "open_above_buy_limit"),
    ],
)
def test_rebound_uses_confirmation_close_for_next_auction(
    protocol_data: dict, opening: float, price: float | None, reason: str,
) -> None:
    from sequoia_x.research.entry_rules import EntryRule

    sample = _sample(
        sessions=66,
        changes={
            (2, "AAA"): {"low": 10, "high": 10.20, "close": 10.20},
            (3, "AAA"): {"open": opening, "low": 10, "high": 10.40},
        },
    )
    rule = EntryRule(kind="rebound_close", wait_sessions=3, rebound_bps=200)
    result = _replay_entry_rule(protocol_data, sample, rule)
    (order,) = (order for order in result.orders if order.side == "buy")
    (attempt,) = (fill for fill in result.fills if fill.side == "buy")

    assert order.created_on == sample.calendar[2]
    assert order.scheduled_for == attempt.session == sample.calendar[3]
    assert order.limit_price == 10.20
    assert order.attempt_count == 1
    assert attempt.price == price
    assert attempt.reason == reason
    assert [day.frozen_cash for day in result.daily_nav[:3]] == [0, 0, 6000]
    assert result.trades[0].exit_date == (sample.calendar[63] if price is not None else None)


def test_unconfirmed_rebound_spends_no_cash_or_entry_slot(protocol_data: dict) -> None:
    from sequoia_x.research.entry_rules import EntryRule
    from sequoia_x.research.replay import Signal

    sample = _sample(symbols=("AAA", "BBB"), changes={(2, "BBB"): {"low": 9.80}})
    signals = tuple(
        Signal(symbol=symbol, signal_date=sample.calendar[0]) for symbol in ("AAA", "BBB")
    )
    rule = EntryRule(kind="rebound_close", wait_sessions=3, rebound_bps=200)
    result = _replay_entry_rule(protocol_data, sample, rule, signals=signals)
    orders = {order.symbol: order for order in result.orders}
    (attempt,) = result.fills

    assert orders["AAA"].reason == "entry_rule_no_trigger"
    assert orders["AAA"].requested_quantity == 0
    assert orders["AAA"].frozen_cash == 0
    assert orders["AAA"].limit_price is None
    assert [day.frozen_cash for day in result.daily_nav[:3]] == [0, 0, 6000]
    assert orders["BBB"].status == "filled"
    assert attempt.symbol == "BBB"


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


@pytest.mark.parametrize("kind", ["breakout_close", "rebound_close"])
def test_known_ex_date_before_trigger_cancels_the_wait(protocol_data: dict, kind: str) -> None:
    from sequoia_x.research.entry_portfolio import run_entry_portfolio
    from sequoia_x.research.entry_rules import EntryRule
    from sequoia_x.research.replay import Signal

    sample = _sample(
        sessions=5,
        changes={
            (0, "AAA"): {"open": 10, "high": 10.5, "low": 9.5, "close": 10},
            (1, "AAA"): {"open": 10.3, "high": 10.5, "low": 10.25, "close": 10.4},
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
    parameters = {"rebound_bps": 200} if kind == "rebound_close" else {}
    rule = EntryRule.model_validate({"kind": kind, **parameters})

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


def test_up_close_waits_for_both_conditions_and_attempts_only_the_next_open(protocol_data):
    from sequoia_x.research.entry_rules import EntryRule, EntryRuleObserver

    sample = _sample(
        symbols=("AAA", "BBB"),
        changes={
            (0, "AAA"): {"close": 10.50, "high": 10.50},
            (1, "AAA"): {"low": 9.75},  # 反弹但比昨日下跌
            (2, "AAA"): {"low": 9.75},  # 反弹但与昨日相等
            (2, "BBB"): {"close": 10.90, "high": 10.90},
            (3, "AAA"): {"low": 10, "close": 10.20, "high": 10.20},
            (4, "AAA"): {"open": 10.30, "high": 10.40},
        },
    )
    d0, d1, d2, d3, d4 = sample.calendar[:5]
    legacy = EntryRule(kind="rebound_close", rebound_bps=200)
    strict = EntryRule(kind="rebound_close", rebound_bps=200, require_up_close=True)
    observer = EntryRuleObserver(sample)
    assert observer.observe(legacy, symbol="AAA", signal_date=d0, through=d4).trigger_date == d1
    assert observer.observe(strict, symbol="AAA", signal_date=d0, through=d2).status == "cutoff"
    assert observer.observe(strict, symbol="AAA", signal_date=d0, through=d4).trigger_date == d3
    (buy,) = _replay_entry_rule(protocol_data, sample, strict).orders
    assert (buy.created_on, buy.scheduled_for, buy.limit_price) == (d3, d4, 10.20)
    assert buy.attempt_count == 1 and buy.filled_quantity == 0
    assert "open_above_buy_limit" in buy.reason
    assert legacy.policy_id != strict.policy_id
    assert "require_up_close" not in legacy.model_dump()


@pytest.mark.parametrize(("changes", "reason"), [
    ({"omit_bars": {(1, "AAA")}}, "entry_rule_missing_bar"),
    ({"changes": {(1, "AAA"): {"close": None}}}, "entry_rule_invalid_bar"),
    ({"changes": {(1, "AAA"): {"price_basis": "back_adjusted"}}}, "entry_rule_invalid_bar"),
    ({"changes": {(1, "AAA"): {"available_on": date(2024, 1, 3)}}}, "entry_rule_late_bar"),
    ({"state_changes": {(1, "AAA"): {"suspended": True}}}, "entry_rule_invalid_state"),
    ({"actions": ({"symbol": "AAA", "ex_date": date(2024, 1, 2),
                   "available_on": date(2024, 1, 1)},)}, "entry_rule_ex_date"),
])
def test_up_close_cancels_on_a_gap_or_known_ex_date(changes, reason):
    from sequoia_x.research.entry_rules import EntryRule, EntryRuleObserver

    sample = _sample(**changes)
    strict = EntryRule(kind="rebound_close", rebound_bps=200, require_up_close=True)
    result = EntryRuleObserver(sample).observe(
        strict, symbol="AAA", signal_date=sample.calendar[0], through=sample.calendar[3]
    )
    assert (result.status, result.reason, result.resolved_on) == (
        "cancelled",
        reason,
        sample.calendar[1],
    )


def test_up_close_requires_intraday_rebound_and_ignores_future_information():
    from sequoia_x.research.entry_rules import EntryRule, EntryRuleObserver

    sample = _sample(
        changes={
            (1, "AAA"): {"open": 10.1, "low": 10.1, "high": 10.1, "close": 10.1},
            (2, "AAA"): {"low": 10, "high": 10.5, "close": 10.2},
        },
        actions=({"symbol": "AAA", "ex_date": date(2024, 1, 3),
                  "available_on": date(2024, 1, 4)},),
    )
    strict = EntryRule(kind="rebound_close", rebound_bps=200, require_up_close=True)
    result = EntryRuleObserver(sample).observe(
        strict, symbol="AAA", signal_date=sample.calendar[0], through=sample.calendar[-1]
    )
    assert result.trigger_date == sample.calendar[2]
