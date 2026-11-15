"""Replay issue #15's actual allocation rule against the frozen descriptive B0.

This is an offline, conditional historical diagnostic, not strategy admission.
Signals, execution, exits, corporate actions and costs stay fixed. The treatment
uses the same EntryAllocator as generate_plan; no approval or data flag is faked.
The real plan-entry compatibility check is reported separately.
"""

from __future__ import annotations

import argparse
import gc
import hashlib
import json
import random
import shutil
import subprocess
import sys
import time
from collections import Counter, defaultdict
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from typing import TypeVar

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from sequoia_x.planning.allocation import EntryAllocator  # noqa: E402
from sequoia_x.planning.daily import MARKET_ZONE, generate_plan  # noqa: E402
from sequoia_x.planning.models import AccountSnapshot, MarketSnapshot, PlanRequest  # noqa: E402
from sequoia_x.research.dataset import (  # noqa: E402
    CorporateAction,
    DailyBar,
    DatasetManifest,
    DatasetSnapshot,
    SecurityState,
)
from sequoia_x.research.portfolio import (  # noqa: E402
    PortfolioOrder,
    PortfolioPolicy,
    PortfolioResult,
    _SharedAccount,
)
from sequoia_x.research.protocol import FrozenModel, FrozenProtocol  # noqa: E402
from sequoia_x.research.registry import ResearchRegistry  # noqa: E402
from sequoia_x.research.replay import ExecutionPolicy, validate_execution_policy  # noqa: E402
from sequoia_x.research.statistics import (  # noqa: E402
    ClosedTrade,
    ResamplingPlan,
    load_report,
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


class PlanAllocationAccount(_SharedAccount):
    """Change close-time allocation only; retain the original opening execution engine."""

    def _issue_orders(self, session: date, nav: Decimal) -> None:
        candidates = sorted(
            (signal for signal in self.signals if signal.signal_date == session),
            key=lambda signal: (signal.symbol, signal.signal_id),
        )
        if self.selection.selection == "seeded_shuffle":
            random.Random(f"{self.selection.seed}:{session.isoformat()}").shuffle(candidates)
        occupied = {lot.signal.symbol for lot in self.lots.values() if lot.quantity}
        occupied.update(
            order.symbol
            for order in self.orders
            if order.side == "buy" and order.status == "pending"
        )
        symbol_budgets: dict[str, Decimal] = defaultdict(Decimal)
        for lot in self.lots.values():
            bar = self._bar(lot.signal.symbol, session)
            if lot.quantity and bar and bar.close is not None and bar.status == "trading":
                symbol_budgets[lot.signal.symbol] += Decimal(str(bar.close)) * lot.quantity
        for order in self.orders:
            if order.side == "buy" and order.status == "pending":
                symbol_budgets[order.symbol] += Decimal(str(order.cash_budget))
        allocator = EntryAllocator(
            self.frozen.protocol.trading,
            self.selection.daily_entry_slots,
            nav=float(nav),
            available_cash=float(self.cash - self._reserved()),
            occupied=occupied,
            recorded_signals={order.signal_id for order in self.orders}
            | {lot.signal.signal_id for lot in self.lots.values() if lot.quantity},
            symbol_budgets=symbol_budgets,
        )
        next_session = next((day for day in self.snapshot.calendar if day > session), None)
        for signal in candidates:
            bar = self._bar(signal.symbol, session)
            state = self.snapshot.state_at(signal.symbol, session)
            reason = "next_session_day"
            allocation = None
            if bar is None or bar.close is None or bar.price_basis != "raw" or state is None:
                reason = "missing_signal_close_or_state"
            elif not state.listed or state.suspended or bar.status != "trading":
                reason = "signal_session_not_tradable"
            else:
                allocation = allocator.propose(signal.symbol, signal.signal_id, bar.close)
                if allocation.reasons:
                    reason = allocation.reasons[0]
            accepted = reason == "next_session_day"
            if accepted:
                assert allocation is not None
                allocator.reserve(signal.symbol, allocation)
            self.orders.append(
                PortfolioOrder(
                    order_id="buy:" + signal.signal_id,
                    trade_id=self.lots[signal.signal_id].trade_id,
                    signal_id=signal.signal_id,
                    episode_id=signal.episode_id,
                    symbol=signal.symbol,
                    side="buy",
                    created_on=session,
                    scheduled_for=next_session,
                    requested_quantity=allocation.quantity if allocation else 0,
                    filled_quantity=0,
                    frozen_cash=float(allocation.cash_budget) if accepted and allocation else 0,
                    cash_budget=float(allocation.cash_budget) if accepted and allocation else 0,
                    status="pending" if accepted else "rejected",
                    reason=reason,
                    attempt_count=0,
                )
            )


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


def entry_probe(snapshot: DatasetSnapshot, b0: dict, original_dir: Path, out: Path) -> list[dict]:
    # Use an actual historical close with a known following calendar session.
    # This is an input-compatibility probe, not a claim that B0 was known on that date.
    on = snapshot.calendar[-2]
    as_of = datetime.combine(on, datetime.min.time(), MARKET_ZONE).replace(hour=18)
    clipped = snapshot.model_copy(
        update={
            "manifest": snapshot.manifest.model_copy(update={"end": on, "as_of": on}),
            "bars": tuple(
                bar for bar in snapshot.bars if bar.date <= on and bar.available_on <= on
            ),
            "states": tuple(
                state
                for state in snapshot.states
                if state.effective_date <= on and state.available_on <= on
            ),
            "actions": tuple(action for action in snapshot.actions if action.available_on <= on),
        }
    )
    registry_path = out / "probe-registry.sqlite"
    shutil.copyfile(original_dir / "scratch-protocols.sqlite", registry_path)
    registry = ResearchRegistry(registry_path)
    outputs = []
    for member in b0["members"]:
        source = member["cash_models"][0]
        protocol = FrozenProtocol.model_validate_json(
            Path(
                json.loads(Path(source["report"]["path"]).read_text())["frozen_protocol"]["path"]
            ).read_text()
        )
        error = None
        report = None
        try:
            report = load_report(source["report"]["path"], source["report"]["sha256"])
        except ValueError as failure:
            error = str(failure)
        plan = generate_plan(
            registry,
            PlanRequest(study_id=protocol.protocol.study_id, signal_date=on, data_cutoff=as_of),
            market=MarketSnapshot(snapshot=clipped, as_of=as_of),
            account=AccountSnapshot(
                account_id="historical-compatibility-probe-explicit-empty-account",
                source="explicit 100000 yuan empty-account probe; not a real broker account",
                evidence_kind="manual",
                as_of=as_of,
                complete=True,
                available_cash=100000,
                nav=100000,
                positions=(),
                orders=(),
            ),
            report=report,
            input_errors=("B0 report schema rejected; see probe error",) if error else (),
        )
        write(out / f"entry-probe-{member['strategy']}.json", plan.model_dump(mode="json"))
        outputs.append(
            {
                "strategy": member["strategy"],
                "date": str(on),
                "status": plan.status,
                "report_schema_accepted": report is not None,
                "report_error": error,
                "adopted_records": sum(
                    decision.status == "adopted"
                    for decision in registry.decisions(protocol.protocol.study_id)
                ),
                "priced_orders": sum(
                    item.order is not None and item.order.planned_quantity > 0
                    for item in plan.items
                ),
                "screened_symbols": len([item for item in plan.items if item.kind == "candidate"]),
                "next_session_rules_supplied": 0,
                "historical_probe_not_prospective_deployment": True,
            }
        )
    write(out / "production-entry-probe.json", outputs)
    return outputs


def replay(out: Path) -> None:
    b0_path = ROOT / "data/research-runs/b0-metrics-20261115/B0.json"
    b0 = json.loads(b0_path.read_text())
    original = ROOT / "data/research-runs/b0-live-20261115/historical-validation/full1700-v3"
    sealed_root = original.parents[1]
    manifest = json.loads((sealed_root / "SAVE-MANIFEST.json").read_text())
    sealed_files = {row["relative_path"]: row for row in manifest["files"]}
    source_files = [ref(b0_path), ref(Path(__file__)), ref(out / "evaluation-plan.json")]
    for path in (ROOT / "sequoia_x/planning/allocation.py", ROOT / "sequoia_x/planning/daily.py"):
        source_files.append(ref(path))
    write(
        out / "source-binding.json",
        {
            "files": source_files,
            "working_diff": subprocess.check_output(
                ["git", "diff", "--", "sequoia_x/planning/daily.py"], cwd=ROOT, text=True
            ),
            "analysis_only_ijson": "3.6.0, temporary external dependency; no uv.lock change",
        },
    )
    rows = []
    for cash_model in ("min", "max"):
        start = time.monotonic()
        snapshot_path = original / cash_model / "snapshot.json"
        frozen_ref = sealed_files[str(snapshot_path.relative_to(sealed_root))]
        actual_ref = ref(snapshot_path)
        assert actual_ref["sha256"] == frozen_ref["sha256"]
        snapshot = load_snapshot(snapshot_path)
        progress("snapshot_verified", model=cash_model, seconds=time.monotonic() - start)
        if cash_model == "min":
            entry_probe(snapshot, b0, original, out)
            progress("production_entry_probe_completed")
        for member in b0["members"]:
            strategy = member["strategy"]
            source = next(row for row in member["cash_models"] if row["cash_model"] == cash_model)
            assert ref(Path(source["account"]["path"]))["sha256"] == source["account"]["sha256"]
            assert ref(Path(source["report"]["path"]))["sha256"] == source["report"]["sha256"]
            archived = PortfolioResult.model_validate_json(
                Path(source["account"]["path"]).read_text()
            )
            report = json.loads(Path(source["report"]["path"]).read_text())
            protocol_ref = report["frozen_protocol"]
            assert ref(Path(protocol_ref["path"]))["sha256"] == protocol_ref["sha256"]
            frozen = FrozenProtocol.model_validate_json(Path(protocol_ref["path"]).read_text())
            execution = ExecutionPolicy.model_validate(report["execution_policy"])
            selection = PortfolioPolicy.model_validate(report["selection_policy"])
            validate_execution_policy(frozen, execution)
            assert frozen.protocol.data_snapshot_id == snapshot.snapshot_id
            assert frozen.protocol.universe == snapshot.manifest.universe_id
            assert archived.execution_policy_id == execution.policy_id
            assert archived.selection_policy_id == selection.policy_id
            calendar = tuple(day.date for day in archived.daily_nav)
            arguments = (
                snapshot,
                frozen,
                execution,
                selection,
                archived.window,
                calendar,
                archived.signals,
                archived.benchmark,
            )
            case_out = out / cash_model / strategy
            progress("baseline_rerun_started", strategy=strategy, cash_model=cash_model)
            baseline = _SharedAccount(*arguments).run()
            if baseline != archived:
                fields = [
                    field
                    for field in PortfolioResult.model_fields
                    if getattr(baseline, field) != getattr(archived, field)
                ]
                raise ValueError(f"Baseline rerun differs from archive: {fields}")
            progress("baseline_exactly_reproduced", strategy=strategy, cash_model=cash_model)
            candidate = PlanAllocationAccount(*arguments).run()
            case_out.mkdir(parents=True, exist_ok=True)
            with (case_out / "candidate-account.json").open("x", encoding="utf8") as stream:
                stream.write(candidate.model_dump_json() + "\n")
            c, b = points(candidate), points(baseline)
            difference = {
                field: c[field] - b[field]
                for field in (
                    "net_win_rate",
                    "net_expectancy_yuan",
                    "portfolio_net_return",
                    "annualized_net_return",
                    "max_drawdown",
                    "total_costs_yuan",
                    "filled_entries",
                    "closed_trades",
                )
                if c[field] is not None and b[field] is not None
            }
            baseline_fills = [
                fill.model_dump(mode="json") for fill in baseline.fills if fill.quantity
            ]
            candidate_fills = [
                fill.model_dump(mode="json") for fill in candidate.fills if fill.quantity
            ]
            # Rejected-plan labels may differ; compare filled cash flows separately.
            fills_identical = baseline_fills == candidate_fills
            row = {
                "strategy": strategy,
                "cash_model": cash_model,
                "baseline_archive_exactly_reproduced": True,
                "baseline_account": source["account"],
                "snapshot": actual_ref,
                "candidate_account": ref(case_out / "candidate-account.json"),
                "baseline": b,
                "candidate": c,
                "candidate_minus_baseline": difference,
                "filled_cashflows_identical": fills_identical,
                "daily_nav_identical": baseline.daily_nav == candidate.daily_nav,
                "closed_trades_identical": closed_trades(baseline) == closed_trades(candidate),
                "candidate_rejection_counts": dict(
                    Counter(
                        order.reason
                        for order in candidate.orders
                        if order.side == "buy" and order.status == "rejected"
                    )
                ),
                "interpretation": (
                    "conditional allocation replay; not actual approved daily orders"
                ),
                "declaration_timing": (
                    "intents at close; verified current-session bounds at opening; "
                    "no future OHLC in close allocation"
                ),
            }
            write(case_out / "comparison.json", row)
            rows.append(row)
            progress(
                "allocation_replay_completed", strategy=strategy, model=cash_model, delta=difference
            )
            del archived, baseline, candidate, arguments
            gc.collect()
        del snapshot
        gc.collect()
    write(out / "replay-results.json", rows)


def statistics(out: Path) -> None:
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
    parser.add_argument("--phase", choices=("replay", "statistics"), required=True)
    args = parser.parse_args()
    assert (args.out / "evaluation-plan.json").is_file(), "Freeze evaluation plan before running"
    if args.phase == "replay":
        replay(args.out)
    else:
        statistics(args.out)


if __name__ == "__main__":
    main()
