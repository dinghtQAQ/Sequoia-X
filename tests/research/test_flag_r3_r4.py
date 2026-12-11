"""FLAG R3/R4 entry and ranking behavior at the shared account seam."""

from datetime import date, timedelta

import pytest

from sequoia_x.research.entry_rules import EntryRule
from sequoia_x.research.flag_entry_diagnostics import (
    compare_flag_rank_day,
    compare_flag_rankings,
)
from sequoia_x.research.portfolio import PortfolioOrder, PortfolioPolicy
from sequoia_x.research.replay import Signal


def _flag_signal(
    symbol: str,
    signal_date: date,
    width: float | None,
) -> Signal:
    features = {} if width is None else {"consolidation_ratio": width}
    return Signal(
        symbol=symbol,
        signal_date=signal_date,
        strategy="flag",
        features=features,
    )


def test_flag_consolidation_orders_by_frozen_signal_day_width_then_symbol() -> None:
    session = date(2024, 1, 2)
    signals = (
        _flag_signal("AAA", session, 1.20),
        _flag_signal("BBB", session, 1.05),
        _flag_signal("CCC", session, 1.10),
        _flag_signal("DDD", session, None),
        _flag_signal("EEE", session, 1.05),
    )
    policy = PortfolioPolicy(
        daily_entry_slots=5,
        selection="flag_consolidation_10d_asc",
        seed=20261114,
    )

    ordered = policy.ordered_signals(tuple(reversed(signals)), session)

    assert [signal.symbol for signal in ordered] == ["BBB", "EEE", "CCC", "AAA", "DDD"]
    assert [signal.signal_id for signal in ordered] == [
        signal.signal_id
        for signal in sorted(
            signals,
            key=lambda item: (
                item.features.get("consolidation_ratio", float("inf")),
                item.symbol,
            ),
        )
    ]


def test_flag_consolidation_uses_signal_day_feature_and_rejects_cross_use() -> None:
    signal_day = date(2024, 1, 2)
    confirmation_day = signal_day + timedelta(days=1)
    policy = PortfolioPolicy(
        daily_entry_slots=5,
        selection="flag_consolidation_10d_asc",
        seed=20261114,
    )
    signals = (
        _flag_signal("AAA", signal_day, 1.20),
        _flag_signal("BBB", signal_day, 1.05),
    )

    ordered = policy.ordered_signals(signals, confirmation_day)

    assert [signal.symbol for signal in ordered] == ["BBB", "AAA"]
    with pytest.raises(ValueError, match="FLAG"):
        policy.ordered_signals(
            (Signal(symbol="AAA", signal_date=signal_day),),
            confirmation_day,
        )
    with pytest.raises(ValueError, match="FLAG"):
        policy.ordered_signals(
            (_flag_signal("AAA", confirmation_day + timedelta(days=1), 1.01),),
            confirmation_day,
        )


def test_legacy_selections_keep_symbol_and_seeded_shuffle_order() -> None:
    session = date(2024, 1, 2)
    signals = (
        _flag_signal("BBB", session, 1.05),
        _flag_signal("AAA", session, 1.20),
    )
    symbol_order = PortfolioPolicy(daily_entry_slots=5, selection="symbol_order", seed=7)
    shuffle = PortfolioPolicy(daily_entry_slots=5, selection="seeded_shuffle", seed=7)

    assert [signal.symbol for signal in symbol_order.ordered_signals(signals, session)] == [
        "AAA",
        "BBB",
    ]
    first = shuffle.ordered_signals(signals, session)
    second = shuffle.ordered_signals(tuple(reversed(signals)), session)
    assert [signal.signal_id for signal in first] == [
        signal.signal_id for signal in second
    ]
    assert {signal.signal_id for signal in first} == {
        signal.signal_id for signal in signals
    }


def _entry_sample(symbols: tuple[str, ...]):
    from tests.research.test_entry_rules import _sample

    changes = {}
    for symbol in symbols:
        changes[(0, symbol)] = {"open": 10, "high": 10.2, "low": 9.5, "close": 10}
        changes[(1, symbol)] = {"open": 10, "high": 10.6, "low": 9.8, "close": 10.5}
    return _sample(sessions=70, symbols=symbols, changes=changes)


