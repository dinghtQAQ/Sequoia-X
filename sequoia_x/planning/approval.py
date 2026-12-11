"""只解析登记簿已采用且有完整研究报告的单策略实现。"""

import json
from dataclasses import dataclass
from typing import Any, Literal

from sequoia_x.research.portfolio import IMPLEMENTATION_VERSION, PortfolioPolicy
from sequoia_x.research.protocol import FrozenProtocol, TradingPolicy
from sequoia_x.research.registry import ResearchRegistry
from sequoia_x.research.replay import ExecutionPolicy, validate_execution_policy
from sequoia_x.research.statistics import (
    BaselineReport,
    StatisticsPlan,
    implementation_fingerprint,
)

from .models import PlanRequest
from .operator_selection import (
    FLAG_REBOUND,
    FLAG_REBOUND_STUDY,
    OperatorReference,
    select_operator_reference,
)


@dataclass(frozen=True)
class ApprovedStrategy:
    frozen: FrozenProtocol
    family: Literal["ma", "flag"]
    execution: ExecutionPolicy
    selection: PortfolioPolicy
    report: BaselineReport

    @property
    def strategy_version(self) -> str:
        return self.frozen.protocol.strategy_version

    @property
    def universe_id(self) -> str:
        return self.frozen.protocol.universe

    @property
    def trading(self) -> TradingPolicy:
        return self.frozen.protocol.trading


@dataclass(frozen=True)
class ApprovedExit:
    frozen: FrozenProtocol
    execution: ExecutionPolicy
    experiment_id: str
    report_id: str


def _execution_contract(
    frozen: FrozenProtocol,
    parameters: dict[str, Any],
) -> tuple[StatisticsPlan, ExecutionPolicy]:
    plan = StatisticsPlan.model_validate(parameters["statistics_plan"])
    execution = ExecutionPolicy.model_validate(
        parameters["execution_policies"][plan.candidate.execution_policy_id]
    )
    validate_execution_policy(frozen, execution)
    return plan, execution


def resolve_exit(
    registry: ResearchRegistry,
    request: PlanRequest,
    version: str,
) -> tuple[ApprovedExit | None, tuple[str, ...]]:
    """旧持仓只沿用原已采用契约；不得借退出管理启用旧版本的新入场。"""
    decisions = [
        decision
        for decision in registry.decisions(request.study_id)
        if decision.status == "adopted"
        and decision.active_version == version
        and decision.evidence_kind == "historical_simulation"
        and decision.finished_at.utcoffset() is not None
        and decision.finished_at <= request.data_cutoff
    ]
    if not decisions:
        return None, ("持仓原版本没有可核对的通过结论，不套用当前版本退出规则",)
    decision = decisions[-1]
    frozen = registry.get_protocol(decision.protocol_id)
    run = next(
        (
            item
            for item in registry.experiments(request.study_id)
            if item.experiment_id == decision.experiment_id
        ),
        None,
    )
    if run is None or run.purpose != "confirmation" or run.stage != "final_test":
        return None, ("持仓原版本缺少确认性实验",)
    try:
        parameters = json.loads(run.parameters_json)
        plan, execution = _execution_contract(frozen, parameters)
    except (KeyError, ValueError, TypeError) as error:
        return None, (f"持仓原版本的执行契约不可用：{error}",)
    if (
        frozen.protocol.strategy_version != version
        or frozen.protocol.exploration_reasons()
        or plan.candidate.protocol_id != frozen.protocol_id
        or plan.candidate.strategy_version != version
        or plan.candidate.implementation_version != IMPLEMENTATION_VERSION
        or plan.candidate.execution_policy_id != execution.policy_id
        or plan.implementation_fingerprint != implementation_fingerprint()
        or decision.evidence is None
        or decision.failure_reason
        or decision.reasons
    ):
        return None, ("持仓原版本的实现、证据或执行指纹不一致，暂停条件单",)
    return ApprovedExit(frozen, execution, run.experiment_id, decision.evidence.report_id), ()


