"""SQLite 事务与追加账本。任何写入都先读取并校验既存事件。"""

import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from hashlib import sha256
from pathlib import Path

from pydantic import TypeAdapter

from .models import PaperEvent

EVENT = TypeAdapter[PaperEvent](PaperEvent)
SCHEMA_VERSION = 1
INTEGRITY_ERROR = "纸面账本完整性校验失败：历史已被修改"


class PaperJournal:
    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(self.connect()) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            tables = {
                name
                for (name,) in connection.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table' "
                    "AND name NOT GLOB 'sqlite_*'"
                )
            }
            paper_tables = {"paper_events", "paper_head"}
            if tables - paper_tables:
                raise ValueError("纸面账本不能使用包含其他业务表的数据库")

            (version,) = connection.execute("PRAGMA user_version").fetchone()
            if version == SCHEMA_VERSION:
                if tables != paper_tables:
                    raise ValueError(INTEGRITY_ERROR)
                self._read_head(connection)
                return
            if version != 0 or "paper_head" in tables:
                raise ValueError(INTEGRITY_ERROR)

            if "paper_events" in tables:
                events, digest = self._read_events(connection)
            else:
                connection.execute(
                    "CREATE TABLE paper_events (sequence INTEGER PRIMARY KEY, "
                    "payload TEXT NOT NULL, digest TEXT NOT NULL UNIQUE)"
                )
                events, digest = (), ""

            connection.execute(
                "CREATE TABLE paper_head (singleton INTEGER PRIMARY KEY CHECK (singleton = 1), "
                "sequence INTEGER NOT NULL CHECK (sequence >= 0), digest TEXT NOT NULL)"
            )
            connection.execute(
                "INSERT INTO paper_head (singleton, sequence, digest) VALUES (1, ?, ?)",
                (len(events), digest),
            )
            connection.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")

    def connect(self) -> sqlite3.Connection:
        return sqlite3.connect(self.path, timeout=30)

    @staticmethod
    def _read_events(connection: sqlite3.Connection) -> tuple[tuple[PaperEvent, ...], str]:
        previous = ""
        result = []
        for sequence, payload, digest in connection.execute(
            "SELECT sequence, payload, digest FROM paper_events ORDER BY sequence"
        ):
            if (
                sequence != len(result) + 1
                or not isinstance(payload, str)
                or sha256((previous + payload).encode()).hexdigest() != digest
            ):
                raise ValueError(INTEGRITY_ERROR)
            result.append(EVENT.validate_json(payload))
            previous = digest
        return tuple(result), previous

    @staticmethod
    def _read_head(connection: sqlite3.Connection) -> tuple[int, str]:
        row = connection.execute(
            "SELECT sequence, digest FROM paper_head WHERE singleton = 1"
        ).fetchone()
        if row is None:
            raise ValueError(INTEGRITY_ERROR)
        sequence, digest = row
        return sequence, digest

    @classmethod
    def read(cls, connection: sqlite3.Connection) -> tuple[PaperEvent, ...]:
        events, digest = cls._read_events(connection)
        if cls._read_head(connection) != (len(events), digest):
            raise ValueError(INTEGRITY_ERROR)
        return events

    @contextmanager
    def write(self) -> Iterator[tuple[sqlite3.Connection, tuple[PaperEvent, ...]]]:
        with closing(self.connect()) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            yield connection, self.read(connection)

    @staticmethod
    def append(connection: sqlite3.Connection, event: PaperEvent) -> None:
        payload = event.model_dump_json()
        row = connection.execute(
            "SELECT sequence, payload, digest FROM paper_events ORDER BY sequence DESC LIMIT 1"
        ).fetchone()
        sequence, previous = 1, ""
        if row is not None:
            last_sequence, last_payload, previous = row
            if event.recorded_at < EVENT.validate_json(last_payload).recorded_at:
                raise ValueError("纸面账本的实际时钟发生倒退")
            sequence = last_sequence + 1
        digest = sha256((previous + payload).encode()).hexdigest()
        connection.execute(
            "INSERT INTO paper_events (sequence, payload, digest) VALUES (?, ?, ?)",
            (sequence, payload, digest),
        )
        connection.execute(
            "UPDATE paper_head SET sequence = ?, digest = ? WHERE singleton = 1",
            (sequence, digest),
        )

    def history(self) -> tuple[PaperEvent, ...]:
        with closing(self.connect()) as connection, connection:
            connection.execute("BEGIN")
            return self.read(connection)
