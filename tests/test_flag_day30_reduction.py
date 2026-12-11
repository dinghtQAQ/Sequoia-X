from datetime import timedelta
from decimal import Decimal

import pytest

from sequoia_x.paper.flag_exits import (
    adjust_exit_targets,
    close_exit_targets,
    project_exit_targets,
)
from sequoia_x.paper.models import PaperFallbackExitTargets, PaperLot
from sequoia_x.paper.settlement import ReconciliationError, settle
from sequoia_x.planning.exit_targets import day30_reduction_quantity
from sequoia_x.planning.models import AccountPosition
from sequoia_x.research.dataset import CorporateAction
from sequoia_x.research.replay import apply_corporate_actions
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


def test_603636_fallback_day30_sizes_seven_hundred_shares():
    assert day30_reduction_quantity(
        30,
        close_price=Decimal("13.20"),
        reference_price=Decimal("13.98"),
        lower_filled=False,
        quantity=1400,
    ) == 700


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


def test_paper_fallback_reduces_at_day30_without_synthetic_target_tiers():
    market = opening_market()
    fallback = PaperFallbackExitTargets(
        reason="insufficient_history",
        raw_reference_price=Decimal("13.98"),
        reference_price=Decimal("13.98"),
        day30_lower_filled=False,
    )
    lot = position().model_copy(update={
        "strategy_version": "flag-rebound-close-v2",
        "signal_date": market.calendar[-32],
        "acquired_on": market.calendar[-31],
        "quantity": 1400,
        "exit_targets": None,
        "exit_target_fallback_reason": fallback.reason,
        "exit_target_fallback": fallback,
        "price": 13.20,
        "price_as_of": ON,
        "valuation_status": "current",
    })

    checked, = close_exit_targets((lot,), market, ON)

    assert checked.exit_targets is None
    assert checked.exit_target_fallback is not None
    assert checked.exit_target_fallback.day30_decided_on == ON
    assert checked.exit_target_fallback.reduction_remaining == 700
    projected = project_exit_targets(
        AccountPosition(
            position_id=lot.position_id,
            symbol=lot.symbol,
            strategy_version=lot.strategy_version,
            signal_id=lot.signal_id,
            signal_date=lot.signal_date,
            acquired_on=lot.acquired_on,
            quantity=lot.quantity,
            available_quantity=lot.quantity,
        ),
        checked.exit_target_fallback,
    )
    assert projected.target_exit is not None
    assert projected.target_exit.fallback_reason == fallback.reason
    assert projected.target_exit.reference_price == 13.98
    assert projected.target_exit.reduction_remaining == 700


def test_paper_legacy_fallback_keeps_original_terms_without_reduction_state():
    market = opening_market()
    lot = position().model_copy(update={
        "strategy_version": "flag-rebound-close-v2",
        "signal_date": market.calendar[-32],
        "acquired_on": market.calendar[-31],
        "exit_targets": None,
        "exit_target_fallback_reason": "insufficient_history",
        "price": 9.0,
        "price_as_of": ON,
        "valuation_status": "current",
    })

    checked, = close_exit_targets((lot,), market, ON)

    assert checked.exit_target_fallback is None
    assert checked.exit_target_fallback_reason == "insufficient_history"
    legacy_payload = lot.model_dump(mode="json", exclude_none=True)
    assert "exit_target_fallback" not in legacy_payload
    assert PaperLot.model_validate(legacy_payload).exit_target_fallback is None


def test_paper_fallback_reference_uses_known_cash_dividend():
    market = opening_market()
    action = CorporateAction(
        symbol=SYMBOL,
        ex_date=ON,
        available_on=ON,
        cash_per_share=0.20,
        pay_date=ON,
    )
    market = market.model_copy(update={"actions": (action,)})
    fallback = PaperFallbackExitTargets(
        reason="insufficient_history",
        raw_reference_price=Decimal("23.62"),
        reference_price=Decimal("23.62"),
    )
    lot = position().model_copy(update={
        "strategy_version": "flag-rebound-close-v2",
        "signal_date": market.calendar[-32],
        "acquired_on": market.calendar[-31],
        "quantity": 1100,
        "exit_targets": None,
        "exit_target_fallback_reason": fallback.reason,
        "exit_target_fallback": fallback,
    })
    change = apply_corporate_actions(market, lot.symbol, ON, lot.quantity)

    adjusted = adjust_exit_targets(lot, change, market, ON)

    assert isinstance(adjusted, PaperFallbackExitTargets)
    assert adjusted.raw_reference_price == Decimal("23.62")
    assert adjusted.reference_price == Decimal("23.42")


def test_paper_fallback_reduction_settles_against_independent_state():
    market = opening_market()
    fallback = PaperFallbackExitTargets(
        reason="insufficient_history",
        raw_reference_price=Decimal("10.00"),
        reference_price=Decimal("10.00"),
        day30_lower_filled=False,
        day30_decided_on=ON - timedelta(days=1),
        reduction_remaining=200,
    )
    lot = position().model_copy(update={
        "exit_targets": None,
        "exit_target_fallback_reason": fallback.reason,
        "exit_target_fallback": fallback,
    })
    order = sell_order(lot, market, quantity=200)
    order = order.model_copy(update={
        "terms": order.terms.model_copy(update={"day30_reduction": True}),
    })

    settled = settle(
        Decimal(10000),
        (lot,),
        (order,),
        market,
        ON,
        EXECUTION,
        cancellations=set(),
        excluded=False,
    )

    assert settled.orders[0].fill and settled.orders[0].fill.quantity == 200
    assert settled.lots[0].quantity == 200
    assert settled.lots[0].exit_targets is None
    assert settled.lots[0].exit_target_fallback is not None
    assert settled.lots[0].exit_target_fallback.reduction_remaining == 0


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
        account,
        clock,
        plans,
        market_history(decision + 3, bars, {}, actions=(action,), rules=rules),
    )
    assert [(r.order.terms.day30_reduction, r.fill.quantity, r.fill.price)
            for r in day.orders] == [(True, 400, 8.99), (False, 200, 9.45)]
    lot, = day.lots
    targets = lot.exit_targets
    assert lot.quantity == targets.remaining_quantity == targets.upper.remaining_quantity == 600
    assert targets.reduction_remaining == targets.lower.remaining_quantity == 0
    assert targets.day30_decided_on == CALENDAR[decision]
    assert targets.reference_price == Decimal("8.91")
