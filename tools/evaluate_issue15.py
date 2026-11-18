"""Verify that the daily planner's shared allocation reproduces sealed B0 accounts.

Parity uses the published research entry point with sealed inputs and writes to a
new directory. The statistics phase can also verify earlier comparison files.
"""

from __future__ import annotations

import argparse
import gc
import hashlib
import json
import subprocess
import sys
import time
from datetime import date
from pathlib import Path
from typing import TypeVar

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from sequoia_x.research.dataset import (  # noqa: E402
    CorporateAction,
    DailyBar,
    DatasetManifest,
    DatasetSnapshot,
    SecurityState,
)
from sequoia_x.research.portfolio import (  # noqa: E402
    PortfolioPolicy,
    PortfolioResult,
    run_portfolio,
)
from sequoia_x.research.protocol import FrozenModel, FrozenProtocol  # noqa: E402
from sequoia_x.research.replay import ExecutionPolicy  # noqa: E402
from sequoia_x.research.statistics import (  # noqa: E402
    ClosedTrade,
    ResamplingPlan,
    summarize_dependence,
)

Model = TypeVar("Model", bound=FrozenModel)


def ref(path: Path) -> dict:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(8 * 1024 * 1024), b""):
            digest.update(block)
    return {"path": str(path.resolve()), "bytes": path.stat().st_size, "sha256": digest.hexdigest()}


def verify_ref(expected: dict, path: Path | None = None) -> dict:
    actual = ref(path or Path(expected["path"]))
    if actual["sha256"] != expected["sha256"] or actual["bytes"] != expected["bytes"]:
        raise ValueError(f"Frozen input SHA256 mismatch: {actual['path']}")
    return actual


def write(path: Path, value: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("x", encoding="utf8") as stream:
        stream.write(json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False) + "\n")


def progress(event: str, **values: object) -> None:
    print(json.dumps({"event": event, **values}, ensure_ascii=False), flush=True)


def load_snapshot(path: Path) -> DatasetSnapshot:
    # Streaming avoids simultaneously retaining a 920 MB JSON string and its dict tree.
    # ijson is an analysis-only dependency installed outside the project environment.
    import ijson

    def one(prefix):
        with path.open("rb") as stream:
            return next(ijson.items(stream, prefix, use_float=True))

    declared_id = one("snapshot_id")
    manifest = DatasetManifest.model_validate(one("snapshot.manifest"))
    calendar = tuple(date.fromisoformat(day) for day in one("snapshot.calendar"))

    def many(field: str, model: type[Model]) -> tuple[Model, ...]:
        with path.open("rb") as stream:
            records = tuple(
                model.model_validate(row)
                for row in ijson.items(stream, f"snapshot.{field}.item", use_float=True)
            )
        progress("snapshot_field_loaded", field=field, records=len(records))
        return records

    snapshot = DatasetSnapshot(
        manifest=manifest,
        calendar=calendar,
        bars=many("bars", DailyBar),
        states=many("states", SecurityState),
        actions=many("actions", CorporateAction),
    )
    if snapshot.snapshot_id != declared_id:
        raise ValueError("Frozen snapshot content fingerprint does not match")
    return snapshot


def points(account: PortfolioResult) -> dict:
    closed = [trade for trade in account.trades if trade.status == "closed"]
    pnl = []
    for trade in closed:
        assert trade.net_pnl is not None
        pnl.append(trade.net_pnl)
    total = account.daily_nav[-1].nav / account.initial_capital - 1
    years = (account.daily_nav[-1].date - account.daily_nav[0].date).days / 365.25
    return {
        "closed_trades": len(closed),
        "open_trades": sum(trade.status == "open" for trade in account.trades),
        "net_win_rate": sum(value > 0 for value in pnl) / len(pnl) if pnl else None,
        "net_expectancy_yuan": sum(pnl) / len(pnl) if pnl else None,
        "portfolio_net_return": total,
        "annualized_net_return": (1 + total) ** (1 / years) - 1,
        "max_drawdown": account.metrics.max_drawdown,
        "total_costs_yuan": sum(day.costs for day in account.daily_nav),
        "sessions": len(account.daily_nav),
        "raw_signals": len(account.signals),
        "signal_dates": len({signal.signal_date for signal in account.signals}),
        "filled_entries": sum(trade.entry_date is not None for trade in account.trades),
        "accepted_close_entry_intents": account.coverage.accepted_entry_orders,
        "data_qualified": account.data_qualified,
        "execution_qualified": account.execution_qualified,
    }


