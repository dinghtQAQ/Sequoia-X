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
def signal_plan() -> dict:
    return {
        "study_id": "issue17-signal-ranking-v2",
        "evidence_kind": "exploratory_historical_simulation",
        "baseline_id": "B0-20261115-v1",
        "window": {"start": "2025-01-01", "end": "2026-11-06"},
        "first_period_end": "2025-06-30",
        "strategies": ["ma", "flag"],
        "cash_models": ["min", "max"],
        "rules": [
            {"id": "ma_relative_volume_desc", "strategy": "ma"},
            {"id": "flag_consolidation_10d_asc", "strategy": "flag"},
        ],
        "family_size": 16,
        "comparison_count": 4,
        "previous_family_members": [
            "ma-existing-fixed-rules-v1+issue17-min-turnover_desc",
            "ma-existing-fixed-rules-v1+issue17-min-intraday_strength_desc",
            "ma-existing-fixed-rules-v1+issue17-min-intraday_range_asc",
            "flag-existing-fixed-rules-v1+issue17-min-turnover_desc",
            "flag-existing-fixed-rules-v1+issue17-min-intraday_strength_desc",
            "flag-existing-fixed-rules-v1+issue17-min-intraday_range_asc",
            "ma-existing-fixed-rules-v1+issue17-max-turnover_desc",
            "ma-existing-fixed-rules-v1+issue17-max-intraday_strength_desc",
            "ma-existing-fixed-rules-v1+issue17-max-intraday_range_asc",
            "flag-existing-fixed-rules-v1+issue17-max-turnover_desc",
            "flag-existing-fixed-rules-v1+issue17-max-intraday_strength_desc",
            "flag-existing-fixed-rules-v1+issue17-max-intraday_range_asc",
        ],
        "prior_exploratory_summary_sha256": "a" * 64,
        "confirmation_status": "Exploratory only; used history.",
    }


@pytest.fixture
def flag_shortlist_plan() -> dict:
    path = (
        Path(__file__).resolve().parents[1]
        / "examples"
        / "research_issue17_flag_shortlist.json"
    )
    return json.loads(path.read_text(encoding="utf-8"))


def test_rules_by_strategy_keeps_legacy_rules_and_filters_tagged_rules(
    signal_plan: dict,
) -> None:
    from tools.evaluate_issue17 import _rules_by_strategy

    legacy = {
        "strategies": ["ma", "flag"],
        "rules": [
            {"id": "turnover_desc"},
            {"id": "intraday_strength_desc"},
            {"id": "intraday_range_asc"},
        ],
    }
    legacy_rules = (
        "turnover_desc",
        "intraday_strength_desc",
        "intraday_range_asc",
    )
    assert _rules_by_strategy(legacy) == {"ma": legacy_rules, "flag": legacy_rules}
    assert _rules_by_strategy(signal_plan) == {
        "ma": ("ma_relative_volume_desc",),
        "flag": ("flag_consolidation_10d_asc",),
    }


def test_rules_by_strategy_rejects_mixed_and_orphan_tags(signal_plan: dict) -> None:
    from tools.evaluate_issue17 import _rules_by_strategy

    mixed = {
        "strategies": ["ma", "flag"],
        "rules": [
            {"id": "turnover_desc"},
            {"id": "flag_consolidation_10d_asc", "strategy": "flag"},
        ],
    }
    orphan = {
        **signal_plan,
        "rules": [*signal_plan["rules"], {"id": "unused", "strategy": "other"}],
    }
    for plan in (mixed, orphan):
        with pytest.raises(ValueError, match="strategy"):
            _rules_by_strategy(plan)


