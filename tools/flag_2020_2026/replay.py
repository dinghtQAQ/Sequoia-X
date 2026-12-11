"""One continuous replay with final production FLAG targets and a read-only market source."""

import argparse
import csv
import json
import os
import subprocess
from bisect import bisect_right
from collections import Counter, defaultdict
from datetime import UTC, date, datetime
from decimal import Decimal
from hashlib import sha256
from pathlib import Path
from statistics import mean, median

import market_input
from market_input import OUT, RANK, MarketInput, log, write_json

from sequoia_x.planning.exit_targets import adjust_flag_exit_target, compute_flag_exit_target
from sequoia_x.planning.operator_selection import FLAG_REBOUND_CLOSE_V2
from sequoia_x.research import exit_target_portfolio as target_portfolio
from sequoia_x.research.entry_portfolio import _LimitedEntryRuleAccount
from sequoia_x.research.entry_rules import EntryRule
from sequoia_x.research.exit_target_portfolio import (
    OpeningFillBasis,
    TargetActionAdjustment,
    TargetEvent,
    _TargetAccount,
)
from sequoia_x.research.exit_targets import (
    TargetComputation,
    TargetMethod,
    adjusted_entry_price,
)
from sequoia_x.research.portfolio import PortfolioPolicy
from sequoia_x.research.protocol import DateWindow, FrozenProtocol, ResearchProtocol
from sequoia_x.research.replay import Signal

REFERENCE = FLAG_REBOUND_CLOSE_V2
RULE = REFERENCE.sell_rule
assert RULE.rule_id == "resistance_60_75_95"
METHOD = TargetMethod(
    id=RULE.rule_id,
    kind=RULE.kind,
    window=RULE.lookback_sessions,
    lower_quantile=RULE.lower_quantile,
    upper_quantile=RULE.upper_quantile,
    lower_floor=RULE.lower_floor,
    upper_floor=RULE.upper_floor,
)
EXECUTION = REFERENCE.execution.model_copy(
    update={
        "fees": tuple(
            fee.model_copy(update={"effective_from": date(2020, 1, 1)})
            for fee in REFERENCE.execution.fees
        )
    }
)
CALENDAR_START = date(2020, 1, 1)


class EntryInit(_LimitedEntryRuleAccount):
    def __init__(self, *args, **kwargs):
        super().__init__(
            *args,
            **kwargs,
            entry_rule=getattr(self, "entry_rule", REFERENCE.entry_rule),
        )

    def _prepare_opening_buys(self, session, opening_cash, known_nav):
        ex_symbols = {
            a.symbol
            for a in self.snapshot.actions
            if a.ex_date == session and a.available_on < session
        }
        for position, order in enumerate(self.orders):
            if order.side == "buy" and order.status == "pending" and order.scheduled_for == session:
                if order.symbol in ex_symbols:
                    self.orders[position] = order.model_copy(
                        update={
                            "status": "rejected",
                            "reason": "entry_session_ex_date",
                            "frozen_cash": 0,
                            "limit_price": None,
                            "unsubmitted_quantity": order.requested_quantity,
                        }
                    )
        return super()._prepare_opening_buys(session, opening_cash, known_nav)


def production_quote(
    bar,
    state,
    quantity,
    target,
    execution,
    *,
    acquired_on,
    used_volume,
    fee_cash,
    opening_fill_basis="daily_range",
):
    fill = target_portfolio._quote_day_target_sell(
        bar,
        state,
        quantity,
        target,
        execution,
        acquired_on=acquired_on,
        used_volume=used_volume,
        fee_cash=Decimal(str(fee_cash)),
        opening_fill_basis=opening_fill_basis,
    )
    return fill.model_copy(update={"session": state.effective_date, "symbol": state.symbol})


