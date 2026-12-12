from datetime import datetime, time
from decimal import Decimal

import pytest

import sequoia_x.paper.account as paper_account
from sequoia_x.paper.models import PaperAlert, PaperDay, PaperSubmission
from sequoia_x.planning import daily
from sequoia_x.planning.operator_selection import (
    FLAG_LOW_VOL20_EFFECTIVE_FROM,
    FLAG_REBOUND_CLOSE_V1,
    FLAG_REBOUND_CLOSE_V2,
    FLAG_REBOUND_CLOSE_V3,
)
from sequoia_x.research.dataset import CorporateAction
from tests.test_flag_rebound_operation import (
    CALENDAR,
    SIGNAL,
    SYMBOL,
    advance,
    market_for,
    paper_run,
)
from tests.test_planning import ZONE

OTHER_SYMBOL = "600002"


def market_history(index, first_bars, second_bars, *, actions=(), rules=None, additional_bars=None):
    market = market_for(index)
    snapshot = market.snapshot
    rules = rules or {}
    histories = {SYMBOL: first_bars, OTHER_SYMBOL: second_bars, **(additional_bars or {})}
    bars = tuple(
        bar.model_copy(update={"symbol": symbol, **changes.get(bar.date, {})})
        for symbol, changes in histories.items()
        for bar in snapshot.bars
    )
    states = tuple(
        state.model_copy(update={
            "symbol": symbol, **rules.get((symbol, state.effective_date), {})
        })
        for symbol in histories
        for state in snapshot.states
    )
    return market.model_copy(update={
        "snapshot": snapshot.model_copy(update={
            "manifest": snapshot.manifest.model_copy(update={"symbols": tuple(histories)}),
            "bars": bars,
            "states": states,
            "actions": tuple(
                action for action in actions if action.ex_date <= snapshot.calendar[-1]
            ),
        }),
        "next_session_rules": tuple(
            state.model_copy(update={
                "symbol": symbol, **rules.get((symbol, state.effective_date), {})
            })
            for symbol in histories
            for state in market.next_session_rules
        ),
    })


def close(account, clock, plans, market):
    clock.set(market.as_of.date(), 18)
    day = account.close(plans, None, market)
    assert isinstance(day, PaperDay), day
    assert day.plan_id
    return day, plans.get(day.plan_id).plan


def submit(account, clock, plans, market):
    session = market.snapshot.calendar[-1]
    clock.set(session, 9)
    batch = account.submit(
        plans, None, market.model_copy(update={"rules_as_of": datetime.combine(
            session, time(9), ZONE
        )}),
    )
    assert isinstance(batch, PaperSubmission), batch
    return batch


