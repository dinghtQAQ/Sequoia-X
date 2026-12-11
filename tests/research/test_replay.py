"""合成的可手算成交样例，不代表真实策略收益。"""

from datetime import date

import pytest

from sequoia_x.research.dataset import DailyBar, SecurityState
from sequoia_x.research.replay import ExecutionPolicy, FeeSchedule, quote_open_fill


def policy(**changes):
    values = dict(
        fees=(
            FeeSchedule(
                effective_from=date(2020, 1, 1),
                commission_rate=0.0003,
                min_commission=5,
                stamp_tax_rate=0.001,
                transfer_fee_rate=0.0001,
            ),
        ),
        max_order_quantity=1_000_000,
        slippage_bps=100,
        max_volume_participation=0.01,
        volume_model="daily_volume_upper_bound",
    )
    values.update(changes)
    return ExecutionPolicy(**values)


def bar(on=date(2025, 1, 6), **changes):
    values = dict(
        symbol="600001", date=on, available_on=on, open=10, high=12, low=9, close=11, volume=100000
    )
    values.update(changes)
    return DailyBar(**values)


def state(on=date(2025, 1, 6), **changes):
    values = dict(
        symbol="600001",
        effective_date=on,
        available_on=on,
        listed=True,
        suspended=False,
        is_st=False,
        board="SSE_MAIN",
        lot_size=100,
        limit_rule="bounded",
        limit_up=12,
        limit_down=8,
    )
    values.update(changes)
    return SecurityState(**values)


def test_open_fill_accounts_for_gap_slippage_fees_and_cent_precision():
    bought = quote_open_fill(bar(), state(), "buy", 100, 2000, policy())
    assert bought.status == "filled"
    assert bought.quantity == 100
    assert bought.market_price == 10
    assert bought.price == 10.1
    assert bought.gross == 1010
    assert bought.commission == 5
    assert bought.transfer_fee == 0.1
    assert bought.cash_delta == -1015.1
    assert bought.slippage_cost == 10

    sold = quote_open_fill(
        bar(open=11), state(), "sell", 100, 0, policy(), acquired_on=date(2025, 1, 3)
    )
    assert sold.price == 10.89
    assert sold.cash_delta == 1082.8
    assert sold.stamp_tax == 1.09
    assert sold.transfer_fee == 0.11
    assert bought.cash_delta + sold.cash_delta == pytest.approx(67.7)


@pytest.mark.parametrize(
    ("side", "acquired_on"),
    [
        ("buy", None),
        ("sell", date(2025, 1, 3)),
    ],
)
def test_open_known_fill_ignores_later_high_low_while_default_stays_legacy(
    side, acquired_on,
):
    realized = bar(open=10, high=10, low=10, close=10)
    legacy = quote_open_fill(
        realized,
        state(),
        side,
        100,
        2000,
        policy(),
        acquired_on=acquired_on,
    )
    open_known = quote_open_fill(
        realized,
        state(),
        side,
        100,
        2000,
        policy(),
        acquired_on=acquired_on,
        opening_fill_basis="open_known",
    )

    assert legacy.reason == "slipped_price_outside_observed_range"
    assert legacy.quantity == 0
    assert open_known.status == "filled"
    assert open_known.quantity == 100
    assert open_known.market_price == 10
    assert open_known.price == (10.1 if side == "buy" else 9.9)


def test_open_known_fill_does_not_require_completed_daily_bar_fields():
    realized = bar(open=10, high=None, low=None, close=None)
    legacy = quote_open_fill(realized, state(), "buy", 100, 2000, policy())
    open_known = quote_open_fill(
        realized,
        state(),
        "buy",
        100,
        2000,
        policy(),
        opening_fill_basis="open_known",
    )

    assert legacy.reason == "missing_execution_data"
    assert open_known.status == "filled"
    assert open_known.quantity == 100


def test_open_known_fill_ignores_future_bar_prices_outside_daily_limits():
    realized = bar(open=10, high=100, low=9, close=100)
    numeric_policy = policy(slippage_bps=0)
    legacy = quote_open_fill(realized, state(), "buy", 100, 2000, numeric_policy)
    open_known = quote_open_fill(
        realized,
        state(),
        "buy",
        100,
        2000,
        numeric_policy,
        opening_fill_basis="open_known",
    )

    assert legacy.reason == "raw_prices_outside_verified_price_limits"
    assert open_known.status == "filled"
    assert open_known.quantity == 100


