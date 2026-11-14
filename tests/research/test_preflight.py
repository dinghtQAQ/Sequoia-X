import hashlib
import json
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from sequoia_x.research.cache import CacheInspection


def invoke(database: Path, output: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [
            sys.executable,
            "-m",
            "sequoia_x.research.preflight",
            "--database",
            str(database),
            "--output",
            str(output),
        ],
        capture_output=True,
        text=True,
    )


def test_preflight_reports_available_raw_data_without_adopting_a_strategy(tmp_path: Path) -> None:
    database = tmp_path / "prices.sqlite"
    with sqlite3.connect(database) as connection:
        connection.execute(
            "CREATE TABLE stock_daily_raw (symbol TEXT, date TEXT, open REAL, high REAL, "
            "low REAL, close REAL, volume REAL)"
        )
        connection.executemany(
            "INSERT INTO stock_daily_raw VALUES (?,?,?,?,?,?,?)",
            [
                ("600000", "2024-01-02", 10, 11, 9, 10.5, 10000),
                ("600000", "2024-01-03", 10.5, 11, 10, 10.8, 12000),
            ],
        )
    before = hashlib.sha256(database.read_bytes()).hexdigest()
    output = tmp_path / "reports"

    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "sequoia_x.research.preflight",
            "--database",
            str(database),
            "--output",
            str(output),
        ],
        capture_output=True,
        text=True,
    )

    assert result.returncode == 0, result.stderr
    payload = json.loads(result.stdout)
    report = payload["report"]
    assert report["cache"]["tables"]["stock_daily_raw"]["rows"] == 2
    assert report["raw_cache_status"] == "available"
    assert report["confirmation_status"] == "blocked"
    assert report["b0_version"] is None
    assert report["strategy_results_computed"] is False
    assert report["final_test_consumed"] is False
    assert report["source_files"]["database"]["sha256"] == before
    assert hashlib.sha256(database.read_bytes()).hexdigest() == before
    assert set(output.glob("*.json")) == {
        Path(payload["artifacts"]["standard"]["path"]),
        Path(payload["artifacts"]["report"]["path"]),
    }
    assert not (tmp_path / "research.sqlite").exists()


@pytest.mark.parametrize("existing_bytes", [None, b"not a SQLite database"])
def test_bad_input_fails_without_creating_a_database_or_reports(
    tmp_path: Path, existing_bytes: bytes | None
) -> None:
    database, output = tmp_path / "prices.sqlite", tmp_path / "reports"
    if existing_bytes is not None:
        database.write_bytes(existing_bytes)

    result = invoke(database, output)

    assert result.returncode == 1
    assert "B0 预检失败" in result.stderr
    assert "Traceback" not in result.stderr
    assert not output.exists()
    if existing_bytes is None:
        assert not database.exists()
    else:
        assert database.read_bytes() == existing_bytes


def test_missing_raw_table_is_reported_without_claiming_cache_readiness(tmp_path: Path) -> None:
    database, output = tmp_path / "prices.sqlite", tmp_path / "reports"
    with sqlite3.connect(database) as connection:
        connection.execute("CREATE TABLE unrelated (value INTEGER)")

    result = invoke(database, output)

    assert result.returncode == 0, result.stderr
    report = json.loads(result.stdout)["report"]
    assert report["raw_cache_status"] == "blocked"
    assert report["cache"]["tables"]["stock_daily_raw"]["exists"] is False
    assert report["confirmation_status"] == "blocked"
    assert report["b0_version"] is None