def test_comparison_family_combines_prior_and_current_versions(signal_plan: dict) -> None:
    from tools.evaluate_issue17 import _comparison_family, _rules_by_strategy

    versions = {
        ("min", "ma"): "ma-existing-fixed-rules-v1",
        ("min", "flag"): "flag-existing-fixed-rules-v1",
        ("max", "ma"): "ma-existing-fixed-rules-v1",
        ("max", "flag"): "flag-existing-fixed-rules-v1",
    }
    current = (
        "ma-existing-fixed-rules-v1+issue17-min-ma_relative_volume_desc",
        "flag-existing-fixed-rules-v1+issue17-min-flag_consolidation_10d_asc",
        "ma-existing-fixed-rules-v1+issue17-max-ma_relative_volume_desc",
        "flag-existing-fixed-rules-v1+issue17-max-flag_consolidation_10d_asc",
    )

    current_members, family = _comparison_family(
        signal_plan, _rules_by_strategy(signal_plan), versions
    )

    assert current_members == current
    assert family == (*signal_plan["previous_family_members"], *current)
    assert len(family) == 16
    assert len(set(family)) == 16
    with pytest.raises(ValueError, match="family"):
        _comparison_family(
            {**signal_plan, "family_size": 15},
            _rules_by_strategy(signal_plan),
            versions,
        )


def test_flag_shortlist_reuses_existing_family_without_new_comparisons(
    flag_shortlist_plan: dict,
) -> None:
    from tools.evaluate_issue17 import (
        _comparison_family,
        _correction_summary,
        _rules_by_strategy,
    )

    versions = {
        ("min", "flag"): "flag-existing-fixed-rules-v1",
        ("max", "flag"): "flag-existing-fixed-rules-v1",
    }
    current, family = _comparison_family(
        flag_shortlist_plan,
        _rules_by_strategy(flag_shortlist_plan),
        versions,
    )

    assert current == tuple(
        f"flag-existing-fixed-rules-v1+issue17-{cash_model}-{rule}"
        for cash_model in flag_shortlist_plan["cash_models"]
        for rule in (
            "intraday_strength_desc",
            "intraday_range_asc",
            "flag_consolidation_10d_asc",
        )
    )
    existing = tuple(flag_shortlist_plan["existing_family_members"])
    assert family == existing

    summary = _correction_summary(flag_shortlist_plan, family, current)

    assert summary["family_id"] == "issue17-signal-ranking-v2"
    assert summary["family_size"] == 16
    assert summary["familywise_interval_count"] == 192
    current_ids = set(current)
    assert summary["rerun_family_members"] == [
        member for member in existing if member in current_ids
    ]
    assert summary["previous_family_members"] == [
        member for member in existing if member not in current_ids
    ]
    assert set(summary["rerun_family_members"]) == set(current)
    assert summary["new_family_members"] == []
    assert summary["new_comparison_count"] == 0
    assert summary["rerun_comparison_count"] == 6
    assert len(summary["previous_family_members"]) == 10
    assert summary["prior_exploratory_summary_sha256s"] == (
        flag_shortlist_plan["prior_exploratory_summary_sha256s"]
    )


@pytest.mark.parametrize("corruption", ("outside", "duplicate", "size"))
def test_flag_shortlist_rejects_family_membership_changes(
    flag_shortlist_plan: dict,
    corruption: str,
) -> None:
    from tools.evaluate_issue17 import _comparison_family, _rules_by_strategy

    plan = json.loads(json.dumps(flag_shortlist_plan))
    if corruption == "outside":
        plan["existing_family_members"][-1] = "outside-existing-family"
    elif corruption == "duplicate":
        plan["existing_family_members"].append(plan["existing_family_members"][0])
    else:
        plan["existing_family_members"].pop()
    versions = {
        ("min", "flag"): "flag-existing-fixed-rules-v1",
        ("max", "flag"): "flag-existing-fixed-rules-v1",
    }

    with pytest.raises(ValueError, match="Existing|Rerun comparisons"):
        _comparison_family(plan, _rules_by_strategy(plan), versions)


