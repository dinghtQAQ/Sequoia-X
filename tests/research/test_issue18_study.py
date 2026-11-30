import hashlib
import json
from dataclasses import replace
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

import tools.evaluate_issue18 as tool
from sequoia_x.research.dataset import DailyBar, DatasetManifest, DatasetSnapshot
from sequoia_x.research.entry_rules import EntryRule
from sequoia_x.research.portfolio import (
    BenchmarkDay,
    DailyAccount,
    PortfolioCoverage,
    PortfolioFill,
    PortfolioMetrics,
    PortfolioOrder,
    PortfolioPolicy,
    PortfolioResult,
    PortfolioTrade,
)
from sequoia_x.research.protocol import DateWindow, FrozenProtocol
from sequoia_x.research.replay import ExecutionPolicy, FeeSchedule, Signal
from tools.evaluate_issue17 import SourceCase

ROOT = Path(__file__).resolve().parents[2]


def _plan() -> dict:
    return json.loads((ROOT / "examples/research_issue18_entry.json").read_text())


def _policy() -> PortfolioPolicy:
    return PortfolioPolicy(selection="symbol_order", daily_entry_slots=5, seed=20261114)


def _execution() -> ExecutionPolicy:
    return ExecutionPolicy(
        fees=(
            FeeSchedule(
                effective_from=date(2024, 1, 1),
                commission_rate=0.0003,
                min_commission=5,
                stamp_tax_rate=0.0005,
                transfer_fee_rate=0.00001,
            ),
        ),
        max_order_quantity=1_000_000,
        slippage_bps=10,
        max_volume_participation=0.01,
        volume_model="daily_volume_upper_bound",
    )


def _protocol(selection: PortfolioPolicy, execution: ExecutionPolicy) -> FrozenProtocol:
    return FrozenProtocol.model_validate(
        {
            "protocol_id": "sealed-source",
            "revision": 1,
            "parent_id": None,
            "frozen_at": "2026-11-14T20:19:14Z",
            "protocol": {
                "study_id": "historical-diagnostic",
                "hypothesis": "Historical diagnostics against idle cash",
                "strategy_version": "ma-existing-fixed-rules-v1",
                "comparison_version": "idle-cash-v1",
                "comparison_role": "initial_reference",
                "universe": "sealed-universe",
                "data_snapshot_id": "sealed-snapshot",
                "data_cutoff": "2026-11-06",
                "train": {"start": "2024-01-02", "end": "2024-12-31"},
                "validation": {"start": "2025-01-01", "end": "2025-06-30"},
                "final_test": {"start": "2025-07-01", "end": "2026-11-06"},
                "final_test_status": "unknown",
                "benchmark": "archived idle cash series",
                "trading": {
                    "initial_capital": 100_000,
                    "max_position_fraction": 0.2,
                    "max_positions": 5,
                    "entry_order_time": "next_session_open_limit",
                    "fees": [f"execution_policy:{execution.policy_id}"],
                    "slippage": f"execution_policy:{execution.policy_id}",
                    "capacity": f"selection_policy:{selection.policy_id}",
                    "repeat_signal_policy": "ignore_while_open",
                },
                "acceptance": {
                    "primary_return": "annualized_net_return",
                    "minimum_return_delta": 0.02,
                    "minimum_win_rate": 0.5,
                    "minimum_win_rate_delta": None,
                    "max_drawdown": 0.2,
                    "max_open_exposure": 1,
                },
            },
        }
    )


def _source(plan: dict) -> SourceCase:
    selection, execution = _policy(), _execution()
    return SourceCase(
        member_id="B0-MA-20261115-v1",
        references={},
        protocol=_protocol(selection, execution),
        execution=execution,
        neutral=selection,
    )


def _family(plan: dict, version: str = "ma-existing-fixed-rules-v1") -> tuple[str, ...]:
    return tuple(
        tool.candidate_version(version, spec.cash_model, spec.cost_id, spec.kind)
        for spec in tool.comparison_specs(plan)
    )