@pytest.mark.parametrize("multiplier", [2, 1.01])
def test_frozen_v1_auction_and_waiting_signal_cross_into_v2_on_the_same_account(
    tmp_path, monkeypatch, multiplier
):
    old_close = SIGNAL + 3
    switch_close = SIGNAL + 4
    entry = SIGNAL + 5
    first_bars = {
        CALENDAR[old_close]: {"close": 18.02},
        CALENDAR[switch_close]: {"open": 17.8, "volume": 70_000},
    }
    second_bars = {
        CALENDAR[SIGNAL]: {"volume": 10_000},
        CALENDAR[old_close]: {"volume": 100},
        CALENDAR[switch_close]: {"close": 18.02},
        CALENDAR[entry]: {"open": 17.8, "volume": 70_000},
        CALENDAR[entry + 1]: {"open": 18.65, "high": 19.5, "volume": 30_000},
        CALENDAR[entry + 2]: {"open": 9.60, "high": 10, "low": 9.55, "close": 9.65,
                             "volume": 100_000},
    }
    ex_session = CALENDAR[entry + 2]
    action = CorporateAction(
        symbol=OTHER_SYMBOL,
        ex_date=ex_session,
        available_on=CALENDAR[entry + 1],
        share_multiplier=multiplier,
    )
    rules = {(OTHER_SYMBOL, ex_session): {"limit_down": 9.55}}
    account, clock, plans = paper_run(tmp_path)
    with monkeypatch.context() as old_installation:
        old_installation.setattr(
            daily,
            "planner_fingerprint",
            lambda: "5e8325b1576af301d00492aef739e4619eaf20ef54fa633d8d1831f91d7a4503",
        )
        for index in range(SIGNAL, old_close):
            market = market_history(index, first_bars, second_bars)
            close(account, clock, plans, market)
            submit(account, clock, plans, market)
        market = market_history(old_close, first_bars, second_bars)
        _, v1_plan = close(account, clock, plans, market)
    assert v1_plan.operator_reference == FLAG_REBOUND_CLOSE_V1
    waiting = next(
        item for item in v1_plan.items
        if item.symbol == OTHER_SYMBOL
        and item.entry_observation
        and item.entry_observation.status == "waiting"
    )
    old_buy, = submit(account, clock, plans, market).orders
    assert old_buy.strategy_version == FLAG_REBOUND_CLOSE_V1.strategy_version
    assert old_buy.terms.side == "buy"

    market = market_history(switch_close, first_bars, second_bars)
    switched, v2_plan = close(account, clock, plans, market)
    old_lot, = switched.lots
    assert old_lot.strategy_version == FLAG_REBOUND_CLOSE_V1.strategy_version
    assert old_lot.exit_targets is None
    assert switched.operator_reference == v2_plan.operator_reference == FLAG_REBOUND_CLOSE_V2
    assert v2_plan.previous_signal_plan_id == v1_plan.plan_id
    new_buy, = submit(account, clock, plans, market).orders
    assert new_buy.terms.side == "buy"
    assert new_buy.signal_id == waiting.signal_id
    assert new_buy.strategy_version == FLAG_REBOUND_CLOSE_V2.strategy_version

    market = market_history(entry, first_bars, second_bars)
    bought, buy_plan = close(account, clock, plans, market)
    new_lot = next(lot for lot in bought.lots if lot.symbol == OTHER_SYMBOL)
    assert new_lot.exit_targets is not None
    assert new_lot.exit_targets.reference_price == Decimal("17.82")
    assert new_lot.quantity == 700
    assert buy_plan.target_exit_strategy_version == FLAG_REBOUND_CLOSE_V2.strategy_version
    assert all(
        position.available_quantity == 0
        for position in bought.account.positions if position.symbol == OTHER_SYMBOL
    )
    first_exit = submit(account, clock, plans, market)
    assert [(order.exit_target_tier, order.terms.limit_price, order.terms.planned_quantity)
            for order in first_exit.orders] == [("lower", 18.50, 300), ("upper", 18.89, 400)]
    assert len({order.order_id for order in first_exit.orders}) == 2

    market = market_history(entry + 1, first_bars, second_bars, actions=(action,), rules=rules)
    partial, _ = close(account, clock, plans, market)
    assert [(order.order.exit_target_tier, order.status) for order in partial.orders] == [
        ("lower", "filled"), ("upper", "unfilled"),
    ]
    revised_batch = submit(account, clock, plans, market)
    opening_position = next(
        position for position in revised_batch.account.positions if position.symbol == OTHER_SYMBOL
    )
    assert opening_position.target_exit is not None
    sold, _ = close(
        account, clock, plans, market_history(
            entry + 2, first_bars, second_bars, actions=(action,), rules=rules
        )
    )
    if multiplier == 1.01:
        assert revised_batch.orders == ()
        assert opening_position.target_exit.fallback_reason == (
            "non_lot_or_inconsistent_corporate_action_quantity"
        )
        remaining = next(lot for lot in sold.lots if lot.symbol == OTHER_SYMBOL)
        assert remaining.exit_target_fallback_reason == opening_position.target_exit.fallback_reason
        assert remaining.exit_targets is None and remaining.quantity == 404
        return

    retried, = revised_batch.orders
    assert retried.exit_target_tier == "upper"
    assert retried.terms.planned_quantity == 800
    assert retried.terms.target_price == 9.45
    assert retried.terms.limit_price == 9.55
    result, = sold.orders
    assert result.fill and result.fill.quantity == 800 and result.fill.limit_price == 9.55

    assert sold.cash > partial.cash
    assert {position.symbol for position in sold.account.positions} == {SYMBOL}


def test_paper_rejects_an_unrecognized_legacy_planner(tmp_path, monkeypatch):
    account, clock, plans = paper_run(tmp_path)
    market = market_for(SIGNAL)
    with monkeypatch.context() as old_installation:
        old_installation.setattr(daily, "planner_fingerprint", lambda: "0" * 64)
        close(account, clock, plans, market)
    clock.set(CALENDAR[SIGNAL + 1], 9)
    result = account.submit(plans, None, market)
    assert isinstance(result, PaperAlert)
    assert result.code == "planner_implementation_changed"
    _, continued = close(account, clock, plans, advance(market, close=18.02))
    assert continued.previous_signal_plan_id is None
    assert all(item.entry_observation is None for item in continued.items)