class FinalFlagAccount(_TargetAccount, EntryInit):
    """Keep the audited historical order loop, using the final production target functions."""

    def __init__(
        self,
        *args,
        entry_rule=None,
        target_matching="open_only",
        day30_reduce=False,
        method=METHOD,
        lower_floor=None,
        upper_floor=None,
        lower_target_scale=None,
        opening_fill_basis: OpeningFillBasis = "daily_range",
    ):
        self.exact_targets = {}
        self.target_initial = {}
        self.entry_rule = entry_rule or REFERENCE.entry_rule
        self.method = method
        self.lower_floor = lower_floor or Decimal(str(method.lower_floor))
        self.upper_floor = upper_floor or Decimal(str(method.upper_floor))
        self.lower_target_scale = lower_target_scale or Decimal("1")
        self.opening_fill_basis = opening_fill_basis
        super().__init__(
            *args,
            method=method,
            target_matching=target_matching,
            day30_reduce=day30_reduce,
            opening_fill_basis=opening_fill_basis,
        )

    def _init_targets(self, lot, session):
        signal_id = lot.signal.signal_id
        if signal_id in self.targets:
            return
        fill = self.entry_fills[signal_id]
        target = compute_flag_exit_target(
            self.snapshot,
            symbol=lot.signal.symbol,
            acquired_on=lot.entry_date,
            entry_price=fill.price,
            quantity=lot.entry_quantity,
            lot_size=100,
            lower_floor=self.lower_floor,
            upper_floor=self.upper_floor,
            lower_target_scale=self.lower_target_scale,
        )
        self.exact_targets[signal_id] = target
        self.target_initial[signal_id] = target
        computation = TargetComputation(
            method_id=self.method.id,
            kind=self.method.kind,
            status="fallback" if target.reason else "available",
            reason=target.reason,
            entry_price=fill.price,
            lower_price=target.lower_price,
            upper_price=target.upper_price,
            window_sessions=self.method.window if not target.reason else 0,
            observations=self.method.window if not target.reason else 0,
        )
        original = target_portfolio.compute_target_range
        target_portfolio.compute_target_range = lambda *args: computation
        try:
            super()._init_targets(lot, session)
        finally:
            target_portfolio.compute_target_range = original
        state = self.targets[signal_id]
        assert (state.lower_initial_quantity, state.upper_initial_quantity) == (
            target.lower_quantity,
            target.upper_quantity,
        )

    def _adjust_target_for_actions(self, state, session, old_lot_quantity, old_lower, old_upper):
        if state.fallback:
            return super()._adjust_target_for_actions(
                state,
                session,
                old_lot_quantity,
                old_lower,
                old_upper,
            )
        if state.target_orders_expired or not state.lot.quantity:
            return
        signal_id = state.lot.signal.signal_id
        symbol = state.lot.signal.symbol
        old = self.exact_targets[signal_id]
        actions = tuple(
            a for a in self.snapshot.actions if a.symbol == symbol and a.ex_date == session
        )
        if not actions and (symbol, session) not in {("603826", date(2026, 7, 14))}:
            if state.lot.quantity != old_lot_quantity:
                self._cancel_targets(state, session, "unexplained_quantity_change")
            return
        adjusted = adjust_flag_exit_target(
            self.snapshot,
            symbol=symbol,
            session=session,
            target=old,
            lower_remaining_quantity=old_lower,
            upper_remaining_quantity=old_upper,
            quantity=state.lot.quantity,
            lot_size=100,
        )
        if adjusted.reason:
            self._cancel_targets(state, session, adjusted.reason)
            return
        self.exact_targets[signal_id] = adjusted
        state.reference_price = adjusted.exact_reference_price or Decimal(
            str(adjusted.reference_price)
        )
        state.lower_price = Decimal(str(adjusted.lower_price))
        state.upper_price = Decimal(str(adjusted.upper_price))
        state.lower_remaining_quantity, state.upper_remaining_quantity = (
            adjusted.lower_quantity,
            adjusted.upper_quantity,
        )
        state.action_adjustments.append(
            TargetActionAdjustment(
                session=session,
                action_ids=tuple(sorted(a.action_id for a in actions)),
                cash_per_share=sum(a.cash_per_share for a in actions),
                share_multiplier=next(
                    (a.share_multiplier for a in actions if a.share_multiplier != 1), 1
                ),
                old_lower_price=old.lower_price,
                old_upper_price=old.upper_price,
                new_lower_price=adjusted.lower_price,
                new_upper_price=adjusted.upper_price,
                lower_quantity=adjusted.lower_quantity,
                upper_quantity=adjusted.upper_quantity,
            )
        )
        for tier, price, quantity in (
            ("lower", adjusted.lower_price, adjusted.lower_quantity),
            ("upper", adjusted.upper_price, adjusted.upper_quantity),
        ):
            order = self._target_order(signal_id, tier)
            if order is not None and order.status not in {"filled", "expired"}:
                index = self.orders.index(order)
                self.orders[index] = order.model_copy(
                    update={
                        "requested_quantity": order.filled_quantity + quantity,
                        "limit_price": price,
                        "reason": "corporate_action_adjusted",
                    }
                )
        self.target_events.append(
            TargetEvent(
                event="action_adjusted_targets",
                trade_id=state.lot.trade_id,
                signal_id=signal_id,
                symbol=symbol,
                session=session,
                target_price=adjusted.lower_price,
                quantity=state.lot.quantity,
            )
        )

    def run(self):
        original = target_portfolio.match_target_sell
        target_portfolio.match_target_sell = production_quote
        try:
            return super().run()
        finally:
            target_portfolio.match_target_sell = original


