"""纸面两档止盈的结算与账本测试，使用受控行情。"""

from datetime import datetime, time, timedelta
from decimal import Decimal

import pytest

from sequoia_x.paper.flag_exits import adjust_exit_targets, close_exit_targets, initialize_exit_targets
from sequoia_x.paper.journal import PaperJournal
from sequoia_x.paper.models import (
    ExitTargetTier,
    PaperConfig,
    PaperDay,
    PaperExitTarget,
    PaperExitTargets,
    PaperLot,
    PaperOrder,
)
from sequoia_x.paper.settlement import (
    ReconciliationError,
    account_orders,
    account_snapshot,
    adjust_lots,
    quote_target_sell,
    settle,
    submission_gaps,
    uncovered_reason,
)
from sequoia_x.planning.models import ConditionalOrder
from sequoia_x.planning.operator_selection import FLAG_REBOUND_CLOSE_CANDIDATE
from sequoia_x.research.dataset import CorporateAction
from sequoia_x.research.replay import ExecutionPolicy, FeeSchedule, quote_open_fill
from tests.test_planning import ON, ZONE, market_for

SYMBOL = "600001"
EXECUTION = ExecutionPolicy(
    fees=(
        FeeSchedule(
            effective_from=ON - timedelta(days=100),
            commission_rate=0,
            min_commission=5,
            stamp_tax_rate=0.001,
            transfer_fee_rate=0,
        ),
    ),
    max_order_quantity=10000,
    slippage_bps=10,
    max_volume_participation=0.01,
    volume_model="daily_volume_upper_bound",
)


def opening_market(*, open_price=16.0, volume=30000, high=None, low=None):
    market = market_for(symbols=(SYMBOL,)).snapshot
    changes = {
        "open": open_price,
        "low": open_price - 0.1 if low is None else low,
        "volume": volume,
    }
    if high is not None:
        changes["high"] = high
    return market.model_copy(
        update={
            "bars": (
                *market.bars[:-1],
                market.bars[-1].model_copy(
                    update=changes
                ),
            ),
        }
    )


def opening_market_with_state(**changes):
    market = opening_market()
    state = market.state_at(SYMBOL, ON)
    assert state is not None
    state = state.model_copy(update=changes)
    return market.model_copy(update={"states": (*market.states[:-1], state)})


def position():
    return PaperLot(
        signal_id="flag-signal",
        symbol=SYMBOL,
        strategy_version="flag-rebound-close-v1",
        signal_date=ON - timedelta(days=2),
        acquired_on=ON - timedelta(days=1),
        quantity=400,
        entry_cash=Decimal("4005"),
        exit_targets=PaperExitTargets(
            reference_price=Decimal("10.00"),
            lower=PaperExitTarget(limit_price=Decimal("14.00"), remaining_quantity=200),
            upper=PaperExitTarget(limit_price=Decimal("15.50"), remaining_quantity=200),
        ),
    )


def sell_order(
    lot,
    market,
    tier: ExitTargetTier | None = None,
    *,
    quantity=None,
    planned=None,
    limit=None,
):
    targets = lot.exit_targets
    target = targets.tier(tier) if targets is not None and tier is not None else None
    quantity = quantity if quantity is not None else (
        target.remaining_quantity if target is not None else lot.quantity
    )
    planned = quantity if planned is None else planned
    state = market.state_at(lot.symbol, ON)
    assert state is not None
    effective_limit = limit
    if effective_limit is None:
        if target is not None:
            effective_limit = target.limit_price
            if state.limit_down is not None:
                effective_limit = max(effective_limit, Decimal(str(state.limit_down)))
        elif state.limit_down is not None:
            effective_limit = state.limit_down
    return PaperOrder(
        order_id=f"{lot.signal_id}:{tier}",
        item_id=f"item:{lot.signal_id}:{tier}",
        symbol=lot.symbol,
        signal_id=lot.signal_id,
        signal_date=lot.signal_date,
        strategy_version=lot.strategy_version,
        exit_target_tier=tier,
        reasons=(),
        terms=ConditionalOrder(
            side="sell",
            session=ON,
            trigger="opening",
            valid_until=ON,
            limit_price=float(effective_limit) if effective_limit is not None else None,
            rules=state,
            requested_quantity=quantity,
            planned_quantity=planned,
            target_tier=tier,
            target_price=float(target.limit_price) if target is not None else None,
            invalidation=(),
        ),
    )


def buy_order(market, *, quantity=400, cash_budget=10000):
    state = market.state_at(SYMBOL, ON)
    assert state is not None
    quote = quote_open_fill(None, state, "buy", quantity, cash_budget, EXECUTION)
    return PaperOrder(
        order_id="buy",
        item_id="entry",
        symbol=SYMBOL,
        signal_id="flag-signal",
        signal_date=ON - timedelta(days=2),
        strategy_version="flag-rebound-close-v1",
        reasons=(),
        terms=ConditionalOrder(
            side="buy",
            session=ON,
            trigger="opening",
            valid_until=ON,
            rules=state,
            requested_quantity=quantity,
            planned_quantity=quote.submitted_quantity,
            limit_price=quote.limit_price,
            cash_budget=cash_budget,
            submission_reserved_cash=quote.reserved_cash,
            invalidation=(),
        ),
    )