def test_study_plan_keeps_legacy_identity_and_registers_new_studies() -> None:
    from tools.evaluate_issue17 import (
        FLAG_SHORTLIST_PLAN_SHA256,
        PLAN_SHA256,
        SIGNAL_PLAN_SHA256,
        _study_plan,
    )

    assert _study_plan(None) == ("research_issue17_ranking.json", PLAN_SHA256)
    assert _study_plan("signal-features") == (
        "research_issue17_signal_ranking.json",
        SIGNAL_PLAN_SHA256,
    )
    assert _study_plan("flag-shortlist") == (
        "research_issue17_flag_shortlist.json",
        FLAG_SHORTLIST_PLAN_SHA256,
    )
    assert SIGNAL_PLAN_SHA256 == (
        "4461b4acf5737612b3b0cca8ee7b6d3d58f117418638b3ee4c91aa928aba3f0e"
    )
    assert FLAG_SHORTLIST_PLAN_SHA256 == (
        "e2000d4bbb3b27664bd241aee34e17a80d33e196904325df3647a70fd1dba3f7"
    )
    assert len(PLAN_SHA256) == len(SIGNAL_PLAN_SHA256) == len(
        FLAG_SHORTLIST_PLAN_SHA256
    ) == 64
    with pytest.raises(ValueError, match="Unknown study"):
        _study_plan("other")


def test_flag_shortlist_plan_is_hash_locked_and_reuses_only_existing_members(
    flag_shortlist_plan: dict,
    signal_plan: dict,
) -> None:
    from tools.evaluate_issue17 import FLAG_SHORTLIST_PLAN_SHA256

    path = (
        Path(__file__).resolve().parents[1]
        / "examples"
        / "research_issue17_flag_shortlist.json"
    )
    assert hashlib.sha256(path.read_bytes()).hexdigest() == FLAG_SHORTLIST_PLAN_SHA256
    assert flag_shortlist_plan["study_id"] == "issue17-flag-shortlist-v1"
    assert flag_shortlist_plan["family_id"] == "issue17-signal-ranking-v2"
    assert flag_shortlist_plan["strategies"] == ["flag"]
    assert flag_shortlist_plan["comparison_count"] == 6
    assert [rule["id"] for rule in flag_shortlist_plan["rules"]] == [
        "intraday_strength_desc",
        "intraday_range_asc",
        "flag_consolidation_10d_asc",
    ]
    assert {rule["strategy"] for rule in flag_shortlist_plan["rules"]} == {"flag"}
    assert flag_shortlist_plan["adoption_recorded"] is False
    assert flag_shortlist_plan["prior_exploratory_summary_sha256s"] == [
        "4fc96fd3e3a8e2756919dcad0649c2b63b8023686dea758fa2816f5f588aa37b",
        "8d129f8c2b24ffb7434cb212725f6719238a8b58c93a799594becd620e75e6e3",
    ]
    existing = flag_shortlist_plan["existing_family_members"]
    expected_existing = [
        *signal_plan["previous_family_members"],
        "ma-existing-fixed-rules-v1+issue17-min-ma_relative_volume_desc",
        "flag-existing-fixed-rules-v1+issue17-min-flag_consolidation_10d_asc",
        "ma-existing-fixed-rules-v1+issue17-max-ma_relative_volume_desc",
        "flag-existing-fixed-rules-v1+issue17-max-flag_consolidation_10d_asc",
    ]
    assert existing == expected_existing
    assert flag_shortlist_plan["family_size"] == len(existing) == 16


def test_rule_registry_keeps_strict_registries_except_flag_shortlist(
    signal_plan: dict,
    flag_shortlist_plan: dict,
) -> None:
    from types import SimpleNamespace

    from tools.evaluate_issue17 import _rules_by_strategy, _validate_rule_registry

    legacy = {
        "strategies": ["ma", "flag"],
        "rules": [
            {"id": "turnover_desc"},
            {"id": "intraday_strength_desc"},
            {"id": "intraday_range_asc"},
        ],
    }
    legacy_rules = ("turnover_desc", "intraday_strength_desc", "intraday_range_asc")
    signal_rules = ("ma_relative_volume_desc", "flag_consolidation_10d_asc")
    engine = SimpleNamespace(RANKING_RULES=legacy_rules, SIGNAL_RANKING_RULES=signal_rules)

    _validate_rule_registry(legacy, engine)
    _validate_rule_registry(signal_plan, engine)
    _validate_rule_registry(flag_shortlist_plan, engine)
    assert _rules_by_strategy(signal_plan)["ma"] == (signal_rules[0],)
    assert _rules_by_strategy(signal_plan)["flag"] == (signal_rules[1],)
    assert _rules_by_strategy(flag_shortlist_plan)["flag"] == (
        "intraday_strength_desc",
        "intraday_range_asc",
        "flag_consolidation_10d_asc",
    )
    with pytest.raises(ValueError, match="differ"):
        _validate_rule_registry(
            {**signal_plan, "rules": list(reversed(signal_plan["rules"]))},
            engine,
        )
    with pytest.raises(ValueError, match="differ"):
        _validate_rule_registry(
            {**signal_plan, "rules": signal_plan["rules"][:1]},
            engine,
        )


