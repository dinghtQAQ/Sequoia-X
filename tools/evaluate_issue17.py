"""Replay all frozen #17 ranking comparisons as exploratory evidence."""

from __future__ import annotations

import argparse
import gc
import hashlib
import json
import platform
import re
import subprocess
import sys
from dataclasses import dataclass
from datetime import date, datetime, timezone
from importlib.metadata import PackageNotFoundError, version
from inspect import getfile
from math import isfinite, prod
from pathlib import Path
from statistics import NormalDist

from sequoia_x.research.dataset import DatasetSnapshot
from sequoia_x.research.portfolio import PortfolioPolicy, PortfolioResult, run_portfolio
from sequoia_x.research.protocol import DateWindow, FrozenProtocol, ResearchProtocol
from sequoia_x.research.replay import ExecutionPolicy
from sequoia_x.research.statistics import DependenceSummary, ResamplingPlan, summarize_dependence
from tools.evaluate_issue15 import closed_trades, load_snapshot, progress, ref, verify_ref, write

ROOT = Path(__file__).resolve().parents[1]
PLAN_NAME = "research_issue17_ranking.json"
# Published in the #17 preregistration before ranking outcomes were measured.
PLAN_SHA256 = "ea30205f87e30414e5ea993a68a851d1997644bcda0fd672efed53b877577f45"
SIGNAL_PLAN_NAME = "research_issue17_signal_ranking.json"
SIGNAL_PLAN_SHA256 = (
    "4461b4acf5737612b3b0cca8ee7b6d3d58f117418638b3ee4c91aa928aba3f0e"
)
FLAG_SHORTLIST_PLAN_NAME = "research_issue17_flag_shortlist.json"
FLAG_SHORTLIST_PLAN_SHA256 = (
    "e2000d4bbb3b27664bd241aee34e17a80d33e196904325df3647a70fd1dba3f7"
)
FLAG_SHORTLIST_STUDY_ID = "issue17-flag-shortlist-v1"
_FAMILY_METRIC_COUNT = 12
BASELINE_DIR = Path("b0-metrics-20261115")
SOURCE_DIR = Path("b0-live-20261115")
PHASE = SOURCE_DIR / "historical-validation"
HISTORICAL_RUN = PHASE / "full1700-v3"
DECISION = "evidence insufficient"
COMPARATOR_REASON = "B0 is a descriptive reference; there is no approved full-account comparator."
POWER_REASON = (
    "Credible joint power is unavailable because this history was used and "
    "there is no approved full-account comparator."
)
EXPLORATORY_ELIGIBILITY = {
    "independent_confirmation": False,
    "confirmation_eligible": False,
    "approved_comparator": False,
    "reason": COMPARATOR_REASON,
}


@dataclass(frozen=True)
class SourceCase:
    member_id: str
    references: dict
    protocol: FrozenProtocol
    execution: ExecutionPolicy
    neutral: PortfolioPolicy


@dataclass(frozen=True)
class SourceArchive:
    baseline_ref: dict
    seal_ref: dict
    snapshots: dict[str, dict]
    cases: dict[tuple[str, str], SourceCase]
    limitations: list[str]
    prior_exposure: str
    current_run_exposure: str


def verify_plan_input(path: Path, expected_sha256: str) -> tuple[bytes, dict]:
    """Verify the same bytes that the caller will parse or archive."""
    content = path.read_bytes()
    sha256 = hashlib.sha256(content).hexdigest()
    if sha256 != expected_sha256:
        raise ValueError(f"Frozen input SHA256 mismatch: {path}")
    return content, {"path": str(path.resolve()), "bytes": len(content), "sha256": sha256}


def read_verified_source(expected: dict) -> bytes:
    """Read and check the exact bytes that a report, protocol or account parser will use."""
    path = Path(expected["path"])
    content, actual = verify_plan_input(path, expected["sha256"])
    if actual["bytes"] != expected["bytes"]:
        raise ValueError(f"Frozen input size mismatch: {path}")
    return content


def _research_path(root: Path, relative: Path) -> Path:
    path = (root / relative).resolve()
    if not path.is_relative_to(root):
        raise ValueError(f"Archive reference escapes research root: {relative}")
    return path


def _sealed_file(root: Path, seal: dict, relative: Path, *other_refs: dict) -> dict:
    # Archived absolute paths label the logical file only. All reads use the
    # explicit path under the selected research root.
    size = len(relative.parts)
    matches = [item for item in seal["files"] if Path(item["path"]).parts[-size:] == relative.parts]
    if len(matches) != 1:
        raise ValueError(f"Expected exactly one source seal entry for {relative}")
    expected = matches[0]
    for other in other_refs:
        if Path(other["path"]).parts[-size:] != relative.parts or any(
            other[field] != expected[field] for field in ("sha256", "bytes")
        ):
            raise ValueError(f"Frozen references disagree for {relative}")
    return verify_ref(expected, _research_path(root, relative))


