"""FLAG 信号日低波动评分，用于同一确认日的候选排序。"""

from collections import defaultdict
from collections.abc import Iterable, Mapping
from datetime import date
from math import isfinite
from statistics import stdev
from typing import Literal

from pydantic import PrivateAttr

from .dataset import CorporateAction, DailyBar, DatasetSnapshot
from .portfolio import PortfolioPolicy
from .replay import Signal


def _score(
    signal: Signal,
    sessions: tuple[date, ...],
    bars: Mapping[tuple[str, date], DailyBar],
    suspensions: Mapping[tuple[str, date], date],
    actions: Mapping[tuple[str, date], list[CorporateAction]],
) -> float | None:
    returns: list[float] = []
    previous_close = None
    for session in sessions:
        key = (signal.symbol, session)
        suspension_available_on = suspensions.get(key)
        if suspension_available_on is not None and suspension_available_on <= signal.signal_date:
            return None
        bar = bars.get(key)
        if (
            bar is None
            or bar.status != "trading"
            or bar.price_basis != "raw"
            or bar.available_on > signal.signal_date
            or bar.close is None
            or bar.close <= 0
            or bar.volume is None
            or bar.volume <= 0
        ):
            return None
        if previous_close is not None:
            multiplier = 1.0
            cash = 0.0
            for action in actions.get(key, []):
                if action.available_on <= signal.signal_date:
                    multiplier *= action.share_multiplier
                    cash += action.cash_per_share
            change = (bar.close * multiplier + cash) / previous_close - 1
            if not isfinite(change):
                return None
            returns.append(change)
        previous_close = bar.close
    return stdev(returns)


class FlagLowVol20dPolicy(PortfolioPolicy):
    """冻结规则和名额，按指定快照暂存分数，不改写原始信号。"""

    rule: Literal["low_vol_20d_asc"]
    _scores: dict[str, float | None] | None = PrivateAttr(default=None)

    def bind(
        self, snapshot: DatasetSnapshot, signals: Iterable[Signal]
    ) -> "FlagLowVol20dPolicy":
        """计算原始信号日分数，返回可按确认日排序的同一政策。"""
        signals = tuple(signals)
        if any(signal.strategy != "flag" for signal in signals):
            raise ValueError("low_vol_20d_asc 只适用于 FLAG 信号")
        cutoff = min(snapshot.manifest.end, snapshot.manifest.as_of)
        calendar = snapshot.calendar
        indices = {day: index for index, day in enumerate(calendar)}
        symbols = {signal.symbol for signal in signals}
        bars: dict[tuple[str, date], DailyBar] = {}
        suspensions: dict[tuple[str, date], date] = {}
        actions: dict[tuple[str, date], list[CorporateAction]] = defaultdict(list)
        if symbols:
            bars = {
                (bar.symbol, bar.date): bar
                for bar in snapshot.bars
                if bar.symbol in symbols and bar.date <= cutoff
            }
            suspensions = {
                (state.symbol, state.effective_date): state.available_on
                for state in snapshot.states
                if state.symbol in symbols
                and state.suspended
                and state.effective_date <= cutoff
                and state.available_on <= cutoff
            }
            for action in snapshot.actions:
                if action.symbol in symbols and action.ex_date <= cutoff:
                    actions[action.symbol, action.ex_date].append(action)
        scores = {}
        for signal in signals:
            index = indices.get(signal.signal_date)
            scores[signal.signal_id] = (
                _score(signal, calendar[index - 20 : index + 1], bars, suspensions, actions)
                if index is not None and index >= 20 and signal.signal_date <= cutoff
                else None
            )
        bound = self.model_copy()
        bound._scores = scores
        return bound

    def score(self, signal_id: str) -> float | None:
        if self._scores is None:
            raise ValueError("须先为 FLAG 低波动排序绑定行情快照")
        if signal_id not in self._scores:
            raise ValueError("FLAG 候选必须已绑定")
        return self._scores[signal_id]

    def ordered_signals(self, signals: Iterable[Signal], session: date) -> list[Signal]:
        """只重排本会话候选，缺分列末尾，同分按代码及信号 ID。"""
        def key(signal: Signal) -> tuple[bool, float, str, str]:
            if signal.signal_date > session:
                raise ValueError("FLAG 信号日不得晚于确认日")
            signal_id = signal.signal_id
            score = self.score(signal_id)
            return score is None, score if score is not None else 0.0, signal.symbol, signal_id

        return sorted(signals, key=key)