def test_proposed_standard_keeps_two_strategies_and_an_unverified_final_window(
    tmp_path: Path,
) -> None:
    database, output = tmp_path / "prices.sqlite", tmp_path / "reports"
    with sqlite3.connect(database) as connection:
        connection.execute("CREATE TABLE unrelated (value INTEGER)")

    result = invoke(database, output)
    assert result.returncode == 0, result.stderr
    payload = json.loads(result.stdout)
    standard = json.loads(Path(payload["artifacts"]["standard"]["path"]).read_text())

    assert standard["scope"] == ["ma", "flag"]
    assert standard["gates"]["primary_return"] == "annualized_net_return"
    assert standard["gates"]["minimum_return_delta_lower"] == 0.02
    assert standard["gates"]["minimum_net_win_rate_lower"] == 0.5
    assert standard["gates"]["max_drawdown"] == 0.2
    assert standard["portfolio"]["holding_sessions"] == 60
    assert standard["anti_overfit"]["parameter_search"] is False
    assert standard["anti_overfit"]["strategy_rule_changes"] is False
    assert standard["anti_overfit"]["same_family_multiplicity"] is True
    assert standard["final_test"] == {
        "start": "2025-07-01",
        "end": "2026-11-06",
        "uses": 1,
        "historical_usage_status": "unknown",
    }
    assert payload["report"]["final_test_usage_status"] == "unknown"


def test_report_files_are_verifiable_idempotent_and_never_overwritten(tmp_path: Path) -> None:
    database, output = tmp_path / "prices.sqlite", tmp_path / "reports"
    with sqlite3.connect(database) as connection:
        connection.execute("CREATE TABLE unrelated (value INTEGER)")
    first, second = invoke(database, output), invoke(database, output)
    assert first.returncode == second.returncode == 0
    assert json.loads(first.stdout) == json.loads(second.stdout)
    payload = json.loads(first.stdout)
    for artifact in payload["artifacts"].values():
        data = Path(artifact["path"]).read_bytes()
        assert hashlib.sha256(data).hexdigest() == artifact["sha256"]
        assert len(data) == artifact["bytes"]
    assert payload["report"]["standard_sha256"] == payload["artifacts"]["standard"]["sha256"]

    standard_path = Path(payload["artifacts"]["standard"]["path"])
    standard_path.write_bytes(b"existing corrupted report retained")
    before = hashlib.sha256(database.read_bytes()).hexdigest()
    repeated = invoke(database, output)

    assert repeated.returncode == 1
    assert "拒绝覆盖" in repeated.stderr
    assert standard_path.read_bytes() == b"existing corrupted report retained"
    assert hashlib.sha256(database.read_bytes()).hexdigest() == before


def test_wal_is_included_in_the_source_fingerprint_without_checkpointing(tmp_path: Path) -> None:
    database, output = tmp_path / "prices.sqlite", tmp_path / "reports"
    writer = sqlite3.connect(database)
    try:
        assert writer.execute("PRAGMA journal_mode=WAL").fetchone()[0] == "wal"
        writer.execute("CREATE TABLE unrelated (value INTEGER)")
        writer.execute("INSERT INTO unrelated VALUES (42)")
        writer.commit()
        wal = database.with_name(database.name + "-wal")
        database_before = hashlib.sha256(database.read_bytes()).hexdigest()
        wal_before = hashlib.sha256(wal.read_bytes()).hexdigest()

        result = invoke(database, output)

        assert result.returncode == 0, result.stderr
        sources = json.loads(result.stdout)["report"]["source_files"]
        assert sources["database"]["sha256"] == database_before
        assert sources["wal"]["sha256"] == wal_before
        assert hashlib.sha256(database.read_bytes()).hexdigest() == database_before
        assert hashlib.sha256(wal.read_bytes()).hexdigest() == wal_before
    finally:
        writer.close()


def test_a_cache_change_during_inspection_does_not_produce_a_report(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sequoia_x.research import preflight

    database = tmp_path / "prices.sqlite"
    with sqlite3.connect(database) as connection:
        connection.execute("CREATE TABLE unrelated (value INTEGER)")
    inspect = preflight.inspect_cache

    def inspect_then_write(path: Path) -> CacheInspection:
        inspected = inspect(path)
        with sqlite3.connect(path) as connection:
            connection.execute("INSERT INTO unrelated VALUES (42)")
        return inspected

    monkeypatch.setattr(preflight, "inspect_cache", inspect_then_write)

    with pytest.raises(ValueError, match="源数据库发生变化"):
        preflight.create_preflight_report(database)
