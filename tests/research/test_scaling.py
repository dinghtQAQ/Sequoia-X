"""公开研究入口的规模与时点回归；输入全为受控合成值。"""

import hashlib
import json
from datetime import date, timedelta

import pytest

from sequoia_x.research.dataset import DailyBar, DatasetManifest, DatasetSnapshot, SecurityState


def sessions(count: int) -> tuple[date, ...]:
    days = []
    day = date(2024, 1, 2)
    while len(days) < count:
        if day.weekday() < 5:
            days.append(day)
        day += timedelta(days=1)
    return tuple(days)


def market(symbols: int = 2, count: int = 84) -> DatasetSnapshot:
    days = sessions(count)
    names = tuple(f"{600001 + i:06d}" for i in range(symbols))
    bars = []
    states = []
    for symbol in names:
        for index, day in enumerate(days):
            close = ([10] * 16 + [9] * 5 + [16] + [20] * (count - 22))[index]
            bars.append(DailyBar(
                symbol=symbol, date=day, available_on=day, open=close, high=close + 1,
                low=close - 1, close=close, volume=300 if index == 21 else 100,
            ))
            states.append(SecurityState(
                symbol=symbol, effective_date=day, available_on=day, listed=True,
                suspended=False, is_st=False, board="SSE_MAIN", limit_rule="bounded",
                limit_up=100, limit_down=1,
            ))
    return DatasetSnapshot(
        manifest=DatasetManifest(
            source="controlled scaling fixture NOT empirical", source_version="1",
            universe_id="controlled-scale", symbols=names, start=days[0], end=days[-1],
            as_of=days[-1], evidence_kind="synthetic", universe_complete=True,
            states_complete=True, actions_complete=True, calendar_complete=True,
        ), calendar=days, bars=tuple(bars), states=tuple(states),
    )


def test_symbol_query_preserves_point_in_time_visibility_and_exact_daily_state():
    original = market()
    days = original.calendar
    delayed = original.bars[2].model_copy(update={"available_on": days[3]})
    snapshot = original.model_copy(update={
        "bars": (*original.bars[:2], delayed, *original.bars[3:]),
    })
    selected = snapshot.bars_as_of(days[2], symbol="600001")
    assert [(bar.symbol, bar.date) for bar in selected] == [
        ("600001", days[0]), ("600001", days[2]),
    ]
    state = snapshot.state_at("600001", days[1])
    assert state is not None and state.effective_date == days[1]
    assert snapshot.bars_as_of(days[2], symbol="does-not-exist") == ()


def mixed_market() -> DatasetSnapshot:
    values = market().model_dump()
    days = values["calendar"]
    for bar in values["bars"]:
        index = days.index(bar["date"])
        if bar["symbol"] == "600002":
            if index < 10:
                bar.update(open=11, high=12, low=10, close=11)
            elif index < 30:
                bar.update(open=19.5, high=20, low=19, close=19.5)
            else:
                bar.update(open=19, high=20, low=18, close=19)
            bar["volume"] = 100 if index in (39, 80, 81) else 1000
            if index in (41, 42):
                bar.update(open=10.5, high=11, low=10, close=10.5)
            if index == 40:
                bar.update(status="missing", open=None, high=None, low=None, close=None)
            if index == 5:
                bar["available_on"] = days[10]
        elif index == 22:
            bar["available_on"] = days[25]
        elif index == 55:
            bar["volume"] = 0
    for state in values["states"]:
        if state["symbol"] == "600001" and state["effective_date"] == days[48]:
            state["available_on"] = days[49]
        if state["symbol"] == "600001" and state["effective_date"] == days[56]:
            state["suspended"] = True
    return DatasetSnapshot.model_validate(values)


@pytest.mark.parametrize("fixture,digest", [
    (mixed_market, "64f3ae8a572162d321400598159d62e4d47811d50955434e98c89a7ff16e0215"),
    (market, "cd5741c0d6f74aad2d676b36201dba0e58e9387c339517956fc51b7434751674"),
])
def test_public_replays_match_approved_original_outputs(fixture, digest):
    from sequoia_x.research.dataset import audit_dataset
    from sequoia_x.research.flag import replay_flag_signals
    from sequoia_x.research.protocol import DateWindow
    from sequoia_x.research.replay import replay_ma_signals

    snapshot = fixture()
    output = {
        "ma": [item.model_dump(mode="json") for item in replay_ma_signals(snapshot)],
        "flag": replay_flag_signals(snapshot, window=DateWindow(
            start=snapshot.calendar[20], end=snapshot.calendar[-1],
        )).model_dump(mode="json"),
        "audit": audit_dataset(snapshot).model_dump(mode="json"),
    }
    # Captured before the replay optimization from the approved 2efb90d public behavior.
    payload = json.dumps(output, sort_keys=True, separators=(",", ":"))
    assert hashlib.sha256(payload.encode()).hexdigest() == digest


