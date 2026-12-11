"""独立 tester 对 R1 全天限价卖单与 R2 第 30 日减仓的验收测试。"""

from datetime import timedelta
from decimal import Decimal

import pytest

from sequoia_x.paper import PaperAccount
from sequoia_x.paper.flag_exits import close_exit_targets
from sequoia_x.paper.models import (
    PaperDay,
    PaperExitTarget,
    PaperExitTargets,
    PaperLot,
    PaperOrder,
)
from sequoia_x.paper.settlement import quote_target_sell, settle
from sequoia_x.planning.daily import (
    DAY_TARGET_EXIT_RULE,
    EXIT_RULE,
    REDUCTION_EXIT_RULE,
    generate_plan,
)
from sequoia_x.planning.exit_targets import (
    adjusted_reduction_quantity,
    day30_reduction_quantity,
    reduction_allocations,
)
from sequoia_x.planning.models import (
    AccountPosition,
    AccountSnapshot,
    ConditionalOrder,
    PlanRequest,
    TargetExitProjection,
    TargetExitTier,
)
from sequoia_x.research.dataset import CorporateAction
from sequoia_x.research.entry_limit_execution import prepare_limited_buy
from tests.test_flag_exit_integration import close, market_history, submit
from tests.test_flag_exit_paper import EXECUTION, ON, SYMBOL, opening_market, position, sell_order
from tests.test_flag_rebound_operation import CALENDAR, SIGNAL, market_for, paper_run
from tests.test_paper import Clock


def _targets(
    *, reference=Decimal("10.00"), lower=Decimal("15.50"), upper=Decimal("15.80"),
    quantity=400, day30_lower_filled=None, day30_decided_on=None, reduction_remaining=0,
) -> PaperExitTargets:
    half = quantity // 2
    return PaperExitTargets(
        reference_price=reference,
        lower=PaperExitTarget(limit_price=lower, remaining_quantity=half),
        upper=PaperExitTarget(limit_price=upper, remaining_quantity=quantity - half),
        day30_lower_filled=day30_lower_filled,
        day30_decided_on=day30_decided_on,
        reduction_remaining=reduction_remaining,
    )


def _lot(
    *, quantity=400, acquired_on=None, targets=None, signal_id="tester-signal",
) -> PaperLot:
    acquired_on = acquired_on or (ON - timedelta(days=1))
    return PaperLot(
        signal_id=signal_id,
        symbol=SYMBOL,
        strategy_version="flag-rebound-close-v2",
        signal_date=acquired_on - timedelta(days=1),
        acquired_on=acquired_on,
        quantity=quantity,
        entry_cash=Decimal("10000"),
        exit_targets=targets or _targets(quantity=quantity),
    )


def _day_order(lot: PaperLot, market, tier: str, *, matching: str, planned=None):
    order = sell_order(lot, market, tier, planned=planned)
    return order.model_copy(
        update={"terms": order.terms.model_copy(update={"target_matching": matching})}
    )


def _reduction_order(lot: PaperLot, market, quantity: int) -> PaperOrder:
    state = market.state_at(lot.symbol, ON)
    assert state is not None
    return PaperOrder(
        order_id=f"{lot.signal_id}:reduce",
        item_id=f"item:{lot.signal_id}:reduce",
        symbol=lot.symbol,
        signal_id=lot.signal_id,
        signal_date=lot.signal_date,
        strategy_version=lot.strategy_version,
        reasons=(),
        terms=ConditionalOrder(
            side="sell",
            session=ON,
            trigger=REDUCTION_EXIT_RULE,
            valid_until=ON,
            limit_price=state.limit_down,
            rules=state,
            requested_quantity=quantity,
            planned_quantity=quantity,
            day30_reduction=True,
            invalidation=(),
        ),
    )