def _account(
    *,
    signals: tuple[Signal, ...],
    daily_nav: tuple[DailyAccount, ...],
    orders: tuple[PortfolioOrder, ...] = (),
    fills: tuple[PortfolioFill, ...] = (),
    trades: tuple[PortfolioTrade, ...] = (),
    selection_policy_id: str | None = None,
    execution_policy_id: str | None = None,
    strategy_version: str = "control",
    protocol_id: str = "source",
) -> PortfolioResult:
    return PortfolioResult(
        protocol_id=protocol_id,
        data_snapshot_id="snapshot",
        strategy_version=strategy_version,
        implementation_version="same-engine",
        execution_policy_id=execution_policy_id or _execution().policy_id,
        selection_policy_id=selection_policy_id or _policy().policy_id,
        evidence_kind="synthetic",
        data_qualified=True,
        execution_qualified=True,
        execution_reasons=(),
        qualification_reasons=(),
        initial_capital=100_000,
        window=DateWindow(start=daily_nav[0].date, end=daily_nav[-1].date),
        signals=signals,
        daily_nav=daily_nav,
        benchmark=tuple(
            BenchmarkDay(date=day.date, nav=100_000, daily_net_return=0) for day in daily_nav
        ),
        orders=orders,
        fills=fills,
        trades=trades,
        metrics=PortfolioMetrics(),
        coverage=PortfolioCoverage(
            total_sessions=len(daily_nav),
            raw_signal_count=len(signals),
            signal_dates=tuple(sorted({signal.signal_date for signal in signals})),
            accepted_entry_orders=sum(order.side == "buy" for order in orders),
            filled_entries=sum(trade.entry_date is not None for trade in trades),
            unfilled_entries=sum(trade.entry_date is None for trade in trades),
            closed_trade_count=sum(trade.status == "closed" for trade in trades),
            open_lots=sum(trade.status == "open" for trade in trades),
            stale_valuation_dates=(),
        ),
    )


def _days() -> tuple[DailyAccount, ...]:
    return tuple(
        DailyAccount(
            date=day,
            cash=100_000,
            available_cash=100_000,
            frozen_cash=0,
            market_value=0,
            receivables_value=0,
            nav=100_000,
            daily_net_return=0,
            open_exposure=0,
            costs=0,
        )
        for day in (
            date(2025, 1, 2),
            date(2025, 1, 3),
            date(2025, 1, 6),
            date(2025, 1, 7),
        )
    )


def _order(signal: Signal, *, created_on: date, scheduled_for: date | None) -> PortfolioOrder:
    no_order = scheduled_for is None
    return PortfolioOrder(
        order_id="buy:" + signal.signal_id,
        trade_id="lot:" + signal.signal_id,
        signal_id=signal.signal_id,
        episode_id=None,
        symbol=signal.symbol,
        side="buy",
        created_on=created_on,
        scheduled_for=scheduled_for,
        requested_quantity=0 if no_order else 100,
        filled_quantity=0 if no_order else 100,
        frozen_cash=0,
        cash_budget=0 if no_order else 1_000,
        submitted_quantity=0 if no_order else 100,
        status="rejected" if no_order else "filled",
        reason="entry_rule_no_trigger" if no_order else "next_session_day",
        attempt_count=0 if no_order else 1,
    )


def _fill(signal: Signal, *, session: date, price: float) -> PortfolioFill:
    return PortfolioFill(
        session=session,
        symbol=signal.symbol,
        side="buy",
        requested_quantity=100,
        submitted_quantity=100,
        quantity=100,
        limit_price=price,
        market_price=price,
        price=price,
        gross=price * 100,
        cash_delta=-price * 100,
        reason="daily_volume_is_simulation_upper_bound",
        status="filled",
        order_id="buy:" + signal.signal_id,
        trade_id="lot:" + signal.signal_id,
        signal_id=signal.signal_id,
    )


def test_plan_is_hash_locked_and_defines_the_complete_matrix() -> None:
    plan = _plan()
    path = ROOT / "examples/research_issue18_entry.json"
    assert hashlib.sha256(path.read_bytes()).hexdigest() == tool.PLAN_SHA256
    tool.validate_plan(plan)
    specs = tool.comparison_specs(plan)
    assert len(specs) == 16
    assert {(item.cash_model, item.strategy, item.cost_id, item.kind) for item in specs} == {
        (cash, strategy, cost, kind)
        for cash in ("min", "max")
        for strategy in ("ma", "flag")
        for cost in ("original", "2x")
        for kind in ("breakout_close", "pullback_close")
    }
def test_plan_rejects_an_incomplete_matrix() -> None:
    plan = _plan()
    plan["entry_candidates"].pop()
    with pytest.raises(ValueError, match="matrix"):
        tool.validate_plan(plan)


