import hashlib
import json
import sys
from datetime import date
from importlib.metadata import PackageNotFoundError
from pathlib import Path

import pytest

from sequoia_x.research.portfolio import (
    BenchmarkDay,
    DailyAccount,
    PortfolioCoverage,
    PortfolioMetrics,
    PortfolioPolicy,
    PortfolioPosition,
    PortfolioResult,
)
from sequoia_x.research.protocol import DateWindow, FrozenProtocol, ResearchProtocol
from sequoia_x.research.replay import Signal
from sequoia_x.research.statistics import DependenceSummary
from tools.evaluate_issue17 import (
    bind_candidate_protocol,
    estimate_planning_power,
    evaluate,
    period_returns,
    read_source_archive,
    read_verified_source,
    require_control_parity,
    require_paired_accounts,
    runtime_environment,
    verify_plan_input,
)


class FixtureRanking(PortfolioPolicy):
    rule: str


@pytest.fixture
def plan() -> dict:
    return {
        "study_id": "issue17-candidate-ranking-v1",
        "family_size": 12,
        "confidence_level": 0.95,
        "dependence_method": "moving_block_signal_date_v1",
        "multiplicity_method": "bonferroni_family_metrics_v1",
        "thresholds": {
            "minimum_annualized_net_return_delta_lower": 0.02,
            "minimum_net_win_rate_lower": 0.5,
            "minimum_net_win_rate_delta_lower": 0,
            "maximum_drawdown": 0.2,
            "maximum_open_exposure": 1,
            "minimum_joint_power": 0.8,
        },
        "power_alternatives": {
            "annualized_return_delta": 0.08,
            "net_win_rate": 0.6,
            "net_win_rate_delta": 0.1,
        },
    }


@pytest.fixture
def neutral_policy() -> PortfolioPolicy:
    return PortfolioPolicy(selection="symbol_order", daily_entry_slots=5, seed=20261114)


@pytest.fixture
def original_protocol(neutral_policy: PortfolioPolicy) -> FrozenProtocol:
    return FrozenProtocol.model_validate({
        "protocol_id": "sealed-source",
        "revision": 1,
        "parent_id": None,
        "frozen_at": "2026-11-14T20:19:14Z",
        "protocol": {
            "study_id": "historical-diagnostic",
            "hypothesis": "Historical diagnostics against idle cash",
            "strategy_version": "ma-original",
            "comparison_version": "idle-cash-v1",
            "comparison_role": "initial_reference",
            "universe": "sealed-universe",
            "data_snapshot_id": "sealed-snapshot",
            "data_cutoff": "2026-11-06",
            "train": {"start": "2024-01-01", "end": "2024-12-31"},
            "validation": {"start": "2025-01-01", "end": "2025-06-30"},
            "final_test": {"start": "2025-07-01", "end": "2026-11-06"},
            "final_test_status": "untouched",
            "benchmark": "archived idle cash series",
            "trading": {
                "initial_capital": 100_000,
                "max_position_fraction": 0.2,
                "max_positions": 5,
                "entry_order_time": "next_session_open_limit",
                "fees": ["execution_policy:fixed"],
                "slippage": "execution_policy:fixed",
                "capacity": f"daily_limit selection_policy:{neutral_policy.policy_id}  fixed",
                "repeat_signal_policy": "ignore_while_open",
            },
            "acceptance": {"max_drawdown": 0.1},
        },
    })


def test_candidate_protocol_binds_full_control_and_preserves_trading(
    original_protocol: FrozenProtocol, neutral_policy: PortfolioPolicy, plan: dict
) -> None:
    family = tuple(
        f"{strategy}-original+issue17-{cash_model}-{rule}"
        for cash_model in ("min", "max")
        for strategy in ("ma", "flag")
        for rule in ("turnover_desc", "intraday_strength_desc", "intraday_range_asc")
    )
    ranked = FixtureRanking(**neutral_policy.model_dump(), rule="turnover_desc")
    results = [
        bind_candidate_protocol(
            original_protocol, neutral_policy, ranked, ranked.rule, cash_model, plan, family
        )
        for cash_model in ("min", "max")
    ]
    assert [item.protocol.strategy_version for item in results] == [
        "ma-original+issue17-min-turnover_desc", "ma-original+issue17-max-turnover_desc",
    ]
    assert len({item.protocol_id for item in results}) == 2
    for item in results:
        protocol = item.protocol
        assert item.parent_id == original_protocol.protocol_id
        assert protocol.comparison_version == "ma-original"
        assert protocol.comparison_role == "approved_strategy"
        assert protocol.final_test_status == "unknown"
        assert protocol.exploration_reasons()
        assert protocol.statistics.family_members == family
        assert protocol.statistics.family_id == plan["study_id"]
        assert protocol.statistics.confidence_level == 0.95
        assert protocol.statistics.power_target == 0.8
        assert protocol.statistics.dependence_method == plan["dependence_method"]
        assert protocol.statistics.multiplicity_method == plan["multiplicity_method"]
        assert protocol.acceptance.primary_return == "annualized_net_return"
        assert protocol.acceptance.minimum_return_delta == 0.02
        assert protocol.acceptance.minimum_win_rate == 0.5
        assert protocol.acceptance.minimum_win_rate_delta == 0
        assert protocol.acceptance.max_drawdown == 0.2
        assert protocol.acceptance.max_open_exposure == 1
        assert protocol.trading == original_protocol.protocol.trading.model_copy(update={
            "capacity": f"daily_limit selection_policy:{ranked.policy_id}  fixed",
        })


