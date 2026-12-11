from decimal import Decimal

import pytest

from sequoia_x.paper.settlement import quote_target_sell, settle
from tests.test_flag_exit_integration import close, market_history, submit
from tests.test_flag_exit_paper import EXECUTION, ON, SYMBOL, opening_market, position, sell_order
from tests.test_flag_rebound_operation import CALENDAR, SIGNAL, paper_run


@pytest.mark.parametrize(("open_price", "high", "matching", "price"), [
    (15.51, 16, "day_strict", 15.50),  # 10 bp 滑点不能穿出售限价
    (16, 16.1, "day_strict", 15.98),
    (15.50, 15.51, "day_strict", 15.50),
    (15, 15.50, "day_strict", None),
    (15, 15.50, "day_touch", 15.50),
    (15, 15.49, "day_touch", None),
    (15, 16, "open_only", None),
])
def test_target_prices_and_frozen_quantity(open_price, high, matching, price):
    market = opening_market(open_price=open_price, high=high)
    state = market.state_at(SYMBOL, ON)
    lot = position()
    fill = quote_target_sell(
        market.bars[-1], state, 200, Decimal("15.50"), EXECUTION, matching=matching,
        acquired_on=lot.acquired_on, used_volume=200, requested_quantity=300,
    )
    assert fill.price == price
    assert fill.quantity == (0 if price is None else 100)
    assert fill.submitted_quantity == fill.reserved_quantity == 200
    assert fill.released_quantity == 200 - fill.quantity
    assert fill.unsubmitted_quantity == 100


def test_opening_exit_precedes_intraday_target_with_same_symbol_capacity():
    market = opening_market(open_price=15.0, high=16, volume=10_000)
    lot = position()
    target = sell_order(lot, market, "upper")
    target = target.model_copy(update={"terms": target.terms.model_copy(
        update={"target_matching": "day_strict"}
    )})
    due = lot.model_copy(update={"signal_id": "due", "exit_targets": None})
    result = settle(
        Decimal(10000), (lot, due), (target, sell_order(due, market)), market, ON, EXECUTION,
        cancellations=set(), excluded=False,
    )
    assert [(r.order.signal_id, r.fill.quantity) for r in result.orders] == [
        ("due", 100), (lot.signal_id, 0)
    ]


def test_account_freezes_day_orders_before_intraday_cross_and_replays_same_quote(tmp_path):
    signal, entry = SIGNAL + 3, SIGNAL + 5
    bars = {
        CALENDAR[signal]: {"volume": 100},
        CALENDAR[entry - 1]: {"close": 18.02},
        CALENDAR[entry]: {"open": 17.8, "volume": 70_000},
        CALENDAR[entry + 1]: {"open": 18.1, "high": 18.89, "volume": 100_000},
    }
    account, clock, plans = paper_run(tmp_path, first_index=signal, target_matching="day_strict")
    for index in range(signal, entry + 1):
        market = market_history(index, bars, {})
        bought, _ = close(account, clock, plans, market)
        batch = submit(account, clock, plans, market)
    assert [(o.exit_target_tier, o.terms.target_matching) for o in batch.orders] == [
        ("lower", "day_strict"), ("upper", "day_strict"),
    ]
    sold, _ = close(account, clock, plans, market_history(entry + 1, bars, {}))
    assert sold.status == "reconciled"
    assert [r.fill.price for r in sold.orders] == [18.50, None]
    used = 0
    for result in sold.orders:
        terms = result.order.terms
        replay = quote_target_sell(
            result.market_bar, result.market_state, terms.planned_quantity,
            Decimal(str(terms.target_price)), bought.operator_reference.execution,
            matching=terms.target_matching, acquired_on=bought.lots[0].acquired_on, used_volume=used,
        )
        assert replay == result.fill
        used += replay.quantity