@pytest.mark.parametrize("has_resistance", [True, False])
def test_candidate_fill_freezes_exit_state_and_makes_the_day30_decision(has_resistance):
    market = opening_market(high=16.02, volume=100_000)
    if has_resistance:
        market = market.model_copy(update={"bars": (
            market.bars[0],
            *(bar.model_copy(update={"high": 17.0}) for bar in market.bars[1:-1]),
            market.bars[-1],
        )})
    candidate = FLAG_REBOUND_CLOSE_CANDIDATE
    order = buy_order(market).model_copy(update={"strategy_version": candidate.strategy_version})
    bought = settle(
        Decimal(100000), (), (order,), market, ON, EXECUTION,
        cancellations=set(), excluded=False, initialize_exit_targets=initialize_exit_targets,
        day30_reduce=candidate.day30_reduce, opening_fill_basis=candidate.opening_fill_basis,
    )
    lot, = bought.lots
    assert lot.quantity == 400
    state = lot.exit_targets if has_resistance else lot.exit_target_fallback
    assert state is not None and state.day30_lower_filled is False
    assert (lot.exit_target_fallback_reason == "no_resistance_above_entry") is not has_resistance

    day30 = ON + timedelta(days=29)
    market = market.model_copy(update={
        "calendar": (*market.calendar, *(ON + timedelta(days=i) for i in range(2, 31))),
        "manifest": market.manifest.model_copy(update={"end": day30, "as_of": day30}),
        "states": (*market.states, market.states[-1].model_copy(update={
            "effective_date": day30, "available_on": day30,
        })),
    })
    underwater = lot.model_copy(update={"price": 15.0, "price_as_of": day30})
    decided, = close_exit_targets((underwater,), market, day30)
    state = decided.exit_targets if has_resistance else decided.exit_target_fallback
    assert state is not None and state.day30_decided_on == day30
    assert state.reduction_remaining == 200


@pytest.mark.parametrize(("volume", "filled"), [(100_000, 400), (30_000, 300), (0, 0)])
def test_split_listing_caps_both_tiers_and_carries_unsold_and_unlisted_shares(volume, filled):
    listing = ON + timedelta(days=1)
    action = CorporateAction(
        symbol=SYMBOL, ex_date=ON, available_on=ON, share_multiplier=2, share_available_on=listing,
    )
    market = opening_market(volume=volume).model_copy(update={"actions": (action,)})
    lot = position().model_copy(update={"strategy_version": "flag-rebound-close-v2"})
    opening, _ = adjust_lots((lot,), market, ON, adjust_exit_targets=adjust_exit_targets)
    start = datetime.combine(ON, time(9), ZONE)
    snapshot = account_snapshot(paper_config(), start, opening, (), Decimal(10000), Decimal(16400))
    assert snapshot.positions[0].quantity == 800
    assert snapshot.positions[0].available_quantity == 400

    oversell = tuple(sell_order(opening[0], market, tier) for tier in ("lower", "upper"))
    with pytest.raises(ReconciliationError, match="申报卖出数量超过"):
        settle(
            Decimal(10000), (lot,), oversell, market, ON, EXECUTION,
            cancellations=set(), excluded=False, adjust_exit_targets=adjust_exit_targets,
        )
    orders = tuple(sell_order(opening[0], market, tier, quantity=200) for tier in ("lower", "upper"))
    settled = settle(
        Decimal(10000), (lot,), orders, market, ON, EXECUTION,
        cancellations=set(), excluded=False, adjust_exit_targets=adjust_exit_targets,
    )
    assert sum(result.fill.submitted_quantity for result in settled.orders if result.fill) == 400
    assert sum(result.fill.quantity for result in settled.orders if result.fill) == filled
    remaining, = settled.lots
    assert remaining.quantity == 800 - filled
    assert remaining.unavailable_to_exit >= 400
    restored = PaperLot.model_validate_json(remaining.model_dump_json())
    snapshot = account_snapshot(paper_config(), start, (restored,), (), settled.cash, settled.nav)
    assert snapshot.positions[0].available_quantity == 400 - filled
    listed, _ = adjust_lots((restored,), market, listing, adjust_exit_targets=adjust_exit_targets)
    snapshot = account_snapshot(
        paper_config(), datetime.combine(listing, time(9), ZONE), listed, (), settled.cash, settled.nav,
    )
    assert snapshot.positions[0].available_quantity == 800 - filled


def test_paper_open_known_routes_candidate_buy_through_new_matching():
    market = opening_market(open_price=16, high=16, low=16, volume=100000)
    order = buy_order(market)

    legacy = settle(
        Decimal(10000), (), (order,), market, ON, EXECUTION,
        cancellations=set(), excluded=False,
    )
    open_known = settle(
        Decimal(10000), (), (order,), market, ON, EXECUTION,
        cancellations=set(), excluded=False, opening_fill_basis="open_known",
    )

    assert legacy.orders[0].status == "unfilled"
    assert legacy.orders[0].fill
    assert legacy.orders[0].fill.reason == "slipped_price_outside_observed_range"
    assert open_known.orders[0].status == "filled"
    assert open_known.orders[0].fill
    assert open_known.orders[0].fill.quantity == 400
    assert open_known.orders[0].fill.price == 16.02
    assert open_known.lots[0].quantity == 400


