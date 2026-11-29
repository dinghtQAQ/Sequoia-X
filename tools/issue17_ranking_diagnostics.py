"""#17 排序诊断：读取既有完整账本，不重放账户或补造成交。"""

from __future__ import annotations

import math
from collections import Counter
from collections.abc import Mapping
from datetime import date

import pandas as pd

from sequoia_x.research.portfolio import PortfolioPolicy, PortfolioResult, PortfolioTrade
from sequoia_x.research.ranking import (
    RANKING_DIRECTIONS,
    RANKING_RULES,
    SIGNAL_RANKING_RULES,
)
from sequoia_x.research.replay import Signal

_SUPPORTED_RULES = RANKING_RULES + SIGNAL_RANKING_RULES
_GROUPS = ("top_k_scored", "remaining_scored", "unscored")
_SAMPLE = (
    "仅统计真实约束下已模拟成交且已平仓的选择性样本；未平仓、未成交或仅有委托"
    "的记录不进入分组和相关性分母。"
)


def ranking_diagnostics(
    baseline: PortfolioResult,
    candidate: PortfolioResult,
    neutral: PortfolioPolicy,
    ranked: PortfolioPolicy,
    features: Mapping[str, Mapping[str, float | None]],
    rule: str,
) -> dict:
    """比较同一候选池、同日历、同一 K 的两本账，输出描述性诊断。"""
    if rule not in _SUPPORTED_RULES:
        raise ValueError(f"不支持的 rule: {rule!r}")
    k = neutral.daily_entry_slots
    if ranked.daily_entry_slots != k:
        raise ValueError("neutral 与 ranked 的 daily_entry_slots 必须相同")
    _validate(baseline, candidate, neutral, ranked)
    by_day = _by_day(candidate.signals)
    groups, pool_sizes, neutral_heads, ranked_heads = _daily_labels(
        by_day, neutral, ranked, features, rule, k
    )
    return {
        "rule": rule,
        "direction": (
            "ascending" if RANKING_DIRECTIONS[rule] > 0 else "descending"
        ),
        "k": k,
        "groups": _groups(baseline, candidate, groups, pool_sizes),
        "rank_correlation": _correlation(candidate, by_day, features, rule),
        "top_k": _top_k(
            baseline, candidate, by_day, neutral_heads, ranked_heads, k
        ),
        "exposure": _exposure(baseline, candidate, features, rule),
        "notes": (
            _SAMPLE
            + " 分组取 ranked 实际顺序中的有效评分前 K；Spearman 只覆盖候选账本成熟交易；"
            "Top-K 头部不是成交；暴露只作描述，行业和市值暂无可核对时点数据。"
        ),
    }


def _validate(
    baseline: PortfolioResult,
    candidate: PortfolioResult,
    neutral: PortfolioPolicy,
    ranked: PortfolioPolicy,
) -> None:
    if baseline.selection_policy_id != neutral.policy_id:
        raise ValueError("baseline 账本不是由 neutral 政策生成的")
    if candidate.selection_policy_id != ranked.policy_id:
        raise ValueError("candidate 账本不是由 ranked 政策生成的")
    left = tuple(row.date for row in baseline.daily_nav)
    right = tuple(row.date for row in candidate.daily_nav)
    if not right or left != right:
        raise ValueError("baseline 与 candidate 的 calendar 必须完全相同")
    left_ids = [signal.signal_id for signal in baseline.signals]
    right_ids = [signal.signal_id for signal in candidate.signals]
    if len(set(right_ids)) != len(right_ids) or Counter(left_ids) != Counter(right_ids):
        raise ValueError("baseline 与 candidate 必须共用同一 signal pool")


def _by_day(signals: tuple[Signal, ...]) -> dict[date, tuple[Signal, ...]]:
    result: dict[date, list[Signal]] = {}
    for signal in signals:
        result.setdefault(signal.signal_date, []).append(signal)
    return {day: tuple(result[day]) for day in sorted(result)}


def _order(
    policy: PortfolioPolicy, pool: tuple[Signal, ...], session: date
) -> tuple[Signal, ...]:
    result = tuple(policy.ordered_signals(pool, session))
    if Counter(signal.signal_id for signal in result) != Counter(
        signal.signal_id for signal in pool
    ):
        raise ValueError("policy 没有返回同一候选池的完整排列")
    return result