def make_protocol(
    snapshot,
    selection,
    *,
    entry_rule=None,
    strategy_version=None,
    comparison_version="none-descriptive-replay",
    study_id="flag-2020-2026-actual-market",
):
    entry_rule = entry_rule or REFERENCE.entry_rule
    trading = REFERENCE.trading.model_copy(
        update={
            "entry_order_time": entry_rule.entry_order_time,
            "fees": (f"execution_policy:{EXECUTION.policy_id}",),
            "slippage": f"execution_policy:{EXECUTION.policy_id}",
            "capacity": f"selection_policy:{selection.policy_id}",
        }
    )
    protocol = ResearchProtocol(
        study_id=study_id,
        hypothesis="Descriptive historical replay of operator-selected FLAG with Issue #17 ranking",
        strategy_version=strategy_version or f"{REFERENCE.strategy_version}+{RANK}",
        comparison_version=comparison_version,
        universe=snapshot.manifest.universe_id,
        data_snapshot_id=snapshot.snapshot_id,
        data_cutoff=snapshot.manifest.end,
        train=DateWindow(start=date(2020, 1, 1), end=date(2021, 12, 31)),
        validation=DateWindow(start=date(2022, 1, 1), end=date(2023, 12, 31)),
        final_test=DateWindow(start=date(2024, 1, 1), end=snapshot.manifest.end),
        final_test_status="used_for_selection",
        benchmark="none",
        trading=trading,
    )
    return FrozenProtocol(
        protocol_id=sha256(protocol.model_dump_json().encode()).hexdigest(),
        revision=1,
        parent_id=None,
        frozen_at=datetime.now(UTC),
        protocol=protocol,
    )


def write_csv(name, rows):
    rows = list(rows)
    path = OUT / name
    tmp = path.with_suffix(".tmp")
    with tmp.open("w", newline="") as stream:
        if rows:
            writer = csv.DictWriter(stream, fieldnames=list(rows[0]))
            writer.writeheader()
            writer.writerows(rows)
    tmp.replace(path)


def sha256_file(path):
    digest = sha256()
    with Path(path).open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def row(obj):
    return obj.model_dump(mode="json")


def rolling_12m_min(daily_rows):
    """Lowest close-to-close return over every complete one-calendar-year window."""
    rows = sorted(daily_rows, key=lambda item: item["date"])
    dates = [item["date"] for item in rows]
    navs = [Decimal(str(item["nav_cny"])) for item in rows]
    values = []
    for index, current in enumerate(dates):
        try:
            target = current.replace(year=current.year - 1)
        except ValueError:
            target = current.replace(year=current.year - 1, day=28)
        prior = bisect_right(dates, target) - 1
        if prior >= 0:
            values.append(navs[index] / navs[prior] - 1)
    return min(values) if values else None


def _weak_position_flags(item, index, lower_fills):
    entry_date = item.get("entry_date")
    if entry_date is None or item["date"] not in index or entry_date not in index:
        return False, False
    holding = index[item["date"]] - index[entry_date] + 1
    if holding < 30:
        return False, False
    first_lower = lower_fills.get(item["signal_id"])
    if first_lower is not None and first_lower <= item["date"]:
        return False, False
    if item.get("valuation_status") != "current" or item.get("price") is None:
        return False, False
    entry_price = item.get("entry_price_adjusted", item.get("entry_price"))
    if entry_price is None:
        return False, False
    entry = Decimal(str(entry_price))
    price = Decimal(str(item["price"]))
    decimal_weak = price < entry
    legacy_mixed_weak = item["price"] < entry
    return decimal_weak, legacy_mixed_weak


def average_weak_capital(days, positions, index, lower_fills):
    """Average share of NAV in weak positions over every trading day."""
    by_day = defaultdict(Decimal)
    for item in positions:
        decimal_weak, _ = _weak_position_flags(item, index, lower_fills)
        if not decimal_weak:
            continue
        by_day[item["date"]] += Decimal(str(item["market_value_cny"])) / Decimal(
            str(item["nav_cny"])
        )
    if not days:
        return Decimal(0)
    return sum(by_day.values(), Decimal(0)) / len(days)