def test_correction_summary_records_prior_and_current_family(
    signal_plan: dict,
) -> None:
    from tools.evaluate_issue17 import (
        _comparison_family,
        _correction_summary,
        _rules_by_strategy,
    )

    versions = {
        ("min", "ma"): "ma-existing-fixed-rules-v1",
        ("min", "flag"): "flag-existing-fixed-rules-v1",
        ("max", "ma"): "ma-existing-fixed-rules-v1",
        ("max", "flag"): "flag-existing-fixed-rules-v1",
    }
    _, family = _comparison_family(
        signal_plan, _rules_by_strategy(signal_plan), versions
    )

    summary = _correction_summary(signal_plan, family)

    assert summary == {
        "family_size": 16,
        "family_members": list(family),
        "previous_family_members": signal_plan["previous_family_members"],
        "prior_exploratory_summary_sha256": signal_plan["prior_exploratory_summary_sha256"],
        "familywise_interval_count": 192,
    }
    assert _correction_summary({}, family) == {}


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


def test_candidate_protocol_binds_the_selected_plan_sha(
    original_protocol: FrozenProtocol, neutral_policy: PortfolioPolicy, plan: dict
) -> None:
    from tools.evaluate_issue17 import (
        FLAG_SHORTLIST_PLAN_SHA256,
        PLAN_SHA256,
        SIGNAL_PLAN_SHA256,
    )

    family = tuple(
        f"ma-original+issue17-{cash_model}-turnover_desc"
        for cash_model in ("min", "max")
    ) + tuple(
        f"flag-original+issue17-{cash_model}-turnover_desc"
        for cash_model in ("min", "max")
    )
    family += tuple(
        f"{strategy}-original+issue17-{cash_model}-{rule}"
        for cash_model in ("min", "max")
        for strategy in ("ma", "flag")
        for rule in ("intraday_strength_desc", "intraday_range_asc")
    )
    ranked = FixtureRanking(**neutral_policy.model_dump(), rule="turnover_desc")

    default = bind_candidate_protocol(
        original_protocol, neutral_policy, ranked, ranked.rule, "min", plan, family
    )
    legacy = bind_candidate_protocol(
        original_protocol,
        neutral_policy,
        ranked,
        ranked.rule,
        "min",
        plan,
        family,
        plan_sha256=PLAN_SHA256,
    )
    signal = bind_candidate_protocol(
        original_protocol,
        neutral_policy,
        ranked,
        ranked.rule,
        "min",
        plan,
        family,
        plan_sha256=SIGNAL_PLAN_SHA256,
    )
    shortlist = bind_candidate_protocol(
        original_protocol,
        neutral_policy,
        ranked,
        ranked.rule,
        "min",
        plan,
        family,
        plan_sha256=FLAG_SHORTLIST_PLAN_SHA256,
    )

    assert default.protocol_id == legacy.protocol_id
    assert len(
        {legacy.protocol_id, signal.protocol_id, shortlist.protocol_id}
    ) == 3


