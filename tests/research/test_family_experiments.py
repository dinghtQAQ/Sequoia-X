"""从公开登记接口验证事前联合保留，而不伪造真实收益研究。"""

import sqlite3
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from threading import Barrier

import pytest

from sequoia_x.research import EvaluationEvidence, ResearchProtocol, ResearchRegistry


def freeze_family(registry, protocol_data):
    frozen = []
    for strategy in ("ma", "flag"):
        values = deepcopy(protocol_data)
        values.update(
            study_id=f"{strategy}-baseline",
            strategy_version=f"{strategy}-v1",
            comparison_role="initial_reference",
        )
        values["acceptance"]["minimum_win_rate_delta"] = None
        values["statistics"].update(
            family_id="ma-flag-family-v1",
            family_members=["ma-v1", "flag-v1", "ma-risk", "flag-risk"],
        )
        frozen.append(registry.freeze(ResearchProtocol.model_validate(values)))
    return tuple(frozen)


def cash_evidence(evidence_data, frozen, run):
    values = deepcopy(evidence_data)
    values.update(
        experiment_id=run.experiment_id,
        protocol_id=frozen.protocol_id,
        candidate_version=run.strategy_version,
        family_id="ma-flag-family-v1",
        family_members=["ma-v1", "flag-v1", "ma-risk", "flag-risk"],
        net_return_delta={"estimate": 0.12, "lower": 0.04, "upper": 0.2},
        net_win_rate_delta=None,
    )
    values["comparison"].update(
        closed_trades=0,
        winning_trades=0,
        losing_trades=0,
        breakeven_trades=0,
        net_win_rate=None,
        average_win=None,
        average_loss=None,
        payoff_ratio=None,
        net_expectancy=None,
        portfolio_net_return=0,
        annualized_net_return=0,
        max_drawdown=0,
        open_exposure=0,
        open_positions=0,
        total_costs=0,
    )
    return EvaluationEvidence.model_validate(values)


def test_preregistered_strategies_share_one_final_window_and_finish_independently(
    tmp_path, protocol_data, evidence_data
):
    path = tmp_path / "research.sqlite"
    registry = ResearchRegistry(path)
    family = freeze_family(registry, protocol_data)

    runs = registry.start_family_experiments(
        {frozen.protocol_id: {"strategy": frozen.protocol.strategy_version} for frozen in family},
        evidence_kind="historical_simulation",
    )

    assert tuple(run.strategy_version for run in runs) == ("ma-v1", "flag-v1")
    assert all(run.stage == "final_test" and run.purpose == "confirmation" for run in runs)
    assert runs[0].used_window == runs[1].used_window == family[0].protocol.final_test
    assert runs[0].parameters_json == '{"strategy":"ma-v1"}'
    assert registry.experiments("ma-baseline") == (runs[0],)
    assert registry.experiments("flag-baseline") == (runs[1],)

    reopened = ResearchRegistry(path)
    for frozen, run in zip(family, runs):
        decision = reopened.finish_experiment(
            run.experiment_id, evidence=cash_evidence(evidence_data, frozen, run)
        )
        assert decision.status == "adopted"
        assert decision.active_version == run.strategy_version
        assert reopened.latest_approved(run.study_id, run.evidence_kind) == run.strategy_version


def test_single_registration_does_not_share_dates_merely_because_family_matches(
    tmp_path, protocol_data
):
    registry = ResearchRegistry(tmp_path / "research.sqlite")
    family = freeze_family(registry, protocol_data)
    registry.start_experiment(
        family[0].protocol_id,
        parameters={},
        stage="final_test",
        purpose="confirmation",
        evidence_kind="historical_simulation",
    )

    with pytest.raises(ValueError, match="已使用或已保留"):
        registry.start_experiment(
            family[1].protocol_id,
            parameters={},
            stage="final_test",
            purpose="confirmation",
            evidence_kind="historical_simulation",
        )
    assert registry.experiments("flag-baseline") == ()


def test_later_exploration_is_not_exempted_from_joint_final_decisions(
    tmp_path, protocol_data, evidence_data
):
    registry = ResearchRegistry(tmp_path / "research.sqlite")
    family = freeze_family(registry, protocol_data)
    runs = registry.start_family_experiments(
        {frozen.protocol_id: {} for frozen in family},
        evidence_kind="historical_simulation",
    )
    registry.start_experiment(
        family[0].protocol_id,
        parameters={"post_registration": True},
        stage="final_test",
        purpose="exploration",
        evidence_kind="historical_simulation",
    )

    for frozen, run in zip(family, runs):
        decision = registry.finish_experiment(
            run.experiment_id, evidence=cash_evidence(evidence_data, frozen, run)
        )
        assert decision.status == "insufficient_evidence"
        assert "其他实验" in decision.reasons[0]
        assert registry.latest_approved(run.study_id, run.evidence_kind) is None