@pytest.mark.parametrize(
    ("side", "realized", "known", "acquired_on", "available_cash", "policy_value", "reason"),
    [
        (
            "buy",
            bar(open=12, high=12, low=12, close=12),
            state(),
            None,
            2000,
            policy(slippage_bps=0),
            "open_at_limit_up",
        ),
        (
            "sell",
            bar(open=8, high=10, low=8, close=9),
            state(),
            date(2025, 1, 3),
            0,
            policy(slippage_bps=0),
            "open_at_limit_down",
        ),
        (
            "buy",
            bar(open=13, high=13, low=13, close=13),
            state(),
            None,
            2000,
            policy(slippage_bps=0),
            "raw_prices_outside_verified_price_limits",
        ),
        (
            "buy",
            bar(volume=0),
            state(),
            None,
            2000,
            policy(slippage_bps=0),
            "invalid_execution_data",
        ),
        (
            "buy",
            bar(open=11.9, high=11.9, low=11.9, close=11.9),
            state(),
            None,
            2000,
            policy(slippage_bps=1000),
            "slipped_price_outside_price_limits",
        ),
        (
            "sell",
            bar(),
            state(),
            None,
            0,
            policy(slippage_bps=0),
            "t_plus_one",
        ),
    ],
)
def test_open_known_fill_keeps_verified_execution_boundaries(
    side,
    realized,
    known,
    acquired_on,
    available_cash,
    policy_value,
    reason,
):
    result = quote_open_fill(
        realized,
        known,
        side,
        100,
        available_cash,
        policy_value,
        acquired_on=acquired_on,
        opening_fill_basis="open_known",
    )

    assert result.status == "unfilled"
    assert result.quantity == 0
    assert result.cash_delta == 0
    assert result.reason == reason


def sample(days, *, bars=None, actions=(), states=None):
    from sequoia_x.research.dataset import DatasetManifest, DatasetSnapshot

    return DatasetSnapshot(
        manifest=DatasetManifest(
            source="hand-worked fixture",
            source_version="v1",
            universe_id="synthetic-single",
            symbols=("600001",),
            start=days[0],
            end=days[-1],
            as_of=days[-1],
            evidence_kind="synthetic",
            universe_complete=True,
            states_complete=True,
            actions_complete=True,
            calendar_complete=True,
        ),
        calendar=tuple(days),
        bars=tuple(bar(day) for day in days) if bars is None else tuple(bars),
        states=tuple(state(day) for day in days) if states is None else tuple(states),
        actions=tuple(actions),
    )


def test_corporate_action_registers_prior_shares_then_pays_after_sale():
    from sequoia_x.research.dataset import CorporateAction
    from sequoia_x.research.replay import apply_corporate_actions

    ex_day, pay_day = date(2025, 1, 7), date(2025, 1, 9)
    snapshot = sample(
        [date(2025, 1, 6), ex_day, date(2025, 1, 8), pay_day],
        actions=[
            CorporateAction(
                symbol="600001",
                ex_date=ex_day,
                available_on=date(2025, 1, 6),
                cash_per_share=1,
                withholding_tax_per_share=0.2,
                share_multiplier=2,
                pay_date=pay_day,
            ),
        ],
    )
    ex_result = apply_corporate_actions(snapshot, "600001", ex_day, 100)
    assert ex_result.quantity == 200
    assert ex_result.distribution_accrual == 100
    assert ex_result.withholding_tax == 20
    assert ex_result.cash_delta == 0
    assert ex_result.receivables[0].amount == 100
    paid = apply_corporate_actions(snapshot, "600001", pay_day, 0, ex_result.receivables)
    assert paid.quantity == 0
    assert paid.cash_delta == 100
    assert paid.distribution_accrual == 0
    assert paid.receivables == ()
    newcomer = apply_corporate_actions(snapshot, "600001", ex_day, 0)
    assert newcomer.quantity == 0
    assert newcomer.receivables == ()


def test_missing_price_keeps_last_market_mark_but_split_without_price_is_unreliable():
    from sequoia_x.research.dataset import CorporateAction
    from sequoia_x.research.replay import mark_position

    first, last = date(2025, 1, 6), date(2025, 1, 7)
    missing_bar = bar(
        last, open=None, high=None, low=None, close=None, volume=None, status="missing"
    )
    snapshot = sample([first, last], bars=[bar(first, close=11), missing_bar])
    mark = mark_position(snapshot, "600001", last, 100)
    assert mark.value == 1100
    assert mark.status == "stale"
    assert mark.as_of == first
    changed = snapshot.model_copy(
        update={
            "actions": (
                CorporateAction(
                    symbol="600001", ex_date=last, available_on=first, share_multiplier=2
                ),
            )
        }
    )
    mark = mark_position(changed, "600001", last, 200)
    assert mark.status == "unreliable"
    assert mark.value is None


def sessions(count):
    from datetime import timedelta

    days = []
    day = date(2025, 1, 2)
    while len(days) < count:
        if day.weekday() < 5:
            days.append(day)
        day += timedelta(days=1)
    return days