def test_flag_shortlist_protocol_binds_existing_correction_family(
    original_protocol: FrozenProtocol,
    neutral_policy: PortfolioPolicy,
    flag_shortlist_plan: dict,
) -> None:
    from tools.evaluate_issue17 import (
        FLAG_SHORTLIST_PLAN_SHA256,
        _comparison_family,
        _rules_by_strategy,
    )

    ranked = FixtureRanking(
        **neutral_policy.model_dump(),
        rule="intraday_strength_desc",
    )
    _, family = _comparison_family(
        flag_shortlist_plan,
        _rules_by_strategy(flag_shortlist_plan),
        {
            ("min", "flag"): "flag-existing-fixed-rules-v1",
            ("max", "flag"): "flag-existing-fixed-rules-v1",
        },
    )

    flag_protocol = original_protocol.model_copy(
        update={
            "protocol": original_protocol.protocol.model_copy(
                update={"strategy_version": "flag-existing-fixed-rules-v1"}
            )
        }
    )
    bound = bind_candidate_protocol(
        flag_protocol,
        neutral_policy,
        ranked,
        ranked.rule,
        "min",
        flag_shortlist_plan,
        family,
        plan_sha256=FLAG_SHORTLIST_PLAN_SHA256,
    )

    assert bound.protocol.statistics.family_id == "issue17-signal-ranking-v2"
    assert bound.protocol.statistics.family_members == family
    assert len(family) == 16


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


@pytest.mark.parametrize("study", ("signal-features", "flag-shortlist"))
def test_runtime_input_records_selected_study(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, study: str
) -> None:
    monkeypatch.chdir(tmp_path)
    runtime = runtime_environment(
        Path("sources"),
        Path("new-output"),
        study=study,
    )

    assert runtime["normalized_cli"] == [
        sys.executable,
        "-m",
        "tools.evaluate_issue17",
        "--research-root",
        str(tmp_path / "sources"),
        "--out",
        str(tmp_path / "new-output"),
        "--study",
        study,
    ]


@pytest.mark.parametrize("study", ("signal-features", "flag-shortlist"))
def test_cli_passes_selected_study_to_evaluator(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, study: str
) -> None:
    import tools.evaluate_issue17 as tool

    calls = []

    def fake_evaluate(research_root: Path, out: Path, study: str | None = None) -> Path:
        calls.append((research_root, out, study))
        return out / "summary.json"

    monkeypatch.setattr(tool, "evaluate", fake_evaluate)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "evaluate_issue17.py",
            "--research-root",
            str(tmp_path / "sources"),
            "--out",
            str(tmp_path / "output"),
            "--study",
            study,
        ],
    )

    tool.main()

    assert calls == [
        (tmp_path / "sources", tmp_path / "output", study)
    ]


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