def _frozen_for(tmp_path, protocol_data, sample, execution, selection, rule):
    from tests.research.test_portfolio import _frozen

    directory = tmp_path / selection.selection
    directory.mkdir()
    return _frozen(
        directory,
        protocol_data,
        sample,
        execution,
        selection,
        initial_capital=100000,
        max_position_fraction=0.2,
        max_positions=5,
        entry_order_time=rule.entry_order_time,
    )


def test_top_five_selection_orders_only_selected_signal_ids_without_revival(
    tmp_path,
    protocol_data: dict,
) -> None:
    from sequoia_x.research.entry_portfolio import run_entry_portfolio
    from tests.research.test_entry_rules import _execution

    symbols = ("AAA", "BBB", "CCC", "DDD", "EEE", "FFF")
    widths = {
        "AAA": 1.10,
        "BBB": 1.05,
        "CCC": 1.04,
        "DDD": 1.03,
        "EEE": 1.02,
        "FFF": 1.01,
    }
    sample = _entry_sample(symbols)
    signals = tuple(
        _flag_signal(symbol, sample.calendar[0], widths[symbol]) for symbol in symbols
    )
    execution = _execution()
    rule = EntryRule(
        kind="rebound_close",
        wait_sessions=3,
        rebound_bps=200,
        require_up_close=True,
    )
    width_policy = PortfolioPolicy(
        daily_entry_slots=5,
        selection="flag_consolidation_10d_asc",
        seed=20261114,
    )
    code_policy = PortfolioPolicy(
        daily_entry_slots=5,
        selection="symbol_order",
        seed=20261114,
    )
    confirmation = sample.calendar[1]

    width_result = run_entry_portfolio(
        sample,
        _frozen_for(tmp_path, protocol_data, sample, execution, width_policy, rule),
        execution,
        width_policy,
        signals=signals,
        entry_rule=rule,
    )
    code_result = run_entry_portfolio(
        sample,
        _frozen_for(tmp_path, protocol_data, sample, execution, code_policy, rule),
        execution,
        code_policy,
        signals=signals,
        entry_rule=rule,
    )

    expected_top_five = {
        signal.signal_id
        for signal in width_policy.ordered_signals(signals, confirmation)[:5]
    }
    rejected = next(
        signal for signal in signals if signal.signal_id not in expected_top_five
    )
    buy_orders = {
        order.signal_id: order
        for order in width_result.orders
        if order.side == "buy"
    }
    assert set(buy_orders) == {signal.signal_id for signal in signals}
    assert {
        signal_id
        for signal_id, order in buy_orders.items()
        if order.requested_quantity > 0
    } == expected_top_five
    assert buy_orders[rejected.signal_id].reason == "daily_entry_slots"
    assert buy_orders[rejected.signal_id].requested_quantity == 0
    assert all(order.created_on == confirmation for order in buy_orders.values())
    assert width_result.daily_nav[1].frozen_cash == 100000
    assert {
        fill.signal_id for fill in width_result.fills if fill.side == "buy"
    } == expected_top_five
    assert {
        trade.signal_id
        for trade in width_result.trades
        if trade.entry_date is not None
    } == expected_top_five

    days = compare_flag_rankings(width_result, code_result)
    assert len(days) == 1
    day = days[0]
    assert day["confirmation_date"] == confirmation.isoformat()
    assert day["candidate_count"] == len(signals)
    assert day["multi_candidate"] is True
    assert day["position_slot_constrained"] is False
    assert day["budget_constrained"] is False
    assert day["five_position_or_budget_constrained"] is False
    assert day["same_account_state"] is True
    assert day["rank_changed"] is True
    assert day["top_five_set_changed"] is True
    assert day["selected_set_changed"] is True
    assert day["methods"]["flag_consolidation_10d_asc"]["daily_slot_rejections"] == 1
    assert day["methods"]["symbol_order"]["daily_slot_rejections"] == 1
    assert day["methods"]["flag_consolidation_10d_asc"]["selected"] == 5
    assert day["methods"]["flag_consolidation_10d_asc"]["filled"] == 5
    rows = {row["signal_id"]: row for row in day["candidates"]}
    assert rows[rejected.signal_id]["flag_consolidation_10d_asc"]["top_five"] is False
    assert rows[rejected.signal_id]["symbol_order"]["top_five"] is True

    prior = code_result.daily_nav[0]
    prior_day_changed = code_result.model_copy(update={
        "daily_nav": (
            prior.model_copy(update={"cash": prior.cash + 1}),
            *code_result.daily_nav[1:],
        ),
    })
    prior_day, = compare_flag_rankings(width_result, prior_day_changed)
    assert prior_day["same_account_state"] is True

    confirmation_close = code_result.daily_nav[1]
    divergent_code_result = code_result.model_copy(update={
        "daily_nav": (
            code_result.daily_nav[0],
            confirmation_close.model_copy(update={"cash": confirmation_close.cash + 1}),
            *code_result.daily_nav[2:],
        ),
    })
    divergent_day, = compare_flag_rankings(width_result, divergent_code_result)
    assert divergent_day["same_account_state"] is False