def test_ma_replay_matches_restored_daily_strategy_and_future_data_cannot_rewrite():
    import pandas as pd

    from sequoia_x.core.config import Settings
    from sequoia_x.research.replay import replay_ma_signals, signal_frame
    from sequoia_x.strategy.ma_volume import MaVolumeStrategy

    days = sessions(25)
    closes = [10] * 16 + [9] * 5 + [16] + [20] * 3
    bars = [
        bar(
            day,
            open=value,
            high=value + 1,
            low=value - 1,
            close=value,
            volume=300 if index == 21 else 100,
        )
        for index, (day, value) in enumerate(zip(days, closes))
    ]
    snapshot = sample(days, bars=bars)
    signals = replay_ma_signals(snapshot, through=days[21])
    assert [(item.symbol, item.signal_date) for item in signals] == [("600001", days[21])]
    full_signals = replay_ma_signals(snapshot)
    assert [item.signal_id for item in full_signals if item.signal_date <= days[21]] == [
        item.signal_id for item in signals
    ]

    class DailySource:
        def get_local_symbols(self):
            return ["600001"]

        def get_ohlcv(self, symbol):
            return pd.DataFrame(
                [
                    dict(date=day, close=value, volume=(300 if i == 21 else 100))
                    for i, (day, value) in enumerate(zip(days, closes))
                    if day <= cutoff
                ]
            )

    for cutoff in days[:22]:
        restored = MaVolumeStrategy(DailySource(), Settings(bark_key="test", _env_file=None)).run()
        replayed = [
            item.symbol
            for item in replay_ma_signals(snapshot, through=cutoff)
            if item.signal_date == cutoff
        ]
        assert restored == replayed
    assert list(signal_frame(snapshot, "600001", days[0]).columns) == [
        "date",
        "open",
        "high",
        "low",
        "close",
        "volume",
    ]


def frozen_for(snapshot, numeric_policy, protocol_data):
    from datetime import datetime

    from sequoia_x.research.protocol import FrozenProtocol, ResearchProtocol

    values = dict(protocol_data)
    values["data_snapshot_id"] = snapshot.snapshot_id
    values["trading"] = dict(
        values["trading"],
        initial_capital=10000,
        max_position_fraction=1,
        fees=[f"execution_policy:{numeric_policy.policy_id}"],
        entry_order_time="next_session_open_limit",
    )
    return FrozenProtocol(
        protocol_id="test-frozen",
        revision=1,
        parent_id=None,
        frozen_at=datetime.fromisoformat("2024-01-01T00:00:00+00:00"),
        protocol=ResearchProtocol.model_validate(values),
    )


def zero_cost_policy():
    return policy(
        fees=(
            FeeSchedule(
                effective_from=date(2020, 1, 1),
                commission_rate=0,
                min_commission=0,
                stamp_tax_rate=0,
                transfer_fee_rate=0,
            ),
        ),
        slippage_bps=0,
    )


def test_trade_holds_60_market_sessions_and_preserves_unfinished_exposure(protocol_data):
    from sequoia_x.research.replay import Signal, replay_trade

    days = sessions(63)
    bars = [
        bar(day, open=(12 if i >= 61 else 10), high=12, low=9, close=(12 if i >= 61 else 10))
        for i, day in enumerate(days)
    ]
    snapshot = sample(days, bars=bars)
    numeric_policy = zero_cost_policy()
    frozen = frozen_for(snapshot, numeric_policy, protocol_data)
    signal = Signal(symbol="600001", signal_date=days[0])
    unfinished = replay_trade(snapshot, frozen, signal, 100, numeric_policy, through=days[60])
    assert unfinished.entry_date == days[1]
    assert unfinished.status == "open"
    assert unfinished.quantity == 100
    assert unfinished.net_pnl is None
    assert unfinished.daily[-1].market_value == 1000
    assert unfinished.holding_sessions == 60
    closed = replay_trade(snapshot, frozen, signal, 100, numeric_policy)
    assert closed.exit_date == days[61]
    assert closed.status == "closed"
    assert closed.entry_cash == 1000
    assert closed.exit_cash == 1200
    assert closed.net_pnl == 200
    assert closed.daily[-1].nav == 10200
    assert closed.evidence_kind == "synthetic"
    assert closed.quality_status == "data_unqualified"


def test_trade_replay_open_known_applies_to_the_scheduled_exit(protocol_data):
    from sequoia_x.research.replay import Signal, replay_trade

    days = sessions(63)
    bars = [bar(day) for day in days]
    bars[1] = bar(days[1], high=10.2, low=9.8, close=10)
    bars[61] = bar(days[61], open=10, high=10, low=10, close=10)
    snapshot = sample(days, bars=bars)
    numeric_policy = policy()
    frozen = frozen_for(snapshot, numeric_policy, protocol_data)
    signal = Signal(symbol="600001", signal_date=days[0])

    legacy = replay_trade(
        snapshot,
        frozen,
        signal,
        100,
        numeric_policy,
        through=days[61],
    )
    open_known = replay_trade(
        snapshot,
        frozen,
        signal,
        100,
        numeric_policy,
        through=days[61],
        opening_fill_basis="open_known",
    )

    assert legacy.status == "exit_blocked"
    assert legacy.orders[-1].reason == "slipped_price_outside_observed_range"
    assert open_known.status == "closed"
    assert open_known.exit_date == days[61]
    assert open_known.fills[-1].reason == "daily_volume_is_simulation_upper_bound"


