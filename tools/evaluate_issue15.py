"""Regenerate sealed B0 signals and verify their shared-account replay.

Parity runs the delivered MA and flag rules against each verified snapshot, then
uses those generated signals through the published portfolio entry point. Outputs
go to a new directory. The statistics phase still verifies earlier comparison files.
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
from sequoia_x.research.flag import replay_flag_signals  # noqa: E402
from sequoia_x.research.portfolio import (  # noqa: E402
    PortfolioPolicy,
    PortfolioResult,
    run_portfolio,
)
from sequoia_x.research.protocol import DateWindow, FrozenModel, FrozenProtocol  # noqa: E402
from sequoia_x.research.replay import (  # noqa: E402
    ExecutionPolicy,
    Signal,
    replay_ma_signals,
)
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


def generate_signals(
    snapshot: DatasetSnapshot, strategy: str, window: DateWindow
) -> tuple[Signal, ...]:
    """按封存生成命令的同一窗口重新执行交付版本的策略规则。"""
    if strategy == "ma":
        generated = replay_ma_signals(snapshot, through=window.end)
    elif strategy == "flag":
        generated = replay_flag_signals(snapshot, through=window.end).signals
    else:
        raise ValueError(f"Unsupported B0 strategy: {strategy}")
    return tuple(signal for signal in generated if window.start <= signal.signal_date <= window.end)


def signal_diagnostic(baseline: tuple[Signal, ...], generated: tuple[Signal, ...]) -> dict:
    """保留可复现的信号差异；完整数据仍分别保存在账户和生成信号文件中。"""
    baseline_ids = {signal.signal_id for signal in baseline}
    generated_ids = {signal.signal_id for signal in generated}
    missing = [signal for signal in baseline if signal.signal_id not in generated_ids]
    extra = [signal for signal in generated if signal.signal_id not in baseline_ids]
    limit = 20
    return {
        "baseline_signal_count": len(baseline),
        "generated_signal_count": len(generated),
        "order_matches": baseline == generated,
        "multiset_matches": sorted(signal.signal_id for signal in baseline)
        == sorted(signal.signal_id for signal in generated),
        "missing_from_generated_count": len(missing),
        "extra_generated_count": len(extra),
        "missing_from_generated": [signal.model_dump(mode="json") for signal in missing[:limit]],
        "extra_generated": [signal.model_dump(mode="json") for signal in extra[:limit]],
        "truncated": len(missing) > limit or len(extra) > limit,
    }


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
    protected_roots = (b0_root.resolve(), sealed_root.resolve())
    if any(out.resolve().is_relative_to(root) for root in protected_roots):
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
        ROOT / "sequoia_x/research/dataset.py",
        ROOT / "sequoia_x/research/entry_allocation.py",
        ROOT / "sequoia_x/research/flag.py",
        ROOT / "sequoia_x/research/portfolio.py",
        ROOT / "sequoia_x/research/protocol.py",
        ROOT / "sequoia_x/research/replay.py",
        ROOT / "sequoia_x/research/statistics.py",
        ROOT / "sequoia_x/planning/approval.py",
        ROOT / "sequoia_x/planning/daily.py",
        ROOT / "sequoia_x/planning/models.py",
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
            generated_signals = generate_signals(snapshot, strategy, baseline.window)
            signals_match = baseline.signals == generated_signals
            progress("shared_allocation_replay_started", strategy=strategy, model=model)
            replayed = run_portfolio(
                snapshot,
                protocol,
                ExecutionPolicy.model_validate(report["execution_policy"]),
                PortfolioPolicy.model_validate(report["selection_policy"]),
                signals=generated_signals,
                benchmark={item.date: item.nav for item in baseline.benchmark},
                window=baseline.window,
            )
            case = out / model / strategy
            case.mkdir(parents=True)
            generated_signals_path = case / "generated-signals.json"
            write(
                generated_signals_path,
                [signal.model_dump(mode="json") for signal in generated_signals],
            )
            account_path = case / "account.json"
            with account_path.open("x", encoding="utf8") as stream:
                stream.write(replayed.model_dump_json() + "\n")
            witness = flag_witness(replayed) if strategy == "flag" else None
            full_account_match = baseline == replayed
            strategy_version_match = baseline.strategy_version == protocol.protocol.strategy_version
            row = {
                "strategy": strategy,
                "strategy_version": baseline.strategy_version,
                "protocol_strategy_version": protocol.protocol.strategy_version,
                "strategy_version_match": strategy_version_match,
                "cash_model": model,
                "symbols": len(snapshot.manifest.symbols),
                "window": baseline.window.model_dump(mode="json"),
                "generated_signal_count": len(generated_signals),
                "baseline_signal_count": len(baseline.signals),
                "closed_trades": replayed.metrics.closed_trades,
                "sessions": len(replayed.daily_nav),
                "portfolio_net_return": replayed.metrics.portfolio_net_return,
                "baseline_portfolio_net_return": baseline.metrics.portfolio_net_return,
                "signals_match": signals_match,
                "evidence_kind": "historical_simulation",
                "source_evidence_kind": replayed.evidence_kind,
                "signal_generator": (
                    "sequoia_x.research.replay.replay_ma_signals"
                    if strategy == "ma"
                    else "sequoia_x.research.flag.replay_flag_signals"
                ),
                "signal_diagnostic": signal_diagnostic(baseline.signals, generated_signals),
                "filled_buys": len(buy_fills(replayed)),
                "buy_fills_match": buy_fills(baseline) == buy_fills(replayed),
                "daily_cash_nav_match": [
                    (day.date, day.cash, day.nav) for day in baseline.daily_nav
                ]
                == [(day.date, day.cash, day.nav) for day in replayed.daily_nav],
                "full_account_match": full_account_match,
                "different_account_fields": [
                    field
                    for field in PortfolioResult.model_fields
                    if getattr(baseline, field) != getattr(replayed, field)
                ],
                "first_difference": first_difference(baseline, replayed),
                "flag_witness": witness,
                "baseline_account": account_ref,
                "generated_signals": ref(generated_signals_path),
                "replayed_account": ref(account_path),
                "snapshot": snapshot_ref,
            }
            write(case / "comparison.json", row)
            rows.append(row)
            progress(
                "shared_allocation_replay_completed",
                strategy=strategy,
                model=model,
                signals_match=signals_match,
                generated_signals=len(generated_signals),
                baseline_signals=len(baseline.signals),
                matched=row["full_account_match"],
                first_difference=row["first_difference"],
            )
            del baseline, replayed, report
        del snapshot
        gc.collect()
    passed = all(
        row["strategy_version_match"]
        and row["signals_match"]
        and row["full_account_match"]
        and (not row["flag_witness"] or row["flag_witness"]["passes"])
        for row in rows
    )
    write(
        out / "parity-results.json",
        {
            "baseline": b0["baseline_id"],
            "evidence_kind": "historical_simulation",
            "passed": passed,
            "cases": rows,
        },
    )
    return passed


def validate_replay_row_set(rows: object, plan: dict) -> None:
    strategies = plan.get("strategies")
    cash_models = plan.get("cash_models")
    if (
        not isinstance(strategies, list)
        or not strategies
        or not all(isinstance(value, str) and value for value in strategies)
        or not isinstance(cash_models, list)
        or not cash_models
        or not all(isinstance(value, str) and value for value in cash_models)
        or len(set(strategies)) != len(strategies)
        or len(set(cash_models)) != len(cash_models)
    ):
        raise ValueError("Evaluation plan has invalid strategies or cash_models")
    if not isinstance(rows, list):
        raise ValueError("Replay result rows must be a JSON array")
    actual_pairs = []
    for index, row in enumerate(rows):
        if (
            not isinstance(row, dict)
            or not isinstance(row.get("strategy"), str)
            or not isinstance(row.get("cash_model"), str)
        ):
            raise ValueError(f"Replay result row {index} has no strategy/cash_model pair")
        actual_pairs.append((row["strategy"], row["cash_model"]))
    expected_pairs = sorted(
        (strategy, cash_model) for strategy in strategies for cash_model in cash_models
    )
    actual_pairs.sort()
    if actual_pairs == expected_pairs:
        return
    expected_set, actual_set = set(expected_pairs), set(actual_pairs)
    raise ValueError(
        "Replay result rows must exactly match evaluation-plan strategies x cash_models; "
        f"missing={sorted(expected_set - actual_set)}, "
        f"extra={sorted(actual_set - expected_set)}, "
        f"duplicates={sorted({pair for pair in actual_pairs if actual_pairs.count(pair) > 1})}"
    )


def verify_frozen_input_fingerprint(out: Path, path: Path, prior_field: str) -> None:
    manifest_path = out / "SAVE-MANIFEST.json"
    if manifest_path.is_file():
        manifest = json.loads(manifest_path.read_text())
        verified_path = out / "SAVE-VERIFIED.json"
        if verified_path.is_file():
            verified = json.loads(verified_path.read_text())
            expected_manifest = verified.get("manifest_sha256")
            if expected_manifest is None and isinstance(verified.get("manifest"), dict):
                expected_manifest = verified["manifest"].get("sha256")
            if expected_manifest is None and isinstance(verified.get("verification"), dict):
                expected_manifest = verified["verification"].get("manifest_sha256")
            actual_manifest = hashlib.sha256(manifest_path.read_bytes()).hexdigest()
            if expected_manifest is not None and expected_manifest != actual_manifest:
                raise ValueError(f"Sealed manifest SHA256 mismatch: {manifest_path}")
        entries = [
            item
            for item in manifest.get("files", [])
            if isinstance(item, dict)
            and isinstance(item.get("relative_path"), str)
            and Path(item["relative_path"]).as_posix() == path.name
        ]
        if len(entries) != 1:
            raise ValueError(f"Sealed manifest must contain one {path.name} entry")
        verify_ref(entries[0], path)

    prior_path = out / "statistics-input-binding.json"
    if prior_path.is_file():
        prior = json.loads(prior_path.read_text())
        expected = prior.get(prior_field)
        if expected is not None:
            if not isinstance(expected, dict):
                raise ValueError(f"Prior statistics binding has invalid {prior_field}")
            verify_ref(expected, path)


def statistics(out: Path) -> None:
    if not (out / "evaluation-plan.json").is_file() or not (out / "replay-results.json").is_file():
        raise ValueError(
            "Statistics requires the original frozen evaluation plan and replay results"
        )
    source_binding_path = out / "source-binding.json"
    verify_frozen_input_fingerprint(out, source_binding_path, "replay_source_binding")
    binding = json.loads(source_binding_path.read_text())
    plan_ref = next(
        item for item in binding["files"] if Path(item["path"]).name == "evaluation-plan.json"
    )
    verified = [verify_ref(plan_ref, out / "evaluation-plan.json")]
    config = json.loads((out / "evaluation-plan.json").read_text())
    result_path = out / "replay-results.json"
    verify_frozen_input_fingerprint(out, result_path, "replay_results")
    rows = json.loads(result_path.read_text())
    validate_replay_row_set(rows, config)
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