def test_actual_source_terms_match_the_frozen_account_terms() -> None:
    plan, source = _plan(), _source(_plan())
    tool.require_source_terms(source, plan)
    trading = source.protocol.protocol.trading.model_copy(update={"initial_capital": 100_001})
    changed = replace(
        source,
        protocol=source.protocol.model_copy(
            update={
                "protocol": source.protocol.protocol.model_copy(update={"trading": trading})
            }
        ),
    )
    with pytest.raises(ValueError, match="initial_capital"):
        tool.require_source_terms(changed, plan)


def test_cost_policy_doubles_every_cost_rate_and_keeps_capacity() -> None:
    source = _execution()
    plan = _plan()
    original = tool.cost_execution_policy(source, plan["cost_scenarios"][0])
    stressed = tool.cost_execution_policy(source, plan["cost_scenarios"][1])
    assert original == source
    fee, stressed_fee = source.fees[0], stressed.fees[0]
    assert stressed_fee.commission_rate == pytest.approx(fee.commission_rate * 2)
    assert stressed_fee.min_commission == fee.min_commission * 2
    assert stressed_fee.stamp_tax_rate == pytest.approx(fee.stamp_tax_rate * 2)
    assert stressed_fee.transfer_fee_rate == pytest.approx(fee.transfer_fee_rate * 2)
    assert stressed.slippage_bps == source.slippage_bps * 2
    assert stressed.max_volume_participation == source.max_volume_participation
    assert stressed.max_order_quantity == source.max_order_quantity
    with pytest.raises(ValueError, match="capacity"):
        tool.cost_execution_policy(
            source,
            {**plan["cost_scenarios"][1], "max_volume_participation_multiplier": 2},
        )


def test_versions_keep_the_original_baseline_and_name_stress_and_candidates() -> None:
    source = "ma-existing-fixed-rules-v1"
    assert tool.baseline_version(source, "min", "original") == source
    assert tool.baseline_version(source, "max", "2x") == (
        "ma-existing-fixed-rules-v1+issue18-max-2x-neutral"
    )
    assert tool.candidate_version(source, "min", "original", "breakout_close") == (
        "ma-existing-fixed-rules-v1+issue18-min-original-breakout_close"
    )
    with pytest.raises(ValueError, match="kind"):
        tool.candidate_version(source, "min", "original", "neutral")


def test_bound_protocol_changes_only_entry_time_for_the_original_cost_pair() -> None:
    plan, source = _plan(), _source(_plan())
    rule = EntryRule(kind="breakout_close", wait_sessions=3, pullback_bps=None)
    version = tool.candidate_version(
        source.protocol.protocol.strategy_version, "min", "original", rule.kind
    )
    bound = tool.bind_account_protocol(
        source,
        plan,
        source.execution,
        source.protocol.protocol.strategy_version,
        version,
        _family(plan),
        entry_rule=rule,
        plan_sha256=tool.PLAN_SHA256,
    )
    assert bound.parent_id == source.protocol.protocol_id
    assert bound.protocol.strategy_version == version
    assert bound.protocol.comparison_version == source.protocol.protocol.strategy_version
    assert bound.protocol.comparison_role == "initial_reference"
    assert bound.protocol.trading.entry_order_time == (
        f"next_session_open_limit entry_rule:{rule.policy_id}"
    )
    assert bound.protocol.trading.model_dump(exclude={"entry_order_time"}) == (
        source.protocol.protocol.trading.model_dump(exclude={"entry_order_time"})
    )
    assert bound.protocol.statistics.family_members == _family(plan)
    assert bound.protocol.statistics.confidence_level == 0.95
    assert bound.protocol.acceptance.minimum_win_rate_delta is None


def test_stress_baseline_binds_the_2x_execution_policy_without_an_entry_rule() -> None:
    plan, source = _plan(), _source(_plan())
    execution = tool.cost_execution_policy(source.execution, plan["cost_scenarios"][1])
    version = tool.baseline_version(source.protocol.protocol.strategy_version, "min", "2x")
    bound = tool.bind_account_protocol(
        source,
        plan,
        execution,
        source.protocol.protocol.strategy_version,
        version,
        _family(plan),
        entry_rule=None,
    )
    assert bound.protocol.trading.entry_order_time == "next_session_open_limit"
    assert bound.protocol.trading.fees == (f"execution_policy:{execution.policy_id}",)
    assert bound.protocol.trading.slippage == f"execution_policy:{execution.policy_id}"
    assert bound.protocol.strategy_version == version


