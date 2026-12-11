"""Shared-account target-exit ordering and day-30 reduction behavior."""

from datetime import date
from decimal import Decimal
from types import SimpleNamespace

import pytest

from sequoia_x.research.dataset import CorporateAction
from sequoia_x.research.exit_targets import (
    TargetComputation,
    TargetMethod,
    adjusted_entry_price,
)
from sequoia_x.research.portfolio import PortfolioPolicy
from sequoia_x.research.replay import Signal
from tests.research.test_portfolio import _execution, _frozen, _sample


def _method() -> TargetMethod:
    return TargetMethod(
        id="synthetic-target",
        kind="resistance_quantile",
        window=60,
        lower_quantile=0.75,
        upper_quantile=0.95,
        lower_floor=1.03,
        upper_floor=1.06,
    )


def _run(
    tmp_path,
    protocol_data,
    monkeypatch,
    sample,
    signals,
    *,
    lower,
    upper,
    matching="day_strict",
    day30_reduce=False,
    max_positions=3,
    max_fraction=0.5,
    initial_capital=10000,
    target_status="available",
    target_reason=None,
    name="run",
):
    import sequoia_x.research.exit_target_portfolio as target_portfolio

    execution = _execution()
    selection = PortfolioPolicy(
        daily_entry_slots=3,
        selection="symbol_order",
        seed=7,
    )
    directory = tmp_path / name
    directory.mkdir()
    frozen = _frozen(
        directory,
        protocol_data,
        sample,
        execution,
        selection,
        max_position_fraction=max_fraction,
        max_positions=max_positions,
        initial_capital=initial_capital,
    )

    def fixed_target(snapshot, symbol, entry_date, entry_price, method):
        return TargetComputation(
            method_id=method.id,
            kind=method.kind,
            status=target_status,
            reason=target_reason,
            entry_price=entry_price,
            lower_price=lower if target_status == "available" else None,
            upper_price=upper if target_status == "available" else None,
            window_sessions=60 if target_status == "available" else 0,
            observations=60 if target_status == "available" else 0,
        )

    monkeypatch.setattr(target_portfolio, "compute_target_range", fixed_target)
    return target_portfolio.run_target_portfolio(
        sample,
        frozen,
        execution,
        selection,
        target_method=_method(),
        signals=signals,
        target_matching=matching,
        day30_reduce=day30_reduce,
    )


def _backstop_release_fills(
    tmp_path,
    protocol_data,
    sample,
    *,
    original_quantity,
    bonus_quantity,
    initial_capital,
    name,
):
    import sequoia_x.research.exit_target_portfolio as target_portfolio
    from sequoia_x.research.portfolio import PortfolioOrder
    from sequoia_x.research.protocol import DateWindow

    execution = _execution()
    selection = PortfolioPolicy(
        daily_entry_slots=3,
        selection="symbol_order",
        seed=7,
    )
    directory = tmp_path / name
    directory.mkdir()
    frozen = _frozen(
        directory,
        protocol_data,
        sample,
        execution,
        selection,
        initial_capital=initial_capital,
        max_position_fraction=1.0,
        max_positions=1,
    )
    signal = Signal(symbol="AAA", signal_date=sample.calendar[0])
    account = target_portfolio._TargetAccount(
        sample,
        frozen,
        execution,
        selection,
        DateWindow(start=sample.calendar[0], end=sample.calendar[-1]),
        sample.calendar,
        (signal,),
        (),
        _method(),
        "day_strict",
    )
    lot = account.lots[signal.signal_id]
    lot.entry_date = sample.calendar[1]
    lot.entry_index = 1
    lot.entry_quantity = original_quantity
    lot.quantity = original_quantity + bonus_quantity
    lot.entry_cash = Decimal(str(original_quantity * 10))
    lot.last_market_value = Decimal(str(lot.quantity * 7.20))
    state = target_portfolio._TargetState(
        lot=lot,
        method=_method(),
        computation=TargetComputation(
            method_id="synthetic-target",
            kind="resistance_quantile",
            status="fallback",
            reason="insufficient_history",
            entry_price=10,
        ),
        fallback=True,
        reference_price=Decimal("7.142857142857142857142857143"),
        unlisted_releases=[(sample.calendar[3], bonus_quantity)],
    )
    account.targets[signal.signal_id] = state
    account.cash = Decimal(str(initial_capital))
    account.orders = [
        PortfolioOrder(
            order_id="sell:" + signal.signal_id,
            trade_id=lot.trade_id,
            signal_id=signal.signal_id,
            episode_id=None,
            symbol="AAA",
            side="sell",
            created_on=sample.calendar[1],
            scheduled_for=sample.calendar[2],
            requested_quantity=lot.quantity,
            filled_quantity=0,
            frozen_cash=0,
            status="pending",
            reason="after_day_60_close_next_tradable_open",
            attempt_count=0,
        )
    ]
    account._process_backstops(sample.calendar[2], account.cash)
    account._release_listed_shares(state, sample.calendar[3])
    account._process_backstops(sample.calendar[3], account.cash)
    return account


