"""Run the frozen #18 buy-point retest on already-used historical data."""

import argparse
from collections import Counter
from datetime import date
from decimal import Decimal
from math import isfinite
from pathlib import Path

from sequoia_x.research.dataset import DailyBar, DatasetSnapshot, SecurityState
from sequoia_x.research.entry_rules import ENTRY_RULE_NO_TRIGGER, EntryRule, EntryRuleObserver
from sequoia_x.research.portfolio import PortfolioResult
from sequoia_x.research.replay import Signal
from tools import evaluate_issue18 as shared
from tools.evaluate_issue15 import ref, write

PLAN_NAME = "research_issue18_buy_points.json"
PLAN_SHA256 = "ab79c7cf427ac1ca60dec4a911de0cd2c99743974505bf420ffd773e60f629ce"


def validate_plan(plan: dict) -> None:
    shared.validate_plan(plan, study=STUDY)


def comparison_specs(plan: dict) -> tuple[shared.ComparisonSpec, ...]:
    return shared.comparison_specs(plan, study=STUDY)


def opening_price_diagnostic(
    buy_limit: Decimal, session: date, bar: DailyBar | None, state: SecurityState | None
) -> dict:
    """Classify raw price coverage without using account capacity or inferring fills."""
    opening = low = None
    bar_problem = "missing_daily_bar"
    if bar is not None:
        bar_problem = "unusable_daily_bar"
        if bar.date == session and bar.available_on <= session and bar.price_basis == "raw":
            if bar.open is not None and isfinite(bar.open):
                opening = bar.open
            if bar.low is not None and isfinite(bar.low):
                low = bar.low
            if (
                bar.status == "trading"
                and opening is not None
                and low is not None
                and bar.high is not None
                and isfinite(bar.high)
                and bar.close is not None
                and isfinite(bar.close)
                and bar.volume is not None
                and isfinite(bar.volume)
                and bar.volume > 0
                and 0 < low <= opening <= bar.high
                and low <= bar.close <= bar.high
            ):
                bar_problem = None

    bounds = _verified_bounds(session, state)
    problem = bar_problem
    if bounds is None:
        problem = problem or "unverified_or_nontradable_daily_state"
    elif bar_problem is None and bar is not None:
        lower, upper = bounds
        assert low is not None and bar.high is not None
        if (
            state is None
            or state.symbol != bar.symbol
            or not lower <= Decimal(str(low)) <= Decimal(str(bar.high)) <= upper
        ):
            problem = "daily_bar_inconsistent_with_verified_state"

    at_or_below = locked_up = in_band = None
    if problem is None:
        assert opening is not None and low is not None and bounds is not None
        lower, upper = bounds
        raw_open = Decimal(str(opening))
        at_or_below = raw_open <= buy_limit
        locked_up = raw_open == upper
        in_band = lower <= buy_limit <= upper
        if at_or_below:
            classification = "open_at_or_below_limit"
        elif in_band and Decimal(str(low)) <= buy_limit:
            classification = "intraday_only"
        else:
            classification = "never_reached"
    else:
        classification = "unobservable"
    return {
        "classification": classification,
        "unobservable_reason": problem,
        "daily_bar_present": bar is not None,
        "daily_bar_covered": bar_problem is None,
        "opening_price_cny": opening,
        "diagnostic_daily_low_cny": low,
        "opening_at_or_below_buy_limit": at_or_below,
        "opening_locked_up": locked_up,
        "buy_limit_in_exchange_band": in_band,
    }


def _verified_bounds(session: date, state: SecurityState | None) -> tuple[Decimal, Decimal] | None:
    if (
        state is None
        or state.effective_date != session
        or state.available_on > session
        or not state.listed
        or state.suspended
        or state.is_st
        or state.board != "SSE_MAIN"
        or state.lot_size != 100
        or state.limit_rule != "bounded"
        or state.limit_down is None
        or state.limit_up is None
        or not isfinite(state.limit_down)
        or not isfinite(state.limit_up)
        or not 0 < state.limit_down < state.limit_up
    ):
        return None
    lower, upper = Decimal(str(state.limit_down)), Decimal(str(state.limit_up))
    tick = Decimal("0.01")
    return (
        (lower, upper) if lower == lower.quantize(tick) and upper == upper.quantize(tick) else None
    )