def test_pair_rejects_changed_selection_or_trading_controls() -> None:
    plan, source = _plan(), _source(_plan())
    rule = EntryRule(kind="pullback_close", wait_sessions=3, pullback_bps=200)
    version = tool.candidate_version(
        source.protocol.protocol.strategy_version, "min", "original", rule.kind
    )
    candidate_protocol = tool.bind_account_protocol(
        source,
        plan,
        source.execution,
        source.protocol.protocol.strategy_version,
        version,
        _family(plan),
        entry_rule=rule,
    )
    signals = (Signal(symbol="600001", signal_date=date(2025, 1, 2)),)
    baseline = _account(
        signals=signals,
        daily_nav=_days(),
        strategy_version=source.protocol.protocol.strategy_version,
    )
    candidate = _account(
        signals=signals,
        daily_nav=_days(),
        selection_policy_id=source.neutral.policy_id,
        strategy_version=version,
        protocol_id=candidate_protocol.protocol_id,
    )
    assert tool.require_paired_experiment(
        baseline, candidate, source.protocol, candidate_protocol
    ) == tuple(day.date for day in _days())
    changed_selection = candidate.model_copy(update={"selection_policy_id": "other"})
    with pytest.raises(ValueError, match="selection"):
        tool.require_paired_experiment(
            baseline, changed_selection, source.protocol, candidate_protocol
        )
    changed_trading = candidate_protocol.protocol.trading.model_copy(
        update={"max_positions": 4}
    )
    changed_protocol = candidate_protocol.model_copy(
        update={
            "protocol": candidate_protocol.protocol.model_copy(update={"trading": changed_trading})
        }
    )
    with pytest.raises(ValueError, match="trading"):
        tool.require_paired_experiment(
            baseline, candidate, source.protocol, changed_protocol
        )
    changed_comparison = candidate_protocol.model_copy(
        update={
            "protocol": candidate_protocol.protocol.model_copy(
                update={"comparison_version": "wrong-baseline"}
            )
        }
    )
    with pytest.raises(ValueError, match="comparison_version"):
        tool.require_paired_experiment(
            baseline, candidate, source.protocol, changed_comparison
        )


def test_entry_diagnostics_counts_events_fills_latency_and_reference_deviation() -> None:
    d1, d2, d3, d4 = (day.date for day in _days())
    signals = (
        Signal(symbol="600001", signal_date=d1),
        Signal(symbol="600002", signal_date=d1),
    )
    baseline = _account(
        signals=signals,
        daily_nav=_days(),
        orders=(
            _order(signals[0], created_on=d1, scheduled_for=d2),
            _order(signals[1], created_on=d1, scheduled_for=d2),
        ),
        fills=(
            _fill(signals[0], session=d2, price=10),
            _fill(signals[1], session=d2, price=20),
        ),
    )
    candidate = _account(
        signals=signals,
        daily_nav=_days(),
        orders=(
            _order(signals[0], created_on=d2, scheduled_for=d3),
            _order(signals[1], created_on=d1, scheduled_for=None),
        ),
        fills=(_fill(signals[0], session=d3, price=10.2),),
    )
    snapshot = DatasetSnapshot(
        manifest=DatasetManifest(
            source="synthetic",
            source_version="v1",
            universe_id="test",
            symbols=("600001", "600002"),
            start=d1,
            end=d4,
            as_of=d4,
            evidence_kind="synthetic",
        ),
        calendar=(d1, d2, d3, d4),
        bars=tuple(
            DailyBar(
                symbol=symbol,
                date=d1,
                available_on=d1,
                open=price,
                high=price,
                low=price,
                close=price,
                volume=1_000_000,
            )
            for symbol, price in (("600001", 10), ("600002", 20))
        ),
    )
    diagnostics = tool.entry_diagnostics(
        snapshot,
        baseline,
        candidate,
        EntryRule(kind="breakout_close", wait_sessions=3, pullback_bps=None),
    )
    candidate_events = diagnostics["candidate"]
    assert candidate_events["triggered_count"] == 1
    assert candidate_events["no_order_count"] == 1
    assert candidate_events["cutoff_unresolved_count"] == 0
    assert candidate_events["pending_actual_order_count"] == 0
    assert candidate_events["attempted_auction_orders"] == 1
    assert candidate_events["attempted_submission_count"] == 1
    assert candidate_events["attempted_zero_submission_count"] == 0
    assert candidate_events["positive_submission_count"] == 1
    assert candidate_events["trigger_latency_counts"] == {"1": 1}
    assert candidate_events["fill_latency_counts"] == {"2": 1}
    assert candidate_events["waiting_reserves_no_cash"] is True
    assert diagnostics["fill_matching"]["matched"] == 1
    assert diagnostics["fill_matching"]["unmatched_candidate_only"] == 0
    assert diagnostics["fill_matching"]["missed"] == 1
    assert diagnostics["fill_rates"]["candidate"]["per_signal"] == 0.5
    assert diagnostics["fill_rates"]["candidate"]["per_submitted_buy_order"] == 1.0
    deviation = diagnostics["matched_fill_price_deviation"]
    assert deviation["matched_fills"] == 1
    assert deviation["mean_bps"] == pytest.approx(200)
    assert "Signal-day raw close" in deviation["denominator"]