def closed_trades(account: PortfolioResult) -> tuple[ClosedTrade, ...]:
    trades = []
    for trade in account.trades:
        if trade.status != "closed":
            continue
        assert trade.entry_date is not None and trade.exit_date is not None
        assert trade.net_pnl is not None
        trades.append(
            ClosedTrade(
                trade_id=trade.trade_id,
                symbol=trade.symbol,
                signal_date=trade.signal_date,
                entry_date=trade.entry_date,
                exit_date=trade.exit_date,
                net_pnl=trade.net_pnl,
            )
        )
    return tuple(trades)


def buy_fills(account: PortfolioResult) -> dict:
    return {
        (fill.session, fill.symbol, fill.signal_id): fill
        for fill in account.fills
        if fill.side == "buy" and fill.quantity
    }


def first_difference(baseline: PortfolioResult, replay: PortfolioResult) -> dict | None:
    expected_fills, actual_fills = buy_fills(baseline), buy_fills(replay)
    expected_orders = {order.order_id: order for order in baseline.orders}
    actual_orders = {order.order_id: order for order in replay.orders}
    expected_days = {day.date: day for day in baseline.daily_nav}
    actual_days = {day.date: day for day in replay.daily_nav}
    compared = sorted(expected_fills.keys() | actual_fills.keys())
    first_buy = next(
        (key for key in compared if expected_fills.get(key) != actual_fills.get(key)),
        None,
    )
    for day in sorted(expected_days.keys() | actual_days.keys()):
        if first_buy and first_buy[0] == day:
            _, symbol, signal_id = first_buy
            order_id = "buy:" + signal_id
            fills = (expected_fills.get(first_buy), actual_fills.get(first_buy))
            orders = (expected_orders.get(order_id), actual_orders.get(order_id))
            return {
                "date": str(day),
                "symbol": symbol,
                "kind": "buy_fill",
                "expected_quantity": fills[0].quantity if fills[0] else 0,
                "actual_quantity": fills[1].quantity if fills[1] else 0,
                "expected_order": orders[0].model_dump(mode="json") if orders[0] else None,
                "actual_order": orders[1].model_dump(mode="json") if orders[1] else None,
            }
        expected, actual = expected_days.get(day), actual_days.get(day)
        if expected != actual:
            positions = [
                {p.symbol: p for p in row.positions} if row else {} for row in (expected, actual)
            ]
            changed_symbols = sorted(
                symbol
                for symbol in positions[0].keys() | positions[1].keys()
                if positions[0].get(symbol) != positions[1].get(symbol)
            )
            return {
                "date": str(day),
                "symbols_with_position_changes": changed_symbols,
                "kind": "daily_account",
                "expected_cash_nav": [expected.cash, expected.nav] if expected else None,
                "actual_cash_nav": [actual.cash, actual.nav] if actual else None,
                "expected": expected.model_dump(mode="json") if expected else None,
                "actual": actual.model_dump(mode="json") if actual else None,
            }
    return None


def flag_witness(account: PortfolioResult) -> dict:
    signal_day = date(2026, 5, 19)
    buy_day = date(2026, 5, 20)
    close = next(day for day in account.daily_nav if day.date == signal_day)
    orders = [
        order for order in account.orders if order.side == "buy" and order.created_on == signal_day
    ]
    fills = [fill for fill in buy_fills(account).values() if fill.session == buy_day]
    held_symbols = sorted({position.symbol for position in close.positions})
    return {
        "signal_date": str(signal_day),
        "buy_date": str(buy_day),
        "held_symbols_at_close": held_symbols,
        "candidates": [
            {
                "symbol": order.symbol,
                "requested_quantity": order.requested_quantity,
                "submitted_quantity": order.submitted_quantity,
                "filled_quantity": order.filled_quantity,
                "reserved_cash": order.reserved_cash,
                "reason": order.reason,
            }
            for order in orders
        ],
        "buys": [
            {"symbol": fill.symbol, "quantity": fill.quantity, "price": fill.price}
            for fill in fills
        ],
        "passes": (
            len(held_symbols) == 4
            and len(orders) >= 4
            and all(order.submitted_quantity == 0 for order in orders[:3])
            and orders[3].symbol == "603637"
            and [(fill.symbol, fill.quantity) for fill in fills] == [("603637", 1700)]
        ),
    }