def test_paper_open_known_routes_ordinary_sell_through_new_matching():
    market = opening_market(open_price=16, high=16, low=16)
    lot = position().model_copy(update={"exit_targets": None})
    order = sell_order(lot, market)

    legacy = settle(
        Decimal(10000), (lot,), (order,), market, ON, EXECUTION,
        cancellations=set(), excluded=False,
    )
    open_known = settle(
        Decimal(10000), (lot,), (order,), market, ON, EXECUTION,
        cancellations=set(), excluded=False, opening_fill_basis="open_known",
    )

    assert legacy.orders[0].status == "unfilled"
    assert legacy.orders[0].fill
    assert legacy.orders[0].fill.reason == "slipped_price_outside_observed_range"
    assert open_known.orders[0].status == "partial"
    assert open_known.orders[0].fill
    assert open_known.orders[0].fill.quantity == 300
    assert open_known.orders[0].fill.price == 15.98


def test_paper_open_known_routes_expiry_sell_through_new_matching():
    market = opening_market(open_price=16, high=16, low=16)
    lot = position()
    order = sell_order(lot, market)

    def expire(before, change, snapshot, session):
        assert before == lot and change.quantity == lot.quantity
        assert snapshot is market and session == ON
        return None

    settled = settle(
        Decimal(10000), (lot,), (order,), market, ON, EXECUTION,
        cancellations=set(), excluded=False, adjust_exit_targets=expire,
        opening_fill_basis="open_known",
    )

    assert settled.orders[0].status == "partial"
    assert settled.orders[0].fill
    assert settled.orders[0].fill.quantity == 300
    assert settled.lots[0].quantity == 100
    assert settled.lots[0].exit_targets is None


def test_paper_open_known_routes_day30_reduction_through_new_matching():
    market = opening_market(open_price=16, high=16, low=16)
    lot = position()
    targets = lot.exit_targets
    assert targets is not None
    lot = lot.model_copy(
        update={
            "exit_targets": targets.model_copy(
                update={
                    "day30_lower_filled": False,
                    "day30_decided_on": ON - timedelta(days=1),
                    "reduction_remaining": 200,
                }
            )
        }
    )
    order = sell_order(lot, market, quantity=200, planned=200)
    order = order.model_copy(
        update={
            "order_id": "day30-reduction",
            "terms": order.terms.model_copy(update={"day30_reduction": True}),
        }
    )

    settled = settle(
        Decimal(10000), (lot,), (order,), market, ON, EXECUTION,
        cancellations=set(), excluded=False, opening_fill_basis="open_known",
    )

    assert settled.orders[0].status == "filled"
    assert settled.orders[0].fill
    assert settled.orders[0].fill.quantity == 200
    assert settled.lots[0].quantity == 200
    assert settled.lots[0].exit_targets
    assert settled.lots[0].exit_targets.reduction_remaining == 0


def test_target_sells_share_volume_and_reduce_only_the_filled_tier():
    market = opening_market()
    lot = position()
    upper = sell_order(lot, market, "upper")
    lower = sell_order(lot, market, "lower")

    settled = settle(
        Decimal(10000), (lot,), (upper, lower), market, ON, EXECUTION,
        cancellations=set(), excluded=False,
    )

    assert [
        (result.order.exit_target_tier, result.status, result.fill.quantity)
        for result in settled.orders if result.fill is not None
    ] == [("lower", "filled", 200), ("upper", "partial", 100)]
    assert all(result.fill and result.fill.price == 15.98 for result in settled.orders)
    assert settled.cash == Decimal("14779.20")
    assert settled.lots[0].quantity == 100
    targets = settled.lots[0].exit_targets
    assert targets is not None
    assert targets.lower.remaining_quantity == 0
    assert targets.upper.remaining_quantity == 100
    assert targets.upper.limit_price == Decimal("15.50")


def test_only_slipped_open_can_fill_the_frozen_target_limit():
    market = opening_market(open_price=15.51)
    lot = position()
    order = sell_order(lot, market, "upper")

    settled = settle(
        Decimal(10000), (lot,), (order,), market, ON, EXECUTION,
        cancellations=set(), excluded=False,
    )
    result = settled.orders[0]
    assert result.market_bar and result.market_bar.high == 16
    assert result.fill and result.fill.market_price == 15.51
    assert result.fill.limit_price == 15.50
    assert result.fill.quantity == result.fill.gross == result.fill.cash_delta == 0
    assert result.fill.reserved_quantity == result.fill.released_quantity == 200
    assert result.fill.reason == "opening_below_target_limit"
    assert not uncovered_reason(result.fill.reason)
    assert settled.cash == 10000 and settled.lots[0].exit_targets == lot.exit_targets

    wrong_limit = sell_order(lot, market, "upper", limit=14)
    with pytest.raises(ReconciliationError, match="实报限价"):
        settle(
            Decimal(10000), (lot,), (wrong_limit,), market, ON, EXECUTION,
            cancellations=set(), excluded=False,
        )

    state = market.state_at(SYMBOL, ON)
    assert state is not None
    rejected = quote_target_sell(
        market.bars[-1], state, 200, Decimal("20.50"), EXECUTION, acquired_on=lot.acquired_on,
    )
    assert rejected.reason == "sell_target_above_session_limit_up_not_submitted"
    assert rejected.quantity == 0 and rejected.limit_price == 20.5


