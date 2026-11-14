"""只读缓存边界的可手算输入，不是策略收益证据。"""

import json
import shutil
import sqlite3
from datetime import date
from hashlib import sha256
from pathlib import Path

import pytest

from sequoia_x.research.dataset import DatasetSnapshot, audit_dataset


def make_cache(path: Path) -> None:
    with sqlite3.connect(path) as connection:
        for table, price in (("stock_daily", 20), ("stock_daily_raw", 10)):
            connection.execute(
                f"CREATE TABLE {table}(symbol TEXT,date TEXT,open REAL,high REAL,"
                "low REAL,close REAL,volume REAL)"
            )
            connection.executemany(
                f"INSERT INTO {table} VALUES(?,?,?,?,?,?,?)",
                [
                    ("600002", "2024-01-03", price, price, price, price, 1000),
                    ("600001", "2024-01-02", price, price, price, price, 2000),
                    ("600001", "2024-01-03", price, price, price, price, 3000),
                ],
            )


def test_inspection_reports_both_tables_without_changing_database(tmp_path: Path) -> None:
    from sequoia_x.research.cache import inspect_cache

    path = tmp_path / "prices.db"
    make_cache(path)
    before = sha256(path.read_bytes()).hexdigest()
    report = inspect_cache(path)
    assert report["database"] == str(path.resolve())
    for table in ("stock_daily", "stock_daily_raw"):
        info = report["tables"][table]
        assert info["exists"] is True
        assert info["rows"] == 3
        assert info["symbols"] == 2
        assert info["symbol_list"] == ["600001", "600002"]
        assert info["first_date"] == "2024-01-02"
        assert info["last_date"] == "2024-01-03"
        assert info["missing_columns"] == []
        assert {column["name"] for column in info["columns"]} == {
            "symbol", "date", "open", "high", "low", "close", "volume"
        }
    json.dumps(report)
    assert sha256(path.read_bytes()).hexdigest() == before


def test_raw_sample_reuses_prices_without_inventing_security_states(tmp_path: Path) -> None:
    from sequoia_x.research.cache import sample_raw_cache

    path = tmp_path / "prices.db"
    make_cache(path)
    before = sha256(path.read_bytes()).hexdigest()
    sample = sample_raw_cache(
        path, ("600001",), date(2024, 1, 2), date(2024, 1, 3), as_of=date(2024, 1, 3)
    )
    assert [bar.close for bar in sample.bars] == [10, 10]
    assert all(bar.price_basis == "raw" for bar in sample.bars)
    assert sample.manifest.symbols == ("600001",)
    assert sample.manifest.indicator_price_basis == "raw_as_of"
    assert sample.states == ()
    assert sample.actions == ()
    assert not sample.manifest.universe_complete
    assert not sample.manifest.states_complete
    assert not sample.manifest.actions_complete
    assert not sample.manifest.calendar_complete
    audit = audit_dataset(sample)
    assert audit.status == "data_unqualified"
    assert audit.missing_state_sessions == 2
    assert not any("非原始市场价格" in reason for reason in audit.reasons)
    assert sample_raw_cache(
        path, ("600001",), date(2024, 1, 2), date(2024, 1, 3), as_of=date(2024, 1, 3)
    ).snapshot_id == sample.snapshot_id
    assert sha256(path.read_bytes()).hexdigest() == before


def source_metadata() -> DatasetSnapshot:
    """可手算的来源补充契约；控制样例不代表实际来源已被核验。"""
    return DatasetSnapshot.model_validate(
        {
            "manifest": {
                "source": "controlled source metadata fixture, NOT empirical evidence",
                "source_version": "fixture-source-v1",
                "universe_id": "fixed-fixture-universe",
                "symbols": ["600001"],
                "start": "2024-01-02",
                "end": "2024-01-03",
                "as_of": "2024-01-03",
                "evidence_kind": "observed",
                "universe_complete": True,
                "states_complete": True,
                "actions_complete": True,
                "calendar_complete": True,
            },
            "calendar": ["2024-01-02", "2024-01-03"],
            "states": [
                {
                    "symbol": "600001",
                    "effective_date": day,
                    "available_on": day,
                    "listed": True,
                    "suspended": False,
                    "is_st": False,
                    "board": "SSE_MAIN",
                    "limit_rule": "bounded",
                    "limit_up": 11,
                    "limit_down": 9,
                }
                for day in ("2024-01-02", "2024-01-03")
            ],
        }
    )