@pytest.mark.parametrize("rollout_delay", [0, 1])
def test_cutover_keeps_v2_auction_and_exit_and_allocates_v3_buys_in_low_volatility_order(
    tmp_path, monkeypatch, rollout_delay
):
    cutover = CALENDAR.index(FLAG_LOW_VOL20_EFFECTIVE_FROM) + rollout_delay
    before = cutover - 1
    momentum_day = CALENDAR[SIGNAL - 30]
    momentum_bar = {"open": 10.01, "high": 11, "low": 10, "close": 10.01}
    first = {
        momentum_day: momentum_bar,
        CALENDAR[cutover - 2]: {"volume": 100},
        CALENDAR[before]: {"close": 18.02},
        CALENDAR[cutover]: {"open": 17.8, "volume": 70_000},
        CALENDAR[cutover + 1]: {"open": 19.5, "high": 19.5, "volume": 70_000},
    }
    other = {
        str(600000 + number): {
            momentum_day: momentum_bar,
            CALENDAR[cutover - 8]: {"close": 17.51 + (7 - number) / 10},
            CALENDAR[cutover - (1 if number % 2 else 2)]: {"volume": 100},
            CALENDAR[cutover]: {"close": 18.02},
            CALENDAR[cutover + 1]: {"open": 17.8, "volume": 70_000},
        }
        for number in range(2, 8)
    }
    symbols_by_rank = list(reversed(other))

    def market(index):
        return market_history(
            index, first, other[OTHER_SYMBOL],
            additional_bars={symbol: other[symbol] for symbol in tuple(other)[1:]},
        )

    account, clock, plans = paper_run(tmp_path, first_index=cutover - 3)
    with monkeypatch.context() as old_installation:
        old_installation.setattr(
            daily, "planner_fingerprint", lambda: daily.PRE_LOW_VOL20_PLANNER
        )
        for module in (daily, paper_account):
            old_installation.setattr(
                module, "resolve_plan_strategy", lambda *_: (FLAG_REBOUND_CLOSE_V2, ())
            )
        for index in range(cutover - 3, before):
            close(account, clock, plans, market(index))
            submit(account, clock, plans, market(index))
        _, old_plan = close(account, clock, plans, market(before))

    assert old_plan.operator_reference == FLAG_REBOUND_CLOSE_V2
    old_order, = submit(account, clock, plans, market(before)).orders
    assert old_order.symbol == SYMBOL
    assert old_order.strategy_version == FLAG_REBOUND_CLOSE_V2.strategy_version
    waiting = {
        item.signal_id for item in old_plan.items
        if item.entry_observation and item.entry_observation.status == "waiting"
    }
    assert len(waiting) == 6

    switched, new_plan = close(account, clock, plans, market(cutover))
    assert new_plan.previous_signal_plan_id == old_plan.plan_id
    assert new_plan.operator_reference == switched.operator_reference == FLAG_REBOUND_CLOSE_V3
    assert plans.get(old_plan.plan_id).plan == old_plan
    old_lot, = switched.lots
    assert old_lot.strategy_version == FLAG_REBOUND_CLOSE_V2.strategy_version
    assert old_lot.exit_targets is not None
    confirmed = [
        item for item in new_plan.items
        if item.entry_observation and item.entry_observation.status == "confirmed"
    ]
    assert [item.symbol for item in confirmed] == symbols_by_rank
    assert {item.signal_id for item in confirmed} == waiting
    assert len({item.signal_date for item in confirmed}) == 2

    next_market = market(cutover)
    bad_snapshot = next_market.snapshot.model_copy(update={
        "bars": tuple(
            bar.model_copy(update={"close": 18})
            if bar.symbol == OTHER_SYMBOL and bar.date == CALENDAR[cutover - 8] else bar
            for bar in next_market.snapshot.bars
        )
    })
    clock.set(CALENDAR[cutover + 1], 9)
    alert = account.submit(plans, None, next_market.model_copy(update={"snapshot": bad_snapshot}))
    assert isinstance(alert, PaperAlert)
    assert alert.code == "changed_signal_input"

    batch = submit(account, clock, plans, next_market)
    sells = [
        order for order in batch.orders
        if order.terms.side == "sell" and order.terms.planned_quantity
    ]
    assert [order.exit_target_tier for order in sells] == ["lower", "upper"]
    assert all(order.strategy_version == old_lot.strategy_version for order in sells)
    assert [Decimal(str(order.terms.limit_price)) for order in sells] == [
        old_lot.exit_targets.lower.limit_price, old_lot.exit_targets.upper.limit_price
    ]
    bought_orders = [
        order for order in batch.orders
        if order.terms.side == "buy" and order.terms.planned_quantity
    ]
    # v2 的存量仍占用一个盘前名额，这批卖出也不能预先释放该名额。
    assert [order.symbol for order in bought_orders] == symbols_by_rank[:4]
    assert all(
        order.strategy_version == FLAG_REBOUND_CLOSE_V3.strategy_version for order in bought_orders
    )
    settled, _ = close(account, clock, plans, market(cutover + 1))
    buy_fills = [
        result.order.symbol for result in settled.orders
        if result.order.terms.side == "buy" and result.fill and result.fill.quantity
    ]
    assert buy_fills == symbols_by_rank[:4]