def test_frozen_target_and_effective_limit_are_checked_separately():
    market = opening_market(open_price=16.2, high=16.3, low=16.0)
    state = market.state_at(SYMBOL, ON)
    assert state is not None
    state = state.model_copy(update={"limit_down": 16, "limit_up": 20})
    market = market.model_copy(update={"states": (*market.states[:-1], state)})
    lot = position()
    order = sell_order(lot, market, "upper")
    assert order.terms.target_price == 15.5
    assert order.terms.limit_price == 16

    settled = settle(
        Decimal(10000), (lot,), (order,), market, ON, EXECUTION,
        cancellations=set(), excluded=False,
    )
    result = settled.orders[0]
    assert result.status == "filled"
    assert result.fill and result.fill.price == 16.18
    assert result.fill.limit_price == 16 and result.fill.quantity == 200

    wrong_limit = order.model_copy(
        update={"terms": order.terms.model_copy(update={"limit_price": 15.5})}
    )
    with pytest.raises(ReconciliationError, match="实报限价"):
        settle(
            Decimal(10000), (lot,), (wrong_limit,), market, ON, EXECUTION,
            cancellations=set(), excluded=False,
        )

    wrong_target = order.model_copy(
        update={"terms": order.terms.model_copy(update={"target_price": 16})}
    )
    with pytest.raises(ReconciliationError, match="目标价"):
        settle(
            Decimal(10000), (lot,), (wrong_target,), market, ON, EXECUTION,
            cancellations=set(), excluded=False,
        )


def test_target_order_rejects_duplicate_or_exhausted_tiers_before_matching():
    market = opening_market()
    lot = position()
    upper = sell_order(lot, market, "upper")
    lower = sell_order(lot, market, "lower")
    duplicate = lower.model_copy(update={"order_id": "duplicate"})
    with pytest.raises(ReconciliationError, match="重复"):
        settle(
            Decimal(10000), (lot,), (lower, duplicate), market, ON, EXECUTION,
            cancellations=set(), excluded=False,
        )
    excessive = sell_order(lot, market, "lower", quantity=300)
    with pytest.raises(ReconciliationError, match="档位余量"):
        settle(
            Decimal(10000), (lot,), (excessive, upper), market, ON, EXECUTION,
            cancellations=set(), excluded=False,
        )
    with pytest.raises(ReconciliationError, match="档位余量"):
        settle(
            Decimal(10000), (lot,), (sell_order(lot, market, "lower", quantity=50),),
            market, ON, EXECUTION, cancellations=set(), excluded=False,
        )
    inconsistent = lot.model_copy(update={"quantity": 300})
    with pytest.raises(ReconciliationError, match="余量合计"):
        settle(
            Decimal(10000), (inconsistent,), (upper,), market, ON, EXECUTION,
            cancellations=set(), excluded=False,
        )
    targets = lot.exit_targets
    assert targets is not None
    reduced = PaperExitTargets(
        reference_price=targets.reference_price,
        lower=PaperExitTarget(limit_price=targets.lower.limit_price, remaining_quantity=0),
        upper=targets.upper,
    )
    remainder = lot.model_copy(update={"quantity": 200, "exit_targets": reduced})
    with pytest.raises(ReconciliationError, match="档位余量"):
        settle(
            Decimal(10000), (remainder,), (lower,), market, ON, EXECUTION,
            cancellations=set(), excluded=False,
        )


def test_target_matching_uses_submitted_quantity_and_keeps_the_request_gap():
    market = opening_market()
    lot = position()
    order = sell_order(lot, market, "lower", quantity=250, planned=200)

    settled = settle(
        Decimal(10000), (lot,), (order,), market, ON, EXECUTION,
        cancellations=set(), excluded=False,
    )
    result = settled.orders[0]
    assert result.status == "filled"
    assert result.fill
    assert result.fill.submitted_quantity == result.fill.quantity == 200
    assert result.fill.requested_quantity == 250
    assert result.fill.unsubmitted_quantity == 50
    assert settled.lots[0].quantity == 200
    targets = settled.lots[0].exit_targets
    assert targets is not None and targets.lower.remaining_quantity == 0

    non_lot_submission = sell_order(lot, market, "lower", quantity=250, planned=150)
    with pytest.raises(ReconciliationError, match="档位余量"):
        settle(
            Decimal(10000), (lot,), (non_lot_submission,), market, ON, EXECUTION,
            cancellations=set(), excluded=False,
        )


@pytest.mark.parametrize(
    ("case", "reason"),
    [
        ("same_day", "t_plus_one"),
        ("suspended", "not_tradable"),
        ("limit_down", "open_at_limit_down"),
        ("above_limit_up", "sell_target_above_session_limit_up_not_submitted"),
    ],
)
def test_target_quote_obeys_market_constraints(case, reason):
    market = opening_market()
    state = market.state_at(SYMBOL, ON)
    assert state is not None
    bar = market.bars[-1]
    acquired_on = ON - timedelta(days=1)
    limit = Decimal("15.50")
    if case == "same_day":
        acquired_on = ON
    elif case == "suspended":
        state = state.model_copy(update={"suspended": True})
    elif case == "limit_down":
        state = state.model_copy(update={"limit_down": 16})
        bar = bar.model_copy(update={"low": 16})
    elif case == "above_limit_up":
        limit = Decimal("20.50")

    fill = quote_target_sell(bar, state, 200, limit, EXECUTION, acquired_on=acquired_on)
    assert fill.quantity == 0
    assert fill.reason == reason
    assert not uncovered_reason(reason)


