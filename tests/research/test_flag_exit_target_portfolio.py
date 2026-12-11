"""Shared-account target-exit ordering and day-30 reduction behavior."""

from datetime import date
from decimal import Decimal
from types import SimpleNamespace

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


def test_day30_partial_reduction_stops_and_does_not_claim_first_target(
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
    )

    plan, = result.plans
    assert plan.day30_decided_on == sample.calendar[30]
    assert plan.reduction_initial_quantity == 400
    assert plan.reduction_filled_quantity == 100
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
    assert not any(
        fill.quantity
        and fill.session == sample.calendar[32]
        and fill.order_id.startswith("sell-reduce:")
        for fill in result.account.fills
    )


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