@pytest.mark.parametrize("finish_first", [False, True])
@pytest.mark.parametrize("change", ["declared_risk_members", "family", "snapshot", "study"])
def test_a_reserved_family_cannot_be_extended_or_relabelled(
    tmp_path, protocol_data, evidence_data, finish_first, change
):
    registry = ResearchRegistry(tmp_path / "research.sqlite")
    family = freeze_family(registry, protocol_data)
    runs = registry.start_family_experiments(
        {frozen.protocol_id: {} for frozen in family},
        evidence_kind="historical_simulation",
    )
    if finish_first:
        registry.finish_experiment(
            runs[0].experiment_id, evidence=cash_evidence(evidence_data, family[0], runs[0])
        )
    later = []
    for frozen in family:
        values = frozen.protocol.model_dump(mode="json")
        values["study_id"] += "-later"
        if change != "study":
            values["strategy_version"] = values["strategy_version"].replace("-v1", "-risk")
        if change == "family":
            values["statistics"]["family_id"] = "renamed-family"
        elif change == "snapshot":
            values["data_snapshot_id"] = "renamed-same-observations"
        later.append(registry.freeze(ResearchProtocol.model_validate(values)))

    with pytest.raises(ValueError, match="已使用或已保留"):
        registry.start_family_experiments(
            {frozen.protocol_id: {} for frozen in later},
            evidence_kind="historical_simulation",
        )
    for frozen in later:
        assert registry.experiments(frozen.protocol.study_id) == ()
    assert registry.experiments("ma-baseline") == (runs[0],)
    assert registry.experiments("flag-baseline") == (runs[1],)


@pytest.mark.parametrize("size", [0, 1])
def test_joint_registration_requires_multiple_predeclared_protocols(tmp_path, protocol_data, size):
    registry = ResearchRegistry(tmp_path / "research.sqlite")
    family = freeze_family(registry, protocol_data)

    with pytest.raises(ValueError, match="至少需要两个协议"):
        registry.start_family_experiments(
            {frozen.protocol_id: {} for frozen in family[:size]},
            evidence_kind="historical_simulation",
        )
    assert registry.experiments("ma-baseline") == ()
    assert registry.experiments("flag-baseline") == ()


@pytest.mark.parametrize(
    ("section", "field", "value"),
    [
        ("statistics", "family_id", "different-family"),
        ("statistics", "family_members", ["ma-v1", "flag-v1"]),
        ("statistics", "confidence_level", 0.9),
        ("statistics", "multiplicity_method", "different-adjustment"),
        ("final_test", "end", "2025-12-30"),
        (None, "data_snapshot_id", "different-snapshot"),
        (None, "data_cutoff", "2026-01-01"),
        (None, "universe", "different-universe"),
        (None, "study_id", "ma-baseline"),
        (None, "strategy_version", "ma-v1"),
        ("acceptance", "minimum_return_delta", None),
        (None, "final_test_status", "used_for_selection"),
    ],
)
def test_incompatible_frozen_protocols_leave_no_partial_experiments(
    tmp_path, protocol_data, section, field, value
):
    registry = ResearchRegistry(tmp_path / "research.sqlite")
    family = freeze_family(registry, protocol_data)
    values = family[1].protocol.model_dump(mode="json")
    target = values[section] if section else values
    target[field] = value
    incompatible = registry.freeze(ResearchProtocol.model_validate(values))

    with pytest.raises(ValueError):
        registry.start_family_experiments(
            {family[0].protocol_id: {}, incompatible.protocol_id: {}},
            evidence_kind="historical_simulation",
        )
    assert registry.experiments("ma-baseline") == ()
    assert registry.experiments("flag-baseline") == ()
    assert registry.start_family_experiments(
        {frozen.protocol_id: {} for frozen in family},
        evidence_kind="historical_simulation",
    )


@pytest.mark.parametrize("invalid", ["unknown_protocol", "non_json_parameters"])
def test_invalid_batch_inputs_do_not_consume_any_final_dates(tmp_path, protocol_data, invalid):
    registry = ResearchRegistry(tmp_path / "research.sqlite")
    family = freeze_family(registry, protocol_data)
    parameters = {frozen.protocol_id: {} for frozen in family}
    if invalid == "unknown_protocol":
        del parameters[family[1].protocol_id]
        parameters["unregistered-protocol"] = {}
        error = KeyError
    else:
        parameters[family[1].protocol_id] = {"not_finite": float("nan")}
        error = ValueError

    with pytest.raises(error):
        registry.start_family_experiments(parameters, evidence_kind="historical_simulation")
    assert registry.experiments("ma-baseline") == ()
    assert registry.experiments("flag-baseline") == ()
    runs = registry.start_family_experiments(
        {frozen.protocol_id: {} for frozen in family},
        evidence_kind="historical_simulation",
    )
    assert len(runs) == 2


