"""策略买入上限在计划申报与纸面结算中的受控样例。"""

import json
from datetime import date, timedelta
from decimal import Decimal

import pytest
from pydantic import ValidationError

from sequoia_x.paper.models import PaperOrder
from sequoia_x.paper.settlement import (
    ReconciliationError,
    settle,
    submission_gaps,
    uncovered_reason,
)
from sequoia_x.planning.limited_submission import prepare_capped_entry_submissions
from sequoia_x.planning.models import ConditionalOrder
from sequoia_x.research.dataset import DailyBar, DatasetManifest, DatasetSnapshot, SecurityState
from sequoia_x.research.entry_allocation import EntryRequest
from sequoia_x.research.entry_limit_execution import (
    BELOW_SESSION_LIMIT_DOWN,
    match_limited_buy,
    prepare_limited_buy,
)
from sequoia_x.research.protocol import TradingPolicy
from sequoia_x.research.replay import ExecutionPolicy, FeeSchedule

SESSION = date(2024, 1, 3)
SIGNAL = SESSION - timedelta(days=1)


def _execution(slippage_bps: int = 0) -> ExecutionPolicy:
    return ExecutionPolicy(
        fees=(
            FeeSchedule(
                effective_from=date(2000, 1, 1),
                commission_rate=0.0003,
                min_commission=5,
                stamp_tax_rate=0.0005,
                transfer_fee_rate=0.00001,
            ),
        ),
        max_order_quantity=1_000_000,
        slippage_bps=slippage_bps,
        max_volume_participation=1,
        volume_model="daily_volume_upper_bound",
    )


def _trading(*, max_positions: int = 2) -> TradingPolicy:
    return TradingPolicy(
        initial_capital=20_000,
        max_position_fraction=0.3,
        max_positions=max_positions,
        entry_order_time="next_session_open_limit",
        fees=("execution_policy:test",),
        slippage="零滑点样例",
        capacity="受控样例",
        repeat_signal_policy="ignore_while_open",
    )


def _state(symbol: str = "AAA", **changes) -> SecurityState:
    values = {
        "symbol": symbol,
        "effective_date": SESSION,
        "available_on": SESSION,
        "listed": True,
        "suspended": False,
        "is_st": False,
        "board": "SSE_MAIN",
        "lot_size": 100,
        "limit_rule": "bounded",
        "limit_up": 11.0,
        "limit_down": 9.0,
    }
    values.update(changes)
    return SecurityState.model_validate(values)


def _request(
    symbol: str = "AAA",
    *,
    quantity: int = 600,
    budget: str = "6000",
    reserved: str = "6000",
) -> EntryRequest:
    return EntryRequest(
        symbol=symbol,
        quantity=quantity,
        budget=Decimal(budget),
        reserved_cash=Decimal(reserved),
    )


def _submissions(
    requests: dict[str, EntryRequest],
    limits: dict[str, Decimal],
    *,
    states: dict[str, SecurityState | None] | None = None,
    free_cash: str = "0",
    symbol_values: dict[str, Decimal] | None = None,
    await_rules: bool = False,
    rejected: dict[str, str] | None = None,
    trading: TradingPolicy | None = None,
):
    return prepare_capped_entry_submissions(
        requests,
        trading or _trading(),
        _execution(),
        nav=Decimal("20000"),
        free_cash=Decimal(free_cash),
        symbol_values=symbol_values or {},
        states=states if states is not None else requests_states(requests),
        await_rules=await_rules,
        rejected=rejected,
        buy_limits=limits,
    )


def requests_states(requests: dict[str, EntryRequest]) -> dict[str, SecurityState]:
    return {request.symbol: _state(request.symbol) for request in requests.values()}


def test_capped_submission_reports_six_hundred_shares_and_its_fee_inclusive_freeze():
    request = _request()
    submissions = _submissions({"sig": request}, {"sig": Decimal("9.80")})

    quote = submissions["sig"].quote
    assert submissions["sig"].reason is None
    assert quote is not None
    assert quote.submitted_quantity == 600
    assert quote.unsubmitted_quantity == 0
    assert quote.limit_price == 9.80
    assert quote.reserved_cash == 5885.06
    assert quote.released_cash == 5885.06
    assert quote.reason == "not_matched"