@pytest.mark.parametrize(
    ("change_bar", "change_state", "side", "acquired", "reason"),
    [
        ({}, {}, "sell", date(2025, 1, 6), "t_plus_one"),
        ({"open": 12}, {}, "buy", None, "open_at_limit_up"),
        ({"open": 8, "low": 8}, {}, "sell", date(2025, 1, 3), "open_at_limit_down"),
        ({"price_basis": "back_adjusted"}, {}, "buy", None, "execution_requires_raw_price"),
        ({}, {"limit_rule": "unknown"}, "buy", None, "unknown_price_limit_rule"),
        (
            {"available_on": date(2025, 1, 7)},
            {},
            "buy",
            None,
            "execution_bar_not_available_on_session",
        ),
    ],
)
def test_illegal_or_unverifiable_open_orders_never_create_a_fill(
    change_bar,
    change_state,
    side,
    acquired,
    reason,
):
    result = quote_open_fill(
        bar(**change_bar),
        state(**change_state),
        side,
        100,
        2000,
        zero_cost_policy(),
        acquired_on=acquired,
    )
    assert result.quantity == 0
    assert result.cash_delta == 0
    assert result.reason == reason


def test_daily_volume_is_only_a_cap_and_fees_cannot_overdraw_cash():
    numeric_policy = zero_cost_policy()
    partial = quote_open_fill(bar(volume=15000), state(), "buy", 300, 10000, numeric_policy)
    assert partial.status == "partial"
    assert partial.quantity == 100
    assert partial.cash_delta == -1000
    unavailable = quote_open_fill(bar(), state(), "buy", 100, 999.99, numeric_policy)
    assert unavailable.quantity == 0
    minimum = quote_open_fill(bar(), state(), "buy", 100, 1004.99, policy(slippage_bps=0))
    assert minimum.quantity == 0
    used = quote_open_fill(
        bar(volume=15000), state(), "buy", 100, 10000, numeric_policy, used_volume=100
    )
    assert used.quantity == 0


def test_fee_schedule_changes_on_the_historical_effective_date():
    old, new = date(2025, 1, 6), date(2025, 1, 7)
    numeric_policy = zero_cost_policy().model_copy(
        update={
            "fees": (
                FeeSchedule(
                    effective_from=old,
                    commission_rate=0,
                    min_commission=0,
                    stamp_tax_rate=0.001,
                    transfer_fee_rate=0,
                ),
                FeeSchedule(
                    effective_from=new,
                    commission_rate=0,
                    min_commission=0,
                    stamp_tax_rate=0.0005,
                    transfer_fee_rate=0,
                ),
            )
        }
    )
    first = quote_open_fill(
        bar(old), state(old), "sell", 100, 0, numeric_policy, acquired_on=date(2025, 1, 3)
    )
    second = quote_open_fill(bar(new), state(new), "sell", 100, 0, numeric_policy, acquired_on=old)
    assert first.stamp_tax == 1
    assert second.stamp_tax == 0.5
    assert second.cash_delta == 999.5
    early = quote_open_fill(
        bar(date(2025, 1, 3)), state(date(2025, 1, 3)), "buy", 100, 2000, numeric_policy
    )
    assert early.reason == "missing_fee_schedule"


def test_full_replay_reconciles_split_net_dividend_tax_and_later_payment(protocol_data):
    from sequoia_x.research.dataset import CorporateAction
    from sequoia_x.research.replay import Signal, replay_trade

    days = sessions(65)
    ex_date, pay_date = days[30], days[62]
    bars = [
        bar(day, open=(4.4 if i >= 30 else 10), high=12, low=4, close=(4.4 if i >= 30 else 10))
        for i, day in enumerate(days)
    ]
    snapshot = sample(
        days,
        bars=bars,
        states=[state(day, limit_down=3) for day in days],
        actions=[
            CorporateAction(
                symbol="600001",
                ex_date=ex_date,
                available_on=days[25],
                cash_per_share=1,
                withholding_tax_per_share=0.2,
                share_multiplier=2,
                pay_date=pay_date,
            ),
        ],
    )
    numeric_policy = zero_cost_policy()
    result = replay_trade(
        snapshot,
        frozen_for(snapshot, numeric_policy, protocol_data),
        Signal(symbol="600001", signal_date=days[0]),
        100,
        numeric_policy,
    )
    assert result.status == "closed"
    assert result.entry_cash == 1000
    assert result.exit_cash == 880
    assert result.distributions_accrued == 100
    assert result.distributions_paid == 100
    assert result.withholding_tax == 20
    assert result.total_costs == 20
    assert result.net_pnl == -20
    assert result.daily[30].quantity == 200
    assert result.daily[30].market_value == 880
    assert result.daily[30].receivables_value == 100
    assert result.daily[30].nav == 9980
    assert result.daily[61].cash == 9880
    assert result.daily[61].receivables_value == 100
    assert result.daily[62].cash == 9980
    assert result.daily[62].receivables_value == 0