def _buy_order(market, *, signal_id="tester-new-signal", quantity=100):
    state = market.state_at(SYMBOL, ON)
    assert state is not None
    budget = Decimal("2000")
    strategy_limit = Decimal("15.10")
    _, quote = prepare_limited_buy(
        state, quantity, budget, strategy_limit, EXECUTION
    )
    assert quote.submitted_quantity == quantity
    return PaperOrder(
        order_id=f"{signal_id}:buy",
        item_id=f"item:{signal_id}:buy",
        symbol=SYMBOL,
        signal_id=signal_id,
        signal_date=ON - timedelta(days=1),
        strategy_version="flag-rebound-close-v2",
        reasons=(),
        terms=ConditionalOrder(
            side="buy",
            session=ON,
            trigger="opening",
            valid_until=ON,
            minimum_price=state.limit_down,
            maximum_price=state.limit_up,
            limit_price=quote.limit_price,
            strategy_buy_limit=float(strategy_limit),
            rules=state,
            requested_quantity=quantity,
            planned_quantity=quote.submitted_quantity,
            cash_budget=float(budget),
            submission_reserved_cash=quote.reserved_cash,
            invalidation=(),
        ),
    )


@pytest.mark.parametrize(
    ("open_price", "high", "matching", "price", "reason"),
    [
        (15.51, 16.00, "day_strict", 15.50, "daily_volume_is_simulation_upper_bound"),
        (16.00, 16.10, "day_strict", 15.98, "daily_volume_is_simulation_upper_bound"),
        (15.50, 15.51, "day_strict", 15.50, "daily_volume_is_simulation_upper_bound"),
        (15.00, 15.51, "day_strict", 15.50, "daily_volume_is_simulation_upper_bound"),
        (15.00, 15.50, "day_strict", None, "day_sell_limit_only_touched"),
        (15.00, 15.49, "day_strict", None, "day_sell_limit_not_reached"),
        (15.00, 15.50, "day_touch", 15.50, "daily_volume_is_simulation_upper_bound"),
        (15.00, 15.49, "day_touch", None, "day_sell_limit_not_reached"),
        (15.50, 15.50, "day_strict", None, "day_sell_limit_only_touched"),
        (15.50, 15.50, "day_touch", 15.50, "daily_volume_is_simulation_upper_bound"),
        (15.00, 16.00, "open_only", None, "opening_below_target_limit"),
    ],
)
def test_r1_intraday_touch_cross_open_improvement(open_price, high, matching, price, reason):
    market = opening_market(open_price=open_price, high=high)
    state = market.state_at(SYMBOL, ON)
    lot = position()
    fill = quote_target_sell(
        market.bars[-1],
        state,
        200,
        Decimal("15.50"),
        EXECUTION,
        matching=matching,
        acquired_on=lot.acquired_on,
        used_volume=200,
        requested_quantity=300,
    )
    assert fill.price == price
    assert fill.quantity == (0 if price is None else 100)
    assert fill.submitted_quantity == fill.reserved_quantity == 200
    assert fill.released_quantity == 200 - fill.quantity
    assert fill.unsubmitted_quantity == 100
    assert fill.reason == reason


@pytest.mark.parametrize(
    ("slippage_bps", "expected_price"),
    [
        (10, 10.99),
        (1000, 10.00),
    ],
)
def test_r1_open_improvement_must_not_depend_on_day_low(
    slippage_bps, expected_price,
):
    state = opening_market(open_price=11.00, high=11.50, low=10.95).state_at(SYMBOL, ON)
    execution = EXECUTION.model_copy(update={"slippage_bps": slippage_bps})
    low_bar = opening_market(open_price=11.00, high=11.50, low=10.95).bars[-1]
    deep_bar = opening_market(open_price=11.00, high=11.50, low=9.00).bars[-1]
    low_fill = quote_target_sell(
        low_bar, state, 100, Decimal("10.00"), execution,
        matching="day_strict", acquired_on=ON - timedelta(days=1),
    )
    deep_fill = quote_target_sell(
        deep_bar, state, 100, Decimal("10.00"), execution,
        matching="day_strict", acquired_on=ON - timedelta(days=1),
    )
    assert low_bar.low != deep_bar.low
    assert low_fill.quantity == deep_fill.quantity == 100
    assert low_fill.market_price == deep_fill.market_price == 11.00
    assert low_fill.price == deep_fill.price == expected_price


