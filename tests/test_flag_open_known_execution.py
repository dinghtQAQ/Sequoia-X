"""Opening and intraday boundaries shared by FLAG research and paper settlement."""

import sqlite3
from collections import Counter
from datetime import timedelta
from decimal import Decimal

import pytest

from sequoia_x.paper.settlement import settle
from sequoia_x.research.exit_target_portfolio import _quote_day_target_sell
from sequoia_x.research.replay import Signal, quote_open_fill, signal_frame, signal_segments
from tests.test_flag_exit_paper import EXECUTION, ON, SYMBOL, opening_market, position, sell_order
from tools.flag_2020_2026.market_input import MarketInput, SignalMarket

PRIOR = ON - timedelta(days=1)


def target_fills(market, target, matching, basis):
    state = market.state_at(SYMBOL, ON)
    lot = position()
    targets = lot.exit_targets
    lot = lot.model_copy(update={"exit_targets": targets.model_copy(update={
        "lower": targets.lower.model_copy(update={"limit_price": target}),
        "upper": targets.upper.model_copy(update={"limit_price": target + Decimal("1")}),
    })})
    order = sell_order(lot, market, "lower")
    order = order.model_copy(update={
        "terms": order.terms.model_copy(update={"target_matching": matching}),
    })
    paper = settle(
        Decimal(10000), (lot,), (order,), market, ON, EXECUTION,
        cancellations=set(), excluded=False, opening_fill_basis=basis,
    ).orders[0].fill
    research = _quote_day_target_sell(
        market.bars[-1], state, 200, target, EXECUTION,
        acquired_on=lot.acquired_on, matching=matching, opening_fill_basis=basis,
        fee_cash=Decimal(10000),
    )
    return research, paper


@pytest.mark.parametrize("matching", ["day_strict", "day_touch"])
@pytest.mark.parametrize("later", [
    {"high": None, "low": None, "close": None},
    {"high": 20.01},
    {"low": 0.99},
    {"close": 20.01},
])
def test_opening_target_is_independent_of_later_prices(matching, later):
    market = opening_market(open_price=16, high=16.20, low=16, volume=15000)
    corrupt = market.model_copy(update={
        "bars": (*market.bars[:-1], market.bars[-1].model_copy(update=later)),
    })
    expected = target_fills(market, Decimal("15.99"), matching, "open_known")
    actual = target_fills(corrupt, Decimal("15.99"), matching, "open_known")
    assert actual == expected
    for fill in actual:
        assert (fill.submitted_quantity, fill.quantity, fill.price) == (200, 100, 15.99)
    for fill in target_fills(corrupt, Decimal("15.99"), matching, "daily_range"):
        assert (fill.submitted_quantity, fill.quantity) == (200, 0)


@pytest.mark.parametrize(("matching", "opening", "low", "high", "close", "price", "reason"), [
    ("day_strict", 16, 16, 16.20, 16.10, None, "day_sell_limit_only_touched"),
    ("day_touch", 16, 16, 16.20, 16.10, 16.20, "daily_volume_is_simulation_upper_bound"),
    ("day_strict", 1, 1, 16.30, 16.10, 16.20, "daily_volume_is_simulation_upper_bound"),
    ("day_strict", 16, 16, 20.01, 16.10, None, "raw_prices_outside_verified_price_limits"),
    ("day_touch", 16, 0.99, 16.20, 16.10, None, "raw_prices_outside_verified_price_limits"),
    ("day_strict", 16, 16, 16.30, 20.01, None, "raw_prices_outside_verified_price_limits"),
    ("day_touch", 16, 16, None, 16.10, None, "missing_execution_data"),
    ("day_touch", 1, 1, 1, 1, None, "open_at_limit_down"),
])
def test_intraday_target_checks_price_limits_and_matching(
    matching, opening, low, high, close, price, reason,
):
    market = opening_market(open_price=opening, low=low)
    bar = market.bars[-1].model_copy(update={"high": high, "close": close})
    market = market.model_copy(update={"bars": (*market.bars[:-1], bar)})
    for basis in ("open_known", "daily_range"):
        for fill in target_fills(market, Decimal("16.20"), matching, basis):
            assert fill.submitted_quantity == 200
            assert (fill.price, fill.reason) == (price, reason)
            assert fill.quantity == (200 if price is not None else 0)


@pytest.mark.parametrize(("high", "vol", "suspended", "quantity", "reason"), [
    (None, 1000, False, 200, "daily_volume_is_simulation_upper_bound"),
    (16.20, 0, False, 0, "insufficient_capacity_or_lot"),
    (16.20, 0, True, 0, "not_tradable"),
])
def test_history_snapshot_preserves_open_and_uses_independent_suspension(
    tmp_path, high, vol, suspended, quantity, reason,
):
    code = f"{SYMBOL}.SH"
    day = ON.strftime("%Y%m%d")
    loader = MarketInput.__new__(MarketInput)
    loader.calendar_keys, loader.calendar = (day,), (ON,)
    loader.start_key = loader.end_key = day
    loader.universe = {code: (ON, ON)}
    loader.out_dir = tmp_path
    loader.gaps = Counter()
    with sqlite3.connect(":memory:") as db:
        loader.db = db
        db.executescript("""
            CREATE TABLE daily(ts_code, trade_date, open, high, low, close, pre_close, vol);
            CREATE TABLE suspend(ts_code, trade_date, suspend_type);
            CREATE TABLE limits(ts_code, trade_date, pre_close, up_limit, down_limit);
            CREATE TABLE st(ts_code, trade_date);
            CREATE TABLE factors(ts_code, trade_date, adj_factor);
            CREATE TABLE dividends(
                ts_code, ex_date, imp_ann_date, pay_date, record_date, div_listdate,
                cash_div, cash_div_tax, stk_div, stk_bo_rate, stk_co_rate, div_proc
            );
        """)
        db.execute("INSERT INTO daily VALUES (?, ?, 16, ?, 16, 16.10, 16, ?)", (code, day, high, vol))
        db.execute("INSERT INTO limits VALUES (?, ?, 16, 17.60, 14.40)", (code, day))
        if suspended:
            db.execute("INSERT INTO suspend VALUES (?, ?, 'S')", (code, day))
        snapshot = loader.snapshot((Signal(symbol=SYMBOL, signal_date=ON, strategy="flag"),))
        scan_bars, suspensions, _ = loader.bars_and_suspension(code, keep_models=False)
    bar, = snapshot.bars
    state = snapshot.state_at(SYMBOL, ON)
    assert state.suspended is suspended
    assert bar.open == 16 and bar.volume == vol * 100
    if high is None:
        assert (bar.high, bar.low, bar.close) == (None, None, None)
    assert signal_frame(snapshot, SYMBOL, ON).empty
    scan = SignalMarket(snapshot.calendar, scan_bars, suspensions, (ON, ON))
    assert signal_segments(scan, SYMBOL, ON) == ()

    opening = quote_open_fill(
        bar, state, "sell", 200, 10000, EXECUTION,
        acquired_on=PRIOR, opening_fill_basis="open_known",
    )
    target = _quote_day_target_sell(
        bar, state, 200, Decimal("15.99"), EXECUTION, acquired_on=PRIOR,
        matching="day_strict", opening_fill_basis="open_known", fee_cash=Decimal(10000),
    )
    for fill in (opening, target):
        assert fill.submitted_quantity == (0 if suspended else 200)
        assert (fill.quantity, fill.reason) == (quantity, reason)