def test_incomplete_action_coverage_blocks_trusted_complete_trade_pnl(protocol_data):
    from sequoia_x.research.replay import Signal, replay_trade

    days = sessions(63)
    snapshot = sample(days)
    snapshot = snapshot.model_copy(
        update={
            "manifest": snapshot.manifest.model_copy(
                update={"actions_complete": False},
            )
        }
    )
    numeric_policy = zero_cost_policy()
    result = replay_trade(
        snapshot,
        frozen_for(snapshot, numeric_policy, protocol_data),
        Signal(symbol="600001", signal_date=days[0]),
        100,
        numeric_policy,
    )
    assert result.status == "closed"
    assert result.net_pnl is None
    assert any("公司行动" in reason for reason in result.quality_reasons)


def test_suspension_counts_toward_60_sessions_and_limit_down_defers_exit(protocol_data):
    from sequoia_x.research.replay import Signal, replay_trade

    days = sessions(64)
    bars = [bar(day) for day in days]
    states = [state(day) for day in days]
    bars[10] = bar(
        days[10], open=None, high=None, low=None, close=None, volume=0, status="suspended"
    )
    states[10] = state(days[10], suspended=True)
    bars[61] = bar(days[61], open=8, high=8, low=8, close=8)
    snapshot = sample(days, bars=bars, states=states)
    numeric_policy = zero_cost_policy()
    frozen = frozen_for(snapshot, numeric_policy, protocol_data)
    signal = Signal(symbol="600001", signal_date=days[0])
    blocked = replay_trade(snapshot, frozen, signal, 100, numeric_policy, through=days[61])
    assert blocked.status == "exit_blocked"
    assert blocked.quantity == 100
    assert blocked.daily[-1].market_value == 800
    assert blocked.net_pnl is None
    assert blocked.orders[-1].session == days[61]
    assert blocked.orders[-1].reason == "open_at_limit_down"
    completed = replay_trade(snapshot, frozen, signal, 100, numeric_policy)
    assert completed.exit_date == days[62]
    assert completed.net_pnl == 0


def test_entry_day_order_expires_and_replay_never_postpones_a_failed_buy(protocol_data):
    from sequoia_x.research.replay import Signal, replay_trade

    days = sessions(64)
    bars = [bar(day) for day in days]
    bars[1] = bar(days[1], open=12, high=12, low=12, close=12)
    snapshot = sample(days, bars=bars)
    numeric_policy = zero_cost_policy()
    result = replay_trade(
        snapshot,
        frozen_for(snapshot, numeric_policy, protocol_data),
        Signal(symbol="600001", signal_date=days[0]),
        100,
        numeric_policy,
    )
    assert result.status == "not_entered"
    assert result.fills == ()
    assert [order.status for order in result.orders] == ["unfilled", "expired"]
    assert result.daily[-1].cash == 10000


def test_explicit_entry_cancellation_is_auditable_without_a_fill(protocol_data):
    from sequoia_x.research.replay import Signal, replay_trade

    days = sessions(3)
    snapshot = sample(days)
    numeric_policy = zero_cost_policy()
    result = replay_trade(
        snapshot,
        frozen_for(snapshot, numeric_policy, protocol_data),
        Signal(symbol="600001", signal_date=days[0]),
        100,
        numeric_policy,
        cancel_entry_on=days[1],
    )
    assert result.status == "not_entered"
    assert result.fills == ()
    assert [(item.status, item.reason) for item in result.orders] == [
        ("cancelled", "explicit_entry_cancellation"),
    ]
    assert result.daily[-1].nav == 10000


def test_replay_rejects_unbound_numeric_costs_and_contradictory_order_time(protocol_data):
    from sequoia_x.research.replay import Signal, replay_trade

    days = sessions(3)
    snapshot = sample(days)
    numeric_policy = zero_cost_policy()
    frozen = frozen_for(snapshot, numeric_policy, protocol_data)
    changed = numeric_policy.model_copy(update={"slippage_bps": 10})
    with pytest.raises(ValueError, match="指纹"):
        replay_trade(snapshot, frozen, Signal(symbol="600001", signal_date=days[0]), 100, changed)
    contradictory = frozen.model_copy(
        update={
            "protocol": frozen.protocol.model_copy(
                update={
                    "trading": frozen.protocol.trading.model_copy(
                        update={"entry_order_time": "same_day_close"}
                    ),
                }
            )
        }
    )
    with pytest.raises(ValueError, match="订单时点"):
        replay_trade(
            snapshot,
            contradictory,
            Signal(symbol="600001", signal_date=days[0]),
            100,
            numeric_policy,
        )