@pytest.mark.parametrize(
    ("changes", "reason"),
    [
        (
            {"limit_rule": "unknown", "limit_up": None, "limit_down": None},
            "unknown_price_limit_rule",
        ),
        (
            {"limit_rule": "unbounded", "limit_up": None, "limit_down": None},
            "unsupported_unbounded_price_limit",
        ),
        (
            {"limit_rule": "bounded", "limit_up": None, "limit_down": None},
            "missing_price_limits",
        ),
    ],
)
def test_target_quote_clearly_rejects_unverified_limits_without_asserting(changes, reason):
    market = opening_market_with_state(**changes)
    state = market.state_at(SYMBOL, ON)
    assert state is not None

    fill = quote_target_sell(
        market.bars[-1], state, 200, Decimal("15.50"), EXECUTION,
        acquired_on=ON - timedelta(days=1),
    )
    assert fill.reason == reason
    assert fill.submitted_quantity == 0 and fill.limit_price == 15.50
    assert fill.requested_quantity == 200 and fill.unsubmitted_quantity == 200
    assert uncovered_reason(reason)

    lot = position()
    order = sell_order(lot, market, "upper")
    settled = settle(
        Decimal(10000), (lot,), (order,), market, ON, EXECUTION,
        cancellations=set(), excluded=False,
    )
    result = settled.orders[0]
    assert result.status == "rejected" and result.reasons == (reason,)
    assert result.fill and result.fill.submitted_quantity == 0
    assert settled.cash == 10000 and settled.lots[0].exit_targets == lot.exit_targets


def test_target_above_limit_up_reports_zero_submission_and_release():
    market = opening_market()
    lot = position()
    targets = lot.exit_targets
    assert targets is not None
    lot = lot.model_copy(
        update={
            "exit_targets": targets.model_copy(
                update={
                    "upper": PaperExitTarget(
                        limit_price=Decimal("20.50"), remaining_quantity=200
                    )
                }
            )
        }
    )
    order = sell_order(lot, market, "upper")
    assert order.terms.target_price == 20.5

    settled = settle(
        Decimal(10000), (lot,), (order,), market, ON, EXECUTION,
        cancellations=set(), excluded=False,
    )
    result = settled.orders[0]
    assert result.status == "rejected"
    assert result.reasons == ("sell_target_above_session_limit_up_not_submitted",)
    assert result.fill
    assert result.fill.submitted_quantity == result.fill.released_quantity == 0
    assert result.fill.requested_quantity == 200
    assert result.fill.unsubmitted_quantity == 200
    assert result.fill.limit_price == 20.5
    assert settled.cash == 10000 and settled.lots[0].exit_targets == lot.exit_targets


@pytest.mark.parametrize(
    ("changes", "reason"),
    [
        (
            {"limit_rule": "unknown", "limit_up": None, "limit_down": None},
            "unknown_price_limit_rule",
        ),
        (
            {"limit_rule": "unbounded", "limit_up": None, "limit_down": None},
            "unsupported_unbounded_price_limit",
        ),
    ],
)
def test_submission_gap_for_unverified_target_limits_is_clear(changes, reason):
    market = opening_market_with_state(**changes)
    lot = position()
    order = sell_order(lot, market, "upper", planned=0)
    assert submission_gaps((order,), (lot,), EXECUTION) == (f"{SYMBOL}:sell:{reason}",)


def test_suspended_target_preflight_does_not_require_a_bar_or_price_limits():
    market = opening_market_with_state(
        suspended=True, limit_rule="unknown", limit_up=None, limit_down=None
    )
    suspended = market.state_at(SYMBOL, ON)
    assert suspended is not None
    fill = quote_target_sell(
        None, suspended, 200, Decimal("15.50"), EXECUTION,
        acquired_on=ON - timedelta(days=1),
    )
    assert fill.reason == "not_tradable"
    assert fill.submitted_quantity == 0 and fill.limit_price == 15.50
    lot = position()
    order = sell_order(lot, market, "upper", planned=0)
    assert submission_gaps((order,), (lot,), EXECUTION) == ()


@pytest.mark.parametrize("changes", [{"symbol": "600002"}, {"effective_date": ON - timedelta(1)}])
def test_target_preflight_rejects_suspension_for_another_stock_or_session(changes):
    market = opening_market_with_state(suspended=True)
    lot = position()
    order = sell_order(lot, market, "upper", planned=0)
    state = order.terms.rules
    assert state is not None
    order = order.model_copy(update={
        "terms": order.terms.model_copy(update={"rules": state.model_copy(update=changes)}),
    })

    assert submission_gaps((order,), (lot,), EXECUTION) == (
        f"{SYMBOL}:sell:state_date_or_symbol_mismatch",
    )


