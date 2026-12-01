"""Run the frozen #18 delayed-entry comparisons as exploratory evidence."""

from __future__ import annotations

import argparse
import gc
import hashlib
import json
import platform
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime, timezone
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from statistics import mean, median
from typing import Any

from sequoia_x.research.dataset import DatasetSnapshot
from sequoia_x.research.entry_portfolio import run_entry_portfolio
from sequoia_x.research.entry_rules import EntryRule
from sequoia_x.research.portfolio import (
    PortfolioOrder,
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
    require_control_parity,
    require_paired_accounts,
    verify_plan_input,
)

ROOT = Path(__file__).resolve().parents[1]
PLAN_NAME = "research_issue18_entry.json"
# Registered on #18 before any market experiment:
# https://github.com/dinghtQAQ/Sequoia-X/issues/18#issuecomment-7259274361
PLAN_SHA256 = "00c462182f3738d9868fb6f666082beae4d3c6f8c1ad8f806adae40b0e302ff8"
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


@dataclass(frozen=True)
class ComparisonSpec:
    cash_model: str
    strategy: str
    cost_id: str
    kind: str


SliceDiagnostics = Callable[[str, EntryRule, PortfolioResult, dict], None]


@dataclass(frozen=True)
class StudyDefinition:
    candidate_ids: tuple[str, ...]
    version_prefix: str
    summary_version: str
    module: str
    confirmation_note: str = ""
    make_slice_diagnostics: (
        Callable[[Path, DatasetSnapshot, PortfolioResult], SliceDiagnostics] | None
    ) = None

    @property
    def comparison_count(self) -> int:
        return 8 * len(self.candidate_ids)

    @property
    def account_count(self) -> int:
        return 8 + self.comparison_count


ENTRY_STUDY = StudyDefinition(
    candidate_ids=("breakout_close", "pullback_close"),
    version_prefix="issue18",
    summary_version="issue18-entry-study-v1",
    module="tools.evaluate_issue18",
)


def _candidate_id(candidate: dict) -> str:
    return candidate.get("id", candidate["kind"])


def validate_plan(plan: dict, *, study: StudyDefinition = ENTRY_STUDY) -> None:
    """Check only the matrix shape; the registered plan bytes carry the terms."""
    if not isinstance(plan, dict):
        raise ValueError("Frozen plan must be a JSON object")
    required_lists = ("strategies", "cash_models", "cost_scenarios", "entry_candidates")
    if any(not isinstance(plan.get(name), list) for name in required_lists):
        raise ValueError("Frozen plan matrix arrays are missing")
    if (
        len(plan["strategies"]) != 2
        or len(plan["cash_models"]) != 2
        or len(plan["cost_scenarios"]) != 2
        or len(plan["entry_candidates"]) != len(study.candidate_ids)
    ):
        raise ValueError(
            f"Frozen plan must remain a 2 x 2 x 2 x {len(study.candidate_ids)} matrix"
        )
    specs = comparison_specs(plan, study=study)
    if (
        plan.get("family_size") != len(specs)
        or plan.get("comparison_count") != len(specs)
        or plan.get("account_count") != study.account_count
    ):
        raise ValueError("Frozen plan family/account counts differ from the matrix")


def require_source_terms(source: SourceCase, plan: dict) -> None:
    """Bind the actual sealed source policy to the reusable frozen account terms."""
    terms = plan["account_terms"]
    trading = source.protocol.protocol.trading
    checks = {
        "initial_capital": (trading.initial_capital, terms["initial_capital_cny"]),
        "daily_entry_slots": (
            source.neutral.daily_entry_slots,
            terms["daily_new_entry_slots"],
        ),
        "selection": (source.neutral.selection, plan["baseline_selection"]),
        "selection_seed": (source.neutral.seed, plan["selection_seed"]),
        "max_positions": (trading.max_positions, terms["maximum_holdings"]),
        "max_position_fraction": (
            trading.max_position_fraction,
            terms["maximum_position_fraction"],
        ),
        "holding_sessions": (
            trading.holding_sessions,
            terms["holding_sessions_from_actual_entry"],
        ),
        "repeat_signal_policy": (trading.repeat_signal_policy, "ignore_while_open"),
        "entry_order_time": (trading.entry_order_time, "next_session_open_limit"),
        "slippage_bps": (source.execution.slippage_bps, terms["slippage_bps"]),
        "max_volume_participation": (
            source.execution.max_volume_participation,
            terms["maximum_volume_participation"],
        ),
    }
    for name, (actual, expected) in checks.items():
        if actual != expected:
            raise ValueError(f"Sealed source {name} differs from the frozen account terms")
    for fee in source.execution.fees:
        for name, expected in (
            ("commission_rate", terms["commission_rate"]),
            ("min_commission", terms["minimum_commission_cny"]),
            ("stamp_tax_rate", terms["sell_stamp_tax_rate"]),
            ("transfer_fee_rate", terms["transfer_fee_rate"]),
        ):
            if getattr(fee, name) != expected:
                raise ValueError(
                    f"Sealed source fee {name} differs from the frozen account terms"
                )