@pytest.mark.parametrize(
    ("volume", "expected"),
    [
        (10_000, [("lower", 100), ("upper", 0)]),
        (20_000, [("lower", 200), ("upper", 0)]),
        (40_000, [("lower", 200), ("upper", 200)]),
    ],
)
def test_r1_two_tier_capacity_is_shared_and_lower_runs_first(volume, expected):
    market = opening_market(open_price=15.00, high=16.00, volume=volume)
    lot = _lot(targets=_targets(lower=Decimal("15.50"), upper=Decimal("15.80")))
    lower = _day_order(lot, market, "lower", matching="day_strict")
    upper = _day_order(lot, market, "upper", matching="day_strict")
    settled = settle(
        Decimal("10000"),
        (lot,),
        (upper, lower),
        market,
        ON,
        EXECUTION,
        cancellations=set(),
        excluded=False,
    )
    assert [
        (result.order.exit_target_tier, result.fill.quantity)
        for result in settled.orders
    ] == expected
    assert all(
        result.fill and result.fill.reason == "daily_volume_is_simulation_upper_bound"
        for result in settled.orders if result.fill and result.fill.quantity
    )


def test_r1_intraday_sell_cannot_fund_or_free_position_for_same_open_buy():
    def run(high):
        market = opening_market(open_price=15.00, high=high, volume=100_000)
        market = market.model_copy(update={
            "bars": (*market.bars[:-1], market.bars[-1].model_copy(update={"close": 15.0})),
        })
        lot = _lot(targets=_targets(lower=Decimal("15.50"), upper=Decimal("15.80")))
        sell = _day_order(lot, market, "upper", matching="day_strict")
        buy = _buy_order(market)
        settled = settle(
            Decimal("10000"),
            (lot,),
            (sell, buy),
            market,
            ON,
            EXECUTION,
            cancellations=set(),
            excluded=False,
        )
        return settled

    filled = run(16.00)
    unfilled = run(15.49)
    assert [result.order.terms.side for result in filled.orders] == ["buy", "sell"]
    assert [result.order.terms.side for result in unfilled.orders] == ["buy", "sell"]
    filled_buy = next(
        result for result in filled.orders if result.order.terms.side == "buy"
    )
    unfilled_buy = next(
        result for result in unfilled.orders if result.order.terms.side == "buy"
    )
    filled_sell = next(
        result for result in filled.orders if result.order.terms.side == "sell"
    )
    unfilled_sell = next(
        result for result in unfilled.orders if result.order.terms.side == "sell"
    )
    assert filled_buy.fill.quantity == unfilled_buy.fill.quantity == 100
    assert filled_buy.fill.cash_delta == unfilled_buy.fill.cash_delta
    assert filled_buy.fill.reserved_cash == float(
        filled_buy.order.terms.submission_reserved_cash
    )
    assert filled_sell.fill.quantity == 200
    assert unfilled_sell.fill.quantity == 0
    assert filled.cash - unfilled.cash == Decimal(str(filled_sell.fill.cash_delta))