def test_explicit_source_metadata_can_complete_the_existing_audit_contract(tmp_path: Path) -> None:
    from sequoia_x.research.cache import sample_raw_cache

    path = tmp_path / "prices.db"
    make_cache(path)
    metadata = source_metadata()
    sample = sample_raw_cache(
        path,
        ("600001",),
        date(2024, 1, 2),
        date(2024, 1, 3),
        as_of=date(2024, 1, 3),
        metadata=metadata,
    )
    assert sample.states == metadata.states
    assert sample.actions == metadata.actions
    assert sample.calendar == metadata.calendar
    assert sample.manifest.universe_id == "fixed-fixture-universe"
    assert sample.manifest.source.startswith(metadata.manifest.source)
    assert audit_dataset(sample).status == "qualified"
    changed = metadata.model_copy(
        update={"manifest": metadata.manifest.model_copy(update={"source_version": "fixture-v2"})}
    )
    revised = sample_raw_cache(
        path, ("600001",), date(2024, 1, 2), date(2024, 1, 3),
        as_of=date(2024, 1, 3), metadata=changed,
    )
    assert revised.snapshot_id != sample.snapshot_id
    assert metadata.bars == ()


def test_missing_database_is_never_created(tmp_path: Path) -> None:
    from sequoia_x.research.cache import inspect_cache, sample_raw_cache

    path = tmp_path / "absent.db"
    with pytest.raises(FileNotFoundError):
        inspect_cache(path)
    with pytest.raises(FileNotFoundError):
        sample_raw_cache(
            path, ("600001",), date(2024, 1, 2), date(2024, 1, 3), as_of=date(2024, 1, 3)
        )
    assert not path.exists()


def test_missing_raw_table_is_reported_without_using_adjusted_prices(tmp_path: Path) -> None:
    from sequoia_x.research.cache import inspect_cache, sample_raw_cache

    path = tmp_path / "adjusted-only.db"
    with sqlite3.connect(path) as connection:
        connection.execute("CREATE TABLE stock_daily(symbol,date,close)")
        connection.execute("INSERT INTO stock_daily VALUES('600001','2024-01-02',20)")
    report = inspect_cache(path)
    assert report["tables"]["stock_daily"]["rows"] == 1
    assert report["tables"]["stock_daily"]["missing_columns"] == [
        "high", "low", "open", "volume"
    ]
    missing = report["tables"]["stock_daily_raw"]
    assert missing["exists"] is False
    assert missing["rows"] is None
    assert missing["symbols"] is None
    assert missing["symbol_list"] == []
    with pytest.raises(ValueError, match="stock_daily_raw"):
        sample_raw_cache(
            path, ("600001",), date(2024, 1, 2), date(2024, 1, 3), as_of=date(2024, 1, 3)
        )