def _unlisted_action_account(
    tmp_path,
    protocol_data,
    sample,
    *,
    fallback,
    name,
):
    import sequoia_x.research.exit_target_portfolio as target_portfolio
    from sequoia_x.research.portfolio import PortfolioOrder
    from sequoia_x.research.protocol import DateWindow

    execution = _execution()
    selection = PortfolioPolicy(
        daily_entry_slots=3,
        selection="symbol_order",
        seed=7,
    )
    directory = tmp_path / name
    directory.mkdir()
    frozen = _frozen(
        directory,
        protocol_data,
        sample,
        execution,
        selection,
        initial_capital=10000,
        max_position_fraction=1.0,
        max_positions=1,
    )
    signal = Signal(symbol="AAA", signal_date=sample.calendar[0])
    account = target_portfolio._TargetAccount(
        sample,
        frozen,
        execution,
        selection,
        DateWindow(start=sample.calendar[0], end=sample.calendar[-1]),
        sample.calendar,
        (signal,),
        (),
        _method(),
        "day_strict",
    )
    lot = account.lots[signal.signal_id]
    lot.entry_date = sample.calendar[1]
    lot.entry_index = 1
    lot.entry_quantity = 500
    lot.quantity = 500
    lot.entry_cash = Decimal("5000")
    lot.last_market_value = Decimal("5000")
    state = target_portfolio._TargetState(
        lot=lot,
        method=_method(),
        computation=TargetComputation(
            method_id="synthetic-target",
            kind="resistance_quantile",
            status="fallback" if fallback else "available",
            reason="insufficient_history" if fallback else None,
            entry_price=10,
            lower_price=None if fallback else 10.50,
            upper_price=None if fallback else 11.00,
        ),
        fallback=fallback,
        reference_price=Decimal("10"),
        lower_price=None if fallback else Decimal("10.50"),
        upper_price=None if fallback else Decimal("11.00"),
        lower_initial_quantity=0 if fallback else 500,
        lower_remaining_quantity=0 if fallback else 500,
    )
    if fallback:
        state.reduction_remaining_quantity = 500
        order_id = "sell-reduce:" + signal.signal_id
        order_type = "day30_reduction"
        limit_price = None
        requested_quantity = 500
    else:
        order_id = "sell-target:" + signal.signal_id + ":lower"
        order_type = "target_limit_sell"
        limit_price = 10.50
        requested_quantity = 500
    account.targets[signal.signal_id] = state
    account.orders = [
        PortfolioOrder(
            order_id=order_id,
            trade_id=lot.trade_id,
            signal_id=signal.signal_id,
            episode_id=None,
            symbol="AAA",
            side="sell",
            created_on=sample.calendar[1],
            scheduled_for=sample.calendar[2],
            requested_quantity=requested_quantity,
            filled_quantity=0,
            frozen_cash=0,
            order_type=order_type,
            limit_price=limit_price,
            status="pending",
            reason="corporate_action_submission_test",
            attempt_count=0,
        )
    ]
    return account, signal, state