def comparison_specs(
    plan: dict, *, study: StudyDefinition = ENTRY_STUDY
) -> tuple[ComparisonSpec, ...]:
    """Return the frozen comparison order used by the Bonferroni family."""
    try:
        specs = tuple(
            ComparisonSpec(cash_model, strategy, cost["id"], _candidate_id(candidate))
            for cash_model in plan["cash_models"]
            for strategy in plan["strategies"]
            for cost in plan["cost_scenarios"]
            for candidate in plan["entry_candidates"]
        )
        distinct_specs = set(specs)
        candidate_ids = {spec.kind for spec in specs}
    except (KeyError, TypeError) as error:
        raise ValueError("Frozen plan matrix entries are incomplete or invalid") from error
    if len(specs) != study.comparison_count or len(distinct_specs) != study.comparison_count:
        raise ValueError(
            f"Frozen matrix must contain {study.comparison_count} distinct comparisons"
        )
    if candidate_ids != set(study.candidate_ids):
        raise ValueError("Frozen matrix does not contain the registered candidates")
    return specs


def candidate_version(
    source_version: str,
    cash_model: str,
    cost_id: str,
    kind: str,
    *,
    study: StudyDefinition = ENTRY_STUDY,
) -> str:
    """Name a candidate without changing the sealed source strategy version."""
    if kind not in study.candidate_ids:
        raise ValueError(f"Unknown entry-rule kind: {kind}")
    if not source_version or not cash_model or not cost_id:
        raise ValueError("Candidate version components must be non-empty")
    return f"{source_version}+{study.version_prefix}-{cash_model}-{cost_id}-{kind}"


def baseline_version(
    source_version: str,
    cash_model: str,
    cost_id: str,
    *,
    study: StudyDefinition = ENTRY_STUDY,
) -> str:
    """Keep the original cost baseline exact; name only the stressed baseline."""
    if not source_version or not cash_model or not cost_id:
        raise ValueError("Baseline version components must be non-empty")
    if cost_id == "original":
        return source_version
    return f"{source_version}+{study.version_prefix}-{cash_model}-{cost_id}-neutral"


def cost_execution_policy(execution: ExecutionPolicy, scenario: dict) -> ExecutionPolicy:
    """Apply one frozen cost scenario; capacity intentionally stays unchanged."""
    if scenario.get("max_volume_participation_multiplier") != 1:
        raise ValueError("capacity max_volume_participation_multiplier must remain 1")
    fields = (
        "commission_rate_multiplier",
        "min_commission_multiplier",
        "stamp_tax_rate_multiplier",
        "transfer_fee_rate_multiplier",
        "slippage_multiplier",
        "max_volume_participation_multiplier",
    )
    multipliers = {}
    for field in fields:
        value = scenario.get(field)
        if not isinstance(value, (int, float)) or value <= 0:
            raise ValueError(f"{field} must be a positive number")
        multipliers[field] = value
    payload = execution.model_dump(mode="json")
    for fee in payload["fees"]:
        fee["commission_rate"] *= multipliers["commission_rate_multiplier"]
        fee["min_commission"] *= multipliers["min_commission_multiplier"]
        fee["stamp_tax_rate"] *= multipliers["stamp_tax_rate_multiplier"]
        fee["transfer_fee_rate"] *= multipliers["transfer_fee_rate_multiplier"]
    payload["slippage_bps"] *= multipliers["slippage_multiplier"]
    payload["max_volume_participation"] *= multipliers[
        "max_volume_participation_multiplier"
    ]
    return ExecutionPolicy.model_validate(payload)


def _replace_policy_token(value: str, prefix: str, old: str, new: str) -> str:
    old_token, new_token = f"{prefix}:{old}", f"{prefix}:{new}"
    if value.count(old_token) != 1:
        raise ValueError(f"Expected exactly one {prefix} binding for {old}")
    return value.replace(old_token, new_token)