@pytest.mark.parametrize(
    ("symbols", "start", "end", "as_of", "message"),
    [
        ((), date(2024, 1, 2), date(2024, 1, 3), date(2024, 1, 3), "证券清单"),
        (("600001", "600001"), date(2024, 1, 2), date(2024, 1, 3), date(2024, 1, 3), "重复"),
        ((" ",), date(2024, 1, 2), date(2024, 1, 3), date(2024, 1, 3), "非空字符串"),
        (("600001",), date(2024, 1, 3), date(2024, 1, 2), date(2024, 1, 3), "日期"),
        (("600001",), date(2024, 1, 2), date(2024, 1, 3), date(2024, 1, 2), "日期"),
        (("missing",), date(2024, 1, 2), date(2024, 1, 3), date(2024, 1, 3), "没有原始行情"),
    ],
)
def test_invalid_or_empty_scope_has_an_explicit_error(
    tmp_path: Path, symbols: tuple[str, ...], start: date, end: date, as_of: date, message: str
) -> None:
    from sequoia_x.research.cache import sample_raw_cache

    path = tmp_path / "prices.db"
    make_cache(path)
    with pytest.raises(ValueError, match=message):
        sample_raw_cache(path, symbols, start, end, as_of=as_of)


def test_snapshot_identity_is_path_and_request_order_independent(tmp_path: Path) -> None:
    from sequoia_x.research.cache import sample_raw_cache

    original = tmp_path / "prices.db"
    copy = tmp_path / "copy.db"
    make_cache(original)
    shutil.copyfile(original, copy)
    first = sample_raw_cache(
        original, ("600002", "600001"), date(2024, 1, 2), date(2024, 1, 3),
        as_of=date(2024, 1, 3),
    )
    second = sample_raw_cache(
        copy, ("600001", "600002"), date(2024, 1, 2), date(2024, 1, 3),
        as_of=date(2024, 1, 3),
    )
    assert first.snapshot_id == second.snapshot_id
    with sqlite3.connect(copy) as connection:
        connection.execute(
            "UPDATE stock_daily_raw SET open=11,high=11,low=11,close=11 "
            "WHERE symbol='600001' AND date='2024-01-03'"
        )
    changed = sample_raw_cache(
        copy, ("600001", "600002"), date(2024, 1, 2), date(2024, 1, 3),
        as_of=date(2024, 1, 3),
    )
    assert changed.snapshot_id != first.snapshot_id


@pytest.mark.parametrize("change", ["symbol", "date", "bars", "indicator"])
def test_metadata_must_match_the_scope_and_cannot_replace_prices(
    tmp_path: Path, change: str
) -> None:
    from sequoia_x.research.cache import sample_raw_cache

    path = tmp_path / "prices.db"
    make_cache(path)
    data = source_metadata().model_dump(mode="json")
    if change == "symbol":
        data["manifest"]["symbols"] = ["600002"]
    elif change == "date":
        data["manifest"]["as_of"] = "2024-01-04"
    elif change == "bars":
        data["bars"] = [{"symbol": "600001", "date": "2024-01-02", "available_on": "2024-01-02"}]
    else:
        data["manifest"]["indicator_price_basis"] = "unverified_adjusted"
    metadata = DatasetSnapshot.model_validate(data)
    with pytest.raises(ValueError):
        sample_raw_cache(
            path, ("600001",), date(2024, 1, 2), date(2024, 1, 3),
            as_of=date(2024, 1, 3), metadata=metadata,
        )


def test_future_state_and_synthetic_source_cannot_become_observed_qualification(
    tmp_path: Path,
) -> None:
    from sequoia_x.research.cache import sample_raw_cache

    path = tmp_path / "prices.db"
    make_cache(path)
    data = source_metadata().model_dump(mode="json")
    data["manifest"]["evidence_kind"] = "synthetic"
    data["states"][1]["available_on"] = "2024-01-04"
    sample = sample_raw_cache(
        path, ("600001",), date(2024, 1, 2), date(2024, 1, 3),
        as_of=date(2024, 1, 3), metadata=DatasetSnapshot.model_validate(data),
    )
    audit = audit_dataset(sample)
    assert sample.manifest.evidence_kind == "synthetic"
    assert sample.state_at("600001", date(2024, 1, 3)) is None
    assert audit.status == "data_unqualified"
    assert audit.missing_state_sessions == 1
    assert any("synthetic" in reason for reason in audit.reasons)