def test_opening_target_batch_precedes_buy_but_does_not_fund_same_open(
    tmp_path, protocol_data, monkeypatch
) -> None:
    sample = _sample(
        sessions=4,
        symbols=("AAA", "BBB", "CCC"),
        changes={
            (2, "AAA"): {"open": 10.9, "high": 11.0, "low": 10.8, "close": 10.9},
            (2, "BBB"): {"open": 10, "high": 10, "low": 10, "close": 10},
            (2, "CCC"): {"open": 10, "high": 10, "low": 10, "close": 10},
        },
    )
    signals = (
        Signal(symbol="AAA", signal_date=sample.calendar[0]),
        Signal(symbol="BBB", signal_date=sample.calendar[1]),
        Signal(symbol="CCC", signal_date=sample.calendar[1]),
    )

    result = _run(
        tmp_path,
        protocol_data,
        monkeypatch,
        sample,
        signals,
        lower=10.5,
        upper=11.0,
        max_fraction=0.6,
    )

    positive = [
        fill
        for fill in result.account.fills
        if fill.quantity and fill.session == sample.calendar[2]
    ]
    assert [(fill.side, fill.symbol, fill.quantity) for fill in positive[:2]] == [
        ("sell", "AAA", 200),
        ("buy", "BBB", 400),
    ]
    assert positive[0].order_id.startswith("sell-target:")
    assert positive[0].price == 10.9
    ccc = next(
        order
        for order in result.account.orders
        if order.side == "buy" and order.symbol == "CCC"
    )
    assert ccc.filled_quantity == 0
    assert ccc.reason.startswith("insufficient_cash_at_limit_or_lot")


def test_intraday_target_cross_runs_after_buy_and_cannot_fund_it(
    tmp_path, protocol_data, monkeypatch
) -> None:
    sample = _sample(
        sessions=4,
        symbols=("AAA", "BBB", "CCC"),
        changes={
            (2, "AAA"): {"open": 10.2, "high": 10.6, "low": 10.0, "close": 10.4},
            (2, "BBB"): {"open": 10, "high": 10, "low": 10, "close": 10},
            (2, "CCC"): {"open": 10, "high": 10, "low": 10, "close": 10},
        },
    )
    signals = (
        Signal(symbol="AAA", signal_date=sample.calendar[0]),
        Signal(symbol="BBB", signal_date=sample.calendar[1]),
        Signal(symbol="CCC", signal_date=sample.calendar[1]),
    )

    result = _run(
        tmp_path,
        protocol_data,
        monkeypatch,
        sample,
        signals,
        lower=10.5,
        upper=11.0,
        max_fraction=0.6,
    )

    positive = [
        fill
        for fill in result.account.fills
        if fill.quantity and fill.session == sample.calendar[2]
    ]
    assert [(fill.side, fill.symbol, fill.quantity) for fill in positive[:2]] == [
        ("buy", "BBB", 400),
        ("sell", "AAA", 200),
    ]
    assert positive[1].price == 10.5
    ccc = next(
        order
        for order in result.account.orders
        if order.side == "buy" and order.symbol == "CCC"
    )
    assert ccc.filled_quantity == 0
    assert ccc.reason.startswith("insufficient_cash_at_limit_or_lot")


def test_intraday_target_fill_cannot_free_opening_position_slot(
    tmp_path, protocol_data, monkeypatch
) -> None:
    sample = _sample(
        sessions=4,
        symbols=("AAA", "BBB"),
        changes={
            (2, "AAA"): {"open": 10.2, "high": 10.6, "low": 10.0, "close": 10.4},
            (2, "BBB"): {"open": 10, "high": 10, "low": 10, "close": 10},
        },
    )
    signals = (
        Signal(symbol="AAA", signal_date=sample.calendar[0]),
        Signal(symbol="BBB", signal_date=sample.calendar[1]),
    )

    result = _run(
        tmp_path,
        protocol_data,
        monkeypatch,
        sample,
        signals,
        lower=10.5,
        upper=11.0,
        max_positions=1,
        max_fraction=0.6,
    )

    bbb = next(
        order
        for order in result.account.orders
        if order.side == "buy" and order.symbol == "BBB"
    )
    assert bbb.filled_quantity == 0
    assert bbb.reason == "max_positions_pre_auction"
    assert any(
        fill.side == "sell" and fill.symbol == "AAA" and fill.quantity == 200
        for fill in result.account.fills
    )