def replay(out: Path) -> bool:
    b0_root = ROOT / "data/research-runs/b0-metrics-20261115"
    sealed_root = ROOT / "data/research-runs/b0-live-20261115"
    original = sealed_root / "historical-validation/full1700-v3"
    if any(out.resolve().is_relative_to(root) for root in (b0_root, sealed_root)):
        raise ValueError("Use a separate output directory; B0 archives are read-only inputs")
    b0_path = b0_root / "B0.json"
    accepted_b0 = json.loads((b0_root / "reviewer/final-acceptance.json").read_text())
    baseline_seal = next(
        item
        for item in accepted_b0["accepted_B0_originals"]
        if Path(item["path"]).name == "B0.json"
    )
    verify_ref(baseline_seal, b0_path)
    b0 = json.loads(b0_path.read_text())
    manifest = json.loads((sealed_root / "SAVE-MANIFEST.json").read_text())
    sealed_files = {row["relative_path"]: row for row in manifest["files"]}
    out.mkdir(parents=True, exist_ok=False)
    paths = (
        b0_path,
        Path(__file__),
        ROOT / "sequoia_x/research/entry_allocation.py",
        ROOT / "sequoia_x/research/portfolio.py",
        ROOT / "sequoia_x/research/replay.py",
        ROOT / "sequoia_x/planning/daily.py",
    )
    write(
        out / "source-binding.json",
        {
            "baseline": b0["baseline_id"],
            "git_head": subprocess.check_output(
                ["git", "rev-parse", "HEAD"], cwd=ROOT, text=True
            ).strip(),
            "files": [ref(path) for path in paths],
        },
    )
    rows = []
    for model in ("min", "max"):
        start = time.monotonic()
        path = original / model / "snapshot.json"
        snapshot_ref = verify_ref(sealed_files[str(path.relative_to(sealed_root))], path)
        snapshot = load_snapshot(path)
        progress("snapshot_verified", model=model, seconds=time.monotonic() - start)
        for member in b0["members"]:
            strategy = member["strategy"]
            source = next(row for row in member["cash_models"] if row["cash_model"] == model)
            account_ref = verify_ref(source["account"])
            report_ref = verify_ref(source["report"])
            baseline = PortfolioResult.model_validate_json(Path(account_ref["path"]).read_text())
            report = json.loads(Path(report_ref["path"]).read_text())
            protocol_ref = verify_ref(report["frozen_protocol"])
            protocol = FrozenProtocol.model_validate_json(Path(protocol_ref["path"]).read_text())
            progress("shared_allocation_replay_started", strategy=strategy, model=model)
            replayed = run_portfolio(
                snapshot,
                protocol,
                ExecutionPolicy.model_validate(report["execution_policy"]),
                PortfolioPolicy.model_validate(report["selection_policy"]),
                signals=baseline.signals,
                benchmark={item.date: item.nav for item in baseline.benchmark},
                window=baseline.window,
            )
            case = out / model / strategy
            case.mkdir(parents=True)
            account_path = case / "account.json"
            with account_path.open("x", encoding="utf8") as stream:
                stream.write(replayed.model_dump_json() + "\n")
            witness = flag_witness(replayed) if strategy == "flag" else None
            row = {
                "strategy": strategy,
                "cash_model": model,
                "symbols": len(snapshot.manifest.symbols),
                "sessions": len(replayed.daily_nav),
                "filled_buys": len(buy_fills(replayed)),
                "buy_fills_match": buy_fills(baseline) == buy_fills(replayed),
                "daily_cash_nav_match": [
                    (day.date, day.cash, day.nav) for day in baseline.daily_nav
                ]
                == [(day.date, day.cash, day.nav) for day in replayed.daily_nav],
                "full_account_match": baseline == replayed,
                "different_account_fields": [
                    field
                    for field in PortfolioResult.model_fields
                    if getattr(baseline, field) != getattr(replayed, field)
                ],
                "first_difference": first_difference(baseline, replayed),
                "flag_witness": witness,
                "baseline_account": account_ref,
                "replayed_account": ref(account_path),
                "snapshot": snapshot_ref,
            }
            write(case / "comparison.json", row)
            rows.append(row)
            progress(
                "shared_allocation_replay_completed",
                strategy=strategy,
                model=model,
                matched=row["full_account_match"],
                first_difference=row["first_difference"],
            )
            del baseline, replayed, report
        del snapshot
        gc.collect()
    passed = all(
        row["full_account_match"] and (not row["flag_witness"] or row["flag_witness"]["passes"])
        for row in rows
    )
    write(
        out / "parity-results.json",
        {"baseline": b0["baseline_id"], "passed": passed, "cases": rows},
    )
    return passed


