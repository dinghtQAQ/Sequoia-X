import hashlib
import json
from datetime import date
from pathlib import Path

import pytest

from sequoia_x.research.portfolio import (
    BenchmarkDay,
    DailyAccount,
    PortfolioCoverage,
    PortfolioMetrics,
    PortfolioPosition,
    PortfolioResult,
)
from sequoia_x.research.protocol import DateWindow
from sequoia_x.research.replay import Signal
from tools.evaluate_issue17 import (
    evaluate,
    period_returns,
    read_source_archive,
    require_control_parity,
    require_paired_accounts,
    verify_plan_input,
)


@pytest.fixture
def account() -> PortfolioResult:
    first, second = date(2025, 6, 30), date(2025, 7, 1)
    calendar = (first, second)
    return PortfolioResult(
        protocol_id="test",
        data_snapshot_id="frozen-data",
        implementation_version="same-engine",
        strategy_version="control",
        evidence_kind="synthetic",
        initial_capital=100_000,
        execution_policy_id="execution",
        selection_policy_id="neutral",
        data_qualified=True,
        execution_qualified=True,
        execution_reasons=(),
        qualification_reasons=(),
        window=DateWindow(start=first, end=second),
        signals=(Signal(symbol="600001", signal_date=first),),
        daily_nav=tuple(
            DailyAccount(
                date=day, cash=100_000, available_cash=100_000, frozen_cash=0,
                market_value=0, receivables_value=0, nav=100_000, daily_net_return=0,
                open_exposure=0, costs=0,
            )
            for day in calendar
        ),
        benchmark=tuple(
            BenchmarkDay(date=day, nav=100_000, daily_net_return=0) for day in calendar
        ),
        orders=(),
        fills=(),
        trades=(),
        metrics=PortfolioMetrics(),
        coverage=PortfolioCoverage(
            total_sessions=2, raw_signal_count=1, signal_dates=(first,),
            accepted_entry_orders=0, filled_entries=0, unfilled_entries=0,
            closed_trade_count=0, open_lots=0, stale_valuation_dates=(),
        ),
    )


def test_source_seal_tampering_is_detected_before_reading_json(tmp_path: Path) -> None:
    path = tmp_path / "phase-v3-sealed-manifest.json"
    original = b'{"files":[]}'
    path.write_bytes(b'{"files":{} }')

    with pytest.raises(ValueError, match="SHA256 mismatch"):
        verify_plan_input(path, hashlib.sha256(original).hexdigest())


def test_pair_accepts_shared_inputs_and_different_policy_ids(account: PortfolioResult) -> None:
    ranked = account.model_copy(
        update={"strategy_version": "ranked", "protocol_id": "new", "selection_policy_id": "rank"}
    )
    assert require_paired_accounts(account, ranked) == (date(2025, 6, 30), date(2025, 7, 1))


def test_pair_rejects_different_signal_pool_on_same_day(account: PortfolioResult) -> None:
    signal = Signal(symbol="600002", signal_date=date(2025, 6, 30))
    ranked = account.model_copy(update={"signals": (signal,)})

    with pytest.raises(ValueError, match="signal sequence"):
        require_paired_accounts(account, ranked)


def test_pair_rejects_same_length_shifted_calendar(account: PortfolioResult) -> None:
    shifted = account.daily_nav[-1].model_copy(update={"date": date(2025, 7, 2)})
    ranked = account.model_copy(update={"daily_nav": (account.daily_nav[0], shifted)})

    with pytest.raises(ValueError, match="calendar"):
        require_paired_accounts(account, ranked)


def test_control_parity_includes_benchmark_nav(account: PortfolioResult) -> None:
    changed = account.benchmark[-1].model_copy(update={"nav": 100_001})
    replayed = account.model_copy(update={"benchmark": (account.benchmark[0], changed)})

    require_control_parity(account, account)
    with pytest.raises(ValueError, match="differs from sealed PortfolioResult: benchmark"):
        require_control_parity(account, replayed)
    with pytest.raises(ValueError, match="differ in benchmark"):
        require_paired_accounts(account, replayed)


def test_historical_split_continues_same_account(account: PortfolioResult) -> None:
    position = PortfolioPosition(
        trade_id="carried-lot", signal_id=account.signals[0].signal_id, symbol="600001",
        quantity=100, market_value=1_000, price=10, price_as_of=date(2025, 6, 30),
        valuation_status="current",
    )
    first = account.daily_nav[0].model_copy(
        update={"daily_net_return": 0.1, "nav": 110_000, "positions": (position,)}
    )
    second = account.daily_nav[1].model_copy(
        update={"daily_net_return": -0.2, "nav": 88_000, "positions": (position,)}
    )
    carried = account.model_copy(update={"daily_nav": (first, second)})

    result = period_returns(carried, first.date)

    assert [segment["portfolio_net_return"] for segment in result["periods"]] == pytest.approx(
        [0.1, -0.2]
    )
    assert result["open_lots_at_split"] == 1
    assert result["capital_reset"] is False
    assert result["historical_data_previously_used"] is True
    with pytest.raises(ValueError, match="Both historical periods"):
        period_returns(carried, second.date)


def test_verified_archive_uses_relocated_files_and_rejects_changed_snapshot(tmp_path: Path) -> None:
    root = tmp_path / "relocated"
    phase = root / "b0-live-20261115" / "historical-validation"
    snapshot = phase / "full1700-v3" / "min" / "snapshot.json"
    snapshot.parent.mkdir(parents=True)
    snapshot.write_bytes(b"frozen snapshots checked by raw bytes")
    archived_ref = {
        "path": "/missing-machine/research-runs/" + snapshot.relative_to(root).as_posix(),
        "bytes": snapshot.stat().st_size,
        "sha256": hashlib.sha256(snapshot.read_bytes()).hexdigest(),
    }
    seal = phase / "phase-v3-sealed-manifest.json"
    seal.write_text(json.dumps({
        "admissible_for_strategy_adoption": False,
        "prior_exposure": "unknown",
        "current_run_exposure": "known_historical_research_use",
        "files": [archived_ref],
    }))
    baseline = root / "b0-metrics-20261115" / "B0.json"
    baseline.parent.mkdir()
    window = {"start": "2025-01-01", "end": "2026-11-06"}
    baseline.write_text(json.dumps({
        "baseline_id": "B0", "window": window, "formal_investment_adoption_asserted": False,
        "known_limitations": [],
    }))
    plan = {
        "baseline_id": "B0", "window": window, "cash_models": ["min"], "strategies": [],
        "baseline_sha256": hashlib.sha256(baseline.read_bytes()).hexdigest(),
        "source_seal_sha256": hashlib.sha256(seal.read_bytes()).hexdigest(),
    }

    archive = read_source_archive(root, plan)

    assert archive.snapshots["min"] == {**archived_ref, "path": str(snapshot.resolve())}
    assert archive.prior_exposure == "unknown"
    assert archive.current_run_exposure == "known_historical_research_use"
    snapshot.write_bytes(snapshot.read_bytes().upper())
    with pytest.raises(ValueError, match="SHA256 mismatch"):
        read_source_archive(root, plan)


def test_output_directory_must_be_new(tmp_path: Path) -> None:
    existing = tmp_path / "out"
    existing.mkdir()
    sentinel = existing / "do-not-touch"
    sentinel.write_text("existing contents")

    with pytest.raises(FileExistsError, match="Output directory must be new"):
        evaluate(tmp_path, existing)

    assert set(existing.iterdir()) == {sentinel}
    assert sentinel.read_text() == "existing contents"