def test_day30_partial_reduction_keeps_unfilled_shares_and_retries(
    tmp_path, protocol_data, monkeypatch
) -> None:
    sample = _sample(
        sessions=34,
        symbols=("AAA",),
        changes={
            (30, "AAA"): {"open": 10, "high": 10, "low": 9, "close": 9},
            (31, "AAA"): {
                "open": 10,
                "high": 10.5,
                "low": 10,
                "close": 10,
                "volume": 100,
            },
            (32, "AAA"): {
                "open": 10,
                "high": 10.5,
                "low": 10,
                "close": 10,
                "volume": 10_000,
            },
        },
    )
    signals = (Signal(symbol="AAA", signal_date=sample.calendar[0]),)

    result = _run(
        tmp_path,
        protocol_data,
        monkeypatch,
        sample,
        signals,
        lower=10.8,
        upper=11.0,
        day30_reduce=True,
        max_positions=1,
        max_fraction=1.0,
        initial_capital=11111,
    )

    plan, = result.plans
    assert plan.day30_decided_on == sample.calendar[30]
    assert plan.reduction_initial_quantity == 500
    assert plan.reduction_filled_quantity == 500
    assert plan.reduction_remaining_quantity == 0
    assert plan.reduction_done is True
    assert plan.day30_lower_filled is False
    assert plan.lower_filled_quantity == 0

    day31 = [
        fill
        for fill in result.account.fills
        if fill.quantity and fill.session == sample.calendar[31]
    ]
    assert [(fill.order_id, fill.quantity) for fill in day31] == [
        ("sell-reduce:" + signals[0].signal_id, 100)
    ]
    day32 = [
        fill
        for fill in result.account.fills
        if fill.quantity
        and fill.session == sample.calendar[32]
        and fill.order_id.startswith("sell-reduce:")
    ]
    assert [(fill.order_id, fill.quantity) for fill in day32] == [
        ("sell-reduce:" + signals[0].signal_id, 400)
    ]


def test_fallback_day30_compares_close_with_known_dividend_adjusted_entry_once(
    tmp_path, protocol_data, monkeypatch
) -> None:
    sample = _sample(
        sessions=34,
        symbols=("AAA",),
        changes={
            (1, "AAA"): {
                "open": 10.01,
                "high": 10.01,
                "low": 10.01,
                "close": 10.01,
            },
            (30, "AAA"): {
                "open": 9.60,
                "high": 9.60,
                "low": 9.60,
                "close": 9.60,
            },
        },
        actions=(
            CorporateAction(
                symbol="AAA",
                ex_date=date(2024, 1, 31),
                available_on=date(2024, 1, 1),
                cash_per_share=0.50,
                pay_date=date(2024, 2, 1),
            ),
        ),
    )
    signals = (Signal(symbol="AAA", signal_date=sample.calendar[0]),)

    result = _run(
        tmp_path,
        protocol_data,
        monkeypatch,
        sample,
        signals,
        lower=10.8,
        upper=11.0,
        day30_reduce=True,
        max_positions=1,
        max_fraction=1.0,
        target_status="fallback",
        target_reason="insufficient_history",
    )

    plan, = result.plans
    assert plan.day30_decided_on == sample.calendar[30]
    assert plan.reduction_initial_quantity == 0
    assert plan.reduction_filled_quantity == 0
    assert not any(
        fill.order_id.startswith("sell-reduce:")
        for fill in result.account.fills
    )
    assert len(result.account.corporate_actions) == 2
    assert result.account.trades[0].distributions == pytest.approx(450)


def test_day30_reduction_applies_to_fallback_without_creating_target_tiers(
    tmp_path, protocol_data, monkeypatch
) -> None:
    sample = _sample(
        sessions=34,
        symbols=("AAA",),
        changes={
            (30, "AAA"): {"open": 9.5, "high": 9.5, "low": 9, "close": 9},
            (31, "AAA"): {"open": 9.2, "high": 9.2, "low": 9.2, "close": 9.2},
        },
    )
    signals = (Signal(symbol="AAA", signal_date=sample.calendar[0]),)

    result = _run(
        tmp_path,
        protocol_data,
        monkeypatch,
        sample,
        signals,
        lower=10.8,
        upper=11.0,
        day30_reduce=True,
        max_positions=1,
        max_fraction=1.0,
        target_status="fallback",
        target_reason="insufficient_history",
    )

    plan, = result.plans
    assert plan.status == "fallback"
    assert plan.lower_price is None and plan.upper_price is None
    assert plan.day30_decided_on == sample.calendar[30]
    assert plan.reduction_initial_quantity == 400
    assert plan.reduction_filled_quantity == 400
    assert plan.reduction_done is True
    assert [
        (fill.order_id, fill.quantity)
        for fill in result.account.fills
        if fill.quantity and fill.session == sample.calendar[31]
    ] == [("sell-reduce:" + signals[0].signal_id, 400)]