def statistics(out: Path) -> None:
    if not (out / "evaluation-plan.json").is_file() or not (out / "replay-results.json").is_file():
        raise ValueError(
            "Statistics requires the original frozen evaluation plan and replay results"
        )
    binding = json.loads((out / "source-binding.json").read_text())
    plan_ref = next(
        item for item in binding["files"] if Path(item["path"]).name == "evaluation-plan.json"
    )
    verified = [verify_ref(plan_ref, out / "evaluation-plan.json")]
    config = json.loads((out / "evaluation-plan.json").read_text())
    rows = json.loads((out / "replay-results.json").read_text())
    for row in rows:
        verified.extend(
            verify_ref(row[field]) for field in ("candidate_account", "baseline_account")
        )
    write(
        out / "statistics-input-binding.json",
        {
            "verified_inputs": verified,
            "replay_source_binding": ref(out / "source-binding.json"),
            "replay_results": ref(out / "replay-results.json"),
            "statistics_runner": ref(Path(__file__)),
            "statistics_engine": ref(ROOT / "sequoia_x/research/statistics.py"),
        },
    )
    summaries = []
    for row in rows:
        candidate = PortfolioResult.model_validate_json(
            Path(row["candidate_account"]["path"]).read_text()
        )
        baseline = PortfolioResult.model_validate_json(
            Path(row["baseline_account"]["path"]).read_text()
        )
        if points(candidate) != row["candidate"] or points(baseline) != row["baseline"]:
            raise ValueError("Replay point estimates and statistical accounts differ")
        calendar = tuple(day.date for day in baseline.daily_nav)
        assert calendar == tuple(day.date for day in candidate.daily_nav)
        for block_sessions in config["statistics"]["block_sessions"]:
            progress(
                "paired_statistics_started",
                strategy=row["strategy"],
                model=row["cash_model"],
                block=block_sessions,
            )
            summary = summarize_dependence(
                calendar,
                tuple(day.daily_net_return for day in candidate.daily_nav),
                tuple(day.daily_net_return for day in baseline.daily_nav),
                closed_trades(candidate),
                closed_trades(baseline),
                ResamplingPlan(
                    block_sessions=block_sessions,
                    resamples=config["statistics"]["resamples"],
                    seed=config["statistics"]["seed"],
                ),
                confidence_level=config["statistics"]["confidence_level"],
                family_size=config["statistics"]["family_size"],
            )
            value = {
                "strategy": row["strategy"],
                "cash_model": row["cash_model"],
                "block_sessions": block_sessions,
                "summary": summary.model_dump(mode="json"),
                "credible_achieved_power": None,
                "independent_final_confirmation": False,
                "adoption_asserted": False,
                "degenerate_paired_delta_is_identity_not_generalization": row["daily_nav_identical"]
                and row["closed_trades_identical"],
            }
            write(
                out / row["cash_model"] / row["strategy"] / f"paired-block{block_sessions}.json",
                value,
            )
            summaries.append(value)
            progress(
                "paired_statistics_completed",
                strategy=row["strategy"],
                model=row["cash_model"],
                block=block_sessions,
                return_delta=summary.return_delta.model_dump(),
                win_delta=summary.win_rate_delta.model_dump() if summary.win_rate_delta else None,
            )
    write(out / "statistics-results.json", summaries)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument(
        "--phase",
        choices=("replay", "statistics"),
        required=True,
        help="replay checks B0 parity; statistics reads the original frozen comparison inputs",
    )
    args = parser.parse_args()
    if args.phase == "replay":
        if not replay(args.out):
            raise SystemExit(1)
    else:
        statistics(args.out)


if __name__ == "__main__":
    main()
