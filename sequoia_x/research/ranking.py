"""预先登记的候选排序规则；只用于研究比较，不接入生产选择。"""

from collections.abc import Iterable, Mapping
from datetime import date
from math import isfinite
from typing import Literal, cast

from pydantic import field_validator

from .dataset import DatasetSnapshot
from .portfolio import PortfolioPolicy
from .replay import Signal

RankingRule = Literal[
    "turnover_desc",
    "intraday_strength_desc",
    "intraday_range_asc",
    "ma_relative_volume_desc",
    "flag_consolidation_10d_asc",
]

RANKING_RULES: tuple[RankingRule, ...] = (
    "turnover_desc",
    "intraday_strength_desc",
    "intraday_range_asc",
)

SIGNAL_RANKING_RULES: tuple[RankingRule, ...] = (
    "ma_relative_volume_desc",
    "flag_consolidation_10d_asc",
)

SIGNAL_RANKING_STRATEGIES: dict[str, Literal["ma", "flag"]] = {
    "ma_relative_volume_desc": "ma",
    "flag_consolidation_10d_asc": "flag",
}

RANKING_DIRECTIONS: dict[str, int] = {
    "turnover_desc": -1,
    "intraday_strength_desc": -1,
    "intraday_range_asc": 1,
    "ma_relative_volume_desc": -1,
    "flag_consolidation_10d_asc": 1,
}

_ALL_RANKING_RULES = RANKING_RULES + SIGNAL_RANKING_RULES


def _known_number(value: float | None, *, positive: bool = False) -> float | None:
    if not isinstance(value, int | float) or isinstance(value, bool):
        return None
    number = float(value)
    if not isfinite(number) or (positive and number <= 0):
        return None
    return number


def ranking_features(
    snapshot: DatasetSnapshot,
    signals: tuple[Signal, ...],
) -> dict[str, dict[str, float | None]]:
    """按信号当日可知的原始交易行情计算五条登记规则。"""
    cutoff = min(snapshot.manifest.end, snapshot.manifest.as_of)
    wanted = {
        (signal.symbol, signal.signal_date)
        for signal in signals
        if signal.signal_date <= cutoff
    }
    bars = {}
    for bar in snapshot.bars:
        key = (bar.symbol, bar.date)
        if key in wanted:
            bars[key] = bar
    result: dict[str, dict[str, float | None]] = {}
    for signal in signals:
        values: dict[str, float | None] = {rule: None for rule in _ALL_RANKING_RULES}
        bar = bars.get((signal.symbol, signal.signal_date))
        if (
            bar is not None
            and bar.status == "trading"
            and bar.price_basis == "raw"
            and bar.available_on <= signal.signal_date
        ):
            close = _known_number(bar.close, positive=True)
            volume = _known_number(bar.volume)
            open_price = _known_number(bar.open, positive=True)
            high = _known_number(bar.high, positive=True)
            low = _known_number(bar.low, positive=True)
            if close is not None and volume is not None and volume >= 0:
                turnover = close * volume
                if isfinite(turnover):
                    values["turnover_desc"] = turnover
            if close is not None and open_price is not None:
                strength = close / open_price - 1
                if isfinite(strength):
                    values["intraday_strength_desc"] = strength
            if high is not None and low is not None and high >= low:
                intraday_range = high / low - 1
                if isfinite(intraday_range):
                    values["intraday_range_asc"] = intraday_range
            if signal.strategy == "ma":
                mean_volume = _known_number(
                    signal.features.get("vol_ma20"), positive=True
                )
                if mean_volume is not None and volume is not None and volume > 0:
                    relative_volume = volume / mean_volume
                    if isfinite(relative_volume):
                        values["ma_relative_volume_desc"] = relative_volume
            elif signal.strategy == "flag":
                consolidation = _known_number(
                    signal.features.get("consolidation_ratio")
                )
                if consolidation is not None and consolidation >= 1:
                    values["flag_consolidation_10d_asc"] = consolidation
        result[signal.signal_id] = values
    return result


