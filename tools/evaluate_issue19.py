"""Run the frozen Issue #19 exit-rule comparisons as exploratory evidence."""

from __future__ import annotations

import argparse
import gc
import hashlib
import json
import math
import platform
import subprocess
import sys
from dataclasses import dataclass
from datetime import date, datetime, timezone
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from statistics import mean, median
from typing import Any

from sequoia_x.research.dataset import DatasetSnapshot
from sequoia_x.research.exit_portfolio import ExitPortfolioResult, run_exit_portfolio
from sequoia_x.research.exit_rules import ExitRule, ExitRuleBinding
from sequoia_x.research.portfolio import (
    PortfolioPolicy,
    PortfolioResult,
    run_portfolio,
)
from sequoia_x.research.protocol import DateWindow, FrozenProtocol, ResearchProtocol
from sequoia_x.research.replay import ExecutionPolicy
from sequoia_x.research.statistics import ResamplingPlan, summarize_dependence
from tools.evaluate_issue15 import closed_trades, load_snapshot, progress, ref, verify_ref, write
from tools.evaluate_issue17 import (
    BASELINE_DIR,
    SOURCE_DIR,
    SourceCase,
    read_source_archive,
    read_verified_source,
    require_paired_accounts,
    verify_plan_input,
)
from tools.evaluate_issue18 import (
    _require_shared_market_inputs,
    cost_execution_policy,
    require_baseline_sessions,
    require_source_terms,
)

ROOT = Path(__file__).resolve().parents[1]
PLAN_NAME = "research_issue19_exits.json"
PLAN_SHA256 = "c31e2c5e04dd798df08fff45482f3838f7b0ef30c7d34540a2b9707c72243177"
REVISION_PATH = ROOT / "examples" / "research_issue19_exits_revision1.json"
REVISION_SHA256 = "fd750faa50ddd9b5b1e586fb35a5ca90349b2b36ba5bbb02d8e1699aea80b244"
FROZEN_AT = datetime(
    2026, 12, 5, 13, 4, 15, tzinfo=timezone.utc  # noqa: UP017 - Python 3.10
)
EXPECTED_COMPARISONS = 16
EXPECTED_ACCOUNTS = 24
_FAMILY_METRIC_COUNT = 12
DECISION = "evidence insufficient"
COMPARATOR_REASON = "B0 is a descriptive reference; there is no approved full-account comparator."
SAMPLE_REASON = (
    "The 2024 warmup and 2025-01-01 through 2026-11-06 evaluation history were already used; "
    "there is no independent untouched confirmation sample."
)
POWER_REASON = (
    "Formal joint power is not estimable without an approved full-account comparator and an "
    "independent untouched sample. No achieved joint power is manufactured."
)
EXPLORATORY_ELIGIBILITY = {
    "independent_confirmation": False,
    "confirmation_eligible": False,
    "approved_comparator": False,
    "reason": f"{COMPARATOR_REASON} {SAMPLE_REASON}",
}
KNOWN_GAP_SYMBOL = "603826"
KNOWN_GAP_DATE = date(2026, 7, 14)
RISK_WARNING_LIMIT_DATE = date(2026, 7, 6)
RESULT_EVIDENCE_SCHEMA = "issue19-exit-result-evidence-v1"


@dataclass(frozen=True)
class ComparisonSpec:
    cash_model: str
    strategy: str
    cost_id: str
    kind: str


def _candidate_id(candidate: dict) -> str:
    return candidate.get("id", candidate["kind"])


def validate_plan(plan: dict) -> None:
    """Check the frozen matrix without interpreting any candidate return."""
    if not isinstance(plan, dict):
        raise ValueError("Frozen plan must be a JSON object")
    for name in ("strategies", "cash_models", "cost_scenarios", "exit_candidates"):
        if not isinstance(plan.get(name), list):
            raise ValueError(f"Frozen plan array is missing: {name}")
    if [item.get("id") for item in plan["exit_candidates"]] != [
        "fixed_40",
        "close_stop_8pct",
    ]:
        raise ValueError("Frozen plan must contain the two registered exit candidates")
    if len(plan["strategies"]) != 2 or len(plan["cash_models"]) != 2:
        raise ValueError("Frozen plan must contain two strategies and two cash models")
    if len(plan["cost_scenarios"]) != 2:
        raise ValueError("Frozen plan must contain two cost scenarios")
    specs = comparison_specs(plan)
    if len(set(specs)) != EXPECTED_COMPARISONS:
        raise ValueError(f"Frozen matrix must contain {EXPECTED_COMPARISONS} distinct comparisons")
    if plan.get("family_size") != EXPECTED_COMPARISONS:
        raise ValueError("Frozen family size differs from the comparison matrix")
    if plan.get("comparison_count") != EXPECTED_COMPARISONS:
        raise ValueError("Frozen comparison count differs from the matrix")
    if plan.get("account_count") != EXPECTED_ACCOUNTS:
        raise ValueError("Frozen account count differs from the matrix")
    if plan["account_terms"]["holding_sessions_from_actual_entry"] != 60:
        raise ValueError("Frozen original holding period must remain 60 sessions")
    if plan.get("all_extra_exits_same_gate") is not True:
        raise ValueError("Every exit candidate must use the same frozen gates")
    if plan.get("legal_limits_and_risk_budget_shared") is not True:
        raise ValueError("Legal limits and the risk budget must be shared")
    thresholds = plan["thresholds"]
    if (
        thresholds["minimum_annualized_net_return_delta_lower"] != 0.02
        or thresholds["minimum_net_win_rate_lower"] != 0.5
        or thresholds["minimum_net_win_rate_delta_lower"] != 0
        or thresholds["maximum_drawdown"] != 0.2
        or thresholds["maximum_open_exposure"] != 1
        or thresholds["minimum_joint_power"] != 0.8
    ):
        raise ValueError("Frozen economic thresholds were changed")
    if plan["resampling"] != {
        "block_sessions": 90,
        "resamples": 20000,
        "seed": 20261130,
    }:
        raise ValueError("Frozen resampling plan was changed")
    if plan["exit_rule_protocol"]["backstop"] != (
        "The original 60-session exit remains in force for every candidate. "
        "No candidate can hold longer than the original strategy merely because its "
        "earlier trigger did not fill."
    ):
        raise ValueError("Frozen backstop text was changed")
    if plan["risk_warning_limit_change"]["effective_date"] != "2026-07-06":
        raise ValueError("Risk-warning limit change date was changed")
    if plan.get("adoption_recorded") is not False:
        raise ValueError("Exploratory plan cannot record adoption")


def validate_revision(revision: dict, plan: dict | None = None) -> None:
    """Require a defect-correction revision, not a post-result parameter change."""
    if revision.get("revision_kind") != "defect_correction_after_review":
        raise ValueError("Issue #19 revision must be a defect correction")
    if revision.get("parameters_changed") is not False:
        raise ValueError("Issue #19 revision cannot change frozen parameters")
    if revision.get("adoption_thresholds_unchanged") is not True:
        raise ValueError("Issue #19 revision must keep adoption thresholds")
    if revision.get("adoption_recorded") is not False:
        raise ValueError("Issue #19 revision cannot record adoption")
    if revision["prior_plan"]["sha256"] != PLAN_SHA256:
        raise ValueError("Issue #19 revision references a different prior plan")
    if revision["prior_defect_evidence"]["summary_sha256"] != (
        "d85d88bedf5d3a2eb7d093a89e7546e0094694cfb7407cc635cd58accb426f1d"
    ):
        raise ValueError("Issue #19 revision references a different defect summary")
    unchanged = revision["unchanged"]
    if unchanged["fixed_sessions"] != 40 or unchanged["stop_loss_bps"] != 800:
        raise ValueError("Issue #19 revision changed the 40-session or 8% candidate")
    if unchanged["window"] != {"start": "2025-01-01", "end": "2026-11-06"}:
        raise ValueError("Issue #19 revision changed the evaluation window")
    if unchanged["expected_sessions"] != 446:
        raise ValueError("Issue #19 revision changed the expected session count")
    if unchanged["thresholds"] != {
        "minimum_annualized_net_return_delta_lower": 0.02,
        "minimum_net_win_rate_lower": 0.5,
        "minimum_net_win_rate_delta_lower": 0,
        "maximum_drawdown": 0.2,
        "maximum_open_exposure": 1,
        "minimum_joint_power": 0.8,
    }:
        raise ValueError("Issue #19 revision changed the adoption gates")
    if unchanged["resampling"] != {
        "block_sessions": 90,
        "resamples": 20000,
        "seed": 20261130,
    }:
        raise ValueError("Issue #19 revision changed the resampling plan")
    if plan is not None:
        if unchanged["window"] != plan["window"]:
            raise ValueError("Issue #19 revision window differs from the frozen plan")
        if unchanged["expected_sessions"] != plan["expected_sessions"]:
            raise ValueError("Issue #19 revision session count differs from the frozen plan")
        if unchanged["thresholds"] != plan["thresholds"]:
            raise ValueError("Issue #19 revision thresholds differ from the frozen plan")
        if unchanged["resampling"] != plan["resampling"]:
            raise ValueError("Issue #19 revision resampling differs from the frozen plan")
        if unchanged["family_size"] != plan["family_size"]:
            raise ValueError("Issue #19 revision family size differs from the frozen plan")
        if unchanged["account_count"] != plan["account_count"]:
            raise ValueError("Issue #19 revision account count differs from the frozen plan")
        if unchanged["cost_scenarios"] != [
            item["id"] for item in plan["cost_scenarios"]
        ]:
            raise ValueError("Issue #19 revision cost scenarios differ from the frozen plan")