def test_actual_suspension_keeps_the_target_order_unfilled_even_with_a_stale_bar():
    market = opening_market()
    lot = position()
    order = sell_order(lot, market, "upper")
    current = market.state_at(SYMBOL, ON)
    assert current is not None
    suspended = current.model_copy(update={"suspended": True})
    market = market.model_copy(
        update={
            "states": (
                *market.states[:-1],
                suspended,
            ),
            "bars": (*market.bars[:-1], market.bars[-1].model_copy(update={"status": "suspended"})),
        }
    )
    order = order.model_copy(
        update={
            "terms": order.terms.model_copy(
                update={
                    "rules": suspended.model_copy(update={"available_on": ON}),
                }
            )
        }
    )

    settled = settle(
        Decimal(10000), (lot,), (order,), market, ON, EXECUTION,
        cancellations=set(), excluded=False,
    )
    result = settled.orders[0]
    assert result.status == "unfilled"
    assert result.reasons == ("not_tradable", "exit_remainder")
    assert result.fill and result.fill.submitted_quantity == 200
    assert settled.lots[0].exit_targets == lot.exit_targets


def test_post_submission_suspension_releases_both_tiers_without_bar_or_limits():
    market = opening_market()
    lot = position()
    orders = (sell_order(lot, market, "lower"), sell_order(lot, market, "upper"))
    current = market.state_at(SYMBOL, ON)
    assert current is not None
    suspended = current.model_copy(update={
        "suspended": True, "limit_rule": "unknown", "limit_up": None, "limit_down": None,
    })
    market = market.model_copy(update={
        "states": (*market.states[:-1], suspended), "bars": market.bars[:-1],
    })

    settled = settle(
        Decimal(10000), (lot,), orders, market, ON, EXECUTION,
        cancellations=set(), excluded=False,
    )
    assert len(settled.orders) == 2
    for result, limit in zip(settled.orders, (14.00, 15.50), strict=True):
        assert result.status == "unfilled" and result.market_bar is None
        assert result.fill and result.fill.reason == "not_tradable"
        assert result.fill.quantity == 0 and result.fill.limit_price == limit
        assert result.fill.reserved_quantity == result.fill.released_quantity == 200
    assert settled.lots[0].exit_preview_reason == "not_tradable"
    assert settled.lots[0].exit_targets == lot.exit_targets


def test_trading_target_rejects_a_post_submission_limit_change():
    lot = position()
    order = sell_order(lot, opening_market(), "upper")
    market = opening_market_with_state(limit_up=19.99)
    assert order.terms.rules is not None and order.terms.rules.limit_up != 19.99

    with pytest.raises(ReconciliationError, match="实际市场规则与事前申报不一致"):
        settle(
            Decimal(10000), (lot,), (order,), market, ON, EXECUTION,
            cancellations=set(), excluded=False,
        )


def test_actual_suspension_zero_fills_before_a_flawed_bar_is_matched():
    market = opening_market()
    lot = position()
    order = sell_order(lot, market, "upper")
    current = market.state_at(SYMBOL, ON)
    assert current is not None
    suspended = current.model_copy(update={"suspended": True})
    market = market.model_copy(
        update={
            "states": (*market.states[:-1], suspended),
            "bars": (
                *market.bars[:-1],
                market.bars[-1].model_copy(
                    update={"open": 16.0, "high": 15.0, "low": 16.5}
                ),
            ),
        }
    )

    settled = settle(
        Decimal(10000), (lot,), (order,), market, ON, EXECUTION,
        cancellations=set(), excluded=False,
    )
    result = settled.orders[0]
    assert result.status == "unfilled"
    assert result.reasons == ("not_tradable", "exit_remainder")
    assert result.fill
    assert result.fill.quantity == 0
    assert result.fill.submitted_quantity == result.fill.released_quantity == 200
    assert settled.lots[0].exit_targets == lot.exit_targets


def test_target_sells_follow_per_signal_order_and_share_symbol_capacity():
    market = opening_market()
    lot_a = position().model_copy(update={"signal_id": "a-signal"})
    lot_b = position().model_copy(update={"signal_id": "b-signal"})
    orders = (
        sell_order(lot_b, market, "upper"),
        sell_order(lot_b, market, "lower"),
        sell_order(lot_a, market, "upper"),
        sell_order(lot_a, market, "lower"),
    )

    settled = settle(
        Decimal(10000), (lot_a, lot_b), orders, market, ON, EXECUTION,
        cancellations=set(), excluded=False,
    )
    assert [
        (
            result.order.signal_id,
            result.order.exit_target_tier,
            result.status,
            result.fill.quantity if result.fill is not None else None,
        )
        for result in settled.orders
    ] == [
        ("a-signal", "lower", "filled", 200),
        ("a-signal", "upper", "partial", 100),
        ("b-signal", "lower", "unfilled", 0),
        ("b-signal", "upper", "unfilled", 0),
    ]


def test_ordinary_sells_keep_submission_order_when_competing_for_capacity():
    market = opening_market()
    first = position().model_copy(update={"signal_id": "z-first", "exit_targets": None})
    second = position().model_copy(update={"signal_id": "a-second", "exit_targets": None})
    settled = settle(
        Decimal(10000),
        (first, second),
        (sell_order(first, market), sell_order(second, market)),
        market,
        ON,
        EXECUTION,
        cancellations=set(),
        excluded=False,
    )

    assert [result.order.signal_id for result in settled.orders] == ["z-first", "a-second"]
    first_fill, second_fill = (result.fill for result in settled.orders)
    assert first_fill is not None and first_fill.quantity == 300
    assert second_fill is not None and second_fill.quantity == 0


