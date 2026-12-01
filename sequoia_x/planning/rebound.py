"""逐交易日观察 FLAG 信号，只有首次收盘确认才进入当日分配。"""

from datetime import date
from typing import Literal

from sequoia_x.research.dataset import DatasetSnapshot
from sequoia_x.research.entry_rules import EntryRule, EntryRuleObserver
from sequoia_x.research.flag import replay_flag_signals
from sequoia_x.research.protocol import DateWindow
from sequoia_x.research.replay import Signal

from .models import FlagEntryObservation

REBOUND_TRIGGER = (
    "信号后第1–3个市场交易日首次收盘价达到当日最低价的102%，下一市场交易日开盘限价买入"
)
_OBSERVATION_STATUS: dict[str, Literal["waiting", "confirmed", "cancelled"]] = {
    "cutoff": "waiting",
    "triggered": "confirmed",
    "cancelled": "cancelled",
}

OBSERVATION_REASONS = {
    "entry_rule_missing_bar": "观察日缺少原始日线",
    "entry_rule_late_bar": "原始日线在观察日不可知",
    "entry_rule_invalid_bar": "观察日原始日线不可用于确认",
    "entry_rule_missing_state": "观察日缺少证券状态",
    "entry_rule_late_state": "证券状态在观察日不可知",
    "entry_rule_invalid_state": "观察日证券状态不满足确认条件",
    "entry_rule_ex_date": "观察期间有已知除权除息",
    "entry_rule_no_trigger": "三个市场交易日内未确认反弹，观察到期",
    "entry_rule_invalid_buy_limit": "确认收盘价无法生成有效的分位买入上限",
}


def observe_rebounds(
    snapshot: DatasetSnapshot,
    on: date,
    *,
    start: date,
    rule: EntryRule,
    prior_signals: tuple[Signal, ...] | None = None,
) -> tuple[tuple[FlagEntryObservation, ...], tuple[str, ...], bool]:
    """从历史时点重放，或只接续上一份及时冻结的待观察信号。"""
    sessions = tuple(day for day in snapshot.calendar if day <= on)
    earliest = sessions[max(0, len(sessions) - 1 - rule.wait_sessions)]
    window_start = max(
        on if prior_signals is not None else earliest,
        start,
        snapshot.manifest.start,
    )
    replay = replay_flag_signals(
        snapshot, through=on, window=DateWindow(start=window_start, end=on)
    )
    observer = EntryRuleObserver(snapshot)
    signals = {
        signal.signal_id: signal
        for signal in (*(prior_signals or ()), *replay.signals)
        if max(earliest, start) <= signal.signal_date <= on
    }
    observations = []
    for signal in signals.values():
        result = observer.observe(
            rule, symbol=signal.symbol, signal_date=signal.signal_date, through=on
        )
        observations.append(
            FlagEntryObservation(
                signal=signal,
                status=_OBSERVATION_STATUS[result.status],
                resolved_on=result.resolved_on,
                reason=result.reason,
                buy_limit=float(result.buy_limit) if result.buy_limit is not None else None,
            )
        )
    today = replay.observations[-1]
    state = snapshot.state_at(today.symbol, on)
    if state is not None and (not state.listed or state.suspended):
        return tuple(observations), ("当日未上市或停牌，不产生当日信号",), True
    if today.formed is None:
        return tuple(observations), today.reasons, False
    return tuple(observations), ("当日未形成 FLAG 信号",) if not today.formed else (), True