def test_capped_batch_sizes_the_second_order_from_remaining_guaranteed_cash():
    requests = {
        "first": _request("AAA", quantity=600, reserved="6000"),
        "second": _request("BBB", quantity=600, budget="6000", reserved="4000"),
    }
    submissions = _submissions(
        requests,
        {"first": Decimal("9.80"), "second": Decimal("9.80")},
    )

    first, second = (submissions[key].quote for key in ("first", "second"))
    assert first is not None and second is not None
    assert (first.submitted_quantity, first.reserved_cash) == (600, 5885.06)
    assert (second.submitted_quantity, second.reserved_cash) == (400, 3925.04)
    assert first.reserved_cash + second.reserved_cash == pytest.approx(9810.10, abs=1e-9)


def test_second_order_can_use_only_the_prior_unknown_order_budget():
    requests = {
        "first": _request("AAA", quantity=600, reserved="6000"),
        "second": _request("BBB", quantity=700, reserved="4000"),
    }
    submissions = _submissions(
        requests,
        {"first": Decimal("9.80"), "second": Decimal("9.80")},
        states={"BBB": _state("BBB")},
    )

    first, second = submissions["first"], submissions["second"]
    assert first.reason is None
    assert first.quote is not None
    assert (first.quote.submitted_quantity, first.quote.reason) == (0, "missing_bar_or_state")
    assert second.quote is not None
    assert (second.quote.submitted_quantity, second.quote.reserved_cash) == (600, 5885.06)
    assert second.quote.reserved_cash <= 4000 + 6000


def test_awaiting_rules_does_not_commit_cash_for_an_unknown_prior_candidate():
    requests = {
        "first": _request("AAA", quantity=600, reserved="6000"),
        "second": _request("BBB", quantity=700, reserved="4000"),
    }
    submissions = _submissions(
        requests,
        {"first": Decimal("9.80"), "second": Decimal("9.80")},
        states={"BBB": _state("BBB")},
        await_rules=True,
    )

    assert submissions["first"].reason == "awaiting_session_rules"
    assert submissions["first"].quote is None
    assert submissions["second"].reason == "awaiting_prior_entry_rules"
    assert submissions["second"].quote is None


def test_buy_limit_below_session_limit_down_is_a_normal_rejection():
    request = _request()
    submissions = _submissions(
        {"sig": request},
        {"sig": Decimal("9.80")},
        states={"AAA": _state(limit_down=9.90)},
    )

    quote = submissions["sig"].quote
    assert quote is not None
    assert quote.reason == BELOW_SESSION_LIMIT_DOWN
    assert quote.submitted_quantity == 0
    assert quote.reserved_cash == 0


def test_verified_exchange_limit_up_clips_a_higher_strategy_cap():
    submissions = _submissions(
        {"sig": _request()},
        {"sig": Decimal("12.00")},
    )

    quote = submissions["sig"].quote
    assert quote is not None
    assert quote.limit_price == 11.0
    assert quote.submitted_quantity == 500
    assert quote.reserved_cash == 5505.06


@pytest.mark.parametrize(
    ("changes", "reason"),
    [
        ({"available_on": SESSION + timedelta(days=1)}, "state_not_yet_known"),
        ({"board": "SZSE_MAIN"}, "unsupported_or_unverified_board"),
        ({"suspended": True}, "not_tradable"),
        (
            {"limit_rule": "unknown", "limit_up": None, "limit_down": None},
            "unknown_price_limit_rule",
        ),
    ],
)
def test_state_and_rule_rejections_are_preserved(changes: dict, reason: str):
    submissions = _submissions(
        {"sig": _request()},
        {"sig": Decimal("9.80")},
        states={"AAA": _state(**changes)},
    )

    quote = submissions["sig"].quote
    assert quote is not None
    assert quote.reason == reason
    assert quote.submitted_quantity == 0
    assert quote.reserved_cash == 0


def test_rejected_and_full_position_cases_do_not_submit():
    requests = {"sig": _request()}
    rejected = _submissions(
        requests,
        {"sig": Decimal("9.80")},
        rejected={"sig": "repeat_signal_while_open"},
    )
    full = _submissions(
        requests,
        {"sig": Decimal("9.80")},
        symbol_values={"CCC": Decimal("1000"), "DDD": Decimal("1000")},
    )

    assert rejected["sig"].reason == "repeat_signal_while_open"
    assert rejected["sig"].quote is None
    assert full["sig"].reason == "max_positions_pre_auction"
    assert full["sig"].quote is None