def _daily_labels(
    by_day: Mapping[date, tuple[Signal, ...]],
    neutral: PortfolioPolicy,
    ranked: PortfolioPolicy,
    features: Mapping[str, Mapping[str, float | None]],
    rule: str,
    k: int,
) -> tuple[dict[str, str], dict[str, int], dict, dict]:
    groups = {}
    pool_sizes = {group: 0 for group in _GROUPS}
    neutral_heads = {}
    ranked_heads = {}
    for session, pool in by_day.items():
        ranked_order = _order(ranked, pool, session)
        neutral_order = _order(neutral, pool, session)
        neutral_heads[session] = neutral_order[:k]
        ranked_heads[session] = ranked_order[:k]
        scored = [
            signal
            for signal in ranked_order
            if _finite(features.get(signal.signal_id, {}).get(rule)) is not None
        ]
        top = {signal.signal_id for signal in scored[:k]}
        for signal in ranked_order:
            score = _finite(features.get(signal.signal_id, {}).get(rule))
            group = (
                "unscored"
                if score is None
                else "top_k_scored"
                if signal.signal_id in top
                else "remaining_scored"
            )
            groups[signal.signal_id] = group
            pool_sizes[group] += 1
    return groups, pool_sizes, neutral_heads, ranked_heads


def _finite(value: float | None) -> float | None:
    try:
        value = float(value) if value is not None else math.nan
    except (TypeError, ValueError):
        return None
    return value if math.isfinite(value) else None


def _mature(trade: PortfolioTrade) -> bool:
    return (
        trade.status == "closed"
        and trade.entry_date is not None
        and trade.exit_date is not None
        and trade.net_return is not None
        and trade.net_pnl is not None
    )


def _mean(values: list[float]) -> float | None:
    return sum(values) / len(values) if values else None


def _stats(trades: list[PortfolioTrade]) -> dict:
    returns = []
    pnls = []
    for trade in trades:
        assert trade.net_return is not None and trade.net_pnl is not None
        returns.append(float(trade.net_return))
        pnls.append(float(trade.net_pnl))
    return {
        "closed_trades": len(trades),
        "average_denominator": len(trades),
        "average_net_return_after_costs": _mean(returns),
        "average_net_pnl_after_costs": _mean(pnls),
        "example_trade_ids": [trade.trade_id for trade in trades[:2]],
    }


def _groups(
    baseline: PortfolioResult,
    candidate: PortfolioResult,
    groups: Mapping[str, str],
    pool_sizes: Mapping[str, int],
) -> dict:
    result = {}
    for name, account in (("baseline", baseline), ("candidate", candidate)):
        mature = [trade for trade in account.trades if _mature(trade)]
        if any(trade.signal_id not in groups for trade in mature):
            raise ValueError(f"{name} 的已平仓交易引用了候选池外的 signal_id")
        for group in _GROUPS:
            result.setdefault(group, {})[name] = _stats(
                [trade for trade in mature if groups[trade.signal_id] == group]
            )
    for group in _GROUPS:
        result[group] = {"pool_signal_count": pool_sizes[group], **result[group]}
    return {
        "by_group": result,
    }


def _spearman(scores: list[float], returns: list[float]) -> float | None:
    left = pd.Series(scores).rank()
    right = pd.Series(returns).rank()
    if left.nunique() < 2 or right.nunique() < 2:
        return None
    return float(left.corr(right))