def test_fallback_keeps_day_60_backstop_without_synthetic_targets(
    tmp_path, protocol_data, monkeypatch
) -> None:
    sample = _sample(sessions=64, symbols=("AAA",))
    signals = (Signal(symbol="AAA", signal_date=sample.calendar[0]),)

    result = _run(
        tmp_path,
        protocol_data,
        monkeypatch,
        sample,
        signals,
        lower=10.8,
        upper=11.0,
        day30_reduce=True,
        max_positions=1,
        max_fraction=1.0,
        target_status="fallback",
        target_reason="insufficient_history",
    )

    plan, = result.plans
    assert plan.lower_price is None and plan.upper_price is None
    assert plan.takeover_session == sample.calendar[60]
    assert plan.target_orders_expired is True
    assert [
        (fill.order_id, fill.quantity, fill.session)
        for fill in result.account.fills
        if fill.quantity and fill.side == "sell"
    ] == [("sell:" + signals[0].signal_id, 900, sample.calendar[61])]


def test_day_touch_fills_exact_touch_while_day_strict_requires_cross(
    tmp_path, protocol_data, monkeypatch
) -> None:
    sample = _sample(
        sessions=4,
        symbols=("AAA",),
        changes={
            (2, "AAA"): {
                "open": 10,
                "high": 10.5,
                "low": 10,
                "close": 10.5,
            },
        },
    )
    signals = (Signal(symbol="AAA", signal_date=sample.calendar[0]),)

    strict = _run(
        tmp_path,
        protocol_data,
        monkeypatch,
        sample,
        signals,
        lower=10.5,
        upper=11.0,
        matching="day_strict",
        max_positions=1,
        max_fraction=1.0,
        name="strict",
    )
    touch = _run(
        tmp_path,
        protocol_data,
        monkeypatch,
        sample,
        signals,
        lower=10.5,
        upper=11.0,
        matching="day_touch",
        max_positions=1,
        max_fraction=1.0,
        name="touch",
    )

    strict_targets = [
        fill
        for fill in strict.account.fills
        if fill.quantity and fill.order_id.startswith("sell-target:")
    ]
    touch_targets = [
        fill
        for fill in touch.account.fills
        if fill.quantity and fill.order_id.startswith("sell-target:")
    ]
    assert strict_targets == []
    assert [(fill.quantity, fill.price) for fill in touch_targets] == [
        (400, 10.5)
    ]


def test_day_strict_uses_submitted_limit_down_for_intraday_classification(
    tmp_path, protocol_data, monkeypatch
) -> None:
    sample = _sample(
        sessions=4,
        symbols=("AAA", "BBB"),
        changes={
            (2, "AAA"): {
                "open": 10.40,
                "high": 10.50,
                "low": 10.40,
                "close": 10.40,
            },
        },
        state_changes={
            (2, "AAA"): {
                "limit_up": 11,
                "limit_down": 10.40,
            },
        },
    )
    signals = (
        Signal(symbol="AAA", signal_date=sample.calendar[0]),
        Signal(symbol="BBB", signal_date=sample.calendar[1]),
    )

    result = _run(
        tmp_path,
        protocol_data,
        monkeypatch,
        sample,
        signals,
        lower=10.32,
        upper=11.0,
        matching="day_strict",
        max_positions=2,
        max_fraction=0.6,
    )

    day2 = [
        fill
        for fill in result.account.fills
        if fill.quantity and fill.session == sample.calendar[2]
    ]
    assert [(fill.side, fill.symbol, fill.quantity) for fill in day2[:2]] == [
        ("buy", "BBB", 400),
        ("sell", "AAA", 200),
    ]
    target_fill = next(
        fill
        for fill in day2
        if fill.order_id.startswith("sell-target:")
    )
    assert target_fill.price == target_fill.limit_price == 10.40