def test_target_fee_cash_is_shared_without_using_same_batch_proceeds():
    tiny = "600002"
    market = market_for(symbols=(SYMBOL, tiny)).snapshot
    market = market.model_copy(
        update={
            "bars": tuple(
                bar.model_copy(
                    update={
                        "open": 0.02,
                        "high": 0.02,
                        "low": 0.02,
                        "close": 0.02,
                        "volume": 30000,
                    }
                )
                if bar.symbol == tiny and bar.date == ON
                else bar.model_copy(update={"low": 15.9})
                if bar.symbol == SYMBOL and bar.date == ON
                else bar
                for bar in market.bars
            ),
            "states": tuple(
                state.model_copy(update={"limit_down": 0.01, "limit_up": 0.03})
                if state.symbol == tiny and state.effective_date == ON
                else state
                for state in market.states
            ),
        }
    )
    lot_a = position().model_copy(update={"signal_id": "a-signal"})
    lot_b = PaperLot(
        signal_id="b-signal",
        symbol=tiny,
        strategy_version="flag-rebound-close-v1",
        signal_date=ON - timedelta(days=2),
        acquired_on=ON - timedelta(days=1),
        quantity=100,
        entry_cash=Decimal("10"),
        exit_targets=PaperExitTargets(
            reference_price=Decimal("0.001"),
            lower=PaperExitTarget(limit_price=Decimal("0.01"), remaining_quantity=100),
            upper=PaperExitTarget(limit_price=Decimal("0.02"), remaining_quantity=0),
        ),
    )
    profitable = sell_order(lot_a, market, "lower")
    fee_heavy = sell_order(lot_b, market, "lower")

    settled = settle(
        Decimal(0), (lot_a, lot_b), (fee_heavy, profitable), market, ON, EXECUTION,
        cancellations=set(), excluded=False,
    )
    assert [
        (result.order.signal_id, result.status, result.fill.reason if result.fill else None)
        for result in settled.orders
    ] == [
        ("a-signal", "filled", "daily_volume_is_simulation_upper_bound"),
        ("b-signal", "unfilled", "insufficient_cash_for_execution_costs"),
    ]


def test_entry_initializer_receives_actual_fill_and_portfolio_projection():
    market = opening_market(volume=20000)
    state = market.state_at(SYMBOL, ON)
    assert state is not None
    lot = position()
    quote = quote_open_fill(None, state, "buy", 400, 10000, EXECUTION)
    buy = PaperOrder(
        order_id="buy",
        item_id="entry",
        symbol=SYMBOL,
        signal_id=lot.signal_id,
        signal_date=lot.signal_date,
        strategy_version=lot.strategy_version,
        reasons=(),
        terms=ConditionalOrder(
            side="buy", session=ON, valid_until=ON, trigger="opening", rules=state,
            requested_quantity=400, planned_quantity=400, limit_price=quote.limit_price,
            cash_budget=10000, submission_reserved_cash=quote.reserved_cash, invalidation=(),
        ),
    )
    position_calls = []

    def make_targets(bought, order, fill, snapshot):
        assert bought.quantity == fill.quantity == 200
        assert fill.price == 16.02
        assert order == buy and snapshot is market
        return PaperExitTargets(
            reference_price=Decimal("16.02"),
            lower=PaperExitTarget(limit_price=Decimal("17"), remaining_quantity=100),
            upper=PaperExitTarget(limit_price=Decimal("18"), remaining_quantity=100),
        )

    def project(position, targets):
        position_calls.append((position.available_quantity, targets.remaining_quantity))
        return position

    market = market.model_copy(
        update={"bars": (*market.bars[:-1], market.bars[-1].model_copy(update={"high": 16.02}))}
    )
    settled = settle(
        Decimal(10000), (), (buy,), market, ON, EXECUTION,
        cancellations=set(), excluded=False, initialize_exit_targets=make_targets,
    )
    assert settled.orders[0].status == "partial"
    account = account_snapshot(
        paper_config(), datetime.combine(ON, time(18), ZONE),
        settled.lots, (), settled.cash, settled.nav, project_exit_targets=project,
    )
    assert position_calls == [(0, 200)]
    assert account.positions[0].quantity == 200


def test_corporate_action_adjusts_targets_through_the_same_preopen_and_close_hook():
    market = opening_market()
    lot = position()
    action = CorporateAction(
        symbol=SYMBOL, ex_date=ON, available_on=ON, share_multiplier=2,
    )
    market = market.model_copy(update={"actions": (action,)})
    adjusted = PaperExitTargets(
        reference_price=Decimal("5.00"),
        lower=PaperExitTarget(limit_price=Decimal("7.00"), remaining_quantity=400),
        upper=PaperExitTarget(limit_price=Decimal("7.75"), remaining_quantity=400),
    )

    def adjust(before, change, snapshot, session):
        assert before == lot and change.quantity == 800
        assert snapshot is market and session == ON
        return adjusted

    opening, actions = adjust_lots((lot,), market, ON, adjust_exit_targets=adjust)
    order = sell_order(opening[0], market, "lower")
    settled = settle(
        Decimal(10000), (lot,), (order,), market, ON, EXECUTION,
        cancellations=set(), excluded=False, adjust_exit_targets=adjust,
    )
    assert settled.actions == actions
    assert settled.lots[0].quantity == 500
    assert settled.lots[0].exit_targets == adjusted.model_copy(
        update={
            "lower": PaperExitTarget(limit_price=Decimal("7.00"), remaining_quantity=100)
        },
    )
    assert settled.orders[0].fill and settled.orders[0].fill.limit_price == 7