def test_warmup_prices_are_available_but_warmup_signals_are_not_research_trades():
    from sequoia_x.research.replay import replay_ma_signals, signal_frame

    days = sessions(25)
    closes = [10] * 16 + [9] * 5 + [16] + [20] * 3
    snapshot = sample(
        days,
        bars=[
            bar(
                day,
                open=value,
                high=value + 1,
                low=value - 1,
                close=value,
                volume=300 if i == 21 else 100,
            )
            for i, (day, value) in enumerate(zip(days, closes))
        ],
    )
    snapshot = snapshot.model_copy(
        update={
            "manifest": snapshot.manifest.model_copy(
                update={
                    "start": days[22],
                }
            )
        }
    )
    assert len(signal_frame(snapshot, "600001", days[22])) == 23
    assert replay_ma_signals(snapshot) == ()


def test_suspended_quote_is_not_a_new_market_price_after_a_share_action():
    from sequoia_x.research.dataset import CorporateAction
    from sequoia_x.research.replay import mark_position

    first, ex_day = date(2025, 1, 6), date(2025, 1, 7)
    snapshot = sample(
        [first, ex_day],
        bars=[
            bar(first, close=10),
            bar(ex_day, open=None, high=None, low=None, close=10, volume=0, status="suspended"),
        ],
        states=[state(first), state(ex_day, suspended=True)],
    )
    unchanged = mark_position(snapshot, "600001", ex_day, 100)
    assert unchanged.status == "stale"
    assert unchanged.as_of == first
    assert unchanged.value == 1000
    changed = snapshot.model_copy(
        update={
            "actions": (
                CorporateAction(
                    symbol="600001", ex_date=ex_day, available_on=first, share_multiplier=2
                ),
            )
        }
    )
    split_mark = mark_position(changed, "600001", ex_day, 200)
    assert split_mark.status == "unreliable"
    assert split_mark.value is None


def test_open_limit_model_refuses_unimplemented_risk_warning_restrictions():
    result = quote_open_fill(bar(), state(is_st=True), "buy", 100, 2000, zero_cost_policy())
    assert result.status == "unfilled"
    assert result.quantity == 0
    assert result.reason == "risk_warning_rules_not_supported"


def test_limit_order_submission_reserves_at_pre_known_limit_and_separates_unsubmitted():
    numeric_policy = zero_cost_policy()
    result = quote_open_fill(bar(open=10), state(limit_up=12), "buy", 600, 6000, numeric_policy)
    assert result.limit_price == 12
    assert result.requested_quantity == 600
    assert result.submitted_quantity == 500
    assert result.unsubmitted_quantity == 100
    assert result.quantity == 500
    assert result.status == "filled"
    assert result.reserved_cash == 6000
    assert result.cash_delta == -5000
    assert result.released_cash == 1000
    capped = quote_open_fill(bar(), state(), "buy", 1_000_100, 20_000_000, numeric_policy)
    assert capped.quantity == 0
    assert capped.submitted_quantity == 0
    assert capped.reason == "order_exceeds_verified_quantity_limit"


def test_limit_order_at_open_limit_is_submitted_then_expires_without_fill():
    result = quote_open_fill(bar(open=12), state(), "buy", 100, 2000, zero_cost_policy())
    assert result.submitted_quantity == 100
    assert result.quantity == 0
    assert result.reserved_cash == 1200
    assert result.released_cash == 1200
    assert result.reason == "open_at_limit_up"


def test_funding_policy_forbids_pre_spending_auction_proceeds_and_unscheduled_dividends():
    numeric_policy = zero_cost_policy()
    assert numeric_policy.sale_proceeds == "available_after_opening_auction"
    assert numeric_policy.dividend_proceeds == "available_at_session_end"
    assert numeric_policy.algorithm_version == "daily-open-limit-v1"
    assert numeric_policy.order_type == "limit_at_verified_session_bounds"