def _correlation(
    candidate: PortfolioResult,
    by_day: Mapping[date, tuple[Signal, ...]],
    features: Mapping[str, Mapping[str, float | None]],
    rule: str,
) -> dict:
    closed = [trade for trade in candidate.trades if _mature(trade)]
    estimates = []
    used = 0
    tied = 0
    missing = Counter()
    for session in by_day:
        trades = [trade for trade in closed if trade.signal_date == session]
        scored = [
            (trade, score)
            for trade in trades
            if (score := _finite(features.get(trade.signal_id, {}).get(rule))) is not None
        ]
        if len(trades) < 2:
            missing["fewer_than_two_closed_trades"] += 1
            continue
        if len(scored) < 2:
            missing["fewer_than_two_scored_closed_trades"] += 1
            continue
        transformed = [
            -score if RANKING_DIRECTIONS[rule] > 0 else score
            for _, score in scored
        ]
        scores = pd.Series(transformed)
        tied += bool(scores.duplicated().any())
        if scores.nunique() < 2:
            missing["constant_rank"] += 1
            continue
        returns = []
        for trade, _ in scored:
            assert trade.net_return is not None
            returns.append(float(trade.net_return))
        estimate = _spearman(transformed, returns)
        if estimate is None:
            missing["constant_return"] += 1
            continue
        estimates.append(estimate)
        used += len(scored)
    value = _mean(estimates)
    return {
        "estimate": value,
        "display": "NA" if value is None else f"{value:.6f}",
        "eligible_dates": len(estimates),
        "signal_dates": len(by_day),
        "coverage": len(estimates) / len(by_day) if by_day else None,
        "closed_trades": len(closed),
        "closed_trades_used": used,
        "trade_coverage": used / len(closed) if closed else None,
        "tied_score_dates": tied,
        "missing_reason_counts": dict(sorted(missing.items())),
    }


def _top_k(
    baseline: PortfolioResult,
    candidate: PortfolioResult,
    by_day: Mapping[date, tuple[Signal, ...]],
    neutral_heads: Mapping[date, tuple[Signal, ...]],
    ranked_heads: Mapping[date, tuple[Signal, ...]],
    k: int,
) -> dict:
    overlaps = []
    competitive_overlaps = []
    changed = 0
    competitive = 0
    head_slots = 0
    overlap_total = 0
    actual = {
        name: {
            "filled_entries_in_neutral_head": 0,
            "filled_entries_in_ranked_head": 0,
            "closed_trades_in_neutral_head": 0,
            "closed_trades_in_ranked_head": 0,
        }
        for name in ("baseline", "candidate")
    }
    entered = {
        name: {
            trade.signal_id
            for trade in account.trades
            if trade.entry_date is not None
        }
        for name, account in (("baseline", baseline), ("candidate", candidate))
    }
    mature = {
        name: {trade.signal_id for trade in account.trades if _mature(trade)}
        for name, account in (("baseline", baseline), ("candidate", candidate))
    }
    for session, pool in by_day.items():
        neutral = neutral_heads[session]
        ranked = ranked_heads[session]
        neutral_ids = {signal.signal_id for signal in neutral}
        ranked_ids = {signal.signal_id for signal in ranked}
        head_size = min(k, len(pool))
        overlap = len(neutral_ids & ranked_ids)
        fraction = overlap / head_size if head_size else None
        is_competitive = len(pool) > k
        head_changed = neutral_ids != ranked_ids
        changed += head_changed
        competitive += is_competitive
        head_slots += head_size
        overlap_total += overlap
        if fraction is not None:
            overlaps.append(fraction)
            if is_competitive:
                competitive_overlaps.append(fraction)
        for name in actual:
            actual[name]["filled_entries_in_neutral_head"] += len(neutral_ids & entered[name])
            actual[name]["filled_entries_in_ranked_head"] += len(ranked_ids & entered[name])
            actual[name]["closed_trades_in_neutral_head"] += len(neutral_ids & mature[name])
            actual[name]["closed_trades_in_ranked_head"] += len(ranked_ids & mature[name])
    return {
        "k": k,
        "summary": {
            "signal_dates": len(by_day),
            "competitive_dates": competitive,
            "changed_head_dates": changed,
            "unchanged_head_dates": len(by_day) - changed,
            "overlap_count": overlap_total,
            "head_slots": head_slots,
            "mean_head_overlap_fraction": _mean(overlaps),
            "competitive_mean_head_overlap_fraction": _mean(competitive_overlaps),
        },
        "actual": actual,
        "entry_comparison": _entry_comparison(baseline, candidate),
    }


