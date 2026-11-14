"""读取已回填的行情；表存在与行情数量不构成真实研究资格。"""

import json
import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from datetime import date
from hashlib import sha256
from pathlib import Path
from typing import TypedDict

from .dataset import DailyBar, DatasetManifest, DatasetSnapshot

_TABLES = ("stock_daily", "stock_daily_raw")
_REQUIRED_COLUMNS = ("symbol", "date", "open", "high", "low", "close", "volume")


class CacheColumn(TypedDict):
    name: str
    type: str


class CacheTable(TypedDict):
    exists: bool
    columns: list[CacheColumn]
    rows: int | None
    symbols: int | None
    first_date: str | None
    last_date: str | None
    symbol_list: list[str]
    missing_columns: list[str]


class CacheInspection(TypedDict):
    database: str
    tables: dict[str, CacheTable]


@contextmanager
def _read_cache(path: str | Path) -> Iterator[sqlite3.Connection]:
    resolved = Path(path).resolve(strict=True)
    with closing(sqlite3.connect(resolved.as_uri() + "?mode=ro", uri=True)) as connection:
        connection.execute("PRAGMA query_only=ON")
        connection.execute("BEGIN")
        try:
            yield connection
        finally:
            connection.rollback()


def inspect_cache(path: str | Path) -> CacheInspection:
    """在同一只读事务内报告两张已知行情表的结构与覆盖，不读取全部价格。"""
    tables: dict[str, CacheTable] = {}
    with _read_cache(path) as connection:
        present = {
            row[0]
            for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        for table in _TABLES:
            columns: list[CacheColumn] = [
                {"name": row[1], "type": row[2]}
                for row in connection.execute(f"PRAGMA table_info({table})")
            ]
            names = {column["name"] for column in columns}
            info: CacheTable = {
                "exists": table in present,
                "columns": columns,
                "rows": None,
                "symbols": None,
                "first_date": None,
                "last_date": None,
                "symbol_list": [],
                "missing_columns": sorted(set(_REQUIRED_COLUMNS) - names),
            }
            if info["exists"]:
                info["rows"] = connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
                if "symbol" in names:
                    info["symbol_list"] = [
                        str(row[0])
                        for row in connection.execute(
                            f"SELECT DISTINCT symbol FROM {table} "
                            "WHERE symbol IS NOT NULL ORDER BY symbol"
                        )
                    ]
                    info["symbols"] = len(info["symbol_list"])
                if "date" in names:
                    info["first_date"], info["last_date"] = connection.execute(
                        f"SELECT MIN(date),MAX(date) FROM {table}"
                    ).fetchone()
            tables[table] = info
    return {"database": str(Path(path).resolve()), "tables": tables}


def sample_raw_cache(
    path: str | Path,
    symbols: tuple[str, ...],
    start: date,
    end: date,
    *,
    as_of: date,
    metadata: DatasetSnapshot | None = None,
) -> DatasetSnapshot:
    """读原始行情；补充来源元数据须无行情且与请求范围完全一致。"""
    if not symbols or len(set(symbols)) != len(symbols):
        raise ValueError("必须指定非空、无重复的证券清单")
    if any(not isinstance(symbol, str) or not symbol.strip() for symbol in symbols):
        raise ValueError("证券标识必须是非空字符串")
    if not start <= end <= as_of:
        raise ValueError("数据日期必须满足 start <= end <= as_of")
    symbols = tuple(sorted(symbols))
    if metadata is not None:
        manifest = metadata.manifest
        if metadata.bars:
            raise ValueError("metadata 只能补充来源、日历、状态和事件，不能携带行情")
        if (manifest.symbols, manifest.start, manifest.end, manifest.as_of) != (
            symbols, start, end, as_of
        ):
            raise ValueError("metadata 的证券、日期范围与 as_of 必须精确匹配请求")
        if manifest.indicator_price_basis != "raw_as_of":
            raise ValueError("原始缓存样本只支持 raw_as_of 指标口径")
    rows = []
    with _read_cache(path) as connection:
        names = {
            row[1] for row in connection.execute("PRAGMA table_info(stock_daily_raw)")
        }
        missing = sorted(set(_REQUIRED_COLUMNS) - names)
        if missing:
            raise ValueError(f"stock_daily_raw 缺表或缺少必要列：{', '.join(missing)}")
        # 不依赖 SQLite 的编译期变量上限；所有批次仍处于同一个只读事务。
        for offset in range(0, len(symbols), 900):
            batch = symbols[offset : offset + 900]
            placeholders = ",".join("?" for _ in batch)
            rows.extend(
                connection.execute(
                    "SELECT symbol,date,open,high,low,close,volume FROM stock_daily_raw "
                    f"WHERE symbol IN ({placeholders}) AND date BETWEEN ? AND ?",
                    (*batch, start.isoformat(), end.isoformat()),
                ).fetchall()
            )
    if not rows:
        raise ValueError("指定证券与区间没有原始行情")
    rows.sort(key=lambda row: (row[1], row[0]))
    known_suspensions: set[tuple[str, str]] = set()
    if metadata is not None:
        known_suspensions = {
            (state.symbol, state.effective_date.isoformat())
            for state in metadata.states
            if state.suspended and state.available_on <= state.effective_date
        }
    bars = tuple(
        DailyBar(
            symbol=row[0],
            date=row[1],
            available_on=row[1],
            open=row[2],
            high=row[3],
            low=row[4],
            close=row[5],
            volume=row[6],
            status=(
                "suspended"
                if (row[0], row[1]) in known_suspensions and row[6] in (0, None)
                else "anomalous" if any(value is None for value in row[2:]) else "trading"
            ),
            price_basis="raw",
        )
        for row in rows
    )
    del rows
    digest = sha256(b"stock_daily_raw:symbol,date,open,high,low,close,volume\n")
    for bar in bars:
        digest.update(bar.model_dump_json().encode())
        digest.update(b"\n")
    if metadata is not None:
        digest.update(metadata.model_dump_json().encode())
    symbol_id = sha256(json.dumps(symbols, ensure_ascii=False).encode()).hexdigest()
    manifest = (
        metadata.manifest.model_copy(
            update={
                "source": metadata.manifest.source + "; local stock_daily_raw read-only extraction",
                "source_version": "sha256:" + digest.hexdigest(),
            }
        )
        if metadata is not None
        else DatasetManifest(
            source="local stock_daily_raw; declared raw prices; read-only extraction",
            source_version="sha256:" + digest.hexdigest(),
            universe_id="explicit-cache-symbols:sha256:" + symbol_id,
            symbols=symbols,
            start=start,
            end=end,
            as_of=as_of,
            evidence_kind="observed",
        )
    )
    return DatasetSnapshot(
        manifest=manifest,
        calendar=(
            metadata.calendar if metadata is not None else tuple(sorted({bar.date for bar in bars}))
        ),
        bars=bars,
        states=metadata.states if metadata is not None else (),
        actions=metadata.actions if metadata is not None else (),
    )