def read_source_archive(research_root: Path, plan: dict) -> SourceArchive:
    """Bind every input file to the frozen plan and the original sealed inventory."""
    root = research_root.resolve()
    baseline_content, baseline_ref = verify_plan_input(
        _research_path(root, BASELINE_DIR / "B0.json"), plan["baseline_sha256"]
    )
    seal_content, seal_ref = verify_plan_input(
        _research_path(root, PHASE / "phase-v3-sealed-manifest.json"), plan["source_seal_sha256"]
    )
    baseline = json.loads(baseline_content)
    seal = json.loads(seal_content)
    if baseline["baseline_id"] != plan["baseline_id"] or baseline["window"] != plan["window"]:
        raise ValueError("Frozen plan and B0 disagree on baseline or window")
    if baseline["formal_investment_adoption_asserted"] or seal["admissible_for_strategy_adoption"]:
        raise ValueError("Expected an exploratory source archive")
    cases: dict[tuple[str, str], SourceCase] = {}
    snapshots = {}
    for cash_model in plan["cash_models"]:
        model_path = HISTORICAL_RUN / cash_model
        snapshots[cash_model] = _sealed_file(root, seal, model_path / "snapshot.json")
        progress("snapshot_bytes_verified", cash_model=cash_model, **snapshots[cash_model])
        for strategy in plan["strategies"]:
            (member,) = [item for item in baseline["members"] if item["strategy"] == strategy]
            (source,) = [item for item in member["cash_models"] if item["cash_model"] == cash_model]
            case_path = model_path / f"{strategy}-baseline"
            report_ref = _sealed_file(root, seal, case_path / "report.json", source["report"])
            report = json.loads(read_verified_source(report_ref))
            if (
                source["window"] != plan["window"]
                or report["window"] != plan["window"]
                or report["strategy"] != strategy
                or report["dividend_source_model"] != cash_model
                or report["scenario"] != "baseline"
            ):
                raise ValueError(f"Wrong source case for {case_path}")
            account_ref = _sealed_file(
                root, seal, case_path / "account.json", source["account"], report["account"]
            )
            protocol_ref = _sealed_file(
                root, seal, case_path / "protocol.json", report["frozen_protocol"]
            )
            protocol = FrozenProtocol.model_validate_json(read_verified_source(protocol_ref))
            execution = ExecutionPolicy.model_validate(report["execution_policy"])
            neutral = PortfolioPolicy.model_validate(report["selection_policy"])
            if (
                neutral.selection != plan["baseline_selection"]
                or neutral.daily_entry_slots != plan["daily_entry_slots"]
                or neutral.seed != plan["selection_seed"]
                or protocol.protocol.trading.initial_capital
                != baseline["initial_capital_per_separate_strategy_account"]
            ):
                raise ValueError(f"Control differs from frozen plan for {case_path}")
            cases[cash_model, strategy] = SourceCase(
                member_id=member["member_id"],
                references={"report": report_ref, "account": account_ref, "protocol": protocol_ref},
                protocol=protocol,
                execution=execution,
                neutral=neutral,
            )
    return SourceArchive(
        baseline_ref, seal_ref, snapshots, cases, baseline["known_limitations"],
        seal["prior_exposure"], seal["current_run_exposure"],
    )


def require_paired_accounts(
    baseline: PortfolioResult, candidate: PortfolioResult
) -> tuple[date, ...]:
    """Reject changed experimental inputs before calculating any paired statistic."""
    if baseline.signals != candidate.signals:
        raise ValueError("Paired accounts have a different signal sequence")
    calendar = tuple(day.date for day in baseline.daily_nav)
    if (
        not calendar
        or calendar != tuple(sorted(set(calendar)))
        or calendar != tuple(day.date for day in candidate.daily_nav)
    ):
        raise ValueError("Paired accounts must share one complete, ordered calendar")
    for field in (
        "window", "data_snapshot_id", "initial_capital", "execution_policy_id",
        "implementation_version", "benchmark",
    ):
        if getattr(baseline, field) != getattr(candidate, field):
            raise ValueError(f"Paired accounts differ in {field}")
    return calendar