def test_rank_day_separates_multiple_candidates_from_position_or_cash_constraint() -> None:
    session = date(2024, 1, 2)
    signals = (
        _flag_signal("AAA", session, 1.10),
        _flag_signal("BBB", session, 1.20),
    )

    def order(signal: Signal, method: str, reason: str) -> PortfolioOrder:
        selected = reason == "selected"
        return PortfolioOrder(
            order_id=f"{method}:{signal.signal_id}",
            trade_id=f"trade:{signal.signal_id}",
            signal_id=signal.signal_id,
            episode_id=None,
            symbol=signal.symbol,
            side="buy",
            created_on=session,
            scheduled_for=session + timedelta(days=1),
            requested_quantity=100 if selected else 0,
            filled_quantity=0,
            frozen_cash=1000 if selected else 0,
            submitted_quantity=100 if selected else 0,
            unsubmitted_quantity=0 if selected else 100,
            status="pending" if selected else "rejected",
            reason=reason,
            attempt_count=0,
        )

    width_orders = (
        order(signals[0], "width", "selected"),
        order(signals[1], "width", "max_positions_pre_auction"),
    )
    code_orders = (
        order(signals[0], "code", "selected"),
        order(signals[1], "code", "insufficient_cash_at_limit_or_lot"),
    )
    day = compare_flag_rank_day(
        session,
        signals,
        width_orders=width_orders,
        code_orders=code_orders,
    )
    assert day["multi_candidate"] is True
    assert day["position_slot_constrained"] is True
    assert day["budget_constrained"] is True
    assert day["five_position_or_budget_constrained"] is True


def test_single_candidate_volume_difference_is_marked_as_account_path_not_competition() -> None:
    session = date(2021, 12, 9)
    signal = _flag_signal("603078", session, 1.10)

    def order(method: str, quantity: int, reason: str) -> PortfolioOrder:
        return PortfolioOrder(
            order_id=f"{method}:{signal.signal_id}",
            trade_id=f"trade:{signal.signal_id}",
            signal_id=signal.signal_id,
            episode_id=None,
            symbol=signal.symbol,
            side="buy",
            created_on=session,
            scheduled_for=session + timedelta(days=1),
            requested_quantity=quantity,
            filled_quantity=0,
            frozen_cash=quantity * 10,
            submitted_quantity=quantity,
            unsubmitted_quantity=0,
            status="pending" if quantity else "rejected",
            reason=reason,
            attempt_count=0,
        )

    day = compare_flag_rank_day(
        session,
        (signal,),
        width_orders=(order("width", 1100, "selected"),),
        code_orders=(order("code", 0, "max_positions_pre_auction"),),
        same_account_state=False,
    )

    assert day["candidate_count"] == 1
    assert day["multi_candidate"] is False
    assert day["same_account_state"] is False
    assert day["position_slot_constrained"] is True
    assert day["budget_constrained"] is False
    assert day["submitted_shares_changed"] is True


def test_rank_day_diagnostics_reject_missing_orders() -> None:
    session = date(2024, 1, 2)
    signals = (
        _flag_signal("AAA", session, 1.20),
        _flag_signal("BBB", session, 1.05),
    )

    with pytest.raises(ValueError, match="逐笔买入决定"):
        compare_flag_rank_day(
            session,
            signals,
            width_orders=(),
            code_orders=(),
        )