@pytest.mark.parametrize(
    ("age", "close_price", "reference", "lower_filled", "quantity", "expected"),
    [
        (29, "9.00", "10.00", False, 700, 0),
        (30, "9.99", "10.00", False, 700, 300),
        (30, "10.00", "10.00", False, 700, 0),
        (30, None, "10.00", False, 700, 0),
        (30, "9.00", "10.00", True, 700, 0),
        (30, "9.00", "10.00", False, 100, 0),
        (30, "9.00", "10.00", False, 200, 100),
        (30, "9.00", "10.00", False, 900, 400),
        (30, "9.00", "10.00", False, 1000, 500),
        (30, "9.00", "10.00", False, 1100, 500),
        (31, "9.00", "10.00", False, 700, 0),
        (30, "8.90", "8.91", False, 1400, 700),
        (30, "8.91", "8.91", False, 1400, 0),
    ],
)
def test_r2_day30_reduction_uses_only_day30_close_and_adjusted_reference(
    age, close_price, reference, lower_filled, quantity, expected
):
    assert day30_reduction_quantity(
        age,
        close_price=Decimal(close_price) if close_price else None,
        reference_price=Decimal(reference),
        lower_filled=lower_filled,
        quantity=quantity,
    ) == expected


def test_r2_reduction_allocations_and_corporate_action_scaling():
    assert reduction_allocations(300, 400, 400) == (300, 0)
    assert reduction_allocations(500, 300, 400) == (300, 200)
    assert reduction_allocations(700, 600, 800) == (600, 100)
    assert adjusted_reduction_quantity(300, 700, 1400, 100) == 600
    assert adjusted_reduction_quantity(100, 700, 1400, 100) == 200
    assert adjusted_reduction_quantity(500, 1000, 500, 100) == 200
    with pytest.raises(ValueError, match="减仓数量超过档位余量"):
        reduction_allocations(801, 400, 400)


def test_r2_actual_lower_fill_suppresses_reduction_even_when_partial():
    market = opening_market(open_price=15.00, high=15.51, volume=10_000)
    lot = _lot(
        acquired_on=market.calendar[market.calendar.index(ON) - 29],
        targets=_targets(
            lower=Decimal("15.50"),
            upper=Decimal("15.80"),
            day30_lower_filled=False,
        ),
    )
    lower = _day_order(lot, market, "lower", matching="day_strict")
    settled = settle(
        Decimal("10000"),
        (lot,),
        (lower,),
        market,
        ON,
        EXECUTION,
        cancellations=set(),
        excluded=False,
    )
    assert settled.orders[0].fill.quantity == 100
    filled_lot = settled.lots[0]
    assert filled_lot.exit_targets.day30_lower_filled is True
    assert filled_lot.exit_targets.lower.remaining_quantity == 100
    checked, = close_exit_targets(
        (filled_lot.model_copy(update={
            "price": 9.0, "price_as_of": ON, "valuation_status": "current",
        }),),
        market,
        ON,
    )
    assert checked.exit_targets.day30_decided_on == ON
    assert checked.exit_targets.reduction_remaining == 0


def test_r2_lower_touch_without_fill_keeps_reduction_alive():
    market = opening_market(open_price=15.00, high=15.50, volume=10_000)
    lot = _lot(
        acquired_on=market.calendar[market.calendar.index(ON) - 29],
        targets=_targets(
            lower=Decimal("15.50"),
            upper=Decimal("15.80"),
            day30_lower_filled=False,
        ),
    )
    lower = _day_order(lot, market, "lower", matching="day_strict")
    settled = settle(
        Decimal("10000"),
        (lot,),
        (lower,),
        market,
        ON,
        EXECUTION,
        cancellations=set(),
        excluded=False,
    )
    assert settled.orders[0].fill.quantity == 0
    checked, = close_exit_targets(
        (settled.lots[0].model_copy(update={
            "price": 9.0, "price_as_of": ON, "valuation_status": "current",
        }),),
        market,
        ON,
    )
    assert checked.exit_targets.day30_lower_filled is False
    assert checked.exit_targets.day30_decided_on == ON
    assert checked.exit_targets.reduction_remaining == 200