def _rules_by_strategy(plan: dict) -> dict[str, tuple[str, ...]]:
    strategies = tuple(plan["strategies"])
    if not strategies or len(set(strategies)) != len(strategies):
        raise ValueError("Frozen plan must declare distinct strategies")
    rows = tuple(plan["rules"])
    if not rows:
        raise ValueError("Frozen plan must declare ranking rules")
    tagged = tuple("strategy" in row for row in rows)
    if any(tagged) and not all(tagged):
        raise ValueError("Rule strategy tags must be all present or all absent")
    rule_ids = tuple(row["id"] for row in rows)
    if (
        any(not isinstance(rule_id, str) or not rule_id for rule_id in rule_ids)
        or len(set(rule_ids)) != len(rule_ids)
    ):
        raise ValueError("Frozen ranking rule IDs must be distinct non-empty strings")
    if not any(tagged):
        return {strategy: rule_ids for strategy in strategies}
    if {row["strategy"] for row in rows} != set(strategies):
        raise ValueError("Rule strategy tags must match the frozen plan strategies")
    by_strategy = {
        strategy: tuple(row["id"] for row in rows if row["strategy"] == strategy)
        for strategy in strategies
    }
    if any(not rule_ids for rule_ids in by_strategy.values()):
        raise ValueError("Every frozen strategy needs at least one ranking rule")
    return by_strategy


def _validate_rule_registry(plan: dict, ranking: object) -> None:
    declared = tuple(rule["id"] for rule in plan["rules"])
    tagged = any("strategy" in rule for rule in plan["rules"])
    legacy = getattr(ranking, "RANKING_RULES", None)
    signal = getattr(ranking, "SIGNAL_RANKING_RULES", None)
    if plan.get("study_id") == FLAG_SHORTLIST_STUDY_ID:
        available = (
            (*legacy, *signal)
            if legacy is not None and signal is not None
            else None
        )
        expected = (
            tuple(rule for rule in available if rule in set(declared))
            if available is not None
            else None
        )
    else:
        expected = signal if tagged else legacy
    if (
        expected is None
        or not declared
        or len(set(declared)) != len(declared)
        or declared != expected
    ):
        raise ValueError("Available ranking rules differ from frozen plan")


