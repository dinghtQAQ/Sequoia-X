from datetime import timedelta
from decimal import Decimal

import pytest

from sequoia_x.paper.flag_exits import close_exit_targets
from sequoia_x.paper.settlement import ReconciliationError, settle
from sequoia_x.planning.exit_targets import day30_reduction_quantity
from sequoia_x.research.dataset import CorporateAction
from tests.test_flag_exit_integration import close, market_history, submit
from tests.test_flag_exit_paper import EXECUTION, ON, SYMBOL, opening_market, position, sell_order
from tests.test_flag_rebound_operation import CALENDAR, SIGNAL, paper_run


@pytest.mark.parametrize(("age", "close_price", "lower_filled", "shares", "expected"), [
    (29, "9", False, 700, 0),
    (30, "9.99999", False, 700, 300),
    (30, "10", False, 700, 0),
    (30, None, False, 700, 0),
    (30, "9", True, 700, 0),
    (30, "9", False, 100, 0),
    (30, "9", False, 200, 100),
    (31, "9", False, 700, 0),
])
def test_reduction_uses_only_day30_raw_close_and_adjusted_entry(
    age, close_price, lower_filled, shares, expected
):
    assert day30_reduction_quantity(
        age, close_price=Decimal(close_price) if close_price else None,
        reference_price=Decimal("10"), lower_filled=lower_filled, quantity=shares,
    ) == expected


def test_settlement_rejects_reusing_shares_reserved_for_reduction():
    market, lot = opening_market(), position()
    lot = lot.model_copy(update={"exit_targets": lot.exit_targets.model_copy(update={
        "day30_lower_filled": False, "day30_decided_on": ON - timedelta(days=1),
        "reduction_remaining": 100,
    })})
    with pytest.raises(ReconciliationError, match="档位余量"):
        settle(
            Decimal(10000), (lot,), (sell_order(lot, market, "lower"),), market, ON, EXECUTION,
            cancellations=set(), excluded=False,
        )


def test_any_lower_fill_is_remembered_and_suppresses_day30_reduction():
    market, lot = opening_market(volume=10_000), position()
    lot = lot.model_copy(update={
        "strategy_version": "flag-rebound-close-v2",
        "acquired_on": market.calendar[market.calendar.index(ON) - 29],
        "exit_targets": lot.exit_targets.model_copy(update={"day30_lower_filled": False}),
    })
    settled = settle(
        Decimal(10000), (lot,), (sell_order(lot, market, "lower"),), market, ON, EXECUTION,
        cancellations=set(), excluded=False,
    )
    lot, = settled.lots
    assert lot.exit_targets.day30_lower_filled and lot.exit_targets.lower.remaining_quantity == 100
    lot = lot.model_copy(update={"price": 9.0})
    checked, = close_exit_targets((lot,), market, ON)
    assert checked.exit_targets.day30_decided_on == ON
    assert checked.exit_targets.reduction_remaining == 0


def test_paper_reloads_frozen_reduction_retries_and_adjusts_only_remaining_shares(tmp_path):
    signal, entry = SIGNAL + 3, SIGNAL + 5
    decision = entry + 29
    suspended, partial, split = (CALENDAR[decision + n] for n in (1, 2, 3))
    split_rules = {"limit_down": 8, "limit_up": 11}
    rules = {(SYMBOL, split): split_rules}
    bars = {
        CALENDAR[signal]: {"volume": 100},
        CALENDAR[entry - 1]: {"close": 18.02},
        CALENDAR[entry]: {"open": 17.8, "volume": 70_000},
        suspended: {"open": None, "high": None, "low": None, "close": None,
                    "volume": 0, "status": "suspended"},
        partial: {"open": 17.8, "volume": 10_000},
        split: {"open": 9, "low": 8.80, "high": 9.46, "close": 9.01, "volume": 60_000},
    }
    action = CorporateAction(
        symbol=SYMBOL, ex_date=split, available_on=partial, share_multiplier=2,
    )
    account, clock, plans = paper_run(
        tmp_path, first_index=signal, target_matching="day_strict", day30_reduce=True
    )
    for index in range(signal, decision + 1):
        market = market_history(index, bars, {}, rules=rules)
        day, _ = close(account, clock, plans, market)
        if entry <= index < decision:
            assert day.lots[0].exit_targets.day30_decided_on is None
        batch = submit(account, clock, plans, market)

    lot, = day.lots
    assert lot.quantity == 700
    assert lot.exit_targets.reference_price == Decimal("17.82")
    assert lot.exit_targets.day30_decided_on == CALENDAR[decision]
    assert lot.exit_targets.reduction_remaining == 300
    assert [(o.terms.day30_reduction, o.terms.target_tier, o.terms.planned_quantity)
            for o in batch.orders] == [(True, None, 300), (False, "upper", 400)]
    assert batch.orders[0].terms.target_matching == "open_only"

    rules[SYMBOL, suspended] = {"suspended": True}
    market = market_history(decision + 1, bars, {}, rules=rules)
    day, _ = close(account, clock, plans, market)
    assert day.orders[0].fill.quantity == 0
    assert day.lots[0].exit_targets.reduction_remaining == 300
    submit(account, clock, plans, market)
    market = market_history(decision + 2, bars, {}, rules=rules)
    day, _ = close(account, clock, plans, market)
    assert day.orders[0].fill.quantity == 100
    assert day.lots[0].exit_targets.reduction_remaining == 200

    batch = submit(account, clock, plans, market.model_copy(update={
        "snapshot": market.snapshot.model_copy(update={"actions": (action,)}),
    }))
    assert [o.terms.planned_quantity for o in batch.orders] == [400, 800]
    day, _ = close(
        account, clock, plans, market_history(decision + 3, bars, {}, actions=(action,), rules=rules)
    )
    assert [(r.order.terms.day30_reduction, r.fill.quantity, r.fill.price)
            for r in day.orders] == [(True, 400, 8.99), (False, 200, 9.45)]
    lot, = day.lots
    targets = lot.exit_targets
    assert lot.quantity == targets.remaining_quantity == targets.upper.remaining_quantity == 600
    assert targets.reduction_remaining == targets.lower.remaining_quantity == 0
    assert targets.day30_decided_on == CALENDAR[decision]
    assert targets.reference_price == Decimal("8.91")