def bind_account_protocol(
    source: SourceCase,
    plan: dict,
    execution: ExecutionPolicy,
    comparison_version: str,
    strategy_version: str,
    family_members: tuple[str, ...],
    *,
    entry_rule: EntryRule | None = None,
    plan_sha256: str = PLAN_SHA256,
) -> FrozenProtocol:
    """Bind one account to the frozen matrix while preserving all control terms."""
    original = source.protocol.protocol
    if entry_rule is None:
        entry_order_time = "next_session_open_limit"
    else:
        expected = f"next_session_open_limit entry_rule:{entry_rule.policy_id}"
        if entry_rule.entry_order_time != expected:
            raise ValueError("EntryRule.entry_order_time differs from the registered contract")
        entry_order_time = entry_rule.entry_order_time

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
    trading["entry_order_time"] = entry_order_time
    if len(family_members) != plan["family_size"] or (
        entry_rule is not None and strategy_version not in family_members
    ):
        raise ValueError("Account version is not in the complete frozen comparison family")
    payload.update(
        study_id=plan["study_id"],
        hypothesis=(
            "Exploratory delayed-entry comparison on already-used history; not adoption evidence"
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
                f"One exploratory report for the frozen {len(family_members)}-pair matrix."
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
        "plan_sha256": plan_sha256,
        "protocol": protocol.model_dump(mode="json"),
    }
    encoded = json.dumps(content, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
    return FrozenProtocol(
        protocol_id=hashlib.sha256(encoded).hexdigest(),
        parent_id=source.protocol.protocol_id,
        revision=source.protocol.revision + 1,
        frozen_at=datetime.now(timezone.utc),  # noqa: UP017 - Python 3.10
        protocol=protocol,
    )


def require_paired_experiment(
    baseline: PortfolioResult,
    candidate: PortfolioResult,
    baseline_protocol: FrozenProtocol,
    candidate_protocol: FrozenProtocol,
) -> tuple[date, ...]:
    """Reject every changed control field before computing paired statistics."""
    calendar = require_paired_accounts(baseline, candidate)
    if baseline.selection_policy_id != candidate.selection_policy_id:
        raise ValueError("Paired accounts differ in selection policy")
    if baseline_protocol.protocol.trading.model_dump(
        exclude={"entry_order_time"}
    ) != candidate_protocol.protocol.trading.model_dump(exclude={"entry_order_time"}):
        raise ValueError("Paired protocols differ in trading constraints")
    if candidate_protocol.protocol.comparison_version != baseline.strategy_version:
        raise ValueError("Candidate comparison_version does not match paired baseline version")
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
    if not baseline_protocol.protocol.trading.entry_order_time.startswith(
        "next_session_open_limit"
    ):
        raise ValueError("Baseline protocol has the wrong entry-order time")
    if "entry_rule:" in baseline_protocol.protocol.trading.entry_order_time:
        raise ValueError("Baseline must use the existing default entry rule")
    if "entry_rule:" not in candidate_protocol.protocol.trading.entry_order_time:
        raise ValueError("Candidate protocol does not bind an entry-rule fingerprint")
    return calendar


def require_baseline_sessions(account: PortfolioResult, plan: dict) -> None:
    dates = tuple(day.date for day in account.daily_nav)
    expected = plan["expected_sessions"]
    if (
        len(dates) != expected
        or dates != tuple(sorted(set(dates)))
        or dates[0].isoformat() != plan["first_session"]
        or dates[-1].isoformat() != plan["last_session"]
    ):
        raise ValueError("Baseline does not cover the frozen 446-session calendar")
    if account.window != DateWindow.model_validate(plan["window"]):
        raise ValueError("Baseline window differs from the frozen plan")


def _calendar(account: PortfolioResult) -> tuple[date, ...]:
    days = tuple(day.date for day in account.daily_nav)
    if not days or days != tuple(sorted(set(days))):
        raise ValueError("Account must have one complete, ordered calendar")
    return days


def _buy_orders_by_signal(account: PortfolioResult) -> dict[str, PortfolioOrder]:
    orders = [order for order in account.orders if order.side == "buy"]
    by_signal = {order.signal_id: order for order in orders}
    required = {signal.signal_id for signal in account.signals}
    if len(by_signal) != len(orders) or set(by_signal) != required:
        raise ValueError("Every signal must have exactly one BUY ledger record")
    return by_signal


def _buy_fills_by_signal(account: PortfolioResult) -> dict[str, Any]:
    fills = [fill for fill in account.fills if fill.side == "buy" and fill.quantity > 0]
    by_signal = {fill.signal_id: fill for fill in fills}
    if len(by_signal) != len(fills):
        raise ValueError("An entry rule cannot fill the same signal more than once")
    return by_signal


def _entry_events(account: PortfolioResult) -> dict:
    calendar = _calendar(account)
    index = {day: position for position, day in enumerate(calendar)}
    orders = _buy_orders_by_signal(account)
    fills = _buy_fills_by_signal(account)
    reason_counts: dict[str, int] = {}
    entry_rule_reason_counts: dict[str, int] = {}
    trigger_latency: dict[str, int] = {}
    fill_latency: dict[str, int] = {}
    no_order_count = 0
    triggered_count = 0
    cutoff_unresolved_count = 0
    pending_actual_order_count = 0
    attempted_auction_orders = 0
    attempted_submission_count = 0
    attempted_zero_submission_count = 0
    attempted_unfilled_count = 0
    positive_submission_count = 0
    rejected_before_auction_count = 0
    waiting_reserves_no_cash = True
    for signal in account.signals:
        order = orders[signal.signal_id]
        reason_counts[order.reason] = reason_counts.get(order.reason, 0) + 1
        is_entry_rule_reason = order.reason.startswith("entry_rule_")
        if is_entry_rule_reason:
            no_order_count += 1
            entry_rule_reason_counts[order.reason] = (
                entry_rule_reason_counts.get(order.reason, 0) + 1
            )
            if order.scheduled_for is not None:
                raise ValueError("entry_rule_ ledger records must not schedule an order")
            if (
                order.requested_quantity
                or order.submitted_quantity
                or order.filled_quantity
                or order.attempt_count
                or order.frozen_cash
                or order.reserved_cash
            ):
                raise ValueError(
                    "entry_rule_ no-order records must retain zero request/fill/reserve"
                )
            waiting_reserves_no_cash = waiting_reserves_no_cash and (
                order.frozen_cash == 0 and order.reserved_cash == 0
            )
            if order.reason == "entry_rule_replay_cutoff":
                cutoff_unresolved_count += 1
        else:
            triggered_count += 1
            if order.created_on not in index:
                raise ValueError("Trigger close is not on the account calendar")
            delay = index[order.created_on] - index[signal.signal_date]
            if delay < 0:
                raise ValueError("Trigger close cannot precede the signal close")
            trigger_latency[str(delay)] = trigger_latency.get(str(delay), 0) + 1
            if order.status == "rejected":
                rejected_before_auction_count += 1
        if not is_entry_rule_reason and order.status == "pending":
            pending_actual_order_count += 1
        if order.attempt_count > 0:
            attempted_auction_orders += 1
            if order.submitted_quantity > 0 or order.filled_quantity > 0:
                attempted_submission_count += 1
            else:
                attempted_zero_submission_count += 1
            if signal.signal_id not in fills:
                attempted_unfilled_count += 1
        if order.submitted_quantity > 0 or order.filled_quantity > 0:
            positive_submission_count += 1
        fill = fills.get(signal.signal_id)
        if fill is not None and fill.session is not None:
            delay = index[fill.session] - index[signal.signal_date]
            fill_latency[str(delay)] = fill_latency.get(str(delay), 0) + 1
    return {
        "signals": len(account.signals),
        "triggered_count": triggered_count,
        "no_order_count": no_order_count,
        "plain_no_order_count": no_order_count - cutoff_unresolved_count,
        "cutoff_unresolved_count": cutoff_unresolved_count,
        "pending_actual_order_count": pending_actual_order_count,
        "possible_unexecuted_actual_order_count": pending_actual_order_count,
        "attempted_auction_orders": attempted_auction_orders,
        "attempted_submission_count": attempted_submission_count,
        "attempted_zero_submission_count": attempted_zero_submission_count,
        "attempted_unfilled_count": attempted_unfilled_count,
        "positive_submission_count": positive_submission_count,
        "rejected_before_auction_count": rejected_before_auction_count,
        "filled_signals": len(fills),
        "triggered_unfilled_count": triggered_count - len(fills),
        "reason_counts": dict(sorted(reason_counts.items())),
        "entry_rule_reason_counts": dict(sorted(entry_rule_reason_counts.items())),
        "trigger_latency_counts": dict(sorted(trigger_latency.items())),
        "fill_latency_counts": dict(sorted(fill_latency.items())),
        "waiting_reserves_no_cash": waiting_reserves_no_cash,
        "trigger_latency_definition": (
            "Full-market sessions from signal close D to the trigger close; "
            "1 is the next session close. Trigger is inferred from the ordinary BUY record "
            "(any reason not starting entry_rule_), not from scheduled_for."
        ),
        "fill_latency_definition": (
            "Full-market sessions from signal close D to the actual fill session."
        ),
        "no_order_definition": (
            "A signal resolved without a triggered order; waiting reserves no cash or position."
        ),
        "cutoff_definition": (
            "A cutoff-unresolved record is not an attempted submission: the replay ended before "
            "the observation window elapsed, with no qualifying close observed, so the observation "
            "is incomplete. A pending "
            "actual order has a confirmed trigger but no executable next-session opening auction "
            "before the replay cutoff, including scheduled_for=None when the last close triggered. "
            "Scheduled allocation/max-position rejects are not pending requests."
        ),
    }


def _fill_matching(
    baseline: PortfolioResult, candidate: PortfolioResult
) -> tuple[dict, dict[str, Any], dict[str, Any]]:
    baseline_fills = _buy_fills_by_signal(baseline)
    candidate_fills = _buy_fills_by_signal(candidate)
    baseline_ids = set(baseline_fills)
    candidate_ids = set(candidate_fills)
    signal_ids = {signal.signal_id for signal in baseline.signals}
    matched = baseline_ids & candidate_ids
    candidate_only = candidate_ids - baseline_ids
    missed = baseline_ids - candidate_ids
    neither = signal_ids - baseline_ids - candidate_ids
    return (
        {
            "definition": (
                "Matched means both accounts filled the same signal. Candidate-only means only "
                "the delayed candidate filled; missed means the baseline filled but the candidate "
                "did not. Unfilled in both is reported separately."
            ),
            "matched": len(matched),
            "unmatched_candidate_only": len(candidate_only),
            "missed": len(missed),
            "unfilled_in_both": len(neither),
        },
        baseline_fills,
        candidate_fills,
    )


def _fill_rates(
    account: PortfolioResult,
    orders: dict[str, PortfolioOrder],
    fills: dict[str, Any],
) -> dict:
    total = len(account.signals)
    submitted = {
        signal_id
        for signal_id, order in orders.items()
        if order.submitted_quantity > 0 or order.filled_quantity > 0
    }
    filled = set(fills)
    return {
        "signals": total,
        "triggered_signals": sum(
            not order.reason.startswith("entry_rule_") for order in orders.values()
        ),
        "submitted_buy_orders": len(submitted),
        "filled_signals": len(filled),
        "per_signal": len(filled) / total if total else None,
        "per_submitted_buy_order": len(filled) / len(submitted) if submitted else None,
        "definition": (
            "Per signal divides filled signals by all signals. Per submitted buy order divides "
            "filled signals by signals with a positive submitted or filled buy quantity."
        ),
    }


def _matched_price_deviation(
    snapshot: DatasetSnapshot,
    matched_ids: set[str],
    baseline_fills: dict[str, Any],
    candidate_fills: dict[str, Any],
    baseline: PortfolioResult,
    candidate: PortfolioResult,
) -> dict:
    signals = {signal.signal_id: signal for signal in candidate.signals}
    needed = {
        (signals[signal_id].symbol, signals[signal_id].signal_date)
        for signal_id in matched_ids
    }
    bars = {}
    for bar in snapshot.bars:
        key = (bar.symbol, bar.date)
        if (
            key in needed
            and bar.price_basis == "raw"
            and bar.status == "trading"
            and bar.available_on <= bar.date
            and bar.close is not None
        ):
            bars[key] = bar
    rows = []
    missing_reference = 0
    for signal_id in sorted(matched_ids):
        signal = signals[signal_id]
        bar = bars.get((signal.symbol, signal.signal_date))
        baseline_fill = baseline_fills[signal_id]
        candidate_fill = candidate_fills[signal_id]
        if (
            bar is None
            or bar.close is None
            or baseline_fill.price is None
            or candidate_fill.price is None
        ):
            missing_reference += 1
            continue
        reference = bar.close
        rows.append(
            {
                "signal_id": signal_id,
                "symbol": signal.symbol,
                "signal_date": signal.signal_date.isoformat(),
                "reference_signal_close": reference,
                "baseline_fill_price": baseline_fill.price,
                "candidate_fill_price": candidate_fill.price,
                "candidate_minus_baseline_bps": (
                    (candidate_fill.price - baseline_fill.price) / reference * 10_000
                ),
                "candidate_minus_reference_bps": (
                    (candidate_fill.price - reference) / reference * 10_000
                ),
                "baseline_minus_reference_bps": (
                    (baseline_fill.price - reference) / reference * 10_000
                ),
            }
        )
    deviations = [row["candidate_minus_baseline_bps"] for row in rows]
    return {
        "matched_fills": len(rows),
        "missing_reference_close": missing_reference,
        "mean_bps": mean(deviations) if deviations else None,
        "median_bps": median(deviations) if deviations else None,
        "denominator": (
            "Signal-day raw close (D close) from the frozen snapshot. The mean is an unweighted "
            "mean across matched signals, not a quantity-weighted trade return and not the "
            "baseline fill price."
        ),
        "corporate_action_disclosure": (
            "Matched entry prices can be affected by known corporate actions. Complete "
            "per-account action events remain in account.json, and known dataset gaps are listed "
            "once in summary.json. Baseline action events: "
            f"{len(baseline.corporate_actions)}; candidate action events: "
            f"{len(candidate.corporate_actions)}."
        ),
        "matched_fill_price_deviations": rows,
    }


def _cash_diagnostics(account: PortfolioResult) -> dict:
    last = account.daily_nav[-1]
    cash_fractions = [
        day.cash / day.nav for day in account.daily_nav if day.nav > 0
    ]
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
        "minimum_available_cash_cny": min(
            day.available_cash for day in account.daily_nav
        ),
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
        "caution": (
            "Waiting does not reserve cash, a position or an entry slot. A triggered order can "
            "reserve cash, and zero market exposure can be an intentional no-order outcome; do "
            "not read every zero-exposure session as a loss."
        ),
    }


def entry_diagnostics(
    snapshot: DatasetSnapshot,
    baseline: PortfolioResult,
    candidate: PortfolioResult,
    rule: EntryRule,
) -> dict:
    """Report the causal entry path, matching and complete cash outcomes."""
    baseline_events = _entry_events(baseline)
    candidate_events = _entry_events(candidate)
    matching, baseline_fills, candidate_fills = _fill_matching(baseline, candidate)
    baseline_orders = _buy_orders_by_signal(baseline)
    candidate_orders = _buy_orders_by_signal(candidate)
    matched_ids = set(baseline_fills) & set(candidate_fills)
    return {
        "rule": {
            **rule.model_dump(mode="json"),
            "policy_id": rule.policy_id,
            "entry_order_time": rule.entry_order_time,
        },
        "baseline": baseline_events,
        "candidate": candidate_events,
        "fill_matching": matching,
        "fill_rates": {
            "baseline": _fill_rates(baseline, baseline_orders, baseline_fills),
            "candidate": _fill_rates(candidate, candidate_orders, candidate_fills),
        },
        "matched_fill_price_deviation": _matched_price_deviation(
            snapshot, matched_ids, baseline_fills, candidate_fills, baseline, candidate
        ),
        "cash": {
            "baseline": _cash_diagnostics(baseline),
            "candidate": _cash_diagnostics(candidate),
        },
    }


def _account_summary(account: PortfolioResult, artifacts: dict) -> dict:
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
        "artifacts": artifacts,
    }