def test_entry_diagnostics_separates_cutoff_pending_and_attempted_orders() -> None:
    d1, d2, d3, d4 = (day.date for day in _days())
    signals = (
        Signal(symbol="600001", signal_date=d1),
        Signal(symbol="600002", signal_date=d1),
        Signal(symbol="600003", signal_date=d1),
        Signal(symbol="600004", signal_date=d1),
    )
    cutoff = _order(signals[0], created_on=d4, scheduled_for=None).model_copy(
        update={"reason": "entry_rule_replay_cutoff"}
    )
    pending = _order(signals[1], created_on=d2, scheduled_for=None).model_copy(
        update={
            "requested_quantity": 100,
            "filled_quantity": 0,
            "submitted_quantity": 0,
            "attempt_count": 0,
            "status": "pending",
            "reason": "next_session_day",
        }
    )
    attempted = _order(signals[2], created_on=d2, scheduled_for=d3).model_copy(
        update={
            "requested_quantity": 100,
            "filled_quantity": 0,
            "submitted_quantity": 100,
            "attempt_count": 1,
            "status": "unfilled",
            "reason": "open_at_limit_up",
        }
    )
    rejected = _order(signals[3], created_on=d2, scheduled_for=d3).model_copy(
        update={
            "requested_quantity": 100,
            "filled_quantity": 0,
            "submitted_quantity": 0,
            "attempt_count": 0,
            "status": "rejected",
            "reason": "daily_entry_slots",
            "frozen_cash": 0,
        }
    )
    baseline = _account(
        signals=signals,
        daily_nav=_days(),
        orders=(
            _order(signals[0], created_on=d1, scheduled_for=d2),
            _order(signals[1], created_on=d1, scheduled_for=d2),
            _order(signals[2], created_on=d1, scheduled_for=d2),
            _order(signals[3], created_on=d1, scheduled_for=d2),
        ),
    )
    candidate = _account(
        signals=signals,
        daily_nav=_days(),
        orders=(cutoff, pending, attempted, rejected),
    )
    snapshot = DatasetSnapshot(
        manifest=DatasetManifest(
            source="synthetic",
            source_version="v1",
            universe_id="test",
            symbols=("600001", "600002", "600003", "600004"),
            start=d1,
            end=d4,
            as_of=d4,
            evidence_kind="synthetic",
        ),
        calendar=(d1, d2, d3, d4),
    )

    diagnostics = tool.entry_diagnostics(
        snapshot,
        baseline,
        candidate,
        EntryRule(kind="breakout_close", wait_sessions=3, pullback_bps=None),
    )

    events = diagnostics["candidate"]
    assert events["cutoff_unresolved_count"] == 1
    assert events["pending_actual_order_count"] == 1
    assert events["attempted_auction_orders"] == 1
    assert events["attempted_submission_count"] == 1
    assert events["attempted_zero_submission_count"] == 0
    assert events["positive_submission_count"] == 1
    assert events["rejected_before_auction_count"] == 1
    assert events["no_order_count"] == 1
    assert events["trigger_latency_counts"] == {"1": 3}
    definition = events["cutoff_definition"]
    assert "before the observation window elapsed, with no qualifying close observed" in definition
    assert "confirmed trigger but no executable next-session opening auction" in definition
    assert "scheduled_for=None when the last close triggered" in definition
    assert diagnostics["fill_rates"]["candidate"]["submitted_buy_orders"] == 1
    assert diagnostics["fill_rates"]["candidate"]["per_submitted_buy_order"] == 0