def calculate(
    account,
    runner,
    snapshot,
    selection,
    input_dir=None,
    target_matching="open_only",
    market_db=None,
):
    days = account.daily_nav
    index = {day.date: n for n, day in enumerate(days)}
    by_signal = {s.signal_id: s for s in account.signals}
    orders = {o.order_id: o for o in account.orders}
    widths = {
        signal.signal_id: signal.features.get("consolidation_ratio") for signal in account.signals
    }
    fills = [f for f in account.fills if f.quantity]
    filled = [t for t in account.trades if t.entry_date]
    closed = [t for t in filled if t.exit_date]
    holding = {t.signal_id: index[t.exit_date] - index[t.entry_date] for t in closed}
    f_by_trade = defaultdict(list)
    for f in fills:
        f_by_trade[f.signal_id].append(f)
    entry_price_by_signal = {}
    entry_date_by_signal = {trade.signal_id: trade.entry_date for trade in filled}
    lower_fill_by_signal = {}
    for fill in fills:
        if fill.side == "buy":
            entry_price_by_signal.setdefault(fill.signal_id, fill.price)
        elif (
            fill.order_id.startswith("sell-target:")
            and fill.order_id.endswith(":lower")
            and fill.session is not None
        ):
            previous = lower_fill_by_signal.get(fill.signal_id)
            lower_fill_by_signal[fill.signal_id] = (
                fill.session if previous is None else min(previous, fill.session)
            )
    assert len(index) == len(days) == 1682
    capital = Decimal(str(account.initial_capital))
    peak = capital
    maximum_drawdown = Decimal("0")
    prior = capital
    daily_rows = []
    positions_daily = []
    weak_precision_rows = []
    for day in days:
        nav = Decimal(str(day.nav))
        cash = Decimal(str(day.cash))
        assert nav == cash + Decimal(str(day.market_value)) + Decimal(str(day.receivables_value))
        assert cash >= 0 and day.available_cash >= 0 and len(day.positions) <= 5
        assert abs(float(nav / prior - 1) - day.daily_net_return) < 1e-12
        peak = max(peak, nav)
        dd = 1 - nav / peak
        maximum_drawdown = max(dd, maximum_drawdown)
        daily_rows.append(
            {
                "date": day.date,
                "nav_cny": day.nav,
                "cumulative_net_return": float(nav / capital - 1),
                "daily_net_return": day.daily_net_return,
                "drawdown": float(dd),
                "cash_cny": day.cash,
                "available_cash_cny": day.available_cash,
                "frozen_cash_cny": day.frozen_cash,
                "market_value_cny": day.market_value,
                "receivables_cny": day.receivables_value,
                "open_positions": len(day.positions),
                "open_exposure": day.open_exposure,
                "costs_cny": day.costs,
                "valuation_flags": "|".join(day.valuation_flags),
            }
        )
        for position in day.positions:
            entry_date = entry_date_by_signal.get(position.signal_id)
            raw_entry_price = entry_price_by_signal.get(position.signal_id)
            adjusted_entry = (
                adjusted_entry_price(
                    snapshot,
                    symbol=position.symbol,
                    entry_date=entry_date,
                    entry_price=raw_entry_price,
                    on=day.date,
                )
                if entry_date is not None and raw_entry_price is not None
                else None
            )
            position_row = {
                "date": day.date,
                "signal_id": position.signal_id,
                "symbol": position.symbol,
                "quantity": position.quantity,
                "market_value_cny": position.market_value,
                "price": position.price,
                "price_as_of": position.price_as_of,
                "valuation_status": position.valuation_status,
                "nav_cny": day.nav,
                "entry_date": entry_date,
                "entry_price_raw": raw_entry_price,
                "entry_price_adjusted": adjusted_entry,
                "entry_price": adjusted_entry,
            }
            decimal_weak, legacy_mixed_weak = _weak_position_flags(
                position_row,
                index,
                lower_fill_by_signal,
            )
            position_row.update(
                weak_decimal=decimal_weak,
                weak_legacy_mixed=legacy_mixed_weak,
            )
            positions_daily.append(position_row)
            if decimal_weak != legacy_mixed_weak:
                weak_precision_rows.append(
                    {
                        "date": day.date,
                        "symbol": position.symbol,
                        "signal_id": position.signal_id,
                        "close": position.price,
                        "entry": adjusted_entry,
                        "market_value": position.market_value,
                        "decimal_weak": decimal_weak,
                        "driver_mixed_type_weak": legacy_mixed_weak,
                    }
                )
        prior = nav
    assert abs(float(maximum_drawdown) - account.metrics.max_drawdown) < 1e-12
    assert len(closed) == account.metrics.closed_trades
    assert sum(t.net_pnl > 0 for t in closed) == account.metrics.winning_trades
    assert len(filled) == len(closed) + len(days[-1].positions)
    close_observations = {
        s.signal_id: obs for entries in runner.entry_triggers.values() for s, obs in entries
    }
    examined = defaultdict(list)
    for order in account.orders:
        if order.side == "buy" and order.signal_id in close_observations:
            examined[order.created_on].append(order)
    shortlist = []
    for day, candidates in sorted(examined.items()):
        expected = selection.ordered_signals([by_signal[o.signal_id] for o in candidates], day)
        assert [o.signal_id for o in candidates] == [s.signal_id for s in expected]
        for rank, order in enumerate(candidates, 1):
            s = by_signal[order.signal_id]
            obs = close_observations[order.signal_id]
            assert index[day] - index[s.signal_date] in (1, 2, 3)
            shortlist.append(
                {
                    "confirmation_date": day,
                    "rank": rank,
                    "signal_date": s.signal_date,
                    "signal_id": s.signal_id,
                    "symbol": s.symbol,
                    "width_score": widths[s.signal_id],
                    "confirmation_low": obs.trigger_bar.low,
                    "confirmation_close": obs.trigger_bar.close,
                    "strategy_limit_cny": obs.buy_limit,
                    "order_session": order.scheduled_for,
                    "final_limit_cny": order.limit_price,
                    "filled_quantity": order.filled_quantity,
                    "status": order.status,
                    "reason": order.reason,
                }
            )
    calendar_index = {session: i for i, session in enumerate(snapshot.calendar)}
    candidate_diagnostics = []
    for item in shortlist:
        limit = item["strategy_limit_cny"]
        order_session = item["order_session"]
        forward_high = None
        if limit is not None and order_session in calendar_index:
            start = calendar_index[order_session]
            highs = []
            for session in snapshot.calendar[start : start + 60]:
                bar = runner._bar(item["symbol"], session)
                if bar is not None and bar.high is not None:
                    highs.append(Decimal(str(bar.high)))
            if highs:
                forward_high = float(max(highs) / Decimal(str(limit)) - 1)
        missed = item["filled_quantity"] == 0
        candidate_diagnostics.append(
            {
                **item,
                "missed": missed,
                "forward_max_return_60d": forward_high,
                "missed_big_winner": bool(
                    missed and forward_high is not None and forward_high >= 0.5
                ),
            }
        )
    by_session_symbol = defaultdict(int)
    for fill in fills:
        state = snapshot.state_at(fill.symbol, fill.session)
        bar = runner._bar(fill.symbol, fill.session)
        trade_fills = f_by_trade[fill.signal_id]
        assert fill.quantity > 0 and bar is not None and state.limit_rule == "bounded"
        assert state.limit_down <= fill.price <= state.limit_up
        # Validate the source bar independently. An opening sell fill may be below
        # the eventual daily low after adverse slippage; that low happened later
        # and must not invalidate the opening price.
        assert bar.low <= bar.open <= bar.high
        by_session_symbol[(fill.session, fill.symbol)] += fill.quantity
        assert by_session_symbol[(fill.session, fill.symbol)] <= int(bar.volume * 0.01 + 1e-8)
        order = orders[fill.order_id]
        if fill.side == "buy":
            assert (
                index[fill.session] == index[order.created_on] + 1
                and fill.session == order.scheduled_for
            )
            assert Decimal(str(fill.price)) <= close_observations[fill.signal_id].buy_limit
            assert fill.market_price == bar.open
        else:
            entered = trade_fills[0]
            assert entered.side == "buy" and entered.session < fill.session
            if fill.order_id.startswith("sell-target:"):
                assert fill.price >= fill.limit_price
                assert index[fill.session] - index[entered.session] < 60
                if target_matching == "open_only":
                    assert fill.market_price == bar.open and fill.price <= bar.open
                else:
                    assert fill.price <= bar.high
            elif fill.order_id.startswith("sell-reduce:"):
                assert fill.market_price == bar.open and fill.price <= bar.open
                assert 30 <= index[fill.session] - index[entered.session] < 60
            else:
                assert fill.market_price == bar.open and fill.price <= bar.open
                assert index[fill.session] - index[entered.session] >= 60
    for trade in filled:
        trade_fills = f_by_trade[trade.signal_id]
        buy = -sum((Decimal(str(f.cash_delta)) for f in trade_fills if f.side == "buy"), Decimal(0))
        sell = sum(
            (Decimal(str(f.cash_delta)) for f in trade_fills if f.side == "sell"), Decimal(0)
        )
        assert buy == Decimal(str(trade.entry_cash)) and sell == Decimal(str(trade.exit_cash))
        if trade.exit_date:
            assert abs(
                sell + Decimal(str(trade.distributions)) - buy - Decimal(str(trade.net_pnl))
            ) < Decimal("0.000001")
    equity = account.initial_capital
    annual = []
    for year in sorted({day.date.year for day in days}):
        sessions = [day for day in days if day.date.year == year]
        annual.append(
            period_row(
                str(year),
                sessions,
                [t for t in closed if t.exit_date.year == year],
                equity,
                holding,
                max_drawdown(sessions, equity),
            )
        )
        equity = sessions[-1].nav
    full = period_row(
        "ALL", days, closed, account.initial_capital, holding, account.metrics.max_drawdown
    )
    full["annualized_net_return"] = account.metrics.annualized_net_return
    compound = 1
    for period in annual:
        compound *= 1 + period["net_return"]
    assert abs(compound - 1 - full["net_return"]) < 1e-12
    monthly = []
    groups = defaultdict(list)
    for d in daily_rows:
        groups[str(d["date"])[:7]].append(d)
    last_equity = account.initial_capital
    for month, month_days in groups.items():
        end = month_days[-1]
        monthly.append(
            {
                "month": month,
                "date": end["date"],
                "nav_cny": end["nav_cny"],
                "monthly_net_return": end["nav_cny"] / last_equity - 1,
                "cumulative_net_return": end["cumulative_net_return"],
                "drawdown": end["drawdown"],
                "open_positions": end["open_positions"],
            }
        )
        last_equity = end["nav_cny"]
    positions = [
        row(p)
        | {
            "entry_date": next(t.entry_date for t in filled if t.signal_id == p.signal_id),
            "as_of": days[-1].date,
        }
        for p in days[-1].positions
    ]
    write_csv("daily_nav.csv", daily_rows)
    write_csv("positions_daily.csv", positions_daily)
    write_csv("weak_precision_reconciliation.csv", weak_precision_rows)
    write_csv("monthly_nav.csv", monthly)
    write_csv("annual_summary.csv", annual + [full])
    write_csv(
        "trades.csv", [row(t) | {"holding_sessions": holding.get(t.signal_id)} for t in filled]
    )
    write_csv("fills.csv", [row(fill) for fill in fills])
    write_csv("attempts.csv", [row(fill) for fill in account.fills])
    write_csv("orders.csv", [row(order) for order in account.orders])
    write_csv("confirmation_shortlist.csv", shortlist)
    write_csv("candidate_diagnostics.csv", candidate_diagnostics)
    write_csv("ending_positions.csv", positions)
    write_json("ending_positions.json", positions)
    write_json(
        "ending_orders.json",
        [
            row(order)
            for order in account.orders
            if order.status in {"pending", "partial", "unfilled"}
            and (order.side == "sell" or order.created_on == days[-1].date)
        ],
    )
    write_json("target_events.json", [row(event) for event in runner.target_events])
    write_json(
        "target_plans.json",
        [
            row(p) | {"initial_production_target": row(runner.target_initial[p.signal_id])}
            for p in runner.target_plans()
        ],
    )
    write_json("account_corporate_actions.json", [row(a) for a in account.corporate_actions])
    gap_rows = json.loads((OUT / "corporate_action_gaps.json").read_text())
    exposure = []
    held_dates = {(p.symbol, day.date) for day in days for p in day.positions}
    for symbol, key, reason in gap_rows:
        on = date.fromisoformat(key)
        idx = index.get(on)
        if idx is not None and (
            (symbol, on) in held_dates or (idx > 0 and (symbol, days[idx - 1].date) in held_dates)
        ):
            exposure.append({"symbol": symbol, "date": on, "reason": reason})
    initial_capital = Decimal(str(account.initial_capital))
    realized_net_pnl = sum((Decimal(str(trade.net_pnl)) for trade in closed), Decimal(0))
    open_unrealized_pnl = sum(
        (Decimal(str(trade.unrealized_pnl)) for trade in filled if not trade.exit_date),
        Decimal(0),
    )
    ending_nav = Decimal(str(days[-1].nav))
    reconciled_nav = initial_capital + realized_net_pnl + open_unrealized_pnl
    if reconciled_nav != ending_nav:
        raise ArithmeticError(f"资金去向不能重算期末净值: {reconciled_nav} != {ending_nav}")
    summary = {
        "strategy_version": account.strategy_version,
        "lower_target_scale": float(runner.lower_target_scale),
        "source_commit": "77758efd8e480bc4725569304f4efdb248fc33dd",
        "archived_order_loop": "c810b85",
        "data_snapshot_id": account.data_snapshot_id,
        "initial_cash_cny": account.initial_capital,
        "final_cash_cny": days[-1].cash,
        "final_market_value_cny": days[-1].market_value,
        "final_receivables_cny": days[-1].receivables_value,
        "final_reserved_cash_cny": days[-1].frozen_cash,
        "final_open_positions": len(positions),
        "raw_signals": len(account.signals),
        "first_signal": min(s.signal_date for s in account.signals),
        "first_entry": min(t.entry_date for t in filled),
        "confirmed_candidate_count": len(shortlist),
        "confirmation_days_with_competition": sum(len(g) > 1 for g in examined.values()),
        "filled_entries": len(filled),
        "fills": len(fills),
        "total_costs_cny": account.metrics.total_costs,
        "rolling_12m_min": (
            float(value) if (value := rolling_12m_min(daily_rows)) is not None else None
        ),
        "average_weak_capital_ratio": float(
            average_weak_capital(days, positions_daily, index, lower_fill_by_signal)
        ),
        "weak_precision_reconciliation_rows": len(weak_precision_rows),
        "entry_price_basis": "raw_as_of_corporate_action_adjusted",
        "missed_big_winner_count": sum(item["missed_big_winner"] for item in candidate_diagnostics),
        "rejected_reason_counts": dict(
            Counter(
                item["reason"].partition(";")[0] for item in candidate_diagnostics if item["missed"]
            )
        ),
        "cash_destinations": {
            "initial_capital_cny": float(initial_capital),
            "realized_net_pnl_cny": float(realized_net_pnl),
            "open_unrealized_pnl_cny": float(open_unrealized_pnl),
            "ending_nav_cny": float(ending_nav),
            "reconciled_nav_cny": float(reconciled_nav),
            "distributions_cny": float(
                sum((Decimal(str(trade.distributions)) for trade in filled), Decimal(0))
            ),
            "total_costs_cny": account.metrics.total_costs,
            "final_cash_cny": days[-1].cash,
            "final_market_value_cny": days[-1].market_value,
            "final_receivables_cny": days[-1].receivables_value,
            "final_reserved_cash_cny": days[-1].frozen_cash,
        },
        "full_period": full,
        "annual": annual,
        "valuation_dates_with_flags": [d.date for d in days if d.valuation_flags],
        "execution_unqualified_reasons_by_code": Counter(
            r.rsplit(":", 1)[-1] for r in account.execution_reasons
        ),
        "target_fallback_counts": Counter(p.reason for p in runner.target_plans() if p.reason),
        "sell_fill_kind_counts": Counter(
            "target"
            if f.order_id.startswith("sell-target:")
            else "reduction"
            if f.order_id.startswith("sell-reduce:")
            else "backstop"
            for f in fills
            if f.side == "sell"
        ),
        "target_adjustment_events": sum(
            e.event == "action_adjusted_targets" for e in runner.target_events
        ),
        "corporate_action_gap_exposure": exposure,
        "transaction_checks": [
            "cash + stocks + receivables = NAV",
            "positive retained cash, max five positions",
            "original-signal-day widths rank each confirmation",
            "confirmation is 1–3 sessions after signal",
            "open price, daily bounds and shared 1% volume cap reconcile",
            "next-open buy and T+1 sell",
            "target and day-60 sale attempts do not overlap",
            "trade PnL cash flows and annual compounding reconcile",
        ],
        "daily_nav_columns": list(daily_rows[0]),
        "monthly_nav_columns": list(monthly[0]),
    }
    summary["source_commit"] = (
        os.environ.get("SEQUOIA_SOURCE_COMMIT")
        or subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip()
    )
    summary["account_window"] = {
        "start": days[0].date,
        "end": days[-1].date,
        "sessions": len(days),
        "preheat_sessions": sum(session < days[0].date for session in snapshot.calendar),
    }
    input_files = {}
    if market_db is not None:
        path = Path(market_db)
        input_files[path.name] = {
            "path": str(path),
            "bytes": path.stat().st_size,
            "sha256": sha256_file(path),
        }
    if input_dir is not None:
        scan_path = Path(input_dir) / "scan.json"
        if scan_path.exists():
            input_files["scan.json"] = {
                "path": str(scan_path),
                "bytes": scan_path.stat().st_size,
                "sha256": sha256_file(scan_path),
            }
    if input_files:
        summary["input_files"] = input_files
    write_json("summary.json", summary)
    log(
        "COMPLETE",
        full,
        "entries",
        len(filled),
        "open",
        len(positions),
        "action gap exposure",
        exposure,
    )
    return summary