def test_every_request_requires_a_positive_buy_limit():
    requests = {"sig": _request()}
    with pytest.raises(ValueError, match="买入上限"):
        _submissions(requests, {})
    with pytest.raises(ValueError, match="买入上限"):
        _submissions(requests, {"sig": Decimal("0")})


def test_sub_cent_strategy_limit_is_not_reported_as_an_order():
    submissions = _submissions(
        {"sig": _request()},
        {"sig": Decimal("9.801")},
    )

    quote = submissions["sig"].quote
    assert quote is not None
    assert quote.reason == "unsupported_limit_price_tick"
    assert quote.submitted_quantity == 0


def test_conditional_order_keeps_legacy_json_and_hash_compatible():
    values = {
        "side": "buy",
        "session": SESSION,
        "trigger": "信号后下一市场交易日开盘限价入场",
        "valid_until": SESSION,
        "minimum_price": 9.0,
        "maximum_price": 11.0,
        "limit_price": 9.8,
        "requested_quantity": 600,
        "planned_quantity": 600,
        "cash_budget": 6000,
        "invalidation": (),
    }
    legacy = ConditionalOrder.model_validate(values)
    payload = json.loads(legacy.model_dump_json())
    assert legacy.strategy_buy_limit is None
    assert "strategy_buy_limit" not in payload

    limited = ConditionalOrder.model_validate({**values, "strategy_buy_limit": 9.8})
    assert json.loads(limited.model_dump_json())["strategy_buy_limit"] == 9.8

    with pytest.raises(ValidationError):
        ConditionalOrder.model_validate({**values, "strategy_buy_limit": 0})
    with pytest.raises(ValidationError, match="买单"):
        ConditionalOrder.model_validate(
            {**values, "side": "sell", "strategy_buy_limit": 9.8}
        )


def _bar(
    symbol: str = "AAA",
    *,
    open_: float = 9.70,
    high: float = 9.90,
    low: float = 9.60,
    close: float | None = 9.80,
    volume: float = 100_000,
) -> DailyBar:
    return DailyBar(
        symbol=symbol,
        date=SESSION,
        available_on=SESSION,
        open=open_,
        high=high,
        low=low,
        close=close,
        volume=volume,
    )


def _snapshot(
    *,
    state: SecurityState | None = None,
    states: tuple[SecurityState, ...] | None = None,
    bars: tuple[DailyBar, ...] = (),
) -> DatasetSnapshot:
    symbols = tuple(dict.fromkeys(bar.symbol for bar in bars)) or ("AAA",)
    rule_set = states if states is not None else (state or _state(),)
    return DatasetSnapshot(
        manifest=DatasetManifest(
            source="controlled-limited-submission",
            source_version="1",
            universe_id="controlled-limited-submission",
            symbols=symbols,
            start=SESSION,
            end=SESSION,
            as_of=SESSION,
            evidence_kind="synthetic",
            universe_complete=True,
            states_complete=True,
            actions_complete=True,
            calendar_complete=True,
        ),
        calendar=(SESSION,),
        bars=bars,
        states=rule_set,
    )


def _terms(
    state: SecurityState,
    *,
    strategy_limit: float = 9.8,
    limit: float = 9.8,
    requested: int = 600,
    planned: int = 600,
    reserved: str = "5885.06",
) -> ConditionalOrder:
    return ConditionalOrder(
        side="buy",
        session=SESSION,
        trigger="信号后下一市场交易日开盘限价入场",
        valid_until=SESSION,
        minimum_price=state.limit_down,
        maximum_price=state.limit_up,
        limit_price=limit,
        strategy_buy_limit=strategy_limit,
        rules_source="controlled-next-session-rules",
        rules=state,
        requested_quantity=requested,
        planned_quantity=planned,
        cash_budget=6000,
        close_reserved_cash=6000,
        submission_reserved_cash=float(reserved),
        invalidation=(),
    )


def _order(terms: ConditionalOrder, symbol: str = "AAA") -> PaperOrder:
    return PaperOrder(
        order_id=f"{SESSION}:buy:{symbol}",
        item_id=f"item-{symbol}",
        symbol=symbol,
        signal_id=f"signal-{symbol}",
        signal_date=SIGNAL,
        strategy_version="flag-v1",
        terms=terms,
        reasons=(),
    )


def _settle(
    order,
    snapshot,
    *,
    execution=None,
    cancellations: set[str] | frozenset[str] = frozenset(),
):
    return settle(
        Decimal("10000"),
        (),
        (order,),
        snapshot,
        SESSION,
        execution or _execution(),
        cancellations=set(cancellations),
        excluded=False,
    )