def comparison_specs(plan: dict) -> tuple[ComparisonSpec, ...]:
    try:
        specs = tuple(
            ComparisonSpec(
                cash_model,
                strategy,
                cost["id"],
                _candidate_id(candidate),
            )
            for cash_model in plan["cash_models"]
            for strategy in plan["strategies"]
            for cost in plan["cost_scenarios"]
            for candidate in plan["exit_candidates"]
        )
    except (KeyError, TypeError) as error:
        raise ValueError("Frozen plan matrix entries are incomplete") from error
    if len(specs) != EXPECTED_COMPARISONS:
        raise ValueError("Frozen matrix does not have 16 comparisons")
    if len({spec.kind for spec in specs}) != 2:
        raise ValueError("Frozen matrix must contain two exit candidates")
    return specs


def candidate_version(
    source_version: str,
    cash_model: str,
    cost_id: str,
    kind: str,
) -> str:
    if kind not in {"fixed_40", "close_stop_8pct"}:
        raise ValueError(f"Unknown exit candidate: {kind}")
    return f"{source_version}+issue19-{cash_model}-{cost_id}-{kind}"


def baseline_version(source_version: str, cash_model: str, cost_id: str) -> str:
    if cost_id == "original":
        return source_version
    return f"{source_version}+issue19-{cash_model}-{cost_id}-neutral"


def _replace_policy_token(value: str, prefix: str, old: str, new: str) -> str:
    old_token, new_token = f"{prefix}:{old}", f"{prefix}:{new}"
    if value.count(old_token) != 1:
        raise ValueError(f"Expected exactly one {prefix} binding for {old}")
    return value.replace(old_token, new_token)