def test_same_day_opening_and_intraday_tier_fills_are_counted_together(
    tmp_path, protocol_data, monkeypatch
) -> None:
    sample = _sample(
        sessions=4,
        symbols=("AAA",),
        changes={
            (2, "AAA"): {
                "open": 11.0,
                "high": 11.20,
                "low": 10.40,
                "close": 11.10,
            },
        },
        state_changes={
            (2, "AAA"): {
                "limit_up": 12,
                "limit_down": 10,
            },
        },
    )
    signals = (Signal(symbol="AAA", signal_date=sample.calendar[0]),)

    result = _run(
        tmp_path,
        protocol_data,
        monkeypatch,
        sample,
        signals,
        lower=10.50,
        upper=11.0,
        matching="day_strict",
        max_positions=1,
        max_fraction=0.6,
    )

    plan, = result.plans
    target_fills = [
        fill
        for fill in result.account.fills
        if fill.quantity
        and fill.session == sample.calendar[2]
        and fill.order_id.startswith("sell-target:")
    ]
    assert [(fill.order_id.rsplit(":", 1)[-1], fill.quantity) for fill in target_fills] == [
        ("lower", 200),
        ("upper", 300),
    ]
    assert plan.same_day_two_tier is True
    assert any(event.event == "same_day_two_tier" for event in result.events)


def test_603110_bonus_shares_are_not_submittable_before_listing(
    tmp_path, protocol_data, monkeypatch
) -> None:
    calendar = (
        date(2021, 6, 2),
        date(2021, 6, 3),
        date(2021, 6, 4),
        date(2021, 6, 7),
        date(2021, 6, 8),
    )
    sample = _sample(
        sessions=len(calendar),
        symbols=("AAA",),
        calendar=calendar,
        changes={
            (2, "AAA"): {
                "open": 7.20,
                "high": 7.50,
                "low": 7.20,
                "close": 7.50,
            },
            (3, "AAA"): {
                "open": 10.50,
                "high": 10.50,
                "low": 10.50,
                "close": 10.50,
            },
        },
        actions=(
            CorporateAction(
                symbol="AAA",
                ex_date=date(2021, 6, 4),
                available_on=date(2021, 5, 31),
                share_multiplier=1.4,
                share_available_on=date(2021, 6, 7),
            ),
        ),
        state_changes={
            (2, "AAA"): {
                "limit_up": 9,
                "limit_down": 6.40,
            },
            (3, "AAA"): {
                "limit_up": 12,
                "limit_down": 7,
            },
        },
    )
    fair = _backstop_release_fills(
        tmp_path,
        protocol_data,
        sample,
        original_quantity=500,
        bonus_quantity=200,
        initial_capital=5556,
        name="fair",
    )
    candidate = _backstop_release_fills(
        tmp_path,
        protocol_data,
        sample,
        original_quantity=300,
        bonus_quantity=120,
        initial_capital=3334,
        name="candidate",
    )

    assert [
        (fill.session, fill.submitted_quantity, fill.quantity)
        for fill in fair.fills
    ] == [
        (date(2021, 6, 4), 500, 500),
        (date(2021, 6, 7), 200, 200),
    ]
    assert [
        (fill.session, fill.submitted_quantity, fill.quantity)
        for fill in candidate.fills
    ] == [
        (date(2021, 6, 4), 300, 300),
        (date(2021, 6, 7), 120, 120),
    ]
    assert fair.orders[0].status == candidate.orders[0].status == "filled"
    assert fair.lots[fair.signals[0].signal_id].quantity == 0
    assert candidate.lots[candidate.signals[0].signal_id].quantity == 0


