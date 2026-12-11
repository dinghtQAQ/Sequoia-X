"""Independently reconcile exported ledger economics and trade periods."""

import csv
import json
import sqlite3
from collections import defaultdict
from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from statistics import mean, median

ROOT = Path(__file__).resolve().parent
ZERO, CENT = Decimal(0), Decimal(".01")


def table(name):
    with (ROOT / name).open(newline="") as stream:
        return list(csv.DictReader(stream))


def cents(value):
    return value.quantize(CENT, rounding=ROUND_HALF_UP)


def close(a, b):
    assert abs(float(a) - float(b)) < 1e-10, (a, b)


def main():
    daily = table("daily_nav.csv")
    trades = table("trades.csv")
    fills = table("fills.csv")
    summary = table("annual_summary.csv")
    monthly = table("monthly_nav.csv")
    report = json.loads((ROOT / "summary.json").read_text())
    target_matching = report.get("target_matching", "open_only")
    initial = Decimal("100000")
    cash = initial
    cash_change, total_costs = defaultdict(Decimal), defaultdict(Decimal)
    fills_by_trade, actions_by_trade = defaultdict(list), defaultdict(list)
    policy = json.loads((ROOT / "execution_policy.json").read_text())
    (fee,) = policy["fees"]
    fee = {name: Decimal(str(value)) for name, value in fee.items() if name != "effective_from"}
    slippage = Decimal(str(policy["slippage_bps"])) / 10_000
    source = sqlite3.connect((ROOT / "market.sqlite").as_uri() + "?mode=ro", uri=True)
    for fill in fills:
        sell = fill["side"] == "sell"
        opened = Decimal(fill["market_price"])
        if sell and target_matching != "open_only":
            low, high = source.execute(
                "SELECT low,high FROM daily WHERE ts_code=? AND trade_date=?",
                (fill["symbol"] + ".SH", fill["session"].replace("-", "")),
            ).fetchone()
            low, high = Decimal(str(low)), Decimal(str(high))
            limit = Decimal(fill["limit_price"])
            assert Decimal(fill["price"]) >= limit
            if opened == limit:
                price = opened
                assert low <= Decimal(fill["price"]) <= high
            elif opened > limit:
                price = max(limit, cents(opened * (1 - slippage)))
                assert price <= high
            else:
                raise AssertionError((fill["session"], fill["symbol"], opened, limit))
        else:
            price = cents(opened * (1 - slippage if sell else 1 + slippage))
        assert Decimal(fill["price"]) == price
        gross = cents(price * int(fill["quantity"]))
        commission = cents(max(fee["min_commission"], gross * fee["commission_rate"]))
        stamp = cents(gross * fee["stamp_tax_rate"]) if sell else ZERO
        transfer = cents(gross * fee["transfer_fee_rate"])
        slip_cost = cents(abs(price - opened) * int(fill["quantity"]))
        delta = (gross if sell else -gross) - commission - stamp - transfer
        assert tuple(
            map(
                Decimal,
                (
                    fill["gross"],
                    fill["commission"],
                    fill["stamp_tax"],
                    fill["transfer_fee"],
                    fill["slippage_cost"],
                    fill["cash_delta"],
                ),
            )
        ) == (gross, commission, stamp, transfer, slip_cost, delta)
        cash_change[fill["session"]] += delta
        total_costs[fill["session"]] += commission + stamp + transfer + slip_cost
        fills_by_trade[fill["signal_id"]].append(fill)
    for action in json.loads((ROOT / "account_corporate_actions.json").read_text()):
        cash_change[action["date"]] += Decimal(str(action["cash_delta"]))
        total_costs[action["date"]] += Decimal(str(action["withholding_tax"]))
        actions_by_trade[action["signal_id"]].append(action)
    dates = {row["date"]: i for i, row in enumerate(daily)}
    assert len(dates) == 1682
    for day in daily:
        cash += cash_change[day["date"]]
        assert cash == Decimal(day["cash_cny"]), (day["date"], cash, day["cash_cny"])
        assert total_costs[day["date"]] == Decimal(day["costs_cny"])
        assert cash + Decimal(day["market_value_cny"]) + Decimal(day["receivables_cny"]) == Decimal(
            day["nav_cny"]
        )
    years, months, closed = defaultdict(list), defaultdict(list), defaultdict(list)
    for day in daily:
        years[day["date"][:4]].append(day)
        months[day["date"][:7]].append(day)
    for trade in trades:
        sid = trade["signal_id"]
        trade_fills = fills_by_trade[sid]
        assert trade_fills[0]["side"] == "buy"
        accrual = sum(
            (Decimal(str(a["distribution_accrual"])) for a in actions_by_trade[sid]), ZERO
        )
        assert accrual == Decimal(trade["distributions"])
        if trade["status"] != "closed":
            assert not trade["exit_date"] and not trade["holding_sessions"]
            continue
        exit_date = trade_fills[-1]["session"]
        assert trade_fills[-1]["side"] == "sell" and exit_date == trade["exit_date"]
        holding = dates[exit_date] - dates[trade_fills[0]["session"]]
        assert holding == int(trade["holding_sessions"])
        pnl = sum((Decimal(f["cash_delta"]) for f in trade_fills), accrual)
        assert pnl == Decimal(trade["net_pnl"])
        closed[exit_date[:4]].append((holding, pnl))
    start = initial
    for count, period in enumerate(summary):
        year = period["period"]
        is_full = year == "ALL"
        if is_full:
            start = initial
        sessions = daily if is_full else years[year]
        result = (
            [item for entries in closed.values() for item in entries] if is_full else closed[year]
        )
        end = Decimal(sessions[-1]["nav_cny"])
        close(period["starting_nav_cny"], start)
        close(period["ending_nav_cny"], end)
        close(period["net_return"], end / start - 1)
        wins = sum(pnl > 0 for _, pnl in result)
        assert (len(result), wins) == (int(period["closed_trades"]), int(period["winning_trades"]))
        if result:
            durations, _ = zip(*result)
            close(period["net_win_rate"], wins / len(result))
            close(period["mean_holding_sessions"], mean(durations))
            close(period["median_holding_sessions"], median(durations))
        peak = start
        drawdown = ZERO
        for day in sessions:
            current = Decimal(day["nav_cny"])
            peak = max(peak, current)
            drawdown = max(drawdown, 1 - current / peak)
        close(period["max_drawdown"], drawdown)
        if is_full:
            elapsed = (
                date.fromisoformat(sessions[-1]["date"]) - date.fromisoformat(sessions[0]["date"])
            ).days
            close(period["annualized_net_return"], float(end / start) ** (365.25 / elapsed) - 1)
        start = end
    start = initial
    for month in monthly:
        end = months[month["month"]][-1]
        assert month["date"] == end["date"]
        close(month["nav_cny"], end["nav_cny"])
        close(month["monthly_net_return"], Decimal(end["nav_cny"]) / start - 1)
        close(month["cumulative_net_return"], Decimal(end["nav_cny"]) / initial - 1)
        start = Decimal(end["nav_cny"])
    positions = table("ending_positions.csv")
    assert len({p["symbol"] for p in positions}) == len(positions)
    for position in positions:
        (bar,) = source.execute(
            "SELECT close FROM daily WHERE ts_code=? AND trade_date=?",
            (position["symbol"] + ".SH", position["price_as_of"].replace("-", "")),
        ).fetchone()
        assert Decimal(str(bar)) == Decimal(position["price"])
        assert cents(Decimal(str(bar)) * int(position["quantity"])) == Decimal(
            position["market_value"]
        )
    assert sum(Decimal(p["market_value"]) for p in positions) == Decimal(
        daily[-1]["market_value_cny"]
    )
    destinations = report["cash_destinations"]
    realized = sum(
        (
            Decimal(trade["net_pnl"])
            for trade in trades
            if trade["status"] == "closed" and trade["net_pnl"]
        ),
        ZERO,
    )
    unrealized = sum(
        (
            Decimal(trade["unrealized_pnl"])
            for trade in trades
            if trade["status"] == "open" and trade["unrealized_pnl"]
        ),
        ZERO,
    )
    ending_nav = Decimal(daily[-1]["nav_cny"])
    assert Decimal(str(destinations["initial_capital_cny"])) == initial
    assert Decimal(str(destinations["realized_net_pnl_cny"])) == realized
    assert Decimal(str(destinations["open_unrealized_pnl_cny"])) == unrealized
    assert Decimal(str(destinations["ending_nav_cny"])) == ending_nav
    assert Decimal(str(destinations["reconciled_nav_cny"])) == initial + realized + unrealized
    assert initial + realized + unrealized == ending_nav
    assert Decimal(str(destinations["final_cash_cny"])) == Decimal(daily[-1]["cash_cny"])
    assert Decimal(str(destinations["final_market_value_cny"])) == Decimal(
        daily[-1]["market_value_cny"]
    )
    assert Decimal(str(destinations["final_receivables_cny"])) == Decimal(
        daily[-1]["receivables_cny"]
    )
    assert Decimal(str(destinations["final_reserved_cash_cny"])) == Decimal(
        daily[-1]["frozen_cash_cny"]
    )
    out = {
        "result": "passed",
        "sessions_reconciled": len(daily),
        "fills_recomputed": len(fills),
        "trades_reconciled": len(trades),
        "annual_and_full_period_rows": len(summary),
        "months_recomputed": len(monthly),
        "ending_position_marks_compared_to_source": len(positions),
        "independent_checks": [
            "raw-open slippage and fee arithmetic for every fill",
            "daily cash reconstruction and NAV",
            "period-end return and drawdown",
            "trade cash, distributions and holding duration",
            "cash destinations reconcile initial + realized + unrealized to ending NAV",
            "ending stock values from raw source closes",
        ],
    }
    (ROOT / "verification.json").write_text(json.dumps(out, indent=2) + "\n")
    print(json.dumps(out))


if __name__ == "__main__":
    main()