def bind_exit_protocol(
    source: SourceCase,
    plan: dict,
    execution: ExecutionPolicy,
    comparison_version: str,
    strategy_version: str,
    family_members: tuple[str, ...],
    *,
    exit_rule: ExitRule | None = None,
) -> FrozenProtocol:
    """Bind one account while changing only the exit trigger and cost policy."""
    original = source.protocol.protocol
    payload = original.model_dump(mode="json")
    trading = payload["trading"]
    old_execution = source.execution.policy_id
    new_execution = execution.policy_id
    trading["fees"] = [
        _replace_policy_token(item, "execution_policy", old_execution, new_execution)
        for item in trading["fees"]
    ]
    trading["slippage"] = _replace_policy_token(
        trading["slippage"], "execution_policy", old_execution, new_execution
    )
    if f"selection_policy:{source.neutral.policy_id}" not in trading["capacity"].split():
        raise ValueError("Sealed protocol does not bind the frozen selection policy")
    trading["entry_order_time"] = "next_session_open_limit"
    if exit_rule is not None and strategy_version not in family_members:
        raise ValueError("Candidate version is not in the complete frozen family")
    payload.update(
        study_id=plan["study_id"],
        hypothesis=(
            "Exploratory exit-rule comparison on already-used history; not adoption evidence"
        ),
        strategy_version=strategy_version,
        comparison_version=comparison_version,
        comparison_role="initial_reference",
        final_test_status="unknown",
        statistics={
            "confidence_level": plan["confidence_level"],
            "power_target": plan["thresholds"]["minimum_joint_power"],
            "dependence_method": plan["dependence_method"],
            "multiplicity_method": plan["multiplicity_method"],
            "family_id": plan["study_id"],
            "family_members": family_members,
            "review_schedule": (
                f"One exploratory report for the frozen {len(family_members)}-pair family."
            ),
            "test_set_rule": "single_final_use",
        },
        acceptance={
            "primary_return": "annualized_net_return",
            "minimum_return_delta": plan["thresholds"][
                "minimum_annualized_net_return_delta_lower"
            ],
            "minimum_win_rate": plan["thresholds"]["minimum_net_win_rate_lower"],
            "minimum_win_rate_delta": None,
            "max_drawdown": plan["thresholds"]["maximum_drawdown"],
            "max_open_exposure": plan["thresholds"]["maximum_open_exposure"],
            "claim": "return_improvement",
            "joint_rule": "all_requirements_must_pass",
        },
    )
    protocol = ResearchProtocol.model_validate(payload)
    content = {
        "parent_id": source.protocol.protocol_id,
        "plan_sha256": PLAN_SHA256,
        "revision_sha256": REVISION_SHA256,
        "protocol": protocol.model_dump(mode="json"),
    }
    encoded = json.dumps(content, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
    return FrozenProtocol(
        protocol_id=hashlib.sha256(encoded).hexdigest(),
        parent_id=source.protocol.protocol_id,
        revision=source.protocol.revision + 1,
        frozen_at=FROZEN_AT,
        protocol=protocol,
    )


def require_paired_experiment(
    baseline: PortfolioResult,
    candidate: PortfolioResult,
    baseline_protocol: FrozenProtocol,
    candidate_protocol: FrozenProtocol,
    exit_rule: ExitRule,
    binding: ExitRuleBinding,
) -> tuple[date, ...]:
    """Reject changed controls before computing any paired statistic."""
    calendar = require_paired_accounts(baseline, candidate)
    if baseline.selection_policy_id != candidate.selection_policy_id:
        raise ValueError("Paired accounts differ in selection policy")
    if baseline_protocol.protocol.trading != candidate_protocol.protocol.trading:
        raise ValueError("Paired protocols differ in trading constraints")
    if binding.protocol_id != candidate_protocol.protocol_id:
        raise ValueError("Exit-rule sidecar does not bind the candidate protocol")
    if binding.exit_rule.policy_id != exit_rule.policy_id:
        raise ValueError("Exit-rule sidecar does not bind the requested rule")
    if candidate_protocol.protocol.comparison_version != baseline.strategy_version:
        raise ValueError("Candidate comparison_version does not match the paired baseline")
    for field in (
        "universe",
        "data_snapshot_id",
        "data_cutoff",
        "train",
        "validation",
        "final_test",
        "final_test_status",
        "comparison_role",
        "benchmark",
        "acceptance",
        "metrics",
    ):
        if getattr(baseline_protocol.protocol, field) != getattr(
            candidate_protocol.protocol, field
        ):
            raise ValueError(f"Paired protocols differ in {field}")
    return calendar


def _calendar(account: PortfolioResult) -> tuple[date, ...]:
    days = tuple(day.date for day in account.daily_nav)
    if not days or days != tuple(sorted(set(days))):
        raise ValueError("Account must contain one complete, ordered calendar")
    return days


def _tail_metrics(account: PortfolioResult) -> dict:
    pnls = sorted(
        trade.net_pnl
        for trade in account.trades
        if trade.status == "closed" and trade.net_pnl is not None
    )
    if not pnls:
        return {
            "closed_trades": 0,
            "worst_single_trade_net_pnl": None,
            "worst_five_trades_sum_net_pnl": None,
            "lower_5pct_cvar": None,
            "loss_count": 0,
        }
    count = max(1, math.ceil(len(pnls) * 0.05))
    return {
        "closed_trades": len(pnls),
        "worst_single_trade_net_pnl": pnls[0],
        "worst_five_trades_sum_net_pnl": sum(pnls[:5]),
        "lower_5pct_cvar": mean(pnls[:count]),
        "loss_count": sum(value < 0 for value in pnls),
    }


def _cash_diagnostics(account: PortfolioResult) -> dict:
    last = account.daily_nav[-1]
    cash_fractions = [day.cash / day.nav for day in account.daily_nav if day.nav > 0]
    return {
        "ending_cash_cny": last.cash,
        "ending_available_cash_cny": last.available_cash,
        "ending_frozen_cash_cny": last.frozen_cash,
        "ending_market_value_cny": last.market_value,
        "ending_receivables_cny": last.receivables_value,
        "ending_nav_cny": last.nav,
        "ending_open_exposure": last.open_exposure,
        "ending_unexitable_exposure": account.metrics.unexitable_exposure,
        "zero_exposure_sessions": sum(day.open_exposure == 0 for day in account.daily_nav),
        "mean_cash_fraction": mean(cash_fractions) if cash_fractions else None,
        "minimum_available_cash_cny": min(day.available_cash for day in account.daily_nav),
        "maximum_frozen_cash_cny": max(day.frozen_cash for day in account.daily_nav),
        "sessions_with_reservations": sum(day.frozen_cash > 0 for day in account.daily_nav),
        "total_costs_cny": account.metrics.total_costs,
        "total_distributions_cny": sum(trade.distributions for trade in account.trades),
        "closed_net_pnl_cny": sum(
            trade.net_pnl for trade in account.trades if trade.net_pnl is not None
        ),
        "open_unrealized_pnl_cny": sum(
            trade.unrealized_pnl for trade in account.trades if trade.status == "open"
        ),
    }


def _capital_release(
    baseline: PortfolioResult,
    candidate: PortfolioResult,
    events: tuple,
) -> dict:
    calendar = _calendar(candidate)
    index = {day: position for position, day in enumerate(calendar)}
    baseline_trades = {trade.signal_id: trade for trade in baseline.trades}
    candidate_trades = {trade.signal_id: trade for trade in candidate.trades}
    details = []
    same_session_buys = 0
    for signal_id, tested in candidate_trades.items():
        control = baseline_trades.get(signal_id)
        if (
            control is None
            or tested.status != "closed"
            or control.status != "closed"
            or tested.exit_date is None
            or control.exit_date is None
            or tested.exit_date >= control.exit_date
        ):
            continue
        exit_position = index[tested.exit_date]
        day = candidate.daily_nav[exit_position]
        next_day = (
            candidate.daily_nav[exit_position + 1]
            if exit_position + 1 < len(calendar)
            else None
        )
        later_buys = [
            fill
            for fill in candidate.fills
            if fill.side == "buy"
            and fill.quantity > 0
            and fill.session is not None
            and fill.session > tested.exit_date
        ]
        next_buy = (
            min(later_buys, key=lambda fill: (fill.session, fill.symbol))
            if later_buys
            else None
        )
        same_day_buys = sum(
            fill.side == "buy"
            and fill.quantity > 0
            and fill.session == tested.exit_date
            for fill in candidate.fills
        )
        same_session_buys += same_day_buys
        details.append(
            {
                "signal_id": signal_id,
                "symbol": tested.symbol,
                "candidate_exit_date": tested.exit_date.isoformat(),
                "baseline_exit_date": control.exit_date.isoformat(),
                "sessions_earlier": index[control.exit_date] - exit_position,
                "exit_cash_cny": tested.exit_cash,
                "cash_on_exit_session_cny": day.cash,
                "available_cash_on_exit_session_cny": day.available_cash,
                "frozen_cash_on_exit_session_cny": day.frozen_cash,
                "cash_on_next_session_cny": next_day.cash if next_day else None,
                "available_cash_on_next_session_cny": (
                    next_day.available_cash if next_day else None
                ),
                "frozen_cash_on_next_session_cny": (
                    next_day.frozen_cash if next_day else None
                ),
                "same_exit_session_buy_fills": same_day_buys,
                "next_buy_fill": (
                    {
                        "session": (
                            next_buy.session.isoformat() if next_buy.session else None
                        ),
                        "symbol": next_buy.symbol,
                        "quantity": next_buy.quantity,
                        "gross_cny": next_buy.gross,
                    }
                    if next_buy is not None
                    else None
                ),
            }
        )
    earlier = [row["sessions_earlier"] for row in details]
    return {
        "early_exit_count": len(details),
        "exit_cash_cny": sum(row["exit_cash_cny"] for row in details),
        "median_sessions_earlier": median(earlier) if earlier else None,
        "total_sessions_earlier": sum(earlier),
        "same_exit_session_buy_fill_count": same_session_buys,
        "reinvested_after_early_exit_count": sum(
            row["next_buy_fill"] is not None for row in details
        ),
        "same_batch_rule": (
            "All buy submissions are frozen before the opening auction matching. Positive "
            "sale proceeds become available after that auction and can fund only a later batch."
        ),
        "details": details,
    }


def _exit_event_diagnostics(account: PortfolioResult, events: tuple) -> list[dict]:
    """Keep actual sell fills and retry reasons, not only the trigger close."""
    diagnostics = []
    for event in events:
        attempts = [
            fill
            for fill in account.fills
            if fill.side == "sell" and fill.trade_id == event.trade_id
        ]
        fills = [fill for fill in attempts if fill.quantity > 0]
        filled_quantity = 0
        filled_value = 0.0
        for fill in fills:
            assert fill.price is not None, "positive sell fill must have a price"
            filled_quantity += fill.quantity
            filled_value += fill.price * fill.quantity
        average_price = filled_value / filled_quantity if filled_quantity else None
        first_session = min((fill.session for fill in fills if fill.session), default=None)
        last_session = max((fill.session for fill in fills if fill.session), default=None)
        gap = None
        gap_reason = None
        if (
            event.stop_reference_price is not None
            and average_price is not None
            and first_session is not None
            and last_session is not None
        ):
            basis_changed = any(
                action.trade_id == event.trade_id
                and action.symbol == event.symbol
                and action.quantity_before != action.quantity_after
                and event.trigger_date < action.date <= last_session
                for action in account.corporate_actions
            )
            if basis_changed:
                gap_reason = (
                    "corporate_action_changed_share_basis_between_trigger_and_fill"
                )
            else:
                gap = average_price / event.stop_reference_price - 1
        diagnostics.append(
            {
                "order_id": event.order_id,
                "trade_id": event.trade_id,
                "signal_id": event.signal_id,
                "symbol": event.symbol,
                "trigger_date": event.trigger_date.isoformat(),
                "scheduled_for": (
                    event.scheduled_for.isoformat() if event.scheduled_for else None
                ),
                "trigger_reasons": list(event.reasons),
                "trigger_close_price": event.close_price,
                "entry_fill_price": event.entry_fill_price,
                "stop_reference_price": event.stop_reference_price,
                "stop_reference_method": event.stop_reference_method,
                "stop_reference_actions": list(event.stop_reference_actions),
                "stop_threshold": event.stop_threshold,
                "actual_fill_date": first_session.isoformat() if first_session else None,
                "last_fill_date": last_session.isoformat() if last_session else None,
                "actual_fill_price": average_price,
                "filled_quantity": filled_quantity,
                "retry_count": max(0, len(attempts) - 1),
                "retry_reasons": [
                    {
                        "session": fill.session.isoformat() if fill.session else None,
                        "status": fill.status,
                        "reason": fill.reason,
                        "filled_quantity": fill.quantity,
                    }
                    for fill in attempts
                ],
                "reference_to_actual_fill_gap": gap,
                "reference_to_actual_fill_gap_reason": gap_reason,
            }
        )
    return diagnostics


def _known_gap_exposure(account: PortfolioResult) -> dict:
    trades = [
        trade.model_dump(mode="json")
        for trade in account.trades
        if trade.symbol == KNOWN_GAP_SYMBOL
    ]
    fills = [
        fill.model_dump(mode="json")
        for fill in account.fills
        if fill.symbol == KNOWN_GAP_SYMBOL
    ]
    actions = [
        action.model_dump(mode="json")
        for action in account.corporate_actions
        if action.symbol == KNOWN_GAP_SYMBOL
    ]
    return {
        "symbol": KNOWN_GAP_SYMBOL,
        "known_gap_date": KNOWN_GAP_DATE.isoformat(),
        "trade_count": len(trades),
        "fill_count": len(fills),
        "action_count": len(actions),
        "has_signal": bool(trades),
        "has_exposure": any(
            trade.get("entry_date") is not None or trade.get("status") == "closed"
            for trade in trades
        )
        or bool(actions),
        "trades": trades,
        "fills": fills,
        "actions": actions,
    }


def _account_summary(
    account: PortfolioResult,
    artifacts: dict,
    *,
    exit_rule: ExitRule | None,
    events: tuple = (),
    stop_skips: tuple = (),
) -> dict:
    last = account.daily_nav[-1]
    return {
        "strategy_version": account.strategy_version,
        "protocol_id": account.protocol_id,
        "data_snapshot_id": account.data_snapshot_id,
        "execution_policy_id": account.execution_policy_id,
        "selection_policy_id": account.selection_policy_id,
        "initial_capital_cny": account.initial_capital,
        "window": account.window.model_dump(mode="json"),
        "metrics": account.metrics.model_dump(mode="json"),
        "coverage": account.coverage.model_dump(mode="json"),
        "data_evidence_kind": account.evidence_kind,
        "data_qualified": account.data_qualified,
        "execution_qualified": account.execution_qualified,
        "qualification_reasons": account.qualification_reasons,
        "execution_reasons": account.execution_reasons,
        "exit_rule": exit_rule.model_dump(mode="json") if exit_rule else None,
        "exit_policy_id": exit_rule.policy_id if exit_rule else None,
        "exit_event_count": len(events),
        "stop_skips": [
            skip.model_dump(mode="json") for skip in stop_skips
        ],
        "open_at_end": {
            "market_value_cny": last.market_value,
            "receivables_value_cny": last.receivables_value,
            "nav_cny": last.nav,
            "lots": [
                trade.model_dump(mode="json")
                for trade in account.trades
                if trade.status == "open"
            ],
        },
        "cash_outcomes": _cash_diagnostics(account),
        "tail_risk": _tail_metrics(account),
        "known_gap_exposure": _known_gap_exposure(account),
        "artifacts": artifacts,
    }


def _threshold_checks(dependence: Any, candidate: PortfolioResult, thresholds: dict) -> dict:
    win_rate = dependence.candidate_win_rate
    win_delta = dependence.win_rate_delta
    values = {
        "minimum_annualized_net_return_delta_lower": (
            dependence.annualized_return_delta.lower,
            ">=",
        ),
        "minimum_net_win_rate_lower": (win_rate.lower if win_rate else None, ">="),
        "minimum_net_win_rate_delta_lower": (win_delta.lower if win_delta else None, ">="),
        "maximum_drawdown": (candidate.metrics.max_drawdown, "<="),
        "maximum_open_exposure": (candidate.metrics.open_exposure, "<="),
        "minimum_joint_power": (None, ">="),
    }
    checks = {}
    for name, (value, operator) in values.items():
        threshold = thresholds[name]
        passed = None
        if value is not None and name != "minimum_joint_power":
            passed = value >= threshold if operator == ">=" else value <= threshold
        checks[name] = {
            "value": value,
            "operator": operator,
            "threshold": threshold,
            "passed": passed,
            "reason": POWER_REASON if name == "minimum_joint_power" else None,
        }
    return checks


def _comparison(
    calendar: tuple[date, ...],
    baseline: PortfolioResult,
    candidate: PortfolioResult,
    baseline_artifacts: dict,
    candidate_artifacts: dict,
    plan: dict,
    *,
    cash_model: str,
    strategy: str,
    cost_id: str,
    kind: str,
    rule: ExitRule,
    events: tuple,
    stop_skips: tuple = (),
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
    controls = _account_summary(baseline, baseline_artifacts, exit_rule=None)
    tested = _account_summary(
        candidate,
        candidate_artifacts,
        exit_rule=rule,
        events=events,
        stop_skips=stop_skips,
    )
    deltas = {}
    for name in (
        "portfolio_net_return",
        "annualized_net_return",
        "net_win_rate",
        "average_win",
        "average_loss",
        "net_expectancy",
        "total_costs",
        "max_drawdown",
        "open_exposure",
    ):
        actual = tested["metrics"].get(name)
        reference = controls["metrics"].get(name)
        deltas[name] = actual - reference if actual is not None and reference is not None else None
    tail = {
        name: {
            "baseline": controls["tail_risk"][name],
            "candidate": tested["tail_risk"][name],
            "delta_candidate_minus_baseline": (
                tested["tail_risk"][name] - controls["tail_risk"][name]
                if tested["tail_risk"][name] is not None
                and controls["tail_risk"][name] is not None
                else None
            ),
        }
        for name in (
            "worst_single_trade_net_pnl",
            "worst_five_trades_sum_net_pnl",
            "lower_5pct_cvar",
        )
    }
    checks = _threshold_checks(dependence, candidate, plan["thresholds"])
    reasons = [
        "Historical data was already observed and used; this is exploratory.",
        COMPARATOR_REASON,
        SAMPLE_REASON,
        POWER_REASON if checks["minimum_joint_power"]["passed"] is None else "",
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
        "cash_model": cash_model,
        "strategy": strategy,
        "cost_id": cost_id,
        "kind": kind,
        "baseline": controls,
        "candidate": tested,
        "delta_candidate_minus_baseline": deltas,
        "tail_risk_delta": tail,
        "capital_release": _capital_release(baseline, candidate, events),
        "exit_event_diagnostics": _exit_event_diagnostics(candidate, events),
        "adjusted_intervals": dependence.model_dump(mode="json"),
        "necessary_conditions": checks,
        "eligibility": {
            **EXPLORATORY_ELIGIBILITY,
            "historical_use": "known_historical_research_use",
        },
        "joint_power": None,
        "joint_power_reason": POWER_REASON,
        "positive_net_gain": (deltas["portfolio_net_return"] or 0) > 0,
        "evidence_kind": "historical_simulation",
        "reasons": [reason for reason in reasons if reason],
        "conclusion": DECISION,
    }


def _write_account(
    case_dir: Path,
    account: PortfolioResult,
    protocol: FrozenProtocol,
    execution: ExecutionPolicy,
    selection: PortfolioPolicy,
    source: SourceCase,
    snapshot_ref: dict,
    inputs_ref: dict,
    plan_ref: dict,
    cost_scenario: dict,
    account_version: str,
    *,
    exit_rule: ExitRule | None,
    events: tuple = (),
    stop_skips: tuple = (),
) -> dict:
    case_dir.mkdir(parents=True, exist_ok=False)
    account_path = case_dir / "account.json"
    write(account_path, account.model_dump(mode="json"))
    protocol_path = case_dir / "protocol.json"
    write(protocol_path, protocol.model_dump(mode="json"))
    rule_record = {
        "account_version": account_version,
        "exit_rule": exit_rule.model_dump(mode="json") if exit_rule else None,
        "policy_id": exit_rule.policy_id if exit_rule else None,
        "protocol_id": protocol.protocol_id,
        "binding_schema": "research-exit-rule-binding-v1",
        "binding_id": (
            ExitRuleBinding(
                protocol_id=protocol.protocol_id,
                exit_rule=exit_rule,
            ).binding_id
            if exit_rule
            else None
        ),
        "events": [event.model_dump(mode="json") for event in events],
        "stop_skips": [skip.model_dump(mode="json") for skip in stop_skips],
    }
    rule_path = case_dir / "exit_rule.json"
    write(rule_path, rule_record)
    binding_path = case_dir / "binding.json"
    binding = {
        "account": ref(account_path),
        "protocol": ref(protocol_path),
        "exit_rule": ref(rule_path),
        "plan": plan_ref,
        "inputs": inputs_ref,
        "source": {**source.references, "snapshot": snapshot_ref},
        "selection_policy": selection.model_dump(mode="json"),
        "execution_policy": execution.model_dump(mode="json"),
        "execution_policy_id": execution.policy_id,
        "cost_scenario": cost_scenario,
        "exit_rule_record": rule_record,
        "evidence_kind": "exploratory_historical_simulation",
        "eligibility": EXPLORATORY_ELIGIBILITY,
    }
    write(binding_path, binding)
    return {
        "account": binding["account"],
        "protocol": binding["protocol"],
        "exit_rule": binding["exit_rule"],
        "binding": ref(binding_path),
    }


def _replay_baseline(
    snapshot: DatasetSnapshot,
    protocol: FrozenProtocol,
    execution: ExecutionPolicy,
    selection: PortfolioPolicy,
    sealed: PortfolioResult,
) -> PortfolioResult:
    return run_portfolio(
        snapshot,
        protocol,
        execution,
        selection,
        signals=sealed.signals,
        benchmark={item.date: item.nav for item in sealed.benchmark}
        if sealed.benchmark
        else None,
        window=sealed.window,
    )


def _replay_candidate(
    snapshot: DatasetSnapshot,
    protocol: FrozenProtocol,
    execution: ExecutionPolicy,
    selection: PortfolioPolicy,
    sealed: PortfolioResult,
    rule: ExitRule,
) -> ExitPortfolioResult:
    binding = ExitRuleBinding(protocol_id=protocol.protocol_id, exit_rule=rule)
    return run_exit_portfolio(
        snapshot,
        protocol,
        execution,
        selection,
        exit_rule=rule,
        binding=binding,
        signals=sealed.signals,
        benchmark={item.date: item.nav for item in sealed.benchmark}
        if sealed.benchmark
        else None,
        window=sealed.window,
    )


def _run_slice(
    out: Path,
    cash_model: str,
    strategy: str,
    source: SourceCase,
    snapshot: DatasetSnapshot,
    snapshot_ref: dict,
    inputs_ref: dict,
    plan_ref: dict,
    plan: dict,
    family_members: tuple[str, ...],
) -> tuple[list[dict], int]:
    require_source_terms(source, plan)
    sealed = PortfolioResult.model_validate_json(
        read_verified_source(source.references["account"])
    )
    if sealed.window != DateWindow.model_validate(plan["window"]):
        raise ValueError(f"Wrong sealed account window for {cash_model}/{strategy}")
    baselines: dict[str, PortfolioResult] = {}
    baseline_protocols: dict[str, FrozenProtocol] = {}
    baseline_artifacts: dict[str, dict] = {}
    for scenario in plan["cost_scenarios"]:
        cost_id = scenario["id"]
        execution = cost_execution_policy(source.execution, scenario)
        version = baseline_version(
            source.protocol.protocol.strategy_version, cash_model, cost_id
        )
        if cost_id == "original":
            protocol = source.protocol
        else:
            protocol = bind_exit_protocol(
                source,
                plan,
                execution,
                source.protocol.protocol.strategy_version,
                version,
                family_members,
            )
        progress(
            "baseline_replay_started",
            cash_model=cash_model,
            strategy=strategy,
            cost_id=cost_id,
            signals=len(sealed.signals),
        )
        baseline = _replay_baseline(snapshot, protocol, execution, source.neutral, sealed)
        if cost_id == "original":
            if baseline != sealed:
                fields = [
                    name
                    for name in PortfolioResult.model_fields
                    if getattr(sealed, name) != getattr(baseline, name)
                ]
                raise ValueError(
                    "Unstressed baseline differs from the sealed account: " + ", ".join(fields)
                )
        else:
            _require_shared_market_inputs(sealed, baseline)
        require_baseline_sessions(baseline, plan)
        if baseline.selection_policy_id != source.neutral.policy_id:
            raise ValueError("Baseline replay changed the frozen selection policy")
        artifacts = _write_account(
            out / cash_model / strategy / cost_id / "neutral",
            baseline,
            protocol,
            execution,
            source.neutral,
            source,
            snapshot_ref,
            inputs_ref,
            plan_ref,
            scenario,
            version,
            exit_rule=None,
        )
        baselines[cost_id] = baseline
        baseline_protocols[cost_id] = protocol
        baseline_artifacts[cost_id] = artifacts
        progress(
            "baseline_replay_completed",
            cash_model=cash_model,
            strategy=strategy,
            cost_id=cost_id,
            control_parity=cost_id == "original",
        )

    rows = []
    for scenario in plan["cost_scenarios"]:
        cost_id = scenario["id"]
        execution = cost_execution_policy(source.execution, scenario)
        baseline = baselines[cost_id]
        baseline_protocol = baseline_protocols[cost_id]
        for candidate_spec in plan["exit_candidates"]:
            kind = _candidate_id(candidate_spec)
            rule = ExitRule.model_validate(
                {name: value for name, value in candidate_spec.items() if name != "id"}
            )
            candidate_account_version = candidate_version(
                source.protocol.protocol.strategy_version,
                cash_model,
                cost_id,
                kind,
            )
            protocol = bind_exit_protocol(
                source,
                plan,
                execution,
                baseline.strategy_version,
                candidate_account_version,
                family_members,
                exit_rule=rule,
            )
            progress(
                "candidate_replay_started",
                cash_model=cash_model,
                strategy=strategy,
                cost_id=cost_id,
                kind=kind,
            )
            replayed = _replay_candidate(
                snapshot,
                protocol,
                execution,
                source.neutral,
                sealed,
                rule,
            )
            candidate = replayed.account
            binding = ExitRuleBinding(
                protocol_id=protocol.protocol_id,
                exit_rule=rule,
            )
            calendar = require_paired_experiment(
                baseline, candidate, baseline_protocol, protocol, rule, binding
            )
            artifacts = _write_account(
                out / cash_model / strategy / cost_id / kind,
                candidate,
                protocol,
                execution,
                source.neutral,
                source,
                snapshot_ref,
                inputs_ref,
                plan_ref,
                scenario,
                candidate_account_version,
                exit_rule=rule,
                events=replayed.events,
                stop_skips=replayed.stop_skips,
            )
            rows.append(
                _comparison(
                    calendar,
                    baseline,
                    candidate,
                    baseline_artifacts[cost_id],
                    artifacts,
                    plan,
                    cash_model=cash_model,
                    strategy=strategy,
                    cost_id=cost_id,
                    kind=kind,
                    rule=rule,
                    events=replayed.events,
                    stop_skips=replayed.stop_skips,
                )
            )
            progress(
                "candidate_comparison_completed",
                cash_model=cash_model,
                strategy=strategy,
                cost_id=cost_id,
                kind=kind,
            )
            del replayed, candidate
    return rows, 2 * (1 + len(plan["exit_candidates"]))


def _cost_pressure_checks(rows: list[dict]) -> list[dict]:
    grouped: dict[tuple[str, str, str], dict[str, float | None]] = {}
    for row in rows:
        key = (row["strategy"], row["cash_model"], row["kind"])
        grouped.setdefault(key, {})[row["cost_id"]] = row[
            "delta_candidate_minus_baseline"
        ]["portfolio_net_return"]
    checks = []
    for (strategy, cash_model, kind), values in sorted(grouped.items()):
        normal = values.get("original")
        stressed = values.get("2x")
        checks.append(
            {
                "strategy": strategy,
                "cash_model": cash_model,
                "kind": kind,
                "original_delta": normal,
                "2x_delta": stressed,
                "passed": normal is not None
                and stressed is not None
                and normal > 0
                and stressed > 0,
            }
        )
    return checks


def _reference_gates(rows: list[dict], pressure: list[dict], plan: dict) -> dict:
    all_conditions = all(
        check["passed"] is True
        for row in rows
        for name, check in row["necessary_conditions"].items()
        if name != "minimum_joint_power"
    )
    return {
        "all_estimable_necessary_conditions": all_conditions,
        "positive_net_gain_under_original_and_2x": pressure,
        "positive_net_gain_all_passed": bool(pressure)
        and all(item["passed"] for item in pressure),
        "minimum_joint_power": {
            "value": None,
            "threshold": plan["thresholds"]["minimum_joint_power"],
            "passed": None,
            "reason": POWER_REASON,
        },
        "independent_untouched_sample": False,
        "approved_full_account_comparator": False,
        "formal_confirmation_possible": False,
        "reason": f"{COMPARATOR_REASON} {SAMPLE_REASON} {POWER_REASON}",
    }


def risk_warning_limit_diagnostic(
    snapshot: DatasetSnapshot,
    change_date: date = RISK_WARNING_LIMIT_DATE,
) -> dict:
    """Check the explicit daily ST bounds around the official change; do not infer them."""
    before = max((day for day in snapshot.calendar if day < change_date), default=None)
    prior = (
        max((day for day in snapshot.calendar if day < before), default=None)
        if before is not None
        else None
    )
    on = min((day for day in snapshot.calendar if day >= change_date), default=None)
    if prior is None or before is None or on is None:
        return {
            "official_effective_date": change_date.isoformat(),
            "prior_session": None if prior is None else prior.isoformat(),
            "before_session": None if before is None else before.isoformat(),
            "on_session": None if on is None else on.isoformat(),
            "limitation": "The snapshot calendar does not contain both sides of the rule change.",
        }
    states = {
        (state.symbol, state.effective_date): state
        for state in snapshot.states
        if state.effective_date in (before, on)
    }
    bars = {
        (bar.symbol, bar.date): bar
        for bar in snapshot.bars
        if bar.date in (prior, before)
        and bar.price_basis == "raw"
        and bar.status == "trading"
        and bar.close is not None
        and bar.available_on <= bar.date
    }
    st_symbols = sorted(
        {
            symbol
            for (symbol, session), state in states.items()
            if session == on and state.is_st
        }
    )
    widened = 0
    unchanged = 0
    missing = 0
    examples = []
    for symbol in st_symbols:
        prior_state = states.get((symbol, before))
        current_state = states.get((symbol, on))
        prior_bar = bars.get((symbol, prior))
        before_bar = bars.get((symbol, before))
        if (
            prior_state is None
            or current_state is None
            or prior_bar is None
            or before_bar is None
            or prior_bar.close in (None, 0)
            or before_bar.close in (None, 0)
            or prior_state.limit_up is None
            or prior_state.limit_down is None
            or current_state.limit_up is None
            or current_state.limit_down is None
            or prior_state.limit_rule != "bounded"
            or current_state.limit_rule != "bounded"
        ):
            missing += 1
            continue
        prior_close = prior_bar.close
        current_close = before_bar.close
        prior_up = prior_state.limit_up / prior_close - 1
        current_up = current_state.limit_up / current_close - 1
        prior_down = prior_state.limit_down / prior_close - 1
        current_down = current_state.limit_down / current_close - 1
        did_widen = (
            current_up >= prior_up + 0.04 and current_down <= prior_down - 0.04
        )
        widened += did_widen
        unchanged += not did_widen
        if len(examples) < 5:
            examples.append(
                {
                    "symbol": symbol,
                    "prior_close": prior_close,
                    "previous_close": current_close,
                    "before_limit_up": prior_state.limit_up,
                    "before_limit_down": prior_state.limit_down,
                    "before_up_fraction": prior_up,
                    "before_down_fraction": prior_down,
                    "on_limit_up": current_state.limit_up,
                    "on_limit_down": current_state.limit_down,
                    "on_up_fraction": current_up,
                    "on_down_fraction": current_down,
                    "explicit_bounds_widened": did_widen,
                    "before_available_on": prior_state.available_on.isoformat(),
                    "on_available_on": current_state.available_on.isoformat(),
                }
            )
    limitation = []
    if not snapshot.manifest.states_complete:
        limitation.append("states_complete is false; historical ST coverage is not proven complete")
    if missing:
        limitation.append(f"{missing} ST symbols lack a usable pair of explicit bounds")
    if unchanged:
        limitation.append(f"{unchanged} ST symbols did not show a widening on the official date")
    return {
        "official_effective_date": change_date.isoformat(),
        "source_url": (
            "https://www.sse.com.cn/lawandrules/sselawsrules2025/stocks/exchange/"
            "c/c_20260424_10816482.shtml"
        ),
        "prior_session": prior.isoformat(),
        "before_session": before.isoformat(),
        "on_session": on.isoformat(),
        "st_symbol_count": len(st_symbols),
        "explicitly_widened_count": widened,
        "unchanged_or_not_widened_count": unchanged,
        "missing_or_unusable_count": missing,
        "states_complete": snapshot.manifest.states_complete,
        "calendar_complete": snapshot.manifest.calendar_complete,
        "examples": examples,
        "assessment": (
            "The engine consumes the explicit per-session limit_up and limit_down. "
            "This diagnostic checks the observed transition; it does not replace a source audit."
        ),
        "limitations": limitation,
    }


def _known_gap_exposure_summary(rows: list[dict]) -> dict:
    exposures = []
    initial_capitals = set()
    observed_net_pnls_by_account = []
    seen: dict[tuple[str, str, str, str], dict] = {}
    for row in rows:
        for side in ("baseline", "candidate"):
            exposure = row[side]["known_gap_exposure"]
            initial_capitals.add(row[side]["initial_capital_cny"])
            if exposure["has_exposure"]:
                key = (
                    row["cash_model"],
                    row["cost_id"],
                    side,
                    row[side]["strategy_version"],
                )
                if key in seen:
                    seen[key]["comparison_occurrences"] += 1
                    continue
                record = {
                    "cash_model": row["cash_model"],
                    "strategy": row["strategy"],
                    "cost_id": row["cost_id"],
                    "kind": row["kind"] if side == "candidate" else "neutral",
                    "side": side,
                    "strategy_version": row[side]["strategy_version"],
                    "exposure": exposure,
                    "comparison_occurrences": 1,
                }
                seen[key] = record
                exposures.append(record)
                account_pnls = [
                    trade["net_pnl"]
                    for trade in exposure["trades"]
                    if trade.get("symbol") == KNOWN_GAP_SYMBOL
                    and trade.get("status") == "closed"
                    and trade.get("net_pnl") is not None
                ]
                if account_pnls:
                    observed_net_pnls_by_account.append(sum(account_pnls))
    observed_total = (
        sum(observed_net_pnls_by_account)
        if observed_net_pnls_by_account
        else None
    )
    observed_worst = (
        min(observed_net_pnls_by_account)
        if observed_net_pnls_by_account
        else None
    )
    initial_capital = min(initial_capitals) if len(initial_capitals) == 1 else None
    observed_share = (
        abs(observed_worst) / initial_capital
        if observed_worst is not None and initial_capital
        else None
    )
    return {
        "symbol": KNOWN_GAP_SYMBOL,
        "known_gap_date": KNOWN_GAP_DATE.isoformat(),
        "has_exposure": bool(exposures),
        "unique_account_count": len(exposures),
        "comparison_exposure_records": sum(
            record["comparison_occurrences"] for record in exposures
        ),
        "observed_closed_net_pnl_by_account_cny": observed_net_pnls_by_account,
        "observed_worst_account_net_pnl_cny": observed_worst,
        "observed_total_closed_net_pnl_cny": observed_total,
        "observed_initial_capital_cny": initial_capital,
        "observed_worst_account_loss_share_of_initial_capital": observed_share,
        "accounts": exposures,
        "note": (
            "The frozen adapter is known not to support the 2026-07-14 603826 "
            "stock-plus-cash event. Any exposure is reported, not repaired in this ticket."
        ),
        "sensitivity_boundary": (
            "The per-account observed closed net P&L is the sealed adapter's loss "
            "magnitude, not an estimate of the missing corporate-action adjustment. "
            "The same 603826 trade appears in the min and max cash-model baselines, so "
            "the total across accounts is not a portfolio loss. The figure is not added "
            "to or subtracted from any candidate return and does not make the used "
            "history adoption evidence."
        ),
    }


def _canonical_sha256(value: object) -> str:
    encoded = json.dumps(
        value,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    ).encode()
    return hashlib.sha256(encoded).hexdigest()


def _stable_coverage(coverage: dict) -> dict:
    return {
        name: coverage[name]
        for name in (
            "total_sessions",
            "raw_signal_count",
            "accepted_entry_orders",
            "filled_entries",
            "unfilled_entries",
            "closed_trade_count",
            "open_lots",
            "stale_valuation_dates",
        )
        if name in coverage
    }


def _stable_account(account: dict) -> dict:
    selected = {
        name: account[name]
        for name in (
            "strategy_version",
            "protocol_id",
            "data_snapshot_id",
            "execution_policy_id",
            "selection_policy_id",
            "initial_capital_cny",
            "window",
            "metrics",
            "data_evidence_kind",
            "data_qualified",
            "execution_qualified",
            "qualification_reasons",
            "execution_reasons",
            "exit_rule",
            "exit_policy_id",
            "exit_event_count",
            "open_at_end",
            "cash_outcomes",
            "tail_risk",
            "known_gap_exposure",
            "stop_skips",
        )
        if name in account
    }
    if "coverage" in account:
        selected["coverage"] = _stable_coverage(account["coverage"])
    return selected


def _stable_comparison(row: dict) -> dict:
    return {
        "cash_model": row["cash_model"],
        "strategy": row["strategy"],
        "cost_id": row["cost_id"],
        "kind": row["kind"],
        "baseline": _stable_account(row["baseline"]),
        "candidate": _stable_account(row["candidate"]),
        "delta_candidate_minus_baseline": row["delta_candidate_minus_baseline"],
        "tail_risk_delta": row["tail_risk_delta"],
        "capital_release": row["capital_release"],
        "exit_event_diagnostics": row.get("exit_event_diagnostics", []),
        "adjusted_intervals": row["adjusted_intervals"],
        "necessary_conditions": row["necessary_conditions"],
        "eligibility": row["eligibility"],
        "positive_net_gain": row["positive_net_gain"],
        "conclusion": row["conclusion"],
        "reasons": row["reasons"],
    }


def result_evidence(summary: dict) -> dict:
    """Stable result identity: no paths, wall-clock metadata or runtime package data."""
    payload = {
        "schema": RESULT_EVIDENCE_SCHEMA,
        "study_id": summary.get("study_id"),
        "baseline_id": summary.get("baseline_id"),
        "window": summary.get("window"),
        "session_count": summary.get("session_count"),
        "plan_sha256": summary.get("plan", {}).get("sha256"),
        "revision_sha256": summary.get("plan", {}).get("revision_sha256"),
        "input_identity_sha256": summary.get("input_binding", {}).get("identity_sha256"),
        "comparisons": [_stable_comparison(row) for row in summary.get("comparisons", [])],
        "cost_pressure_checks": summary.get("cost_pressure_checks"),
        "reference_gates": summary.get("reference_gates"),
        "risk_warning_limit_change": summary.get("risk_warning_limit_change"),
        "known_gap_exposure": summary.get("known_gap_exposure"),
        "deployed_flag_rebound_interaction": summary.get(
            "deployed_flag_rebound_interaction"
        ),
        "confirmation_status": summary.get("confirmation_status"),
        "conclusion": summary.get("conclusion"),
    }
    return {
        "schema": RESULT_EVIDENCE_SCHEMA,
        "sha256": _canonical_sha256(payload),
        "comparison_count": len(payload["comparisons"]),
        "account_count": summary.get("account_count"),
        "plan_sha256": payload["plan_sha256"],
        "revision_sha256": payload["revision_sha256"],
        "input_identity_sha256": payload["input_identity_sha256"],
    }


def stable_input_identity(
    archive,
    plan: dict,
    *,
    family_members: tuple[str, ...],
) -> dict:
    """Bind measurement inputs without output paths, current time or process data."""
    source_files = []
    for path in _source_paths():
        relative = path.relative_to(ROOT)
        content = path.read_bytes()
        source_files.append(
            {
                "path": str(relative),
                "bytes": len(content),
                "sha256": hashlib.sha256(content).hexdigest(),
            }
        )
    source_cases = {}
    for cash_model in plan["cash_models"]:
        source_cases[cash_model] = {}
        for strategy in plan["strategies"]:
            case = archive.cases[cash_model, strategy]
            source_cases[cash_model][strategy] = {
                "member_id": case.member_id,
                "protocol_id": case.protocol.protocol_id,
                "report_sha256": case.references["report"]["sha256"],
                "account_sha256": case.references["account"]["sha256"],
                "protocol_sha256": case.references["protocol"]["sha256"],
            }
    payload = {
        "schema_version": 1,
        "study_id": plan["study_id"],
        "plan_sha256": PLAN_SHA256,
        "revision_sha256": REVISION_SHA256,
        "baseline_sha256": archive.baseline_ref["sha256"],
        "source_seal_sha256": archive.seal_ref["sha256"],
        "snapshots": {
            cash_model: {
                "sha256": snapshot_ref["sha256"],
                "bytes": snapshot_ref["bytes"],
            }
            for cash_model, snapshot_ref in archive.snapshots.items()
        },
        "source_cases": source_cases,
        "source_files": source_files,
        "family_members": list(family_members),
        "git_commit": subprocess.check_output(
            ["git", "rev-parse", "HEAD"], cwd=ROOT, text=True
        ).strip(),
    }
    return {**payload, "sha256": _canonical_sha256(payload)}


def _compact_gap_exposure(exposure: dict) -> dict:
    accounts = []
    for record in exposure.get("accounts", []):
        raw = record.get("exposure", {})
        accounts.append(
            {
                "cash_model": record.get("cash_model"),
                "strategy": record.get("strategy"),
                "cost_id": record.get("cost_id"),
                "kind": record.get("kind"),
                "side": record.get("side"),
                "strategy_version": record.get("strategy_version"),
                "has_exposure": raw.get("has_exposure"),
                "trade_count": raw.get("trade_count"),
                "fill_count": raw.get("fill_count"),
                "action_count": raw.get("action_count"),
                "comparison_occurrences": record.get("comparison_occurrences"),
                "trades": [
                    {
                        name: trade.get(name)
                        for name in (
                            "symbol",
                            "entry_date",
                            "exit_date",
                            "entry_quantity",
                            "entry_cash",
                            "exit_cash",
                            "distributions",
                            "net_pnl",
                        )
                    }
                    for trade in raw.get("trades", [])
                ],
            }
        )
    return {
        name: exposure.get(name)
        for name in (
            "symbol",
            "known_gap_date",
            "has_exposure",
            "unique_account_count",
            "comparison_exposure_records",
            "observed_closed_net_pnl_by_account_cny",
            "observed_worst_account_net_pnl_cny",
            "observed_total_closed_net_pnl_cny",
            "observed_initial_capital_cny",
            "observed_worst_account_loss_share_of_initial_capital",
            "note",
            "sensitivity_boundary",
        )
    } | {"accounts": accounts}


def _compact_account(account: dict) -> dict:
    def grouped(reasons: list[str]) -> dict[str, int]:
        groups: dict[str, int] = {}
        for reason in reasons:
            if reason.startswith("执行模型或输入未覆盖:"):
                group = "执行模型或输入未覆盖:" + reason.rsplit(":", 1)[-1]
            elif reason.startswith(("buy:", "sell:")):
                group = reason.rsplit(":", 1)[-1]
            else:
                group = reason.split("：", 1)[0]
            groups[group] = groups.get(group, 0) + 1
        return groups

    qualification_reasons = list(account.get("qualification_reasons") or [])
    execution_reasons = list(account.get("execution_reasons") or [])
    metric_names = (
        "annualized_net_return",
        "average_loss",
        "average_win",
        "closed_trades",
        "max_drawdown",
        "net_expectancy",
        "net_win_rate",
        "open_exposure",
        "portfolio_net_return",
        "total_costs",
        "turnover",
        "unexitable_exposure",
    )
    selected = {
        "strategy_version": account.get("strategy_version"),
        "metrics": {
            name: account.get("metrics", {}).get(name) for name in metric_names
        },
        "coverage": _stable_coverage(account.get("coverage", {})),
        "data_qualified": account.get("data_qualified"),
        "execution_qualified": account.get("execution_qualified"),
        "qualification_reason_count": len(qualification_reasons),
        "qualification_reasons_first": qualification_reasons[:3],
        "qualification_reason_groups": grouped(qualification_reasons),
        "execution_reason_count": len(execution_reasons),
        "execution_reasons_first": execution_reasons[:3],
        "execution_reason_groups": grouped(execution_reasons),
        "exit_rule": account.get("exit_rule"),
        "exit_policy_id": account.get("exit_policy_id"),
        "exit_event_count": account.get("exit_event_count"),
        "stop_skip_count": len(account.get("stop_skips", [])),
        "cash_outcomes": account.get("cash_outcomes"),
        "tail_risk": account.get("tail_risk"),
    }
    return selected


def _compact_capital_release(release: dict) -> dict:
    details = release.get("details", [])
    return {
        **{name: value for name, value in release.items() if name != "details"},
        "detail_count": len(details),
        "examples": details[:1],
    }


def _compact_exit_diagnostics(diagnostics: list[dict]) -> dict:
    priority = {"603067", "605117", "603826"}
    ordered = sorted(
        diagnostics,
        key=lambda item: (
            item.get("symbol") not in priority,
            item.get("retry_count", 0) == 0
            and item.get("reference_to_actual_fill_gap_reason") is None
            and item.get("stop_reference_method") == "actual_entry_fill_price",
        ),
    )
    examples = []
    for item in ordered[:1]:
        examples.append(
            {
                name: item.get(name)
                for name in (
                    "order_id",
                    "trade_id",
                    "signal_id",
                    "symbol",
                    "trigger_date",
                    "scheduled_for",
                    "trigger_reasons",
                    "trigger_close_price",
                    "entry_fill_price",
                    "stop_reference_price",
                    "stop_reference_method",
                    "stop_reference_actions",
                    "stop_threshold",
                    "actual_fill_date",
                    "last_fill_date",
                    "actual_fill_price",
                    "filled_quantity",
                    "retry_count",
                    "reference_to_actual_fill_gap",
                    "reference_to_actual_fill_gap_reason",
                )
            }
            | {
                "retry_reasons": [
                    reason
                    for reason in item.get("retry_reasons", [])
                    if reason.get("status") != "filled"
                ]
            }
        )
    return {
        "event_count": len(diagnostics),
        "retry_event_count": sum(
            item.get("retry_count", 0) > 0 for item in diagnostics
        ),
        "corporate_action_reference_count": sum(
            item.get("stop_reference_method")
            == "corporate_action_adjusted_entry_fill_price"
            for item in diagnostics
        ),
        "incomparable_gap_count": sum(
            item.get("reference_to_actual_fill_gap_reason") is not None
            for item in diagnostics
        ),
        "examples": examples,
    }


def _compact_comparison(row: dict) -> dict:
    diagnostics = row.get("exit_event_diagnostics", [])
    reason_codes = []
    for reason in row["reasons"]:
        if reason.startswith("Historical data was already observed"):
            reason_codes.append("already_used_history")
        elif reason.startswith("B0 is a descriptive reference"):
            reason_codes.append("no_approved_full_account_comparator")
        elif reason.startswith("The 2024 warmup"):
            reason_codes.append("no_independent_untouched_sample")
        elif reason.startswith("Formal joint power"):
            reason_codes.append("joint_power_not_estimable")
        elif reason.startswith(("control account", "candidate account")):
            reason_codes.append(reason.split(" ", 1)[0] + "_account_unqualified")
        else:
            reason_codes.append(reason)
    return {
        "cash_model": row["cash_model"],
        "strategy": row["strategy"],
        "cost_id": row["cost_id"],
        "kind": row["kind"],
        "baseline": _compact_account(row["baseline"]),
        "candidate": _compact_account(row["candidate"]),
        "delta_candidate_minus_baseline": row["delta_candidate_minus_baseline"],
        "tail_risk_delta": row["tail_risk_delta"],
        "capital_release": _compact_capital_release(row["capital_release"]),
        "exit_event_diagnostics": (
            _compact_exit_diagnostics(diagnostics)
            if row["kind"] != "fixed_40"
            else {
                "event_count": len(diagnostics),
                "note": "fixed_40 has no optional stop; full fill diagnostics are in summary.json",
            }
        ),
        "adjusted_intervals": row["adjusted_intervals"],
        "necessary_conditions": row["necessary_conditions"],
        "eligibility": row["eligibility"],
        "positive_net_gain": row["positive_net_gain"],
        "conclusion": row["conclusion"],
        "reasons": reason_codes,
    }


def _compact_risk_warning(value: dict) -> dict:
    compact = dict(value)
    compact["by_cash_model"] = {
        name: {
            **record,
            "examples": record.get("examples", [])[:1],
        }
        for name, record in value.get("by_cash_model", {}).items()
    }
    return compact


def compact_summary(summary_path: Path) -> dict:
    """Build the small checked-in result view from a full summary."""
    content = summary_path.read_bytes()
    summary = json.loads(content)
    evidence = result_evidence(summary)
    recorded = summary.get("result_evidence")
    if recorded is not None and recorded.get("sha256") != evidence["sha256"]:
        raise ValueError("Summary result evidence hash does not match its measurements")
    compact = {
        "schema_version": 1,
        "study_id": summary["study_id"],
        "evidence_kind": summary["evidence_kind"],
        "baseline_id": summary["baseline_id"],
        "window": summary["window"],
        "session_count": summary["session_count"],
        "historical_exposure": summary["historical_exposure"],
        "plan": {
            "sha256": summary["plan"]["sha256"],
            "revision_sha256": summary["plan"].get("revision_sha256"),
        },
        "input_binding": summary["input_binding"],
        "result_evidence": evidence,
        "comparisons": [_compact_comparison(row) for row in summary["comparisons"]],
        "cost_pressure_checks": summary["cost_pressure_checks"],
        "reference_gates": summary["reference_gates"],
        "risk_warning_limit_change": _compact_risk_warning(
            summary["risk_warning_limit_change"]
        ),
        "known_gap_exposure": _compact_gap_exposure(summary["known_gap_exposure"]),
        "deployed_flag_rebound_interaction": summary[
            "deployed_flag_rebound_interaction"
        ],
        "source_limitations": summary["source_limitations"],
        "known_dataset_gaps": summary["known_dataset_gaps"],
        "eligibility": summary["eligibility"],
        "joint_power": summary["joint_power"],
        "joint_power_reason": summary["joint_power_reason"],
        "evidence_status": summary["evidence_status"],
        "confirmation_status": summary["confirmation_status"],
        "adoption_recorded": summary["adoption_recorded"],
        "conclusion": summary["conclusion"],
        "full_summary": {
            "sha256": hashlib.sha256(content).hexdigest(),
            "bytes": len(content),
        },
    }
    return compact


def runtime_environment(research_root: Path, out: Path) -> dict:
    packages = {}
    for name in ("ijson", "pandas", "pydantic"):
        try:
            packages[name] = version(name)
        except PackageNotFoundError:
            packages[name] = None
    return {
        "normalized_cli": [
            sys.executable,
            "-m",
            "tools.evaluate_issue19",
            "--research-root",
            str(research_root.resolve()),
            "--out",
            str(out.resolve()),
        ],
        "plan_sha256": PLAN_SHA256,
        "cwd": str(Path.cwd()),
        "python_version": platform.python_version(),
        "packages": packages,
    }


def write_compact(path: Path, value: object) -> None:
    """Write the checked-in digest without thousands of formatting lines."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("x", encoding="utf8") as stream:
        stream.write(
            json.dumps(
                value,
                ensure_ascii=False,
                separators=(",", ":"),
                allow_nan=False,
            )
            + "\n"
        )


def _source_paths() -> list[Path]:
    paths = [
        Path(__file__),
        ROOT / "tools" / "evaluate_issue15.py",
        ROOT / "tools" / "evaluate_issue17.py",
        ROOT / "tools" / "evaluate_issue18.py",
        *(ROOT / "sequoia_x" / "research" / name for name in (
            "dataset.py",
            "entry_allocation.py",
            "entry_portfolio.py",
            "exit_portfolio.py",
            "exit_rules.py",
            "experiments.py",
            "portfolio.py",
            "protocol.py",
            "replay.py",
            "statistics.py",
        )),
    ]
    missing = [str(path) for path in paths if not path.is_file()]
    if missing:
        raise ValueError(f"Missing frozen Issue #19 source files: {missing}")
    return paths


def evaluate(research_root: Path, out: Path) -> Path:
    """Create one complete evidence directory and return the summary path."""
    root, out = research_root.resolve(), out.resolve()
    if out.exists():
        raise FileExistsError(f"Output directory must be new: {out}")
    if any(
        out.is_relative_to((root / directory).resolve())
        for directory in (BASELINE_DIR, SOURCE_DIR)
    ):
        raise ValueError("Output directory must be outside the two read-only source archives")
    plan_content, plan_ref = verify_plan_input(
        ROOT / "examples" / PLAN_NAME, PLAN_SHA256
    )
    plan = json.loads(plan_content)
    validate_plan(plan)
    revision_content, revision_ref = verify_plan_input(REVISION_PATH, REVISION_SHA256)
    revision = json.loads(revision_content)
    validate_revision(revision, plan)
    specs = comparison_specs(plan)
    progress("input_verification_started", research_root=str(root))
    archive = read_source_archive(root, plan)
    versions = {
        (cash_model, strategy): archive.cases[
            cash_model, strategy
        ].protocol.protocol.strategy_version
        for cash_model in plan["cash_models"]
        for strategy in plan["strategies"]
    }
    family_members = tuple(
        candidate_version(
            versions[spec.cash_model, spec.strategy],
            spec.cash_model,
            spec.cost_id,
            spec.kind,
        )
        for spec in specs
    )
    if len(set(family_members)) != EXPECTED_COMPARISONS:
        raise ValueError("Frozen candidate family contains duplicate versions")
    out.mkdir(parents=True, exist_ok=False)
    plan_copy = out / "plan.json"
    with plan_copy.open("xb") as stream:
        stream.write(plan_content)
    revision_copy = out / "revision.json"
    with revision_copy.open("xb") as stream:
        stream.write(revision_content)
    identity = stable_input_identity(
        archive,
        plan,
        family_members=family_members,
    )
    environment_path = out / "environment.json"
    write(
        environment_path,
        {
            "schema_version": 1,
            "runtime": runtime_environment(root, out),
            "output_directory": str(out),
            "research_root": str(root),
            "plan": plan_ref,
            "revision": revision_ref,
            "archived_plan": ref(plan_copy),
            "archived_revision": ref(revision_copy),
            "inputs": {
                "baseline": archive.baseline_ref,
                "source_seal": archive.seal_ref,
                "snapshots": archive.snapshots,
                "source_cases": {
                    model: {
                        strategy: archive.cases[model, strategy].references
                        for strategy in plan["strategies"]
                    }
                    for model in plan["cash_models"]
                },
                "source_files": [ref(path) for path in _source_paths()],
            },
        },
    )
    inputs_path = out / "inputs.json"
    write(
        inputs_path,
        {
            "identity": identity,
            "identity_sha256": identity["sha256"],
            "plan_sha256": PLAN_SHA256,
            "revision_sha256": REVISION_SHA256,
            "environment": ref(environment_path),
            "eligibility": EXPLORATORY_ELIGIBILITY,
        },
    )
    progress(
        "inputs_bound",
        identity_sha256=identity["sha256"],
        plan_sha256=PLAN_SHA256,
        revision_sha256=REVISION_SHA256,
    )
    rows = []
    account_count = 0
    limit_diagnostics = {}
    for cash_model in plan["cash_models"]:
        snapshot_ref = archive.snapshots[cash_model]
        snapshot_path = Path(snapshot_ref["path"])
        progress("snapshot_loading", cash_model=cash_model)
        snapshot = load_snapshot(snapshot_path)
        verify_ref(snapshot_ref, snapshot_path)
        progress("snapshot_loaded", cash_model=cash_model, snapshot_id=snapshot.snapshot_id)
        limit_diagnostics[cash_model] = risk_warning_limit_diagnostic(snapshot)
        for strategy in plan["strategies"]:
            slice_rows, slice_accounts = _run_slice(
                out,
                cash_model,
                strategy,
                archive.cases[cash_model, strategy],
                snapshot,
                snapshot_ref,
                identity,
                plan_ref,
                plan,
                family_members,
            )
            rows.extend(slice_rows)
            account_count += slice_accounts
        del snapshot
        gc.collect()
        progress("snapshot_released", cash_model=cash_model)
    if len(rows) != EXPECTED_COMPARISONS or account_count != EXPECTED_ACCOUNTS:
        raise ValueError(
            f"Frozen matrix produced {len(rows)} comparisons and {account_count} accounts"
        )
    pressure = _cost_pressure_checks(rows)
    summary = out / "summary.json"
    pending = out / ".summary.tmp"
    summary_payload = {
        "schema_version": 1,
        "summary_version": "issue19-exit-study-v1",
        "study_id": plan["study_id"],
        "evidence_kind": plan["evidence_kind"],
        "baseline_id": plan["baseline_id"],
        "baseline_description": plan["baseline_description"],
        "window": plan["window"],
        "session_count": plan["expected_sessions"],
        "historical_exposure": {
            "prior": archive.prior_exposure,
            "current_run": archive.current_run_exposure,
            "note": plan["warmup"],
        },
        "plan": {
            "sha256": PLAN_SHA256,
            "revision_sha256": REVISION_SHA256,
            "revision": {
                "revision": revision["revision"],
                "revision_kind": revision["revision_kind"],
                "frozen_at": revision["frozen_at"],
                "prior_plan_sha256": revision["prior_plan"]["sha256"],
                "prior_summary_sha256": revision["prior_defect_evidence"]["summary_sha256"],
            },
        },
        "input_binding": {
            "identity_sha256": identity["sha256"],
            "plan_sha256": PLAN_SHA256,
            "revision_sha256": REVISION_SHA256,
            "git_commit": identity["git_commit"],
            "snapshots": identity["snapshots"],
            "source_cases": identity["source_cases"],
        },
        "matrix": {
            "strategies": plan["strategies"],
            "cash_models": plan["cash_models"],
            "cost_scenarios": plan["cost_scenarios"],
            "exit_candidates": plan["exit_candidates"],
            "family_members": list(family_members),
            "family_size": plan["family_size"],
        },
        "family_size": plan["family_size"],
        "familywise_interval_count": plan["family_size"] * _FAMILY_METRIC_COUNT,
        "comparison_count": len(rows),
        "account_count": account_count,
        "comparisons": rows,
        "cost_pressure_checks": pressure,
        "reference_gates": _reference_gates(rows, pressure, plan),
        "risk_warning_limit_change": {
            "official_effective_date": RISK_WARNING_LIMIT_DATE.isoformat(),
            "source_url": plan["risk_warning_limit_change"]["source_url"],
            "by_cash_model": limit_diagnostics,
            "assessment": plan["risk_warning_limit_change"]["handling"],
        },
        "known_gap_exposure": _known_gap_exposure_summary(rows),
        "deployed_flag_rebound_interaction": {
            **plan["deployed_flag_rebound"],
            "formal_confirmation": "optional skipped",
            "coverage_inside_study_window": False,
            "comparison_use": "historical counterfactual only",
        },
        "evidence_status": {
            "historical_simulation": "produced",
            "paper_trading": "none",
            "live_fills": "none",
        },
        "source_limitations": archive.limitations,
        "known_dataset_gaps": plan["known_dataset_gaps"],
        "eligibility": EXPLORATORY_ELIGIBILITY,
        "joint_power": None,
        "joint_power_reason": POWER_REASON,
        "confirmation_status": (
            "not formally confirmed: already-used history, no approved full-account "
            "comparator, and no independent untouched sample"
        ),
        "adoption_recorded": False,
        "conclusion": DECISION,
    }
    summary_payload["result_evidence"] = result_evidence(summary_payload)
    write(pending, summary_payload)
    pending.rename(summary)
    progress("summary_written", summary=ref(summary))
    return summary


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--research-root", type=Path)
    parser.add_argument("--out", type=Path)
    parser.add_argument(
        "--compact-summary",
        type=Path,
        help="Read an existing summary and write the compact checked-in view.",
    )
    parser.add_argument(
        "--compact-out",
        type=Path,
        help="Destination for --compact-summary; must not already exist.",
    )
    args = parser.parse_args()
    if args.compact_summary is not None:
        if args.compact_out is None:
            parser.error("--compact-summary requires --compact-out")
        if args.compact_out.exists():
            raise FileExistsError(f"Compact output must be new: {args.compact_out}")
        write_compact(args.compact_out, compact_summary(args.compact_summary))
        return
    if args.research_root is None or args.out is None:
        parser.error("--research-root and --out are required unless --compact-summary is used")
    evaluate(args.research_root, args.out)


if __name__ == "__main__":
    main()