def resolve_strategy(
    registry: ResearchRegistry,
    request: PlanRequest,
    report: BaselineReport | None,
) -> tuple[ApprovedStrategy | None, tuple[str, ...]]:
    cutoff = request.data_cutoff
    known_historical = [
        item
        for item in registry.decisions(request.study_id)
        if item.evidence_kind == "historical_simulation"
        and item.finished_at.utcoffset() is not None
        and item.finished_at.astimezone(cutoff.tzinfo) <= cutoff
    ]
    known_historical.sort(key=lambda item: item.finished_at.astimezone(cutoff.tzinfo))
    adopted = [
        item
        for item in known_historical
        if item.status == "adopted"
    ]
    if not adopted:
        reasons = known_historical[-1].reasons if known_historical else ("研究尚无通过版本",)
        return None, ("无通过策略", *reasons)
    decision = adopted[-1]
    if report is None:
        return None, ("未提供已通过版本的完整研究报告；不启用探索策略",)
    report = BaselineReport.model_validate_json(report.model_dump_json())
    if report.decision != decision or report.decision.status != "adopted":
        return None, ("报告不是该研究最近通过的完整版本",)
    if report.evidence_source != "observed" or report.diagnostic_gaps:
        return None, ("研究数据或诊断未通过，不能将合成/探索结果用于计划",)
    if report.implementation_fingerprint != implementation_fingerprint():
        return None, ("研究实现指纹已变化，须独立确认新版本",)
    frozen = registry.get_protocol(decision.protocol_id)
    runs = registry.experiments(request.study_id)
    run = next((item for item in runs if item.experiment_id == decision.experiment_id), None)
    if (
        run is None
        or run.purpose != "confirmation"
        or run.stage != "final_test"
        or report.protocol_id != frozen.protocol_id
        or report.experiment_id != decision.experiment_id
        or report.data_snapshot_id != frozen.protocol.data_snapshot_id
        or report.frozen_parameters_json != run.parameters_json
        or frozen.protocol.strategy_version != decision.active_version
        or frozen.protocol.exploration_reasons()
        or decision.evidence is None
        or report.b0_version != decision.active_version
        or report.report_id != decision.evidence.report_id
    ):
        return None, ("完整报告、冻结协议和确认性实验登记不一致",)
    try:
        parameters = json.loads(run.parameters_json)
        plan, execution = _execution_contract(frozen, parameters)
        selection = PortfolioPolicy.model_validate(
            parameters["selection_policies"][plan.candidate.selection_policy_id]
        )
    except (KeyError, ValueError, TypeError) as error:
        return None, (f"缺少已验证的完整执行/选择规则：{error}",)
    if (
        report.strategy_family != plan.strategy_family
        or plan.candidate.protocol_id != frozen.protocol_id
        or plan.candidate.strategy_version != decision.active_version
        or plan.candidate.implementation_version != IMPLEMENTATION_VERSION
        or plan.implementation_fingerprint != report.implementation_fingerprint
        or plan.candidate.execution_policy_id != execution.policy_id
        or plan.candidate.selection_policy_id != selection.policy_id
        or f"selection_policy:{selection.policy_id}" not in frozen.protocol.trading.capacity.split()
    ):
        return None, ("单策略版本、实现、执行或中性选择政策的指纹不一致",)
    return ApprovedStrategy(frozen, plan.strategy_family, execution, selection, report), ()


def resolve_plan_strategy(
    registry: ResearchRegistry | None,
    request: PlanRequest,
    report: BaselineReport | None,
) -> tuple[ApprovedStrategy | OperatorReference | None, tuple[str, ...]]:
    if request.study_id == FLAG_REBOUND_STUDY:
        operator = select_operator_reference(request.signal_date, request.operator_version)
        if operator is None:
            if request.operator_version:
                return None, (f"用户选用的 FLAG 版本尚未生效：{request.operator_version}",)
            return None, (f"FLAG 收盘反弹自 {FLAG_REBOUND.effective_from} 起观察新信号",)
        return operator, ()
    if registry is None:
        return None, ("无通过策略", "缺少研究登记簿")
    return resolve_strategy(registry, request, report)