def test_r2_frozen_reduction_round_trips_through_archive_json():
    lot = _lot(
        acquired_on=ON - timedelta(days=29),
        targets=_targets(
            day30_lower_filled=False,
            day30_decided_on=ON,
            reduction_remaining=200,
        ),
    )
    loaded = PaperLot.model_validate_json(lot.model_dump_json())
    assert loaded.exit_targets.day30_lower_filled is False
    assert loaded.exit_targets.day30_decided_on == ON
    assert loaded.exit_targets.reduction_remaining == 200


def _run_flag_to_day30(
    tmp_path, *, action_on_decision=False, missing_price=False, submit_after_close=True,
):
    signal, entry = SIGNAL + 3, SIGNAL + 5
    decision = entry + 29
    bars = {
        CALENDAR[signal]: {"volume": 100},
        CALENDAR[entry - 1]: {"close": 18.02},
        CALENDAR[entry]: {"open": 17.8, "volume": 70_000},
    }
    actions = ()
    rules = {}
    if action_on_decision:
        bars[CALENDAR[decision]] = {
            "open": 8.90, "high": 8.95, "low": 8.80, "close": 8.90, "volume": 60_000,
        }
        actions = (
            CorporateAction(
                symbol=SYMBOL,
                ex_date=CALENDAR[decision],
                available_on=CALENDAR[decision - 1],
                share_multiplier=2,
            ),
        )
        rules[(SYMBOL, CALENDAR[decision])] = {"limit_down": 8, "limit_up": 11}
    if missing_price:
        bars[CALENDAR[decision]] = {
            "open": None, "high": None, "low": None, "close": None,
            "volume": 0, "status": "suspended",
        }
        rules[(SYMBOL, CALENDAR[decision])] = {"suspended": True}
    account, clock, plans = paper_run(
        tmp_path, first_index=signal, target_matching="day_strict", day30_reduce=True
    )
    day = batch = None
    for index in range(signal, decision + 1):
        market = market_history(index, bars, {}, actions=actions, rules=rules)
        day, _ = close(account, clock, plans, market)
        if submit_after_close or index < decision:
            batch = submit(account, clock, plans, market)
    assert isinstance(day, PaperDay)
    return account, clock, plans, day, batch, decision, bars, actions, rules


def test_r2_ex_rights_on_day30_adjusts_reference_and_freezes_half_lot(tmp_path):
    _, _, _, day, _, decision, _, _, _ = _run_flag_to_day30(
        tmp_path, action_on_decision=True
    )
    lot, = day.lots
    targets = lot.exit_targets
    assert lot.quantity == 1400
    assert targets.reference_price == Decimal("8.91")
    assert targets.lower.limit_price == Decimal("9.25")
    assert targets.upper.limit_price == Decimal("9.45")
    assert targets.day30_lower_filled is False
    assert targets.day30_decided_on == CALENDAR[decision]
    assert targets.reduction_remaining == 700
    assert targets.lower.remaining_quantity == 600
    assert targets.upper.remaining_quantity == 800


def test_r2_missing_day30_close_freezes_zero_reduction_and_does_not_retry(tmp_path):
    _, _, _, day, batch, decision, _, _, _ = _run_flag_to_day30(
        tmp_path, missing_price=True
    )
    lot, = day.lots
    assert lot.exit_targets.day30_lower_filled is False
    assert lot.exit_targets.day30_decided_on == CALENDAR[decision]
    assert lot.exit_targets.reduction_remaining == 0
    assert all(not order.terms.day30_reduction for order in batch.orders)


def test_r2_frozen_reduction_persists_across_a_new_account_handle(tmp_path):
    _, _, plans, day, _, decision, bars, _, rules = _run_flag_to_day30(
        tmp_path, submit_after_close=False
    )
    lot, = day.lots
    assert lot.exit_targets.reduction_remaining == 300
    reopened_clock = Clock(CALENDAR[decision])
    reopened = PaperAccount(tmp_path / "paper.sqlite", clock=reopened_clock)
    days = [event for event in reopened.history() if isinstance(event, PaperDay)]
    persisted = days[-1].lots[0].exit_targets
    assert persisted.day30_decided_on == CALENDAR[decision]
    assert persisted.reduction_remaining == 300
    next_batch = submit(
        reopened, reopened_clock, plans,
        market_history(decision, bars, {}, rules=rules),
    )
    assert [(o.terms.day30_reduction, o.terms.target_tier, o.terms.planned_quantity)
            for o in next_batch.orders] == [(True, None, 300), (False, "upper", 400)]