def test_limited_buy_open_known_ignores_later_range_and_keeps_strategy_limit():
    state = _state()
    execution = _execution(slippage_bps=100)
    matching_cash, submission = prepare_limited_buy(
        state,
        600,
        Decimal("6000"),
        Decimal("9.90"),
        execution,
    )
    realized = _bar(open_=9.8, high=9.8, low=9.8, close=9.8)

    legacy = match_limited_buy(
        submission,
        realized,
        state,
        matching_cash,
        execution,
        used_volume=0,
    )
    open_known = match_limited_buy(
        submission,
        realized,
        state,
        matching_cash,
        execution,
        used_volume=0,
        opening_fill_basis="open_known",
    )

    assert legacy.reason == "slipped_price_outside_observed_range"
    assert legacy.quantity == 0
    assert open_known.status == "filled"
    assert open_known.quantity == 600
    assert open_known.market_price == 9.8
    assert open_known.price == 9.9


def test_paper_open_known_keeps_603277_fill_when_only_later_high_changes():
    symbol = "603277"
    state = _state(symbol, limit_up=17.11, limit_down=14.00)
    terms = _terms(
        state,
        strategy_limit=15.55,
        limit=15.55,
        requested=1400,
        planned=1400,
        reserved="21776.75",
    ).model_copy(
        update={"cash_budget": 21776.75, "close_reserved_cash": 21776.75}
    )
    order = _order(terms, symbol)
    execution = _execution(slippage_bps=10)

    def replay(high: float, opening_fill_basis: str | None):
        snapshot = _snapshot(
            state=state,
            bars=(
                _bar(
                    symbol,
                    open_=15.20,
                    high=high,
                    low=15.00,
                    close=15.10,
                ),
            ),
        )
        kwargs = {} if opening_fill_basis is None else {
            "opening_fill_basis": opening_fill_basis,
        }
        return settle(
            Decimal("110000"),
            (),
            (order,),
            snapshot,
            SESSION,
            execution,
            cancellations=set(),
            excluded=False,
            **kwargs,
        )

    cold_original = replay(15.20, None)
    cold_later_high = replay(15.23, None)
    open_known_original = replay(15.20, "open_known")
    open_known_later_high = replay(15.23, "open_known")

    cold_attempt = cold_original.orders[0].fill
    assert cold_attempt is not None
    assert cold_attempt.reason == "slipped_price_outside_observed_range"
    assert cold_attempt.quantity == 0
    assert cold_later_high.orders[0].fill is not None
    assert cold_later_high.orders[0].fill.quantity == 1400
    for result in (open_known_original, open_known_later_high):
        fill = result.orders[0].fill
        assert fill is not None
        assert fill.quantity == 1400
        assert fill.market_price == 15.2
        assert fill.price == 15.22
        assert fill.gross == 21308.0
        assert fill.commission == 6.39
        assert fill.transfer_fee == 0.21
        assert fill.slippage_cost == 28.0
        assert fill.cash_delta == -21314.60
        assert result.cash == Decimal("88685.40")


def test_paper_matches_capped_buy_at_the_open_and_releases_the_remainder():
    state = _state()
    order = _order(_terms(state))
    result = _settle(order, _snapshot(state=state, bars=(_bar(),)))

    (outcome,) = result.orders
    fill = outcome.fill
    assert fill is not None
    assert outcome.status == "filled"
    assert (fill.submitted_quantity, fill.quantity) == (600, 600)
    assert fill.limit_price == 9.80
    assert fill.price == 9.70
    assert fill.reserved_cash == 5885.06
    assert fill.released_cash == 60.00
    assert result.cash == Decimal("4174.94")
    assert result.lots[0].quantity == 600
    assert uncovered_reason(fill.reason) is False