def _threshold_checks(
    dependence: Any, candidate: PortfolioResult, thresholds: dict
) -> dict:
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
    snapshot: DatasetSnapshot,
    rule: EntryRule,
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
    controls = _account_summary(baseline, baseline_artifacts)
    tested = _account_summary(candidate, candidate_artifacts)
    deltas = {}
    for name in (
        "portfolio_net_return",
        "annualized_net_return",
        "net_win_rate",
        "net_expectancy",
        "total_costs",
        "max_drawdown",
        "open_exposure",
    ):
        actual = tested["metrics"].get(name)
        reference = controls["metrics"].get(name)
        deltas[name] = actual - reference if actual is not None and reference is not None else None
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
        "adjusted_intervals": dependence.model_dump(mode="json"),
        "necessary_conditions": checks,
        "entry_diagnostics": entry_diagnostics(snapshot, baseline, candidate, rule),
        "eligibility": {
            **EXPLORATORY_ELIGIBILITY,
            "historical_use": "known_historical_research_use",
        },
        "joint_power": None,
        "joint_power_reason": POWER_REASON,
        "positive_net_gain": (deltas["portfolio_net_return"] or 0) > 0,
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
    entry_rule: EntryRule | None,
    account_version: str,
) -> dict:
    case_dir.mkdir(parents=True, exist_ok=False)
    account_path = case_dir / "account.json"
    write(account_path, account.model_dump(mode="json"))
    protocol_path = case_dir / "protocol.json"
    write(protocol_path, protocol.model_dump(mode="json"))
    rule_record = {
        "account_version": account_version,
        "entry_rule": entry_rule.model_dump(mode="json") if entry_rule else None,
        "policy_id": entry_rule.policy_id if entry_rule else None,
        "entry_order_time": protocol.protocol.trading.entry_order_time,
    }
    rule_path = case_dir / "entry_rule.json"
    write(rule_path, rule_record)
    binding_path = case_dir / "binding.json"
    binding = {
        "account": ref(account_path),
        "protocol": ref(protocol_path),
        "entry_rule": ref(rule_path),
        "plan": plan_ref,
        "inputs": inputs_ref,
        "source": {
            **source.references,
            "snapshot": snapshot_ref,
        },
        "selection_policy": selection.model_dump(mode="json"),
        "execution_policy": execution.model_dump(mode="json"),
        "execution_policy_id": execution.policy_id,
        "cost_scenario": cost_scenario,
        "entry_rule_record": rule_record,
        "evidence_kind": "exploratory_historical_simulation",
        "eligibility": EXPLORATORY_ELIGIBILITY,
    }
    write(binding_path, binding)
    return {
        "account": binding["account"],
        "protocol": binding["protocol"],
        "entry_rule": binding["entry_rule"],
        "binding": ref(binding_path),
    }