def test_duplicate_declared_family_members_cannot_be_used_for_a_joint_reservation(
    tmp_path, protocol_data
):
    registry = ResearchRegistry(tmp_path / "research.sqlite")
    protocol_data["statistics"]["family_members"] = ["ma-v1", "flag-v1", "flag-v1"]
    family = []
    for strategy in ("ma", "flag"):
        values = deepcopy(protocol_data)
        values.update(study_id=f"{strategy}-baseline", strategy_version=f"{strategy}-v1")
        family.append(registry.freeze(ResearchProtocol.model_validate(values)))

    with pytest.raises(ValueError, match="家族成员不能重复"):
        registry.start_family_experiments(
            {frozen.protocol_id: {} for frozen in family},
            evidence_kind="historical_simulation",
        )
    assert registry.experiments("ma-baseline") == ()
    assert registry.experiments("flag-baseline") == ()


def test_previously_used_dates_block_the_whole_batch_even_in_another_source(
    tmp_path, protocol_data
):
    registry = ResearchRegistry(tmp_path / "research.sqlite")
    family = freeze_family(registry, protocol_data)
    registry.start_experiment(
        family[0].protocol_id,
        parameters={},
        stage="final_test",
        purpose="exploration",
        evidence_kind="paper_trading",
    )

    with pytest.raises(ValueError, match="已使用或已保留"):
        registry.start_family_experiments(
            {frozen.protocol_id: {} for frozen in family},
            evidence_kind="historical_simulation",
        )
    assert len(registry.experiments("ma-baseline")) == 1
    assert registry.experiments("flag-baseline") == ()


def test_simultaneous_batches_cannot_both_reserve_the_same_window(tmp_path, protocol_data):
    path = tmp_path / "research.sqlite"
    registry = ResearchRegistry(path)
    family = freeze_family(registry, protocol_data)
    barrier = Barrier(2)

    def start():
        concurrent_registry = ResearchRegistry(path)
        barrier.wait(timeout=5)
        try:
            return concurrent_registry.start_family_experiments(
                {frozen.protocol_id: {} for frozen in family},
                evidence_kind="historical_simulation",
            )
        except ValueError as error:
            return str(error)

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = tuple(pool.map(lambda _: start(), range(2)))

    assert sum(isinstance(result, tuple) for result in results) == 1
    assert sum(isinstance(result, str) and "已使用或已保留" in result for result in results) == 1
    assert len(registry.experiments("ma-baseline")) == 1
    assert len(registry.experiments("flag-baseline")) == 1


def test_single_and_batch_registration_share_one_exclusive_date_reservation(
    tmp_path, protocol_data
):
    path = tmp_path / "research.sqlite"
    registry = ResearchRegistry(path)
    family = freeze_family(registry, protocol_data)
    barrier = Barrier(2)

    def start(joint):
        concurrent_registry = ResearchRegistry(path)
        barrier.wait(timeout=5)
        try:
            if joint:
                return concurrent_registry.start_family_experiments(
                    {frozen.protocol_id: {} for frozen in family},
                    evidence_kind="historical_simulation",
                )
            return concurrent_registry.start_experiment(
                family[0].protocol_id,
                parameters={},
                stage="final_test",
                purpose="confirmation",
                evidence_kind="historical_simulation",
            )
        except ValueError as error:
            return str(error)

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = tuple(pool.map(start, (False, True)))

    assert sum(isinstance(result, str) and "已使用或已保留" in result for result in results) == 1
    joint_won = isinstance(results[1], tuple)
    assert len(registry.experiments("ma-baseline")) == 1
    assert len(registry.experiments("flag-baseline")) == int(joint_won)


def test_commit_failure_rolls_back_members_and_their_shared_reservation(tmp_path, protocol_data):
    path = tmp_path / "research.sqlite"
    registry = ResearchRegistry(path)
    family = freeze_family(registry, protocol_data)

    # 外部读事务让 SQLite 允许写入、但无法提交；不访问登记簿私有事件格式。
    with sqlite3.connect(path) as blocker:
        blocker.execute("BEGIN")
        blocker.execute("SELECT name FROM sqlite_master").fetchall()
        with pytest.raises(sqlite3.OperationalError, match="locked"):
            registry.start_family_experiments(
                {frozen.protocol_id: {} for frozen in family},
                evidence_kind="historical_simulation",
            )
        blocker.rollback()

    assert registry.experiments("ma-baseline") == ()
    assert registry.experiments("flag-baseline") == ()
    runs = registry.start_family_experiments(
        {frozen.protocol_id: {} for frozen in family},
        evidence_kind="historical_simulation",
    )
    assert len(runs) == 2