@pytest.mark.parametrize(
    ("content", "recorded_size"), [(b'{"ok":false}', 11), (b'{"ok":true}', 12)]
)
def test_source_read_rechecks_the_bytes_parsed(
    tmp_path: Path, content: bytes, recorded_size: int
) -> None:
    path = tmp_path / "report.json"
    path.write_bytes(content)
    archived = {
        "path": str(path),
        "bytes": recorded_size,
        "sha256": hashlib.sha256(b'{"ok":true}').hexdigest(),
    }
    with pytest.raises(ValueError, match="Frozen input (SHA256|size) mismatch"):
        read_verified_source(archived)


def test_runtime_input_records_normalized_paths_and_missing_dependency(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fixture_version(name: str) -> str:
        if name == "ijson":
            raise PackageNotFoundError(name)
        return {"pandas": "2.0.0", "pydantic": "2.10.0"}[name]

    monkeypatch.setattr("tools.evaluate_issue17.version", fixture_version)
    monkeypatch.chdir(tmp_path)
    runtime = runtime_environment(Path("sources"), Path("new-output"))
    assert runtime["normalized_cli"] == [
        sys.executable, "-m", "tools.evaluate_issue17",
        "--research-root", str(tmp_path / "sources"), "--out", str(tmp_path / "new-output"),
    ]
    assert runtime["packages"] == {"ijson": None, "pandas": "2.0.0", "pydantic": "2.10.0"}
    assert runtime["python_version"]


@pytest.fixture
def planning_inputs(
    original_protocol: FrozenProtocol, plan: dict
) -> tuple[DependenceSummary, ResearchProtocol]:
    interval = {"estimate": 0, "lower": 0, "upper": 0}
    dependence = DependenceSummary.model_validate({
        **dict.fromkeys((
            "candidate_return", "comparison_return", "candidate_annualized_return",
            "comparison_annualized_return", "annualized_return_delta", "return_delta",
        ), interval),
        **dict.fromkeys((
            "candidate_win_rate", "comparison_win_rate", "win_rate_delta",
            "candidate_expectancy", "comparison_expectancy", "expectancy_delta",
            "return_delta_standard_error",
        )),
        "candidate_closed_trades": 40,
        "comparison_closed_trades": 40,
        "date_count": 446,
        "independent_block_equivalents": 446 / 90,
        "annualized_delta_standard_error": 0.012,
        "win_rate_standard_error": 0.022,
        "win_delta_standard_error": 0.022,
        "familywise_interval_count": 144,
        "reasons": (),
    })
    control = original_protocol.protocol
    protocol = control.model_copy(update={
        "comparison_role": "approved_strategy",
        "statistics": control.statistics.model_copy(update={
            "confidence_level": plan["confidence_level"], "power_target": 0.8,
        }),
        "acceptance": control.acceptance.model_copy(update={
            "minimum_return_delta": 0.02, "minimum_win_rate": 0.5, "minimum_win_rate_delta": 0,
        }),
    })
    return dependence, protocol


def test_planning_power_uses_frozen_alternatives_and_adjustment(
    planning_inputs: tuple[DependenceSummary, ResearchProtocol], plan: dict
) -> None:
    dependence, protocol = planning_inputs
    power = estimate_planning_power(dependence, protocol, plan["power_alternatives"])

    assert power["planning_only"]
    assert power["familywise_interval_count"] == 144
    assert [row["estimated_power"] for row in power["metrics"].values()] == pytest.approx(
        [0.92259504, 0.83352779, 0.83352779]
    )
    assert power["joint_bonferroni_lower"] == pytest.approx(0.58965063)


def test_planning_power_unavailable_without_all_block_variances(
    planning_inputs: tuple[DependenceSummary, ResearchProtocol], plan: dict
) -> None:
    dependence, protocol = planning_inputs
    missing = dependence.model_copy(update={"win_delta_standard_error": 0})
    power = estimate_planning_power(missing, protocol, plan["power_alternatives"])

    assert power["joint_bonferroni_lower"] is None
    assert power["metrics"]["net_win_rate_delta"]["estimated_power"] is None
    assert any("standard error" in reason for reason in power["reasons"])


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