def test_derived_queries_do_not_change_serialization_identity_or_copy_updates():
    snapshot = market()
    serialized, identity = snapshot.model_dump_json(), snapshot.snapshot_id
    snapshot.state_at("600001", snapshot.calendar[0])
    snapshot.bars_as_of(snapshot.calendar[-1], symbol="600001")
    assert snapshot.model_dump_json() == serialized
    assert snapshot == DatasetSnapshot.model_validate_json(serialized)
    assert snapshot.snapshot_id == identity
    replacement = snapshot.bars[0].model_copy(update={"close": 10.5})
    changed = snapshot.model_copy(update={"bars": (replacement, *snapshot.bars[1:])})
    assert changed.snapshot_id != identity
    assert changed.bars_as_of(snapshot.calendar[0], symbol="600001")[0].close == 10.5
    without_states = snapshot.model_copy(update={"states": ()})
    assert without_states.state_at("600001", snapshot.calendar[0]) is None


def test_bulk_replay_preserves_all_symbols_and_day_first_order():
    from sequoia_x.research.dataset import audit_dataset
    from sequoia_x.research.flag import replay_flag_signals
    from sequoia_x.research.replay import replay_ma_signals

    snapshot = market(symbols=24, count=120)
    signals = replay_ma_signals(snapshot)
    assert [(signal.signal_date, signal.symbol) for signal in signals] == [
        (snapshot.calendar[21], symbol) for symbol in snapshot.manifest.symbols
    ]
    assert {tuple(signal.features.items()) for signal in signals} == {
        (("ma5", 10.4), ("ma20", 10.05), ("vol_ma20", 110.0)),
    }
    flag = replay_flag_signals(snapshot)
    assert flag.signals == ()
    assert flag.coverage.total_observations == 2880
    assert flag.coverage.warmup_observations == 936
    assert [(row.date, row.symbol) for row in flag.observations[:24]] == [
        (snapshot.calendar[0], symbol) for symbol in snapshot.manifest.symbols
    ]
    assert audit_dataset(snapshot).bar_counts["trading"] == 2880
    assert audit_dataset(snapshot).replay_eligible


def test_batched_flag_decimal_features_match_the_public_single_date_observer():
    import pandas as pd

    from sequoia_x.research.flag import observe_flag, replay_flag_signals
    from sequoia_x.research.replay import signal_frame

    original = market(symbols=1)
    bars = []
    for index, bar in enumerate(original.bars):
        high = 10 + (index * 13 % 17) / 10
        bars.append(bar.model_copy(update={
            "open": high - 0.2, "high": high, "low": high - 0.5, "close": high - 0.1,
            "volume": 100 + index / 7,
        }))
    snapshot = original.model_copy(update={"bars": tuple(bars)})
    replay = replay_flag_signals(snapshot)
    frame = pd.DataFrame([dict(
        date=bar.date, open=bar.open, high=bar.high, low=bar.low,
        close=bar.close, volume=bar.volume,
    ) for bar in bars])
    for observation in replay.observations:
        expected = observe_flag(frame, on=observation.date)
        assert observation.features == expected.features
        assert observation.formed == expected.formed
        assert observation.status == expected.status
        assert signal_frame(snapshot, observation.symbol, observation.date).iloc[-1]["date"] \
            == observation.date


def test_delayed_indicator_visibility_does_not_retroactively_create_a_signal():
    from sequoia_x.research.replay import replay_ma_signals, signal_frame

    values = market(symbols=1).model_dump()
    days = values["calendar"]
    values["manifest"].update(
        indicator_price_basis="point_in_time_adjusted", indicator_source_version="controlled-v1",
    )
    for index, bar in enumerate(values["bars"]):
        bar.update(
            indicator_open=bar["open"], indicator_high=bar["high"],
            indicator_low=bar["low"], indicator_close=bar["close"],
            indicator_available_on=days[50] if index == 10 else bar["date"],
        )
    snapshot = DatasetSnapshot.model_validate(values)
    assert len(signal_frame(snapshot, "600001", days[21])) == 11
    assert len(signal_frame(snapshot, "600001", days[50])) == 51
    assert replay_ma_signals(snapshot, through=days[30]) == ()
    assert replay_ma_signals(snapshot) == ()


def test_replay_keeps_manifest_order_after_copying_a_snapshot():
    from sequoia_x.research.replay import replay_ma_signals

    original = market()
    manifest = original.manifest.model_copy(update={"symbols": ("600002", "600001")})
    snapshot = original.model_copy(update={"manifest": manifest})
    assert [signal.symbol for signal in replay_ma_signals(snapshot)] == ["600002", "600001"]