def _entered_by_signal(
    account: PortfolioResult,
) -> dict[str, tuple[str, date, int]]:
    result: dict[str, tuple[str, date, int]] = {}
    for trade in account.trades:
        if trade.entry_date is None or trade.entry_quantity <= 0:
            continue
        symbol, signal_date, quantity = result.get(
            trade.signal_id, (trade.symbol, trade.signal_date, 0)
        )
        result[trade.signal_id] = symbol, signal_date, quantity + trade.entry_quantity
    return result


def _entry_row(signal_id: str, entry: tuple[str, date, int]) -> dict:
    symbol, signal_date, quantity = entry
    return {
        "signal_id": signal_id,
        "symbol": symbol,
        "signal_date": signal_date.isoformat(),
        "entry_quantity": quantity,
    }


def _entry_comparison(baseline: PortfolioResult, candidate: PortfolioResult) -> dict:
    left = _entered_by_signal(baseline)
    right = _entered_by_signal(candidate)
    common = left.keys() & right.keys()
    baseline_only = [
        _entry_row(signal_id, left[signal_id])
        for signal_id in sorted(
            left.keys() - right.keys(),
            key=lambda key: (left[key][1], left[key][0], key),
        )
    ]
    candidate_only = [
        _entry_row(signal_id, right[signal_id])
        for signal_id in sorted(
            right.keys() - left.keys(),
            key=lambda key: (right[key][1], right[key][0], key),
        )
    ]
    quantity_changes = []
    unchanged = 0
    for signal_id in common:
        baseline_entry = left[signal_id]
        candidate_entry = right[signal_id]
        if baseline_entry[2] == candidate_entry[2]:
            unchanged += 1
            continue
        quantity_changes.append(
            {
                "signal_id": signal_id,
                "symbol": baseline_entry[0],
                "signal_date": baseline_entry[1].isoformat(),
                "baseline_entry_quantity": baseline_entry[2],
                "candidate_entry_quantity": candidate_entry[2],
                "entry_quantity_delta": candidate_entry[2] - baseline_entry[2],
            }
        )
    quantity_changes.sort(
        key=lambda row: (
            str(row["signal_date"]),
            str(row["symbol"]),
            str(row["signal_id"]),
        )
    )
    return {
        "scope": (
            "仅按 entry_date 非空且 entry_quantity > 0 的已实际完成模拟入场汇总；"
            "不使用政策头部、订单或委托。"
        ),
        "baseline_entry_signal_count": len(left),
        "candidate_entry_signal_count": len(right),
        "common_entry_signal_count": len(common),
        "unchanged_quantity_signal_count": unchanged,
        "baseline_only": {"count": len(baseline_only), "entries": baseline_only},
        "candidate_only": {"count": len(candidate_only), "entries": candidate_only},
        "quantity_changes": {
            "count": len(quantity_changes),
            "entries": quantity_changes,
        },
    }


def _feature_stats(
    account: PortfolioResult,
    rule: str,
    features: Mapping[str, Mapping[str, float | None]],
) -> dict:
    entered = {trade.signal_id for trade in account.trades if trade.entry_date is not None}
    values = [
        value
        for signal_id in entered
        if (value := _finite(features.get(signal_id, {}).get(rule))) is not None
    ]
    return {
        "entered_signal_count": len(entered),
        "covered": len(values),
        "coverage": len(values) / len(entered) if entered else None,
        "mean": _mean(values),
    }


def _exposure(
    baseline: PortfolioResult,
    candidate: PortfolioResult,
    features: Mapping[str, Mapping[str, float | None]],
    rule: str,
) -> dict:
    report = {}
    rules = RANKING_RULES if rule in RANKING_RULES else (*RANKING_RULES, rule)
    for feature_rule in rules:
        left = _feature_stats(baseline, feature_rule, features)
        right = _feature_stats(candidate, feature_rule, features)
        report[feature_rule] = {
            "baseline": left,
            "candidate": right,
            "change": (
                right["mean"] - left["mean"]
                if left["mean"] is not None and right["mean"] is not None
                else None
            ),
        }
    return {
        "features": report,
        "industry": None,
        "market_cap": None,
        "unavailable_reasons": {
            "industry": "当前没有经核对的时点行业分类数据。",
            "market_cap": "当前没有经核对的时点总市值数据；不以成交原价代替。",
        },
        "interpretation": "descriptive_only_not_causal",
    }