def test_capped_plan_quote_can_be_settled_by_the_paper_account():
    state = _state()
    request = _request()
    submissions = _submissions(
        {"sig": request},
        {"sig": Decimal("9.80")},
        states={"AAA": state},
    )
    quote = submissions["sig"].quote
    assert quote is not None
    terms = ConditionalOrder(
        side="buy",
        session=SESSION,
        trigger="信号后下一市场交易日开盘限价入场",
        valid_until=SESSION,
        minimum_price=state.limit_down,
        maximum_price=state.limit_up,
        limit_price=quote.limit_price,
        strategy_buy_limit=9.8,
        rules_source="controlled-next-session-rules",
        rules=state,
        requested_quantity=request.quantity,
        planned_quantity=quote.submitted_quantity,
        cash_budget=float(request.budget),
        close_reserved_cash=float(request.reserved_cash),
        submission_reserved_cash=quote.reserved_cash,
        invalidation=(),
    )
    result = _settle(_order(terms), _snapshot(state=state, bars=(_bar(),)))

    (outcome,) = result.orders
    assert outcome.status == "filled"
    assert outcome.fill is not None
    assert outcome.fill.submitted_quantity == quote.submitted_quantity
    assert outcome.fill.limit_price == quote.limit_price
    assert outcome.fill.reserved_cash == quote.reserved_cash
    assert outcome.released_cash == Decimal("60.00")


def test_paper_rejects_an_open_above_the_strategy_cap_and_releases_everything():
    state = _state()
    order = _order(_terms(state))
    result = _settle(
        order,
        _snapshot(state=state, bars=(_bar(open_=9.82, low=9.50, high=10.0, close=9.90),)),
    )

    (outcome,) = result.orders
    assert outcome.status == "unfilled"
    assert outcome.fill is not None
    assert outcome.fill.reason == "open_above_buy_limit"
    assert outcome.fill.quantity == 0
    assert outcome.released_cash == Decimal("5885.06")
    assert "entry_remainder_expired" in outcome.reasons
    assert result.cash == Decimal("10000.00")
    assert result.lots == ()
    assert uncovered_reason(outcome.fill.reason) is False


def test_paper_rejects_a_slipped_open_above_the_strategy_cap():
    state = _state()
    order = _order(_terms(state))
    result = _settle(
        order,
        _snapshot(state=state, bars=(_bar(open_=9.79, low=9.50, high=10.0, close=9.90),)),
        execution=_execution(slippage_bps=20),
    )

    (outcome,) = result.orders
    assert outcome.fill is not None
    assert outcome.fill.reason == "slipped_price_above_buy_limit"
    assert outcome.fill.quantity == 0
    assert outcome.released_cash == Decimal("5885.06")
    assert result.cash == Decimal("10000.00")
    assert uncovered_reason(outcome.fill.reason) is False


def test_paper_limit_up_open_is_not_bought_and_cash_is_released():
    state = _state(limit_up=11.0)
    order = _order(
        _terms(
            state,
            strategy_limit=12.0,
            limit=11.0,
            requested=500,
            planned=500,
            reserved="5505.06",
        )
    )
    result = _settle(
        order,
        _snapshot(
            state=state,
            bars=(_bar(open_=11.0, high=11.0, low=10.5, close=10.8),),
        ),
    )

    (outcome,) = result.orders
    assert outcome.fill is not None
    assert outcome.fill.reason == "open_at_limit_up"
    assert outcome.fill.quantity == 0
    assert outcome.released_cash == Decimal("5505.06")
    assert result.cash == Decimal("10000.00")
    assert result.lots == ()
    assert uncovered_reason(outcome.fill.reason) is False


def test_exchange_limit_up_clips_a_higher_strategy_cap():
    state = _state(limit_up=11.0)
    order = _order(
        _terms(
            state,
            strategy_limit=12.0,
            limit=11.0,
            requested=500,
            planned=500,
            reserved="5505.06",
        )
    )
    result = _settle(
        order,
        _snapshot(
            state=state,
            bars=(_bar(open_=10.0, high=11.0, low=9.90, close=10.50),),
        ),
    )

    (outcome,) = result.orders
    assert outcome.fill is not None
    assert outcome.fill.limit_price == 11.0
    assert outcome.fill.quantity == 500
    assert outcome.fill.price == 10.0
    assert order.terms.strategy_buy_limit == 12.0
    assert order.terms.maximum_price == 11.0


def test_missing_daily_bar_is_kept_as_uncovered_evidence():
    state = _state()
    order = _order(_terms(state))
    result = _settle(order, _snapshot(state=state))

    (outcome,) = result.orders
    assert outcome.fill is not None
    assert outcome.fill.reason == "missing_bar_or_state"
    assert outcome.fill.quantity == 0
    assert outcome.released_cash == Decimal("5885.06")
    assert result.cash == Decimal("10000.00")
    assert uncovered_reason(outcome.fill.reason) is True