def _replay(
    snapshot: DatasetSnapshot,
    protocol: FrozenProtocol,
    execution: ExecutionPolicy,
    selection: PortfolioPolicy,
    sealed: PortfolioResult,
    entry_rule: EntryRule | None = None,
) -> PortfolioResult:
    arguments = {
        "signals": sealed.signals,
        "benchmark": {item.date: item.nav for item in sealed.benchmark}
        if sealed.benchmark
        else None,
        "window": sealed.window,
    }
    if entry_rule is None:
        return run_portfolio(snapshot, protocol, execution, selection, **arguments)
    return run_entry_portfolio(
        snapshot,
        protocol,
        execution,
        selection,
        entry_rule=entry_rule,
        **arguments,
    )


def _require_shared_market_inputs(
    sealed: PortfolioResult, baseline: PortfolioResult
) -> None:
    if (
        sealed.signals != baseline.signals
        or sealed.window != baseline.window
        or sealed.data_snapshot_id != baseline.data_snapshot_id
        or sealed.initial_capital != baseline.initial_capital
        or sealed.benchmark != baseline.benchmark
        or tuple(day.date for day in sealed.daily_nav)
        != tuple(day.date for day in baseline.daily_nav)
    ):
        raise ValueError("Stressed baseline changed the shared signal or market inputs")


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
    *,
    study: StudyDefinition = ENTRY_STUDY,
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
            source.protocol.protocol.strategy_version, cash_model, cost_id, study=study
        )
        if cost_id == "original":
            protocol = source.protocol
        else:
            protocol = bind_account_protocol(
                source,
                plan,
                execution,
                source.protocol.protocol.strategy_version,
                version,
                family_members,
                plan_sha256=plan_ref["sha256"],
            )
        progress(
            "baseline_replay_started",
            cash_model=cash_model,
            strategy=strategy,
            cost_id=cost_id,
            signals=len(sealed.signals),
        )
        baseline = _replay(snapshot, protocol, execution, source.neutral, sealed)
        if cost_id == "original":
            require_control_parity(sealed, baseline)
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
            None,
            version,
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

    make_diagnostics = study.make_slice_diagnostics
    record_diagnostics = (
        make_diagnostics(out / cash_model / strategy, snapshot, sealed)
        if make_diagnostics is not None
        else None
    )
    rows = []
    for scenario in plan["cost_scenarios"]:
        cost_id = scenario["id"]
        execution = cost_execution_policy(source.execution, scenario)
        baseline = baselines[cost_id]
        baseline_protocol = baseline_protocols[cost_id]
        for candidate_spec in plan["entry_candidates"]:
            candidate_id = _candidate_id(candidate_spec)
            rule = EntryRule.model_validate(
                {name: value for name, value in candidate_spec.items() if name != "id"}
            )
            candidate_account_version = candidate_version(
                source.protocol.protocol.strategy_version,
                cash_model,
                cost_id,
                candidate_id,
                study=study,
            )
            protocol = bind_account_protocol(
                source,
                plan,
                execution,
                baseline.strategy_version,
                candidate_account_version,
                family_members,
                entry_rule=rule,
                plan_sha256=plan_ref["sha256"],
            )
            progress(
                "candidate_replay_started",
                cash_model=cash_model,
                strategy=strategy,
                cost_id=cost_id,
                kind=candidate_id,
            )
            candidate = _replay(
                snapshot,
                protocol,
                execution,
                source.neutral,
                sealed,
                entry_rule=rule,
            )
            calendar = require_paired_experiment(
                baseline, candidate, baseline_protocol, protocol
            )
            artifacts = _write_account(
                out / cash_model / strategy / cost_id / candidate_id,
                candidate,
                protocol,
                execution,
                source.neutral,
                source,
                snapshot_ref,
                inputs_ref,
                plan_ref,
                scenario,
                rule,
                candidate_account_version,
            )
            row = _comparison(
                calendar,
                baseline,
                candidate,
                baseline_artifacts[cost_id],
                artifacts,
                plan,
                cash_model=cash_model,
                strategy=strategy,
                cost_id=cost_id,
                kind=candidate_id,
                snapshot=snapshot,
                rule=rule,
            )
            if record_diagnostics is not None:
                record_diagnostics(candidate_id, rule, candidate, row)
            rows.append(row)
            progress(
                "candidate_comparison_completed",
                cash_model=cash_model,
                strategy=strategy,
                cost_id=cost_id,
                kind=candidate_id,
            )
            del candidate
    return rows, 2 * (1 + len(plan["entry_candidates"]))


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
        passed = (
            normal is not None
            and stressed is not None
            and normal > 0
            and stressed > 0
        )
        checks.append(
            {
                "strategy": strategy,
                "cash_model": cash_model,
                "kind": kind,
                "original_delta": normal,
                "2x_delta": stressed,
                "passed": passed,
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


def runtime_environment(
    research_root: Path,
    out: Path,
    *,
    module: str = ENTRY_STUDY.module,
    plan_sha256: str | None = None,
) -> dict:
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
            module,
            "--research-root",
            str(research_root.resolve()),
            "--out",
            str(out.resolve()),
        ],
        "plan_sha256": PLAN_SHA256 if plan_sha256 is None else plan_sha256,
        "cwd": str(Path.cwd()),
        "python_version": platform.python_version(),
        "packages": packages,
    }