def test_ex_date_resubmits_both_tiers_from_unrounded_prices(tmp_path):
    signal = SIGNAL + 3
    entry = signal + 2
    ex_session = CALENDAR[entry + 1]
    bars = {
        CALENDAR[signal]: {"volume": 100},
        CALENDAR[entry - 1]: {"close": 18.02},
        CALENDAR[entry]: {"open": 17.8, "volume": 70_000},
        ex_session: {"open": 19.20, "high": 19.50, "volume": 100_000},
    }
    dividend = CorporateAction(
        symbol=SYMBOL, ex_date=ex_session, available_on=CALENDAR[entry],
        cash_per_share=0.0095, pay_date=ex_session,
    )
    account, clock, plans = paper_run(tmp_path, first_index=signal)
    for index in range(signal, entry):
        market = market_history(index, bars, {})
        close(account, clock, plans, market)
        submit(account, clock, plans, market)

    market = market_history(entry, bars, {})
    bought, _ = close(account, clock, plans, market)
    lot, = bought.lots
    assert lot.exit_targets is not None
    assert lot.exit_targets.upper.unrounded_price == Decimal("18.8892")
    assert lot.exit_targets.upper.limit_price == Decimal("18.89")

    batch = submit(account, clock, plans, market.model_copy(update={
        "snapshot": market.snapshot.model_copy(update={"actions": (dividend,)}),
    }))
    assert [(order.exit_target_tier, order.terms.limit_price) for order in batch.orders] == [
        ("lower", 18.50), ("upper", 18.88),
    ]
    sold, _ = close(
        account, clock, plans, market_history(entry + 1, bars, {}, actions=(dividend,))
    )
    assert [(result.order.exit_target_tier, result.status) for result in sold.orders] == [
        ("lower", "filled"), ("upper", "filled"),
    ]
    assert sold.account.positions == ()


def test_day_sixty_expires_targets_even_if_next_auction_is_suspended(tmp_path):
    signal = SIGNAL + 3
    entry = SIGNAL + 5
    day_sixty = entry + 59
    blocked = CALENDAR[day_sixty + 1]
    first_bars = {
        CALENDAR[SIGNAL]: {"volume": 10_000},
        CALENDAR[signal]: {"volume": 100},
        CALENDAR[entry - 1]: {"close": 18.02},
        CALENDAR[entry]: {"open": 17.8, "volume": 70_000},
        blocked: {"open": None, "high": None, "low": None, "close": None,
                  "volume": 0, "status": "suspended"},
        CALENDAR[day_sixty + 2]: {"open": 17.8, "volume": 100_000},
    }
    second_bars = {
        CALENDAR[signal]: {"close": 18.02},
        CALENDAR[entry - 1]: {"open": 17.8, "volume": 70_000},
        CALENDAR[day_sixty]: {"open": 17.8, "volume": 100_000},
    }
    rules = {(SYMBOL, blocked): {"suspended": True}}
    account, clock, plans = paper_run(tmp_path)
    for index in range(SIGNAL, day_sixty):
        market = market_history(index, first_bars, second_bars, rules=rules)
        day, _ = close(account, clock, plans, market)
        if index == entry:
            lot = next(lot for lot in day.lots if lot.symbol == SYMBOL)
            assert lot.exit_targets is not None
        batch = submit(account, clock, plans, market)
        if index == day_sixty - 1:
            old_exit, = [order for order in batch.orders if order.symbol == OTHER_SYMBOL]
            assert old_exit.strategy_version == FLAG_REBOUND_CLOSE_V1.strategy_version
            assert old_exit.exit_target_tier is None and old_exit.terms.planned_quantity == 700
    market = market_history(day_sixty, first_bars, second_bars, rules=rules)
    day, plan = close(account, clock, plans, market)
    old_sales = [order.status for order in day.orders if order.order.symbol == OTHER_SYMBOL]
    assert old_sales == ["filled"]
    expiring_lot = next(lot for lot in day.lots if lot.symbol == SYMBOL)
    assert expiring_lot.exit_targets is None
    batch = submit(account, clock, plans, market)
    scheduled, = [item.order for item in plan.items if item.kind == "position" and item.order]
    assert scheduled.target_tier is None
    assert scheduled.planned_quantity == 0 and scheduled.requested_quantity == 700
    position, = batch.account.positions
    assert position.target_exit is None
    market = market_history(day_sixty + 1, first_bars, second_bars, rules=rules)
    day, _ = close(account, clock, plans, market)
    lot, = day.lots
    assert lot.exit_targets is None
    assert lot.quantity == 700
    original_exit, = submit(account, clock, plans, market).orders
    assert original_exit.exit_target_tier is None and original_exit.terms.planned_quantity == 700
    market = market_history(day_sixty + 2, first_bars, second_bars, rules=rules)
    day, _ = close(account, clock, plans, market)
    assert day.account.positions == ()