def _comparison_family(
    plan: dict,
    rules_by_strategy: dict[str, tuple[str, ...]],
    case_versions: dict[tuple[str, str], str],
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    cash_models = tuple(plan["cash_models"])
    if not cash_models or len(set(cash_models)) != len(cash_models):
        raise ValueError("Frozen plan must declare distinct cash models")
    current = []
    for cash_model in cash_models:
        for strategy in plan["strategies"]:
            version = case_versions.get((cash_model, strategy))
            if not version:
                raise ValueError(f"Missing source strategy version for {cash_model}/{strategy}")
            current.extend(
                _candidate_version(version, cash_model, rule)
                for rule in rules_by_strategy[strategy]
            )
    current_members = tuple(current)
    comparison_count = sum(
        len(rules_by_strategy[strategy]) for strategy in plan["strategies"]
    ) * len(cash_models)
    if plan.get("comparison_count", comparison_count) != comparison_count:
        raise ValueError("Comparison count differs from the frozen rule matrix")
    previous = tuple(plan.get("previous_family_members", ()))
    existing = tuple(plan.get("existing_family_members", ()))
    if any(
        not isinstance(member, str) or not member
        for member in (*previous, *existing)
    ):
        raise ValueError("Previous family members must be non-empty strings")
    if existing:
        if (
            len(existing) != plan["family_size"]
            or len(set(existing)) != len(existing)
        ):
            raise ValueError("Existing comparison family is incomplete or contains duplicates")
        if (
            not set(current_members).issubset(existing)
            or previous
            or len(current_members) != comparison_count
        ):
            raise ValueError("Rerun comparisons must be a subset of the existing family")
        family_members = existing
    else:
        family_members = previous + current_members
    if (
        len(family_members) != plan["family_size"]
        or len(set(family_members)) != len(family_members)
    ):
        raise ValueError("Frozen comparison family is incomplete or contains duplicates")
    return current_members, family_members


def _correction_summary(
    plan: dict,
    family_members: tuple[str, ...],
    current_members: tuple[str, ...] = (),
) -> dict:
    previous = tuple(plan.get("previous_family_members", ()))
    existing = tuple(plan.get("existing_family_members", ()))
    rerun: tuple[str, ...] = ()
    if not previous and not existing:
        return {}
    if existing:
        if not current_members:
            raise ValueError("Existing-family reruns need the current comparison members")
        rerun_ids = set(current_members)
        previous = tuple(member for member in existing if member not in rerun_ids)
        rerun = tuple(member for member in existing if member in rerun_ids)
    prior_summary_sha256 = plan["prior_exploratory_summary_sha256"]
    summary = {
        "family_size": len(family_members),
        "family_members": list(family_members),
        "previous_family_members": list(previous),
        "prior_exploratory_summary_sha256": prior_summary_sha256,
        "familywise_interval_count": len(family_members) * _FAMILY_METRIC_COUNT,
    }
    if existing:
        summary.update(
            {
                "family_id": plan.get("family_id", plan["study_id"]),
                "existing_family_members": list(existing),
                "rerun_family_members": list(rerun),
                "new_family_members": [],
                "rerun_comparison_count": len(rerun),
                "new_comparison_count": 0,
                "prior_exploratory_summary_sha256s": list(
                    plan["prior_exploratory_summary_sha256s"]
                ),
            }
        )
    return summary


def bind_candidate_protocol(
    original: FrozenProtocol,
    neutral: PortfolioPolicy,
    ranked: PortfolioPolicy,
    rule: str,
    cash_model: str,
    plan: dict,
    family_members: tuple[str, ...],
    plan_sha256: str | None = None,
) -> FrozenProtocol:
    """Bind a ranked policy to a local, content-addressed exploratory protocol."""
    if any(
        getattr(neutral, name) != getattr(ranked, name)
        for name in PortfolioPolicy.model_fields
    ):
        raise ValueError("Ranking must preserve the control selection settings and daily slots")
    if neutral.policy_id == ranked.policy_id:
        raise ValueError("Ranking needs a distinct selection policy ID")
    payload = original.protocol.model_dump(mode="json")
    capacity = original.protocol.trading.capacity
    token = r"(?<!\S)selection_policy:\S+"
    if re.findall(token, capacity) != [f"selection_policy:{neutral.policy_id}"]:
        raise ValueError("Source protocol must bind exactly one control selection policy")
    payload["trading"]["capacity"] = re.sub(token, f"selection_policy:{ranked.policy_id}", capacity)
    strategy_version = _candidate_version(original.protocol.strategy_version, cash_model, rule)
    if (
        len(family_members) != plan["family_size"]
        or len(set(family_members)) != len(family_members)
        or strategy_version not in family_members
    ):
        raise ValueError("Candidate version is not in a complete frozen comparison family")
    thresholds = plan["thresholds"]
    payload.update(
        study_id=plan["study_id"],
        hypothesis=f"Exploratory candidate ordering by {rule} on previously used history",
        strategy_version=strategy_version,
        comparison_version=original.protocol.strategy_version,
        comparison_role="approved_strategy",
        final_test_status="unknown",
        statistics={
            "confidence_level": plan["confidence_level"],
            "power_target": thresholds["minimum_joint_power"],
            "dependence_method": plan["dependence_method"],
            "multiplicity_method": plan["multiplicity_method"],
            "family_id": plan.get("family_id", plan["study_id"]),
            "family_members": family_members,
            "review_schedule": "One exploratory report for the frozen comparison matrix.",
            "test_set_rule": "single_final_use",
        },
        acceptance={
            "primary_return": "annualized_net_return",
            "minimum_return_delta": thresholds["minimum_annualized_net_return_delta_lower"],
            "minimum_win_rate": thresholds["minimum_net_win_rate_lower"],
            "minimum_win_rate_delta": thresholds["minimum_net_win_rate_delta_lower"],
            "max_drawdown": thresholds["maximum_drawdown"],
            "max_open_exposure": thresholds["maximum_open_exposure"],
            "claim": "return_improvement",
            "joint_rule": "all_requirements_must_pass",
        },
    )
    protocol = ResearchProtocol.model_validate(payload)
    content = {
        "parent_id": original.protocol_id,
        "plan_sha256": plan_sha256 or PLAN_SHA256,
        "protocol": protocol.model_dump(mode="json"),
    }
    encoded = json.dumps(content, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
    return FrozenProtocol(
        protocol_id=hashlib.sha256(encoded).hexdigest(),
        parent_id=original.protocol_id,
        revision=original.revision + 1,
        frozen_at=datetime.now(timezone.utc),  # noqa: UP017 - Python 3.10
        protocol=protocol,
    )


def _candidate_version(control_version: str, cash_model: str, rule: str) -> str:
    return f"{control_version}+issue17-{cash_model}-{rule}"


def _study_plan(study: str | None) -> tuple[str, str]:
    if study is None:
        return PLAN_NAME, PLAN_SHA256
    if study == "signal-features":
        return SIGNAL_PLAN_NAME, SIGNAL_PLAN_SHA256
    if study == "flag-shortlist":
        return FLAG_SHORTLIST_PLAN_NAME, FLAG_SHORTLIST_PLAN_SHA256
    raise ValueError(f"Unknown study: {study}")


def _replay(
    snapshot: DatasetSnapshot,
    source: SourceCase,
    sealed: PortfolioResult,
    protocol: FrozenProtocol,
    selection: PortfolioPolicy,
) -> PortfolioResult:
    return run_portfolio(
        snapshot,
        protocol,
        source.execution,
        selection,
        signals=sealed.signals,
        benchmark={item.date: item.nav for item in sealed.benchmark} if sealed.benchmark else None,
        window=sealed.window,
    )


def require_control_parity(sealed: PortfolioResult, replayed: PortfolioResult) -> None:
    if sealed != replayed:
        fields = [
            field for field in PortfolioResult.model_fields
            if getattr(sealed, field) != getattr(replayed, field)
        ]
        raise ValueError(
            f"Unranked control differs from sealed PortfolioResult: {', '.join(fields)}"
        )


def _write_account(
    case_dir: Path,
    account: PortfolioResult,
    protocol: FrozenProtocol,
    selection: PortfolioPolicy,
    source: SourceCase,
    snapshot_ref: dict,
    run_inputs_ref: dict,
) -> dict:
    case_dir.mkdir(parents=True, exist_ok=False)
    account_path = case_dir / "account.json"
    with account_path.open("x", encoding="utf-8") as stream:
        stream.write(account.model_dump_json() + "\n")
    protocol_path = case_dir / "protocol.json"
    write(protocol_path, protocol.model_dump(mode="json"))
    binding_path = case_dir / "binding.json"
    binding = {
        "account": ref(account_path),
        "protocol": ref(protocol_path),
        "source": {**source.references, "snapshot": snapshot_ref},
        "run_inputs": run_inputs_ref,
        "selection_policy": selection.model_dump(mode="json"),
        "execution_policy": source.execution.model_dump(mode="json"),
        "evidence_kind": "exploratory_historical_simulation",
        "eligibility": EXPLORATORY_ELIGIBILITY,
    }
    write(binding_path, binding)
    return {
        "account": binding["account"],
        "protocol": binding["protocol"],
        "binding": ref(binding_path),
    }


def period_returns(account: PortfolioResult, first_period_end: date) -> dict:
    """Compound the daily returns of the full account on either side of the split."""
    first = [day for day in account.daily_nav if day.date <= first_period_end]
    second = [day for day in account.daily_nav if day.date > first_period_end]
    if not first or not second:
        raise ValueError("Both historical periods must contain trading sessions")
    return {
        "first_period_end": first_period_end.isoformat(),
        "periods": [
            {
                "first_session": period[0].date.isoformat(),
                "last_session": period[-1].date.isoformat(),
                "session_count": len(period),
                "portfolio_net_return": prod(1 + day.daily_net_return for day in period) - 1,
            }
            for period in (first, second)
        ],
        "same_account_path": True,
        "open_lots_at_split": len(first[-1].positions),
        "capital_reset": False,
        "historical_data_previously_used": True,
    }


def _account_summary(account: PortfolioResult, artifacts: dict, first_period_end: date) -> dict:
    last = account.daily_nav[-1]
    return {
        "strategy_version": account.strategy_version,
        "protocol_id": account.protocol_id,
        "data_snapshot_id": account.data_snapshot_id,
        "execution_policy_id": account.execution_policy_id,
        "selection_policy_id": account.selection_policy_id,
        "initial_capital_yuan": account.initial_capital,
        "window": account.window.model_dump(mode="json"),
        "metrics": account.metrics.model_dump(mode="json"),
        "coverage": account.coverage.model_dump(mode="json"),
        "data_evidence_kind": account.evidence_kind,
        "data_qualified": account.data_qualified,
        "execution_qualified": account.execution_qualified,
        "qualification_reasons": account.qualification_reasons,
        "execution_reasons": account.execution_reasons,
        "open_at_end": {
            "market_value_yuan": last.market_value,
            "receivables_value_yuan": last.receivables_value,
            "nav_yuan": last.nav,
            "lots": [
                trade.model_dump(mode="json") for trade in account.trades if trade.status == "open"
            ],
        },
        "historical_period_returns": period_returns(account, first_period_end),
        "artifacts": artifacts,
    }


def _threshold_checks(
    dependence: DependenceSummary, candidate: PortfolioResult, thresholds: dict
) -> dict:
    checks = {
        "minimum_annualized_net_return_delta_lower": (
            dependence.annualized_return_delta.lower, ">="
        ),
        "minimum_net_win_rate_lower": (
            dependence.candidate_win_rate.lower if dependence.candidate_win_rate else None, ">="
        ),
        "minimum_net_win_rate_delta_lower": (
            dependence.win_rate_delta.lower if dependence.win_rate_delta else None, ">="
        ),
        "maximum_drawdown": (candidate.metrics.max_drawdown, "<="),
        "maximum_open_exposure": (candidate.metrics.open_exposure, "<="),
        "minimum_joint_power": (None, ">="),
    }
    result = {}
    for name, (value, operator) in checks.items():
        limit = thresholds[name]
        passed = None
        if value is not None:
            passed = value >= limit if operator == ">=" else value <= limit
        result[name] = {"value": value, "operator": operator, "threshold": limit, "passed": passed}
    return result


def estimate_planning_power(
    dependence: DependenceSummary, protocol: ResearchProtocol, alternatives: dict
) -> dict:
    """Apply the research normal approximation to the observed block standard errors."""
    gate = protocol.acceptance
    tests = {
        "annualized_return_delta": (
            gate.minimum_return_delta, dependence.annualized_delta_standard_error,
        ),
        "net_win_rate": (gate.minimum_win_rate, dependence.win_rate_standard_error),
        "net_win_rate_delta": (gate.minimum_win_rate_delta, dependence.win_delta_standard_error),
    }
    confidence = protocol.statistics.confidence_level
    interval_count = dependence.familywise_interval_count
    normal = NormalDist()
    reasons = list(dependence.reasons)
    critical = None
    if confidence is None or interval_count < 1:
        reasons.append("Missing confidence or familywise calibration for the power approximation.")
    elif not dependence.reasons:
        critical = normal.inv_cdf(1 - (1 - confidence) / (2 * interval_count))
    metrics = {}
    powers = []
    for name, (threshold, standard_error) in tests.items():
        alternative = alternatives[name]
        power = None
        if standard_error is None or standard_error <= 0 or not isfinite(standard_error):
            reasons.append(f"{name}: no positive, finite block standard error.")
        elif threshold is None or alternative <= threshold:
            reasons.append(f"{name}: the frozen alternative must exceed the threshold.")
        elif critical is not None:
            # Same one-sided passing probability as statistics.assess_power.
            power = 1 - normal.cdf(critical - (alternative - threshold) / standard_error)
            powers.append(power)
        metrics[name] = {
            "alternative": alternative,
            "threshold": threshold,
            "standard_error": standard_error,
            "estimated_power": power,
        }
    return {
        "method": "normal_block_standard_error_v1",
        "planning_only": True,
        "familywise_interval_count": interval_count,
        "minimum_joint_power": protocol.statistics.power_target,
        "metrics": metrics,
        "joint_bonferroni_lower": (
            max(0.0, 1 - sum(1 - power for power in powers)) if len(powers) == len(tests) else None
        ),
        "reasons": reasons,
        "limitation": (
            "Approximation assumes weak stationarity and approximate block independence. "
            "Those assumptions are unverified on this used history; the estimate is for planning."
        ),
    }


def _comparison(
    calendar: tuple[date, ...],
    baseline: PortfolioResult,
    candidate: PortfolioResult,
    baseline_artifacts: dict,
    candidate_artifacts: dict,
    candidate_protocol: ResearchProtocol,
    plan: dict,
) -> dict:
    dependence = summarize_dependence(
        calendar,
        tuple(day.daily_net_return for day in candidate.daily_nav),
        tuple(day.daily_net_return for day in baseline.daily_nav),
        closed_trades(candidate),
        closed_trades(baseline),
        ResamplingPlan.model_validate(plan["resampling"]),
        confidence_level=plan["confidence_level"],
        family_size=plan["family_size"],
    )
    split = date.fromisoformat(plan["first_period_end"])
    controls = _account_summary(baseline, baseline_artifacts, split)
    ranked = _account_summary(candidate, candidate_artifacts, split)
    metric_deltas: dict[str, float | None] = {}
    for metric in (
        "portfolio_net_return", "annualized_net_return", "net_win_rate", "net_expectancy",
        "total_costs",
    ):
        actual, reference = ranked["metrics"][metric], controls["metrics"][metric]
        metric_deltas[metric] = (
            actual - reference if actual is not None and reference is not None else None
        )
    checks = _threshold_checks(dependence, candidate, plan["thresholds"])
    reasons = [
        "Historical data was already observed and used for diagnostics.",
        COMPARATOR_REASON,
        POWER_REASON,
        *dependence.reasons,
    ]
    for label, account in (("control", baseline), ("candidate", candidate)):
        if not account.data_qualified:
            reasons.append(f"{label} account data is unqualified")
        if not account.execution_qualified:
            reasons.append(f"{label} account execution is unqualified")
    reasons.extend(
        f"Necessary condition failed or unavailable: {name}"
        for name, check in checks.items()
        if check["passed"] is not True
    )
    return {
        "baseline": controls,
        "candidate": ranked,
        "delta_candidate_minus_baseline": metric_deltas,
        "adjusted_intervals": dependence.model_dump(mode="json"),
        "necessary_conditions": checks,
        "eligibility": {
            **EXPLORATORY_ELIGIBILITY,
            "historical_use": "known_historical_research_use",
        },
        "joint_power": None,
        "joint_power_reason": POWER_REASON,
        "planning_power": estimate_planning_power(
            dependence, candidate_protocol, plan["power_alternatives"]
        ),
        "reasons": reasons,
        "conclusion": DECISION,
    }


def _run_case(
    out: Path,
    cash_model: str,
    strategy: str,
    source: SourceCase,
    snapshot: DatasetSnapshot,
    snapshot_ref: dict,
    inputs_ref: dict,
    plan: dict,
    rules: tuple[str, ...],
    family_members: tuple[str, ...],
    plan_sha256: str = PLAN_SHA256,
) -> list[dict]:
    from sequoia_x.research.ranking import build_ranking_policy, ranking_features
    from tools.issue17_ranking_diagnostics import ranking_diagnostics

    case_key = {"cash_model": cash_model, "strategy": strategy}
    case_path = out / cash_model / strategy
    sealed = PortfolioResult.model_validate_json(read_verified_source(source.references["account"]))
    if sealed.window != DateWindow.model_validate(plan["window"]):
        raise ValueError(f"Wrong sealed account window for {case_path}")
    progress("control_replay_started", **case_key, signals=len(sealed.signals))
    baseline = _replay(snapshot, source, sealed, source.protocol, source.neutral)
    require_control_parity(sealed, baseline)
    del sealed
    baseline_artifacts = _write_account(
        case_path / "no-rank", baseline, source.protocol, source.neutral,
        source, snapshot_ref, inputs_ref,
    )
    progress("control_parity_passed", **case_key, account=baseline_artifacts["account"])
    features = ranking_features(snapshot, baseline.signals)
    comparisons = []
    for rule in rules:
        progress("ranking_replay_started", **case_key, rule=rule)
        ranked = build_ranking_policy(source.neutral, baseline.signals, features, rule)
        protocol = bind_candidate_protocol(
            source.protocol,
            source.neutral,
            ranked,
            rule,
            cash_model,
            plan,
            family_members,
            plan_sha256=plan_sha256,
        )
        candidate = _replay(snapshot, source, baseline, protocol, ranked)
        calendar = require_paired_accounts(baseline, candidate)
        candidate_artifacts = _write_account(
            case_path / rule, candidate, protocol, ranked, source, snapshot_ref, inputs_ref
        )
        progress(
            "ranking_account_written", **case_key, rule=rule, account=candidate_artifacts["account"]
        )
        row = _comparison(
            calendar, baseline, candidate, baseline_artifacts, candidate_artifacts,
            protocol.protocol, plan,
        )
        row["baseline"]["b0_member_id"] = source.member_id
        row.update(
            case_key,
            rule=rule,
            control_matches_sealed_ledger=True,
            diagnostics=ranking_diagnostics(
                baseline, candidate, source.neutral, ranked, features, rule
            ),
        )
        comparisons.append(row)
        progress("comparison_completed", **case_key, rule=rule)
        del candidate
    return comparisons


def runtime_environment(
    research_root: Path, out: Path, study: str | None = None
) -> dict:
    """Record the interpreter, normalized invocation and installed dependency versions."""
    packages = {}
    for name in ("ijson", "pandas", "pydantic"):
        try:
            packages[name] = version(name)
        except PackageNotFoundError:
            packages[name] = None
    normalized_cli = [
        sys.executable, "-m", "tools.evaluate_issue17",
        "--research-root", str(research_root.resolve()), "--out", str(out.resolve()),
    ]
    if study is not None:
        normalized_cli.extend(["--study", study])
    return {
        "normalized_cli": normalized_cli,
        "cwd": str(Path.cwd()),
        "python_version": platform.python_version(),
        "packages": packages,
    }


def evaluate(research_root: Path, out: Path, study: str | None = None) -> Path:
    """Create one complete #17 evidence directory and return its final summary."""
    root, out = research_root.resolve(), out.resolve()
    if out.exists():
        raise FileExistsError(f"Output directory must be new: {out}")
    if any(
        out.is_relative_to((root / directory).resolve())
        for directory in (BASELINE_DIR, SOURCE_DIR)
    ):
        raise ValueError("Output directory must be outside the two read-only source archives")
    plan_name, plan_sha256 = _study_plan(study)
    plan_content, plan_ref = verify_plan_input(
        ROOT / "examples" / plan_name, plan_sha256
    )
    plan = json.loads(plan_content)
    from sequoia_x.research import ranking
    from tools import issue17_ranking_diagnostics

    rules_by_strategy = _rules_by_strategy(plan)
    _validate_rule_registry(plan, ranking)
    progress("input_verification_started", research_root=str(root))
    archive = read_source_archive(root, plan)
    current_members, family_members = _comparison_family(
        plan,
        rules_by_strategy,
        {
            (model, strategy): archive.cases[
                model, strategy
            ].protocol.protocol.strategy_version
            for model in plan["cash_models"]
            for strategy in plan["strategies"]
        },
    )
    out.mkdir(parents=True, exist_ok=False)
    plan_copy = out / "plan.json"
    with plan_copy.open("xb") as stream:
        stream.write(plan_content)
    source_paths = [
        Path(__file__),
        Path(getfile(ranking)),
        Path(getfile(issue17_ranking_diagnostics)),
        Path(getfile(load_snapshot)),
        *(ROOT / "sequoia_x" / "research" / name for name in (
            "dataset.py", "entry_allocation.py", "experiments.py", "portfolio.py",
            "protocol.py", "replay.py", "statistics.py",
        )),
    ]
    inputs_path = out / "inputs.json"
    write(
        inputs_path,
        {
            "baseline": archive.baseline_ref,
            "source_seal": archive.seal_ref,
            "source_plan": plan_ref,
            "archived_plan": ref(plan_copy),
            "research_root": str(root),
            "runtime": runtime_environment(root, out, study),
            "eligibility": EXPLORATORY_ELIGIBILITY,
            "snapshots": archive.snapshots,
            "source_cases": {
                model: {
                    strategy: archive.cases[model, strategy].references
                    for strategy in plan["strategies"]
                }
                for model in plan["cash_models"]
            },
            "git_head": subprocess.check_output(
                ["git", "rev-parse", "HEAD"], cwd=ROOT, text=True
            ).strip(),
            "source_files": [ref(path) for path in source_paths],
        },
    )
    inputs_ref = ref(inputs_path)
    progress("inputs_bound", inputs=inputs_ref)
    rows = []
    for cash_model in plan["cash_models"]:
        snapshot_ref = archive.snapshots[cash_model]
        snapshot_path = Path(snapshot_ref["path"])
        progress("snapshot_loading", cash_model=cash_model)
        snapshot = load_snapshot(snapshot_path)
        verify_ref(snapshot_ref, snapshot_path)
        progress("snapshot_loaded", cash_model=cash_model, snapshot_id=snapshot.snapshot_id)
        for strategy in plan["strategies"]:
            rows.extend(_run_case(
                out, cash_model, strategy, archive.cases[cash_model, strategy],
                snapshot, snapshot_ref, inputs_ref, plan, rules_by_strategy[strategy],
                family_members, plan_ref["sha256"],
            ))
        del snapshot
        gc.collect()
        progress("snapshot_released", cash_model=cash_model)
    summary = out / "summary.json"
    pending = out / ".summary.tmp"
    write(
        pending,
        {
            "schema_version": 1,
            "study_id": plan["study_id"],
            "evidence_kind": plan["evidence_kind"],
            "baseline_id": plan["baseline_id"],
            "window": plan["window"],
            "first_period_end": plan["first_period_end"],
            "prior_exposure": archive.prior_exposure,
            "current_run_exposure": archive.current_run_exposure,
            "historical_period_note": (
                "The two compounded periods share the account and its carried positions. "
                "Both periods use previously observed historical data."
            ),
            "input_binding": inputs_ref,
            "comparison_count": len(rows),
            "account_count": len(rows) + len(archive.cases),
            **_correction_summary(plan, family_members, current_members),
            "comparisons": rows,
            "source_limitations": archive.limitations,
            "eligibility": EXPLORATORY_ELIGIBILITY,
            "joint_power": None,
            "joint_power_reason": POWER_REASON,
            "confirmation_status": plan["confirmation_status"],
            "adoption_recorded": False,
            "conclusion": DECISION,
        },
    )
    pending.rename(summary)
    progress("summary_written", summary=ref(summary))
    return summary


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--research-root", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--study", choices=("signal-features", "flag-shortlist"))
    args = parser.parse_args()
    evaluate(args.research_root, args.out, study=args.study)


if __name__ == "__main__":
    main()