def test_r2_day60_exit_takes_priority_over_targets_and_reduction(tmp_path):
    index = SIGNAL + 70
    market = market_for(index)
    on = CALENDAR[index]
    acquired_on = CALENDAR[index - 59]
    projection = TargetExitProjection(
        reference_price=10.0,
        exact_reference_price=Decimal("10.00"),
        lower=TargetExitTier(price=14.0, remaining_quantity=200),
        upper=TargetExitTier(price=15.5, remaining_quantity=200),
        reduction_remaining=200,
    )
    position = AccountPosition(
        position_id=f"{acquired_on}:{SYMBOL}:tester-signal",
        symbol=SYMBOL,
        strategy_version="flag-rebound-close-v2",
        signal_id="tester-signal",
        signal_date=acquired_on - timedelta(days=1),
        acquired_on=acquired_on,
        quantity=400,
        available_quantity=400,
        target_exit=projection,
    )
    account = AccountSnapshot(
        account_id="tester",
        source="tester",
        evidence_kind="manual",
        as_of=market.as_of,
        complete=True,
        available_cash=50000,
        nav=100000,
        positions=(position,),
        orders=(),
    )
    plan = generate_plan(
        None,
        PlanRequest(
            study_id="flag-rebound",
            signal_date=on,
            data_cutoff=market.as_of,
            target_matching="day_strict",
        ),
        market=market,
        account=account,
    )
    position_items = [item for item in plan.items if item.kind == "position"]
    assert len(position_items) == 1
    item = position_items[0]
    assert item.order is not None
    assert item.order.target_tier is None
    assert item.order.day30_reduction is False
    assert item.order.trigger == EXIT_RULE
    assert item.exit_rule == EXIT_RULE
    assert item.state == "pending_exit"


def test_r2_day59_still_uses_targets_and_reduction(tmp_path):
    index = SIGNAL + 69
    market = market_for(index)
    on = CALENDAR[index]
    acquired_on = CALENDAR[index - 58]
    projection = TargetExitProjection(
        reference_price=10.0,
        exact_reference_price=Decimal("10.00"),
        lower=TargetExitTier(price=14.0, remaining_quantity=200),
        upper=TargetExitTier(price=15.5, remaining_quantity=200),
        reduction_remaining=200,
    )
    position = AccountPosition(
        position_id=f"{acquired_on}:{SYMBOL}:tester-signal",
        symbol=SYMBOL,
        strategy_version="flag-rebound-close-v2",
        signal_id="tester-signal",
        signal_date=acquired_on - timedelta(days=1),
        acquired_on=acquired_on,
        quantity=400,
        available_quantity=400,
        target_exit=projection,
    )
    account = AccountSnapshot(
        account_id="tester",
        source="tester",
        evidence_kind="manual",
        as_of=market.as_of,
        complete=True,
        available_cash=50000,
        nav=100000,
        positions=(position,),
        orders=(),
    )
    plan = generate_plan(
        None,
        PlanRequest(
            study_id="flag-rebound",
            signal_date=on,
            data_cutoff=market.as_of,
            target_matching="day_strict",
        ),
        market=market,
        account=account,
    )
    orders = [
        item.order for item in plan.items
        if item.kind == "position" and item.order is not None
    ]
    assert [(order.day30_reduction, order.target_tier) for order in orders] == [
        (True, None), (False, "upper")
    ]
    assert all(order.trigger in (REDUCTION_EXIT_RULE, DAY_TARGET_EXIT_RULE) for order in orders)