def _source_paths(module: str = ENTRY_STUDY.module) -> list[Path]:
    paths = [
        Path(__file__),
        ROOT / "tools" / "evaluate_issue17.py",
        ROOT / "tools" / "evaluate_issue15.py",
        *(ROOT / "sequoia_x" / "research" / name for name in (
            "dataset.py",
            "entry_allocation.py",
            "entry_portfolio.py",
            "entry_rules.py",
            "experiments.py",
            "portfolio.py",
            "protocol.py",
            "replay.py",
            "statistics.py",
        )),
    ]
    if module != ENTRY_STUDY.module:
        paths.insert(0, ROOT / f"{module.replace('.', '/')}.py")
    missing = [str(path) for path in paths if not path.is_file()]
    if missing:
        raise ValueError(f"Missing frozen #18 source files: {missing}")
    return paths


def evaluate(
    research_root: Path,
    out: Path,
    *,
    plan_name: str | None = None,
    plan_sha256: str | None = None,
    study: StudyDefinition = ENTRY_STUDY,
) -> Path:
    """Create one complete #18 evidence directory and return the summary path."""
    root, out = research_root.resolve(), out.resolve()
    if out.exists():
        raise FileExistsError(f"Output directory must be new: {out}")
    if any(
        out.is_relative_to((root / directory).resolve())
        for directory in (BASELINE_DIR, SOURCE_DIR)
    ):
        raise ValueError("Output directory must be outside the two read-only source archives")
    plan_name = PLAN_NAME if plan_name is None else plan_name
    plan_sha256 = PLAN_SHA256 if plan_sha256 is None else plan_sha256
    plan_content, plan_ref = verify_plan_input(ROOT / "examples" / plan_name, plan_sha256)
    plan = json.loads(plan_content)
    validate_plan(plan, study=study)
    specs = comparison_specs(plan, study=study)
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
            study=study,
        )
        for spec in specs
    )
    if len(set(family_members)) != study.comparison_count:
        raise ValueError("Frozen candidate family contains duplicate versions")
    out.mkdir(parents=True, exist_ok=False)
    plan_copy = out / "plan.json"
    with plan_copy.open("xb") as stream:
        stream.write(plan_content)
    inputs_path = out / "inputs.json"
    write(
        inputs_path,
        {
            "baseline": archive.baseline_ref,
            "source_seal": archive.seal_ref,
            "source_plan": plan_ref,
            "archived_plan": ref(plan_copy),
            "research_root": str(root),
            "runtime": runtime_environment(
                root, out, module=study.module, plan_sha256=plan_sha256
            ),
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
            "source_files": [ref(path) for path in _source_paths(study.module)],
            "family_members": list(family_members),
        },
    )
    inputs_ref = ref(inputs_path)
    progress("inputs_bound", inputs=inputs_ref, plan_sha256=plan_sha256)
    rows = []
    account_count = 0
    for cash_model in plan["cash_models"]:
        snapshot_ref = archive.snapshots[cash_model]
        snapshot_path = Path(snapshot_ref["path"])
        progress("snapshot_loading", cash_model=cash_model)
        snapshot = load_snapshot(snapshot_path)
        verify_ref(snapshot_ref, snapshot_path)
        progress("snapshot_loaded", cash_model=cash_model, snapshot_id=snapshot.snapshot_id)
        for strategy in plan["strategies"]:
            slice_rows, slice_accounts = _run_slice(
                out,
                cash_model,
                strategy,
                archive.cases[cash_model, strategy],
                snapshot,
                snapshot_ref,
                inputs_ref,
                plan_ref,
                plan,
                family_members,
                study=study,
            )
            rows.extend(slice_rows)
            account_count += slice_accounts
        del snapshot
        gc.collect()
        progress("snapshot_released", cash_model=cash_model)
    if len(rows) != study.comparison_count or account_count != study.account_count:
        raise ValueError(
            f"Frozen matrix produced {len(rows)} comparisons and {account_count} accounts"
        )
    pressure = _cost_pressure_checks(rows)
    summary = out / "summary.json"
    pending = out / ".summary.tmp"
    write(
        pending,
        {
            "schema_version": 1,
            "summary_version": study.summary_version,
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
            "plan": plan_ref,
            "input_binding": inputs_ref,
            "matrix": {
                "strategies": plan["strategies"],
                "cash_models": plan["cash_models"],
                "cost_scenarios": plan["cost_scenarios"],
                "entry_candidates": plan["entry_candidates"],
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
            "source_limitations": archive.limitations,
            "known_dataset_gaps": plan["known_dataset_gaps"],
            "eligibility": EXPLORATORY_ELIGIBILITY,
            "joint_power": None,
            "joint_power_reason": POWER_REASON,
            "confirmation_status": (
                f"{plan['confirmation_status']} {study.confirmation_note}".strip()
            ),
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
    args = parser.parse_args()
    evaluate(args.research_root, args.out)


if __name__ == "__main__":
    main()