def test_expired_targets_return_to_the_existing_full_tail_sell():
    market = opening_market(volume=15000)
    lot = position()

    def expire(before, change, snapshot, session):
        return None

    opening, _ = adjust_lots((lot,), market, ON, adjust_exit_targets=expire)
    ordinary = sell_order(opening[0], market)
    with pytest.raises(ReconciliationError, match="先结束止盈档位"):
        settle(
            Decimal(10000), (lot,), (ordinary,), market, ON, EXECUTION,
            cancellations=set(), excluded=False,
        )
    settled = settle(
        Decimal(10000), (lot,), (ordinary,), market, ON, EXECUTION,
        cancellations=set(), excluded=False, adjust_exit_targets=expire,
    )
    assert settled.lots[0].quantity == 300 and settled.lots[0].exit_targets is None

    tail = settled.lots[0].model_copy(update={"quantity": 50})
    result = settle(
        settled.cash, (tail,), (sell_order(tail, market),), market, ON, EXECUTION,
        cancellations=set(), excluded=False, adjust_exit_targets=expire,
    )
    assert result.orders[0].fill and result.orders[0].fill.quantity == 50
    assert result.lots[0].closed_on == ON
    assert result.lots[0].exit_targets is None


def test_failed_target_submission_keeps_prior_cash_and_tier_state():
    market = opening_market()
    lot = position()
    order = sell_order(lot, market, "upper")
    order = order.model_copy(
        update={"terms": order.terms.model_copy(update={"planned_quantity": 0})}
    )
    settled = settle(
        Decimal(10000), (lot,), (order,), market, ON, EXECUTION,
        cancellations=set(), excluded=False,
    )
    result = settled.orders[0]
    assert result.status == "rejected" and result.reasons == ("unsubmitted",)
    assert result.fill is None
    assert settled.cash == 10000 and settled.lots[0].exit_targets == lot.exit_targets


def test_expired_target_projection_keeps_the_frozen_target_tier():
    market = opening_market(open_price=15.0)
    lot = position()
    order = sell_order(lot, market, "upper")
    settled = settle(
        Decimal(10000), (lot,), (order,), market, ON, EXECUTION,
        cancellations=set(), excluded=False,
    )
    result = settled.orders[0]
    assert result.status == "unfilled"
    assert result.fill and result.fill.reason == "opening_below_target_limit"

    (projected,) = account_orders(settled.orders, ON)
    assert projected.status == "expired"
    assert projected.target_tier == "upper"
    assert projected.quantity == 200


def paper_config():
    return PaperConfig(
        account_id="flag-paper",
        study_id="flag-v1",
        first_session=ON - timedelta(days=2),
        initial_cash=Decimal("10000"),
        input_kind="synthetic_fixture",
        review_dates=(ON + timedelta(days=60),),
    )


def test_append_only_ledger_reads_both_legacy_and_two_tier_payloads(tmp_path):
    journal = PaperJournal(tmp_path / "flag.sqlite")
    lot = position()
    legacy = lot.model_copy(update={"exit_targets": None})
    market = opening_market()
    cash = Decimal(10000)
    recorded_at = datetime.combine(ON, time(18), ZONE)
    legacy_order = sell_order(legacy, market)
    legacy_settled = settle(
        cash, (legacy,), (legacy_order,), market, ON, EXECUTION,
        cancellations=set(), excluded=False,
    )
    assert legacy_settled.orders[0].fill and legacy_settled.orders[0].fill.quantity == 300
    assert "exit_targets" not in legacy_settled.lots[0].model_dump()
    assert "exit_target_tier" not in legacy_order.model_dump()

    def day(settled):
        account = account_snapshot(
            paper_config(), recorded_at, settled.lots, (), settled.cash, settled.nav,
        )
        return PaperDay(
            input_kind="synthetic_fixture", recorded_at=recorded_at, session=ON,
            next_session=ON + timedelta(days=1),
            status="reconciled", reasons=(), input_id="input", signal_input_id="signals",
            session_data_id="session", market_snapshot_id="market", market_as_of=recorded_at,
            cash=settled.cash, nav=settled.nav, costs=settled.costs,
            market_value=settled.market_value, receivables_value=settled.receivables_value,
            account=account, baseline=None, plan_id=None, submission_plan_id=None,
            orders=settled.orders, lots=settled.lots, actions=settled.actions,
        )

    legacy_day = day(legacy_settled)
    with journal.write() as (connection, _):
        journal.append(connection, legacy_day)
        archived = connection.execute("SELECT payload, digest FROM paper_events").fetchone()

    targets_day = day(
        settle(
            cash, (lot,), (sell_order(lot, market, "lower"),), market, ON, EXECUTION,
            cancellations=set(), excluded=False,
        )
    )
    with journal.write() as (connection, events):
        assert events == (legacy_day,)
        journal.append(connection, targets_day)
        assert connection.execute(
            "SELECT payload, digest FROM paper_events WHERE sequence = 1"
        ).fetchone() == archived
    assert PaperJournal(journal.path).history() == (legacy_day, targets_day)