def max_drawdown(days, opening):
    peak, worst = opening, 0
    for day in days:
        peak = max(peak, day.nav)
        worst = max(worst, 1 - day.nav / peak)
    return worst


def period_row(label, days, closed, starting_nav, holding, drawdown):
    durations = [holding[t.signal_id] for t in closed]
    wins = sum(t.net_pnl > 0 for t in closed)
    return {
        "period": label,
        "start_date": days[0].date,
        "end_date": days[-1].date,
        "sessions": len(days),
        "starting_nav_cny": starting_nav,
        "ending_nav_cny": days[-1].nav,
        "net_return": days[-1].nav / starting_nav - 1,
        "annualized_net_return": None,
        "max_drawdown": drawdown,
        "closed_trades": len(closed),
        "winning_trades": wins,
        "net_win_rate": wins / len(closed) if closed else None,
        "mean_holding_sessions": mean(durations) if durations else None,
        "median_holding_sessions": median(durations) if durations else None,
        "ending_open_positions": len(days[-1].positions),
    }


def run_variant(
    data_dir,
    out_dir,
    *,
    market_db=None,
    selection=RANK,
    target_matching="open_only",
    day30_reduce=False,
    require_up_close=False,
    lower_floor=None,
    upper_floor=None,
    lower_target_scale=None,
    opening_fill_basis: OpeningFillBasis = "daily_range",
    strategy_version=None,
    comparison_version="none-descriptive-replay",
    study_id="flag-2020-2026-actual-market",
    rescan=False,
    scan_start=None,
    end=date(2026, 12, 10),
    return_context=False,
):
    """Run one continuous account variant and return its exported summary."""
    market = MarketInput(
        data_dir=data_dir,
        market_db=market_db,
        out_dir=out_dir,
        start=scan_start or CALENDAR_START,
        end=end,
    )
    globals()["OUT"] = market.out_dir
    market_input.OUT = market.out_dir
    if rescan:
        all_signals = market.scan()
    else:
        scan_path = Path(out_dir) / "scan.json"
        if not scan_path.exists():
            scan_path = market.data_dir / "scan.json"
        all_signals = tuple(
            Signal.model_validate(item) for item in json.loads(scan_path.read_text())["signals"]
        )
    trade_start = date(2020, 1, 2)
    signals = tuple(signal for signal in all_signals if signal.signal_date >= trade_start)
    preheat_signals = tuple(signal for signal in all_signals if signal.signal_date < trade_start)
    assert all(signal.signal_date >= trade_start for signal in signals)
    snapshot = market.snapshot(signals)
    market.coverage()
    account_calendar = tuple(
        session for session in snapshot.calendar if trade_start <= session <= end
    )
    if not account_calendar:
        raise ValueError("账户交易窗口没有交易日")
    selection_policy = PortfolioPolicy(
        daily_entry_slots=REFERENCE.selection.daily_entry_slots,
        selection=selection,
        seed=REFERENCE.selection.seed,
    )
    entry_rule = EntryRule(
        kind="rebound_close",
        wait_sessions=3,
        rebound_bps=200,
        require_up_close=require_up_close,
    )
    method = METHOD.model_copy(
        update={
            "lower_floor": float(lower_floor or METHOD.lower_floor),
            "upper_floor": float(upper_floor or METHOD.upper_floor),
        }
    )
    protocol = make_protocol(
        snapshot,
        selection_policy,
        entry_rule=entry_rule,
        strategy_version=strategy_version,
        comparison_version=comparison_version,
        study_id=study_id,
    )
    write_json("protocol.json", row(protocol))
    write_json("execution_policy.json", row(EXECUTION))
    runner = FinalFlagAccount(
        snapshot,
        protocol,
        EXECUTION,
        selection_policy,
        DateWindow(start=trade_start, end=end),
        account_calendar,
        signals,
        (),
        entry_rule=entry_rule,
        target_matching=target_matching,
        day30_reduce=day30_reduce,
        method=method,
        lower_floor=Decimal(str(method.lower_floor)),
        upper_floor=Decimal(str(method.upper_floor)),
        lower_target_scale=Decimal(str(lower_target_scale or 1)),
        opening_fill_basis=opening_fill_basis,
    )
    log(
        "starting continuous account",
        len(signals),
        "signals",
        len(snapshot.calendar),
        "sessions",
        strategy_version or selection,
    )
    account = runner.run()
    log("finished continuous account; verifying and exporting")
    summary = calculate(
        account,
        runner,
        snapshot,
        selection_policy,
        market.data_dir,
        target_matching,
        market.market_db,
    )
    summary["scan_mode"] = "rescan" if rescan else "persisted"
    summary["scan_start"] = scan_start or CALENDAR_START
    summary["target_matching"] = target_matching
    summary["opening_fill_basis"] = opening_fill_basis
    summary["signal_filter"] = {
        "raw_scan_signals": len(all_signals),
        "preheat_signals_excluded": len(preheat_signals),
        "trade_signals": len(signals),
        "trade_start": trade_start,
        "preheat_trading_allowed": False,
    }
    scan_path = Path(out_dir) / "scan.json"
    if scan_path.exists():
        summary["comparison_scan"] = {
            "path": str(scan_path),
            "bytes": scan_path.stat().st_size,
            "sha256": sha256_file(scan_path),
        }
    write_json("summary.json", summary)
    if return_context:
        return summary, account, runner, snapshot
    return summary


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--data-dir", type=Path, default=None)
    parser.add_argument("--market-db", type=Path, default=None)
    parser.add_argument("--out-dir", type=Path, default=None)
    parser.add_argument("--selection", default=RANK)
    parser.add_argument(
        "--target-matching", default="open_only", choices=("open_only", "day_strict", "day_touch")
    )
    parser.add_argument("--day30-reduce", action="store_true")
    parser.add_argument("--require-up-close", action="store_true")
    parser.add_argument("--lower-floor", type=float, default=None)
    parser.add_argument("--upper-floor", type=float, default=None)
    parser.add_argument("--lower-target-scale", type=float, default=None)
    parser.add_argument(
        "--opening-fill-basis",
        choices=("daily_range", "open_known"),
        default="daily_range",
    )
    parser.add_argument("--strategy-version", default=None)
    parser.add_argument("--comparison-version", default="none-descriptive-replay")
    parser.add_argument("--study-id", default="flag-2020-2026-actual-market")
    parser.add_argument("--rescan", action="store_true")
    parser.add_argument("--scan-start", type=date.fromisoformat, default=None)
    parser.add_argument("--end", type=date.fromisoformat, default=date(2026, 12, 10))
    args = parser.parse_args()
    run_variant(
        args.data_dir,
        args.out_dir,
        market_db=args.market_db,
        selection=args.selection,
        target_matching=args.target_matching,
        day30_reduce=args.day30_reduce,
        require_up_close=args.require_up_close,
        lower_floor=args.lower_floor,
        upper_floor=args.upper_floor,
        lower_target_scale=args.lower_target_scale,
        opening_fill_basis=args.opening_fill_basis,
        strategy_version=args.strategy_version,
        comparison_version=args.comparison_version,
        study_id=args.study_id,
        rescan=args.rescan,
        scan_start=args.scan_start,
        end=args.end,
    )
