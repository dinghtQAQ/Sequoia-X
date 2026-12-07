"""纸面两档止盈的结算与账本测试，使用受控行情。"""

from datetime import datetime, time, timedelta
from decimal import Decimal

import pytest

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
    account_snapshot,
    adjust_lots,
    quote_target_sell,
    settle,
    uncovered_reason,
)
from sequoia_x.planning.models import ConditionalOrder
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


def opening_market(*, open_price=16.0, volume=30000):
    market = market_for(symbols=(SYMBOL,)).snapshot
    return market.model_copy(
        update={
            "bars": (
                *market.bars[:-1],
                market.bars[-1].model_copy(
                    update={"open": open_price, "low": open_price - 0.1, "volume": volume}
                ),
            ),
        }
    )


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


def sell_order(lot, market, tier: ExitTargetTier | None = None, *, quantity=None, limit=None):
    targets = lot.exit_targets
    target = targets.tier(tier) if targets is not None and tier is not None else None
    quantity = quantity if quantity is not None else (
        target.remaining_quantity if target is not None else lot.quantity
    )
    state = market.state_at(lot.symbol, ON)
    assert state is not None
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
            limit_price=limit if limit is not None else (
                float(target.limit_price) if target is not None else state.limit_down
            ),
            rules=state,
            requested_quantity=quantity,
            planned_quantity=quantity,
            invalidation=(),
        ),
    )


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
    with pytest.raises(ReconciliationError, match="冻结档位"):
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


def test_suspended_target_still_passes_limit_up_preflight():
    market = opening_market()
    state = market.state_at(SYMBOL, ON)
    assert state is not None
    suspended = state.model_copy(update={"suspended": True, "limit_up": 10})
    fill = quote_target_sell(
        market.bars[-1], suspended, 200, Decimal("15.50"), EXECUTION,
        acquired_on=ON - timedelta(days=1),
    )
    assert fill.reason == "not_tradable"
    assert fill.submitted_quantity == 0 and fill.limit_price == 15.50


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


def test_post_submission_suspension_does_not_require_a_stale_execution_bar():
    market = opening_market()
    lot = position()
    order = sell_order(lot, market, "upper")
    current = market.state_at(SYMBOL, ON)
    assert current is not None
    suspended = current.model_copy(update={"suspended": True})
    market = market.model_copy(update={"states": (*market.states[:-1], suspended)})
    order = order.model_copy(
        update={
            "terms": order.terms.model_copy(
                update={"rules": suspended.model_copy(update={"available_on": ON})}
            )
        }
    )

    settled = settle(
        Decimal(10000), (lot,), (order,), market, ON, EXECUTION,
        cancellations=set(), excluded=False,
    )
    result = settled.orders[0]
    assert result.fill and result.fill.reason == "not_tradable"
    assert result.fill.quantity == 0 and result.fill.limit_price == 15.50
    assert result.fill.reserved_quantity == result.fill.released_quantity == 200
    assert settled.lots[0].exit_targets == lot.exit_targets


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