@pytest.mark.parametrize(
    ("fallback", "order_prefix", "name"),
    (
        (False, "sell-target:", "target"),
        (True, "sell-reduce:", "reduction"),
    ),
)
def test_603110_all_sell_paths_submit_only_listed_shares(
    tmp_path,
    protocol_data,
    monkeypatch,
    fallback,
    order_prefix,
    name,
) -> None:
    calendar = (
        date(2021, 6, 2),
        date(2021, 6, 3),
        date(2021, 6, 4),
        date(2021, 6, 7),
    )
    sample = _sample(
        sessions=len(calendar),
        symbols=("AAA",),
        calendar=calendar,
        changes={
            (2, "AAA"): {
                "open": 7.20,
                "high": 7.60,
                "low": 7.20,
                "close": 7.50,
            },
            (3, "AAA"): {
                "open": 10.50,
                "high": 10.50,
                "low": 10.50,
                "close": 10.50,
            },
        },
        actions=(
            CorporateAction(
                symbol="AAA",
                ex_date=date(2021, 6, 4),
                available_on=date(2021, 5, 31),
                share_multiplier=1.4,
                share_available_on=date(2021, 6, 7),
            ),
        ),
        state_changes={
            (2, "AAA"): {
                "limit_up": 9,
                "limit_down": 6.40,
            },
            (3, "AAA"): {
                "limit_up": 12,
                "limit_down": 7,
            },
        },
    )
    account, signal, state = _unlisted_action_account(
        tmp_path,
        protocol_data,
        sample,
        fallback=fallback,
        name=name,
    )

    account._apply_actions(sample.calendar[2])
    account._sell_due(sample.calendar[2], account.cash)
    account._sell_due_intraday(sample.calendar[2], account.cash)

    order = account.orders[0]
    first_fill = account.fills[-1]
    assert order.order_id.startswith(order_prefix + signal.signal_id)
    assert (first_fill.submitted_quantity, first_fill.quantity) == (500, 500)
    assert state.lot.quantity == 200
    assert state.reduction_remaining_quantity == (200 if fallback else 0)
    assert state.lower_remaining_quantity == (0 if fallback else 200)

    account._apply_actions(sample.calendar[3])
    account._sell_due(sample.calendar[3], account.cash)
    account._sell_due_intraday(sample.calendar[3], account.cash)

    retries = [
        fill
        for fill in account.fills
        if fill.session == sample.calendar[3] and fill.side == "sell"
    ]
    assert retries, (
        account.orders,
        state.unlisted_releases,
        state.lot.quantity,
        state.reduction_remaining_quantity,
        state.lower_remaining_quantity,
    )
    retry = retries[-1]
    assert (retry.submitted_quantity, retry.quantity) == (200, 200)
    assert state.lot.quantity == 0


def test_adjusted_entry_price_uses_only_known_effective_actions_without_targets() -> None:
    entry_date = date(2024, 1, 2)
    ex_date = date(2024, 2, 1)
    actions = (
        CorporateAction(
            symbol="AAA",
            ex_date=ex_date,
            available_on=date(2024, 2, 2),
            cash_per_share=0.5,
            share_multiplier=2,
            pay_date=date(2024, 2, 2),
        ),
    )
    snapshot = SimpleNamespace(
        manifest=SimpleNamespace(as_of=date(2024, 2, 3)),
        actions=actions,
        actions_as_of=lambda on: tuple(
            action for action in actions if action.available_on <= on
        ),
    )

    assert adjusted_entry_price(
        snapshot,
        symbol="AAA",
        entry_date=entry_date,
        entry_price=10,
        on=ex_date,
    ) == Decimal("10")
    assert adjusted_entry_price(
        snapshot,
        symbol="AAA",
        entry_date=entry_date,
        entry_price=10,
        on=date(2024, 2, 2),
    ) == Decimal("4.75")


def test_open_known_basis_is_forwarded_to_shared_quote_helpers(monkeypatch) -> None:
    import sequoia_x.research.exit_target_portfolio as target_portfolio

    calls = {}

    def quote_open(*args, **kwargs):
        calls["open"] = kwargs["opening_fill_basis"]
        return "open-fill"

    def quote_target(*args, **kwargs):
        calls["target"] = kwargs["opening_fill_basis"]
        return "target-fill"

    monkeypatch.setattr(target_portfolio, "quote_open_fill", quote_open)
    monkeypatch.setattr(target_portfolio, "quote_day_target_sell", quote_target)
    monkeypatch.setattr(target_portfolio, "_QUOTE_OPEN_FILL_HAS_BASIS", True)
    monkeypatch.setattr(target_portfolio, "_QUOTE_TARGET_SELL_HAS_BASIS", True)

    assert target_portfolio._quote_open_fill(
        None,
        None,
        "sell",
        100,
        0,
        SimpleNamespace(),
        opening_fill_basis="open_known",
    ) == "open-fill"
    assert target_portfolio._quote_day_target_sell(
        None,
        None,
        100,
        Decimal("10.00"),
        SimpleNamespace(),
        acquired_on=date(2024, 1, 2),
        opening_fill_basis="open_known",
    ) == "target-fill"
    assert calls == {"open": "open_known", "target": "open_known"}