class ResearchRankingPolicy(PortfolioPolicy):
    """保留中性选择字段，并把每日排序作为研究策略身份的一部分。"""

    rule: RankingRule
    ranked_signal_ids: tuple[tuple[date, tuple[str, ...]], ...]

    @field_validator("ranked_signal_ids")
    @classmethod
    def ordered_days(
        cls,
        values: tuple[tuple[date, tuple[str, ...]], ...],
    ) -> tuple[tuple[date, tuple[str, ...]], ...]:
        days = tuple(day for day, _ in values)
        if days != tuple(sorted(days)) or len(set(days)) != len(days):
            raise ValueError("排序日期必须唯一且按顺序保存")
        for day, signal_ids in values:
            if not signal_ids:
                raise ValueError(f"{day} 的排序不能为空")
            if len(set(signal_ids)) != len(signal_ids):
                raise ValueError(f"{day} 的排序包含重复 signal_id")
        return values

    def ordered_signals(self, signals: Iterable[Signal], session: date) -> list[Signal]:
        by_id: dict[str, Signal] = {}
        for signal in signals:
            signal_id = signal.signal_id
            if signal_id in by_id:
                raise ValueError(f"{session} 的候选包含重复 signal_id")
            by_id[signal_id] = signal
        _require_matching_signal_strategy(self.rule, by_id.values())
        ranked = next(
            (signal_ids for day, signal_ids in self.ranked_signal_ids if day == session),
            None,
        )
        if ranked is None:
            if not by_id:
                return []
            raise ValueError(f"{session} 缺少候选排序")
        if not by_id:
            raise ValueError(f"{session} 缺少候选 signal_id")
        candidate_ids = set(by_id)
        ranked_ids = set(ranked)
        missing = ranked_ids - candidate_ids
        if missing:
            raise ValueError(f"{session} 缺少候选 signal_id: {sorted(missing)}")
        extra = candidate_ids - ranked_ids
        if extra:
            raise ValueError(f"{session} 包含额外候选 signal_id: {sorted(extra)}")
        return [by_id[signal_id] for signal_id in ranked]


def build_ranking_policy(
    neutral: PortfolioPolicy,
    signals: tuple[Signal, ...],
    features: Mapping[str, Mapping[str, float | None]],
    rule: str,
) -> ResearchRankingPolicy:
    """按中性原池生成选定规则的研究排序；缺数和并列沿用基线顺序。"""
    if rule not in _ALL_RANKING_RULES:
        raise ValueError(f"未知排序规则: {rule}")
    ranking_rule = cast(RankingRule, rule)
    candidate_ids: set[str] = set()
    for signal in signals:
        signal_id = signal.signal_id
        if signal_id in candidate_ids:
            raise ValueError("候选 signal_id 不可重复")
        candidate_ids.add(signal_id)
    _require_matching_signal_strategy(ranking_rule, signals)
    extra_features = set(features) - candidate_ids
    if extra_features:
        raise ValueError(f"特征包含额外 signal_id: {sorted(extra_features)}")

    by_date: dict[date, list[Signal]] = {}
    for signal in signals:
        by_date.setdefault(signal.signal_date, []).append(signal)

    rankings: list[tuple[date, tuple[str, ...]]] = []
    for session in sorted(by_date):
        pool = neutral.ordered_signals(by_date[session], session)
        pool_by_id: dict[str, Signal] = {}
        for signal in pool:
            signal_id = signal.signal_id
            if signal_id in pool_by_id:
                raise ValueError(f"{session} 的原候选包含重复 signal_id")
            pool_by_id[signal_id] = signal

        def sort_key(signal_id: str) -> tuple[int, float]:
            value = _known_number(features.get(signal_id, {}).get(ranking_rule))
            if value is None:
                return (1, 0.0)
            return (0, RANKING_DIRECTIONS[ranking_rule] * value)

        ranked_ids = tuple(sorted(pool_by_id, key=sort_key))
        if len(ranked_ids) != len(pool) or set(ranked_ids) != set(pool_by_id):
            raise ValueError(f"{session} 的排序不是原候选池的完整排列")
        rankings.append((session, ranked_ids))

    return ResearchRankingPolicy(
        daily_entry_slots=neutral.daily_entry_slots,
        selection=neutral.selection,
        seed=neutral.seed,
        rule=ranking_rule,
        ranked_signal_ids=tuple(rankings),
    )


def _require_matching_signal_strategy(
    rule: str, signals: Iterable[Signal]
) -> None:
    required = SIGNAL_RANKING_STRATEGIES.get(rule)
    if required is None:
        return
    mismatched = sorted({signal.strategy for signal in signals if signal.strategy != required})
    if mismatched:
        raise ValueError(
            f"{rule} 只适用于 {required} 策略信号，实际包含: {mismatched}"
        )