def test_replay_routes_only_candidates_through_entry_portfolio(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = []

    def replay_default(*args, **kwargs):
        calls.append(("default", args, kwargs))
        return "default"

    def replay_entry(*args, **kwargs):
        calls.append(("entry", args, kwargs))
        return "entry"

    monkeypatch.setattr(tool, "run_portfolio", replay_default)
    monkeypatch.setattr(tool, "run_entry_portfolio", replay_entry)
    signal = Signal(symbol="600001", signal_date=date(2025, 1, 2))
    sealed: Any = SimpleNamespace(
        signals=(signal,),
        benchmark=(),
        window=DateWindow(start=date(2025, 1, 2), end=date(2025, 1, 3)),
    )
    rule = EntryRule(kind="breakout_close", wait_sessions=3, pullback_bps=None)
    arguments: tuple[Any, ...] = (object(), object(), object(), object(), sealed)

    assert tool._replay(*arguments) == "default"
    assert tool._replay(*arguments, entry_rule=rule) == "entry"

    assert calls[0][0] == "default"
    assert "entry_rule" not in calls[0][2]
    assert calls[1][0] == "entry"
    assert calls[1][2]["entry_rule"] is rule


def test_evaluate_writes_24_accounts_and_16_comparisons(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "repo"
    plan_path = root / "examples" / tool.PLAN_NAME
    plan_path.parent.mkdir(parents=True)
    plan_content = (ROOT / "examples/research_issue18_entry.json").read_bytes()
    plan_path.write_bytes(plan_content)
    plan_hash = hashlib.sha256(plan_content).hexdigest()
    source_dir = root / "sequoia_x" / "research"
    source_dir.mkdir(parents=True)
    for name in (
        "dataset.py",
        "entry_allocation.py",
        "entry_portfolio.py",
        "entry_rules.py",
        "experiments.py",
        "portfolio.py",
        "protocol.py",
        "replay.py",
        "statistics.py",
    ):
        (source_dir / name).write_text("source\n")
    for name in ("evaluate_issue15.py", "evaluate_issue17.py"):
        (root / "tools").mkdir(exist_ok=True)
        (root / "tools" / name).write_text("source\n")
    monkeypatch.setattr(tool, "ROOT", root)
    monkeypatch.setattr(tool, "PLAN_SHA256", plan_hash)
    plan = json.loads(plan_content)
    archive = SimpleNamespace(
        baseline_ref={"path": "/archive/B0.json", "bytes": 1, "sha256": "a" * 64},
        seal_ref={"path": "/archive/seal.json", "bytes": 1, "sha256": "b" * 64},
        snapshots={
            model: {"path": f"/archive/{model}.json", "bytes": 1, "sha256": "c" * 64}
            for model in ("min", "max")
        },
        cases={
            (model, strategy): SimpleNamespace(
                protocol=SimpleNamespace(
                    protocol=SimpleNamespace(strategy_version=f"{strategy}-source")
                ),
                references={},
            )
            for model in ("min", "max")
            for strategy in ("ma", "flag")
        },
        limitations=["known gap"],
        prior_exposure="used",
        current_run_exposure="used_again",
    )
    calls = []

    def fake_slice(*args, **kwargs):
        calls.append((args[1], args[2]))
        return (
            [
                {
                    "cash_model": args[1],
                    "strategy": args[2],
                    "cost_id": cost,
                    "kind": kind,
                    "delta_candidate_minus_baseline": {"portfolio_net_return": 0.01},
                    "necessary_conditions": {
                        "maximum_drawdown": {"passed": True},
                    },
                }
                for cost in ("original", "2x")
                for kind in ("breakout_close", "pullback_close")
            ],
            6,
        )

    monkeypatch.setattr(tool, "read_source_archive", lambda root, plan: archive)
    monkeypatch.setattr(tool, "load_snapshot", lambda path: SimpleNamespace(snapshot_id="s"))
    monkeypatch.setattr(tool, "verify_ref", lambda *args: None)
    monkeypatch.setattr(tool, "_run_slice", fake_slice)
    monkeypatch.setattr(tool, "_cost_pressure_checks", lambda rows: [])
    monkeypatch.setattr(tool.subprocess, "check_output", lambda *args, **kwargs: "abc123")
    out = tmp_path / "output"

    summary_path = tool.evaluate(root, out)

    assert calls == [
        ("min", "ma"),
        ("min", "flag"),
        ("max", "ma"),
        ("max", "flag"),
    ]
    summary = json.loads(summary_path.read_text())
    assert "entry_portfolio.py" in {path.name for path in tool._source_paths()}
    assert summary["comparison_count"] == 16
    assert summary["account_count"] == 24
    assert summary["plan"]["sha256"] == plan_hash
    assert summary["joint_power"] is None
    assert summary["eligibility"]["confirmation_eligible"] is False
    assert summary["known_dataset_gaps"] == plan["known_dataset_gaps"]
    assert summary["source_limitations"] == ["known gap"]