def test_paper_suspension_after_submission_is_not_bought():
    frozen = _state()
    actual = frozen.model_copy(update={"suspended": True})
    order = _order(_terms(frozen))
    result = _settle(order, _snapshot(state=actual))

    (outcome,) = result.orders
    assert outcome.fill is not None
    assert outcome.fill.reason == "not_tradable"
    assert outcome.fill.quantity == 0
    assert outcome.released_cash == Decimal("5885.06")
    assert result.cash == Decimal("10000.00")
    assert result.lots == ()
    assert uncovered_reason(outcome.fill.reason) is False


def test_capped_cancellation_releases_the_planned_freeze_without_matching():
    state = _state()
    order = _order(_terms(state))
    result = _settle(
        order,
        _snapshot(state=state, bars=(_bar(),)),
        cancellations={order.order_id},
    )

    (outcome,) = result.orders
    assert outcome.status == "cancelled"
    assert outcome.fill is None
    assert outcome.released_cash == Decimal("5885.06")
    assert result.cash == Decimal("10000.00")
    assert result.lots == ()


@pytest.mark.parametrize(
    ("planned", "reserved"),
    [(500, "5885.06"), (600, "5000")],
)
def test_paper_rejects_a_cap_plan_that_cannot_be_rebuilt(planned: int, reserved: str):
    state = _state()
    order = _order(_terms(state, planned=planned, reserved=reserved))
    with pytest.raises(ReconciliationError):
        _settle(order, _snapshot(state=state, bars=(_bar(),)))


def test_paper_rejects_a_frozen_sub_cent_buy_limit():
    state = _state()
    order = _order(_terms(state, strategy_limit=9.801, limit=9.801, reserved="5885.66"))
    with pytest.raises(ReconciliationError, match="不能按冻结资金与上限复算"):
        _settle(order, _snapshot(state=state, bars=(_bar(),)))


def test_paper_rejects_a_real_state_that_disagrees_with_the_frozen_rules():
    frozen = _state()
    actual = _state(limit_up=10.5)
    order = _order(_terms(frozen))
    with pytest.raises(ReconciliationError, match="实际市场规则"):
        _settle(order, _snapshot(state=actual, bars=(_bar(),)))


def test_multi_order_capped_batch_keeps_rejections_and_fills_separate():
    first_state, second_state = _state("AAA"), _state("BBB")
    first = _order(_terms(first_state), "AAA")
    second = _order(
        _terms(
            second_state,
            requested=700,
            planned=400,
            reserved="3925.04",
        ),
        "BBB",
    )
    snapshot = _snapshot(
        states=(first_state, second_state),
        bars=(
            _bar("AAA", open_=9.90, low=9.50, high=10.0, close=9.80),
            _bar("BBB", open_=9.75, low=9.70, high=9.90, close=9.80),
        ),
    )
    result = settle(
        Decimal("10000"),
        (),
        (first, second),
        snapshot,
        SESSION,
        _execution(),
        cancellations=set(),
        excluded=False,
    )

    rejected, filled = result.orders
    assert rejected.fill is not None and rejected.fill.reason == "open_above_buy_limit"
    assert rejected.released_cash == Decimal("5885.06")
    assert filled.status == "filled"
    assert filled.fill is not None
    assert (filled.fill.quantity, filled.fill.price) == (400, 9.75)
    assert filled.released_cash == Decimal("20.00")
    assert result.cash == Decimal("6094.96")
    assert [(lot.symbol, lot.quantity) for lot in result.lots] == [("BBB", 400)]
    assert all(
        outcome.fill is not None and uncovered_reason(outcome.fill.reason) is False
        for outcome in result.orders
    )


def test_unsubmitted_capped_order_is_checked_at_its_real_cap_not_the_exchange_limit_up():
    state = _state(limit_down=9.90)
    order = _order(
        _terms(state, requested=600, planned=0, reserved="0"),
    )

    assert submission_gaps((order,), (), _execution()) == ()
    assert uncovered_reason(BELOW_SESSION_LIMIT_DOWN) is False
    assert uncovered_reason("open_above_buy_limit") is False
    assert uncovered_reason("slipped_price_above_buy_limit") is False
    assert uncovered_reason("missing_bar_or_state") is True


def test_unsubmitted_legacy_order_keeps_missing_rules_as_a_gap():
    state = _state()
    terms = _terms(state, planned=0, requested=600, reserved="0").model_copy(
        update={"rules": None, "strategy_buy_limit": None}
    )
    order = _order(terms)
    assert submission_gaps((order,), (), _execution()) == ("AAA:buy:missing_submission_rules",)