def test_signal_study_runs_four_matched_cases_with_the_full_family(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, signal_plan: dict
) -> None:
    from types import SimpleNamespace

    import tools.evaluate_issue17 as tool
    from sequoia_x.research import ranking

    root = tmp_path / "repo"
    plan_path = root / "examples" / tool.SIGNAL_PLAN_NAME
    plan_path.parent.mkdir(parents=True)
    plan_content = json.dumps(signal_plan, sort_keys=True).encode()
    plan_path.write_bytes(plan_content)
    plan_sha256 = hashlib.sha256(plan_content).hexdigest()
    source_directory = root / "sequoia_x" / "research"
    source_directory.mkdir(parents=True)
    for name in (
        "dataset.py",
        "entry_allocation.py",
        "experiments.py",
        "portfolio.py",
        "protocol.py",
        "replay.py",
        "statistics.py",
    ):
        (source_directory / name).write_text("source\n")
    monkeypatch.setattr(tool, "ROOT", root)
    monkeypatch.setattr(tool, "SIGNAL_PLAN_SHA256", plan_sha256)
    monkeypatch.setattr(
        ranking,
        "SIGNAL_RANKING_RULES",
        ("ma_relative_volume_desc", "flag_consolidation_10d_asc"),
        raising=False,
    )

    versions = {
        ("min", "ma"): "ma-existing-fixed-rules-v1",
        ("min", "flag"): "flag-existing-fixed-rules-v1",
        ("max", "ma"): "ma-existing-fixed-rules-v1",
        ("max", "flag"): "flag-existing-fixed-rules-v1",
    }
    cases = {
        (cash_model, strategy): SimpleNamespace(
            member_id=f"{strategy}-{cash_model}",
            references={"account": {"path": "account.json"}},
            protocol=SimpleNamespace(
                protocol=SimpleNamespace(strategy_version=versions[cash_model, strategy])
            ),
        )
        for cash_model in signal_plan["cash_models"]
        for strategy in signal_plan["strategies"]
    }
    snapshots = {
        cash_model: {
            "path": f"/snapshots/{cash_model}.json",
            "bytes": 10,
            "sha256": "b" * 64,
        }
        for cash_model in signal_plan["cash_models"]
    }
    archive = SimpleNamespace(
        baseline_ref={"path": "/archive/B0.json", "bytes": 10, "sha256": "c" * 64},
        seal_ref={"path": "/archive/seal.json", "bytes": 10, "sha256": "d" * 64},
        snapshots=snapshots,
        cases=cases,
        limitations=[],
        prior_exposure="known",
        current_run_exposure="known_historical_research_use",
    )
    calls = []

    def fake_snapshot(path: Path) -> SimpleNamespace:
        return SimpleNamespace(snapshot_id=f"snapshot:{path.name}")

    def fake_run_case(
        out: Path,
        cash_model: str,
        strategy: str,
        source: object,
        snapshot: object,
        snapshot_ref: dict,
        inputs_ref: dict,
        loaded_plan: dict,
        rules: tuple[str, ...],
        family_members: tuple[str, ...],
        selected_plan_sha256: str,
    ) -> list[dict]:
        calls.append({
            "cash_model": cash_model,
            "strategy": strategy,
            "rules": rules,
            "family_members": family_members,
            "plan_sha256": selected_plan_sha256,
        })
        return [{"cash_model": cash_model, "strategy": strategy, "rule": rules[0]}]

    monkeypatch.setattr(tool, "read_source_archive", lambda root, plan: archive)
    monkeypatch.setattr(tool, "load_snapshot", fake_snapshot)
    monkeypatch.setattr(tool, "verify_ref", lambda *args: None)
    monkeypatch.setattr(tool, "_run_case", fake_run_case)
    monkeypatch.setattr(tool.subprocess, "check_output", lambda *args, **kwargs: "abc123")
    out = tmp_path / "output"

    summary_path = tool.evaluate(root, out, study="signal-features")

    assert [(call["cash_model"], call["strategy"]) for call in calls] == [
        ("min", "ma"),
        ("min", "flag"),
        ("max", "ma"),
        ("max", "flag"),
    ]
    assert [call["rules"] for call in calls] == [
        ("ma_relative_volume_desc",),
        ("flag_consolidation_10d_asc",),
        ("ma_relative_volume_desc",),
        ("flag_consolidation_10d_asc",),
    ]
    assert all(len(call["family_members"]) == 16 for call in calls)
    assert all(call["plan_sha256"] == plan_sha256 for call in calls)
    summary = json.loads(summary_path.read_text())
    assert summary["comparison_count"] == 4
    assert summary["account_count"] == 8
    assert summary["family_size"] == 16
    assert summary["familywise_interval_count"] == 192
    assert summary["previous_family_members"] == signal_plan["previous_family_members"]
    assert (
        summary["prior_exploratory_summary_sha256"]
        == signal_plan["prior_exploratory_summary_sha256"]
    )
    inputs = json.loads((out / "inputs.json").read_text())
    assert inputs["archived_plan"]["sha256"] == plan_sha256
    assert inputs["runtime"]["normalized_cli"][-2:] == ["--study", "signal-features"]


def test_output_directory_must_be_new(tmp_path: Path) -> None:
    existing = tmp_path / "out"
    existing.mkdir()
    sentinel = existing / "do-not-touch"
    sentinel.write_text("existing contents")

    with pytest.raises(FileExistsError, match="Output directory must be new"):
        evaluate(tmp_path, existing)

    assert set(existing.iterdir()) == {sentinel}
    assert sentinel.read_text() == "existing contents"