def test_single_trade_ledger_keeps_unsubmitted_cash_shortfall_distinct(protocol_data):
    from sequoia_x.research.replay import Signal, replay_trade

    days = sessions(3)
    snapshot = sample(days)
    numeric_policy = zero_cost_policy()
    frozen = frozen_for(snapshot, numeric_policy, protocol_data)
    frozen = frozen.model_copy(
        update={
            "protocol": frozen.protocol.model_copy(
                update={
                    "trading": frozen.protocol.trading.model_copy(
                        update={"max_position_fraction": 0.6}
                    ),
                }
            )
        }
    )
    result = replay_trade(
        snapshot, frozen, Signal(symbol="600001", signal_date=days[0]), 600, numeric_policy
    )
    assert result.quantity == 500
    assert len(result.orders) == 1
    order = result.orders[0]
    assert order.requested_quantity == 600
    assert order.quantity == 500
    assert order.unsubmitted_quantity == 100
    assert order.filled_quantity == 500
    assert order.status == "filled"
    assert order.limit_price == 12
    assert order.reserved_cash == 6000
    assert order.released_cash == 1000
    assert result.daily[-1].cash == 5000


@pytest.mark.parametrize(
    "changes, reason",
    [
        ({"board": "main"}, "unsupported_or_unverified_board"),
        ({"board": "STAR"}, "unsupported_or_unverified_board"),
        (
            {"limit_rule": "unbounded", "limit_up": None, "limit_down": None},
            "unsupported_unbounded_price_limit",
        ),
        ({"lot_size": 200}, "unsupported_quantity_unit"),
    ],
)
def test_limit_model_does_not_generalize_to_unverified_markets(changes, reason):
    result = quote_open_fill(bar(), state(**changes), "buy", 100, 2000, zero_cost_policy())
    assert result.quantity == 0
    assert result.submitted_quantity == 0
    assert result.reason == reason


def test_raw_prices_outside_verified_daily_limits_cannot_create_fills_or_nav():
    from sequoia_x.research.replay import mark_position

    on = date(2025, 1, 6)
    bad = bar(on, open=10, high=100, low=9, close=100)
    known = state(on, limit_down=9, limit_up=11)
    attempt = quote_open_fill(bad, known, "buy", 100, 2000, zero_cost_policy())
    assert attempt.submitted_quantity == 100
    assert attempt.quantity == 0
    assert attempt.reason == "raw_prices_outside_verified_price_limits"
    snapshot = sample([on], bars=[bad], states=[known])
    mark = mark_position(snapshot, "600001", on, 100)
    assert mark.status == "unreliable"
    assert mark.value is None
    assert mark.reason == "market_close_outside_verified_price_limits"


def test_future_matching_data_cannot_change_pre_registered_submission_or_reservation():
    numeric_policy = zero_cost_policy()
    inputs = [
        bar(open=10),
        bar(open=12),
        bar(volume=0),
        bar(open=100, high=100, low=100, close=100),
        None,
    ]
    for realized_bar in inputs:
        attempt = quote_open_fill(realized_bar, state(), "buy", 600, 6000, numeric_policy)
        assert attempt.limit_price == 12
        assert attempt.submitted_quantity == 500
        assert attempt.unsubmitted_quantity == 100
        assert attempt.reserved_cash == 6000
    assert quote_open_fill(inputs[0], state(), "buy", 600, 6000, numeric_policy).quantity == 500
    for realized_bar in inputs[1:]:
        assert (
            quote_open_fill(realized_bar, state(), "buy", 600, 6000, numeric_policy).quantity == 0
        )


def test_dividend_paid_at_day_end_cannot_fund_that_opening_exit_fee(protocol_data):
    from sequoia_x.research.dataset import CorporateAction
    from sequoia_x.research.replay import Signal, replay_trade

    days = sessions(64)
    snapshot = sample(
        days,
        actions=[
            CorporateAction(
                symbol="600001",
                ex_date=days[30],
                available_on=days[29],
                cash_per_share=1,
                pay_date=days[61],
            ),
        ],
    )
    numeric_policy = zero_cost_policy().model_copy(
        update={
            "fees": (
                FeeSchedule(
                    effective_from=days[0],
                    commission_rate=0,
                    min_commission=0,
                    stamp_tax_rate=0,
                    transfer_fee_rate=0,
                ),
                FeeSchedule(
                    effective_from=days[61],
                    commission_rate=0,
                    min_commission=10001,
                    stamp_tax_rate=0,
                    transfer_fee_rate=0,
                ),
            )
        }
    )
    frozen = frozen_for(snapshot, numeric_policy, protocol_data)
    signal = Signal(symbol="600001", signal_date=days[0])
    blocked = replay_trade(snapshot, frozen, signal, 100, numeric_policy, through=days[61])
    assert blocked.status == "exit_blocked"
    assert blocked.exit_date is None
    assert blocked.orders[-1].reason == "insufficient_cash_for_execution_costs"
    assert blocked.daily[-1].cash == 9100
    assert blocked.quantity == 100
    completed = replay_trade(snapshot, frozen, signal, 100, numeric_policy)
    assert completed.exit_date == days[62]
    assert completed.daily[-1].cash == 99