class BuyPointDiagnostics:
    def __init__(self, out: Path, snapshot: DatasetSnapshot, sealed: PortfolioResult) -> None:
        self.out = out
        self.signals = sealed.signals
        self.through = sealed.window.end
        self.next_session = dict(zip(snapshot.calendar, snapshot.calendar[1:], strict=False))
        coverage_keys = set()
        for signal in self.signals:
            session = signal.signal_date
            # D, three possible confirmation dates, and the next opening after D+3.
            for _ in range(5):
                if session is None or session > self.through:
                    break
                coverage_keys.add((signal.symbol, session))
                session = self.next_session.get(session)
        self.bars = {
            (bar.symbol, bar.date): bar
            for bar in snapshot.bars
            if (bar.symbol, bar.date) in coverage_keys
        }
        self.states = {
            (state.symbol, state.effective_date): state
            for state in snapshot.states
            if (state.symbol, state.effective_date) in coverage_keys
        }
        self.observer = EntryRuleObserver(snapshot, bars=self.bars, states=self.states)
        self.pending: dict[str, tuple[dict, dict]] = {}

    def _observe_signal(self, signal: Signal, rule: EntryRule) -> dict:
        observation = self.observer.observe(
            rule, symbol=signal.symbol, signal_date=signal.signal_date, through=self.through
        )
        buy_limit: Decimal | None = getattr(observation, "buy_limit", None)
        trigger_date = observation.trigger_date
        attempt_date = self.next_session.get(trigger_date) if trigger_date is not None else None
        prices: dict = {
            "classification": "observation_unavailable",
            "unobservable_reason": observation.reason,
            "daily_bar_present": None,
            "daily_bar_covered": None,
            "opening_price_cny": None,
            "diagnostic_daily_low_cny": None,
            "opening_at_or_below_buy_limit": None,
            "opening_locked_up": None,
            "buy_limit_in_exchange_band": None,
        }
        if observation.status == "triggered":
            if (
                buy_limit is None
                or observation.trigger_bar is None
                or observation.trigger_state is None
            ):
                raise ValueError("Triggered buy point must bind a verified trigger and buy limit")
            if trigger_date is None:
                raise ValueError("Triggered buy point must identify the trigger session")
            if attempt_date is None or attempt_date > self.through:
                prices["classification"] = "cutoff"
                prices["unobservable_reason"] = "scheduled_opening_outside_replay"
            else:
                key = (signal.symbol, attempt_date)
                prices = opening_price_diagnostic(
                    buy_limit, attempt_date, self.bars.get(key), self.states.get(key)
                )
        elif observation.status == "cutoff":
            prices["classification"] = "cutoff"
        elif observation.reason == ENTRY_RULE_NO_TRIGGER:
            prices["classification"] = "no_trigger"

        return {
            "signal_id": signal.signal_id,
            "symbol": signal.symbol,
            "signal_date": signal.signal_date.isoformat(),
            "observation_status": observation.status,
            "observation_reason": observation.reason,
            "observation_resolved_on": observation.resolved_on.isoformat(),
            "trigger_date": trigger_date.isoformat() if trigger_date else None,
            "trigger_close_cny": observation.trigger_bar.close if observation.trigger_bar else None,
            "buy_limit_cny": str(buy_limit) if buy_limit is not None else None,
            "intended_attempt_date": attempt_date.isoformat() if attempt_date else None,
            **prices,
            "accounts": {},
        }

    def record(
        self, candidate_id: str, rule: EntryRule, account: PortfolioResult, comparison: dict
    ) -> None:
        cost_id = comparison["cost_id"]
        if cost_id == "original":
            report = {
                "schema_version": 1,
                "candidate_id": candidate_id,
                "rule": rule.model_dump(mode="json"),
                "rule_policy_id": rule.policy_id,
                "cost_account_ledgers": {},
                "signals": [self._observe_signal(signal, rule) for signal in self.signals],
                "interpretation": (
                    "Price classification is independent of account allocation, fees and slippage. "
                    "Daily low is diagnostic only. A fill requires a verified opening at or below "
                    "the strategy buy limit and below the exchange upper limit. Its simulated "
                    "price must stay within the strategy limit. The effective order limit can "
                    "be lower than buy_limit_cny when clipped to the exchange band."
                ),
            }
            original = comparison
            self.pending[candidate_id] = (report, comparison)
        else:
            report, original = self.pending.pop(candidate_id)

        report["cost_account_ledgers"][cost_id] = comparison["candidate"]["artifacts"]
        orders = shared._buy_orders_by_signal(account)
        attempts = [fill for fill in account.fills if fill.side == "buy"]
        by_order = {attempt.order_id: attempt for attempt in attempts}
        if len(attempts) != len(by_order):
            raise ValueError("A buy-point candidate opened more than one attempt per order")
        for signal_row in report["signals"]:
            order = orders[signal_row["signal_id"]]
            attempt = by_order.get(order.order_id)
            if order.attempt_count > 1 or order.filled_quantity != (
                attempt.quantity if attempt is not None else 0
            ):
                raise ValueError(f"Buy attempt disagrees with its ledger order: {order.order_id}")
            if order.filled_quantity and (
                signal_row["classification"] != "open_at_or_below_limit"
                or signal_row["opening_locked_up"] is not False
                or attempt is None
                or attempt.session is None
                or attempt.session.isoformat() != signal_row["intended_attempt_date"]
                or attempt.price is None
                or Decimal(str(attempt.price)) > Decimal(signal_row["buy_limit_cny"])
            ):
                raise ValueError(
                    f"Buy-point replay filled an ineligible opening: {order.order_id} "
                    f"(classification={signal_row['classification']}, "
                    f"opening_locked_up={signal_row['opening_locked_up']})"
                )
            signal_row["accounts"][cost_id] = {
                "order_id": order.order_id,
                "scheduled_for": order.scheduled_for.isoformat() if order.scheduled_for else None,
                "order_status": order.status,
                "order_reason": order.reason,
                "attempt_count": order.attempt_count,
                "requested_quantity": order.requested_quantity,
                "submitted_quantity": order.submitted_quantity,
                "filled_quantity": order.filled_quantity,
                "order_limit_cny": order.limit_price,
                "opening_attempt": (
                    attempt.model_dump(
                        mode="json",
                        include={
                            "session",
                            "limit_price",
                            "market_price",
                            "price",
                            "quantity",
                            "reason",
                            "status",
                        },
                    )
                    if attempt is not None
                    else None
                ),
            }

        if cost_id != "original":
            counts = Counter(row["classification"] for row in report["signals"])
            locked_up_count = sum(row["opening_locked_up"] is True for row in report["signals"])
            path = self.out / "buy_point_diagnostics" / f"{candidate_id}.json"
            write(path, report)
            evidence = {
                "artifact": ref(path),
                "signal_count": len(report["signals"]),
                "classification_counts": dict(sorted(counts.items())),
                "opening_locked_up_count": locked_up_count,
            }
            original["buy_point_diagnostics"] = evidence
            comparison["buy_point_diagnostics"] = evidence


def make_slice_diagnostics(
    out: Path, snapshot: DatasetSnapshot, sealed: PortfolioResult
) -> shared.SliceDiagnostics:
    return BuyPointDiagnostics(out, snapshot, sealed).record


STUDY = shared.StudyDefinition(
    candidate_ids=("next_open_limit_minus_2pct", "next_open_limit_plus_2pct", "rebound_close"),
    version_prefix="issue18-buy-points",
    summary_version="issue18-buy-point-study-v1",
    module="tools.evaluate_issue18_buy_points",
    confirmation_note="Retain the existing next-session-open entry rule.",
    make_slice_diagnostics=make_slice_diagnostics,
)


def evaluate(research_root: Path, out: Path) -> Path:
    return shared.evaluate(
        research_root, out, plan_name=PLAN_NAME, plan_sha256=PLAN_SHA256, study=STUDY
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--research-root", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    evaluate(args.research_root, args.out)


if __name__ == "__main__":
    main()