@pytest.mark.parametrize("value", [-1, float("inf"), "invalid"])
def test_invalid_raw_numbers_are_not_silently_accepted(tmp_path: Path, value: object) -> None:
    from sequoia_x.research.cache import sample_raw_cache

    path = tmp_path / "prices.db"
    make_cache(path)
    with sqlite3.connect(path) as connection:
        connection.execute("UPDATE stock_daily_raw SET close=?", (value,))
    with pytest.raises(ValueError):
        sample_raw_cache(
            path, ("600001",), date(2024, 1, 2), date(2024, 1, 3), as_of=date(2024, 1, 3)
        )


def test_missing_ohlc_and_duplicate_records_have_visible_failures(tmp_path: Path) -> None:
    from sequoia_x.research.cache import sample_raw_cache

    path = tmp_path / "prices.db"
    make_cache(path)
    with sqlite3.connect(path) as connection:
        connection.execute("UPDATE stock_daily_raw SET close=NULL WHERE date='2024-01-02'")
    sample = sample_raw_cache(
        path, ("600001",), date(2024, 1, 2), date(2024, 1, 3), as_of=date(2024, 1, 3)
    )
    assert sample.bars[0].status == "anomalous"
    assert audit_dataset(sample).bar_counts["anomalous"] == 1
    with sqlite3.connect(path) as connection:
        connection.execute(
            "INSERT INTO stock_daily_raw SELECT * FROM stock_daily_raw "
            "WHERE symbol='600001' AND date='2024-01-03'"
        )
    with pytest.raises(ValueError, match="重复行情"):
        sample_raw_cache(
            path, ("600001",), date(2024, 1, 2), date(2024, 1, 3), as_of=date(2024, 1, 3)
        )


def test_suspension_uses_only_known_metadata_and_does_not_hide_positive_volume(
    tmp_path: Path,
) -> None:
    from sequoia_x.research.cache import sample_raw_cache

    path = tmp_path / "prices.db"
    make_cache(path)
    data = source_metadata().model_dump(mode="json")
    data["states"][1]["suspended"] = True
    metadata = DatasetSnapshot.model_validate(data)
    with sqlite3.connect(path) as connection:
        connection.execute("UPDATE stock_daily_raw SET volume=0 WHERE date='2024-01-03'")
    suspended = sample_raw_cache(
        path, ("600001",), date(2024, 1, 2), date(2024, 1, 3),
        as_of=date(2024, 1, 3), metadata=metadata,
    )
    assert suspended.bars[1].status == "suspended"
    assert audit_dataset(suspended).status == "qualified"
    with sqlite3.connect(path) as connection:
        connection.execute("UPDATE stock_daily_raw SET volume=1000 WHERE date='2024-01-03'")
    contradicted = sample_raw_cache(
        path, ("600001",), date(2024, 1, 2), date(2024, 1, 3),
        as_of=date(2024, 1, 3), metadata=metadata,
    )
    assert contradicted.bars[1].status == "trading"
    audit = audit_dataset(contradicted)
    assert audit.status == "data_unqualified"
    assert any("状态与可交易行情冲突" in reason for reason in audit.reasons)


def test_empty_tables_and_invalid_sqlite_are_reported_without_creation(tmp_path: Path) -> None:
    from sequoia_x.research.cache import inspect_cache

    empty = tmp_path / "empty.db"
    with sqlite3.connect(empty) as connection:
        connection.execute("CREATE TABLE stock_daily_raw(symbol,date,open,high,low,close,volume)")
    raw = inspect_cache(empty)["tables"]["stock_daily_raw"]
    assert raw["rows"] == 0
    assert raw["symbols"] == 0
    assert raw["first_date"] is None
    assert raw["last_date"] is None
    invalid = tmp_path / "invalid.db"
    invalid.write_bytes(b"not sqlite")
    with pytest.raises(sqlite3.DatabaseError):
        inspect_cache(invalid)
    assert invalid.read_bytes() == b"not sqlite"