@pytest.mark.parametrize("limit_up,limit_down", [(10.5, 9.5), (11, 9)])
def test_existing_sse_position_can_sell_after_becoming_risk_warning(limit_up, limit_down):
    on = date(2026, 7, 10)
    result = quote_open_fill(
        bar(on, open=10, high=10.5, low=9.5, close=10),
        state(on, is_st=True, limit_up=limit_up, limit_down=limit_down),
        "sell", 100, 0, policy(), acquired_on=date(2026, 4, 13),
    )

    assert result.status == "filled"
    assert result.submitted_quantity == result.quantity == 100
    assert result.market_price == 10
    assert result.price == 9.9
    assert result.limit_price == limit_down
    assert result.gross == 990
    assert result.commission == 5
    assert result.stamp_tax == 0.99
    assert result.transfer_fee == 0.1
    assert result.slippage_cost == 10
    assert result.cash_delta == 983.91


@pytest.mark.parametrize(
    "bar_change,state_change,acquired,reason",
    [
        ({}, {}, None, "t_plus_one"),
        ({}, {}, date(2026, 7, 10), "t_plus_one"),
        ({"open": 9.5, "high": 9.5, "low": 9.5, "close": 9.5}, {},
         date(2026, 4, 13), "open_at_limit_down"),
        ({"volume": 0}, {}, date(2026, 4, 13), "invalid_execution_data"),
        ({}, {"board": "STAR"}, date(2026, 4, 13), "unsupported_or_unverified_board"),
        ({}, {"lot_size": 200}, date(2026, 4, 13), "unsupported_quantity_unit"),
        ({}, {"limit_rule": "unknown"}, date(2026, 4, 13), "unknown_price_limit_rule"),
        ({}, {"limit_down": None}, date(2026, 4, 13), "missing_price_limits"),
        ({}, {"available_on": date(2026, 7, 13)},
         date(2026, 4, 13), "state_not_yet_known"),
        ({}, {"limit_rule": "unbounded", "limit_up": None, "limit_down": None},
         date(2026, 4, 13), "unsupported_unbounded_price_limit"),
        ({"price_basis": "back_adjusted"}, {},
         date(2026, 4, 13), "execution_requires_raw_price"),
        ({"available_on": date(2026, 7, 13)}, {},
         date(2026, 4, 13), "execution_bar_not_available_on_session"),
        ({"high": 11}, {}, date(2026, 4, 13), "raw_prices_outside_verified_price_limits"),
        ({"status": "suspended"}, {"suspended": True}, date(2026, 4, 13), "not_tradable"),
        ({"open": 9.6, "high": 9.6, "low": 9.6, "close": 9.6}, {},
         date(2026, 4, 13), "slipped_price_outside_observed_range"),
    ],
)
def test_risk_warning_exit_keeps_normal_execution_restrictions(
    bar_change, state_change, acquired, reason,
):
    on = date(2026, 7, 10)
    values = dict(open=10, high=10.5, low=9.5, close=10)
    values.update(bar_change)
    known = dict(is_st=True, limit_up=10.5, limit_down=9.5)
    known.update(state_change)
    result = quote_open_fill(
        bar(on, **values), state(on, **known), "sell", 100, 2000, policy(),
        acquired_on=acquired,
    )
    assert result.status == "unfilled"
    assert result.quantity == 0
    assert result.cash_delta == 0
    assert result.reason == reason


@pytest.mark.parametrize("scenario,reason", [
    ("missing_bar", "missing_bar_or_state"),
    ("missing_state", "missing_bar_or_state"),
    ("missing_fee", "missing_fee_schedule"),
    ("exhausted_capacity", "insufficient_capacity_or_lot"),
    ("cash_for_fee", "insufficient_cash_for_execution_costs"),
])
def test_risk_warning_exit_keeps_source_capacity_and_fee_requirements(scenario, reason):
    on = date(2026, 7, 10)
    market = None if scenario == "missing_bar" else bar(
        on, open=10, high=10.5, low=9.5, close=10,
    )
    known = None if scenario == "missing_state" else state(
        on, is_st=True, limit_up=10.5, limit_down=9.5,
    )
    execution = policy()
    if scenario == "missing_fee":
        execution = policy(fees=(FeeSchedule(
            effective_from=date(2027, 1, 1), commission_rate=0.0003, min_commission=5,
            stamp_tax_rate=0.001, transfer_fee_rate=0.0001,
        ),))
    elif scenario == "cash_for_fee":
        execution = policy(fees=(FeeSchedule(
            effective_from=date(2020, 1, 1), commission_rate=0, min_commission=2000,
            stamp_tax_rate=0, transfer_fee_rate=0,
        ),))
    result = quote_open_fill(
        market, known, "sell", 100, 0, execution, acquired_on=date(2026, 4, 13),
        used_volume=1000 if scenario == "exhausted_capacity" else 0,
    )
    assert result.status == "unfilled"
    assert result.quantity == 0
    assert result.cash_delta == 0
    assert result.reason == reason
