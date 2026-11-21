"""SQLite 事务与追加账本。任何写入都先读取并校验既存事件。"""

import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from hashlib import sha256
from pathlib import Path

from pydantic import TypeAdapter

from .models import PaperEvent

EVENT = TypeAdapter[PaperEvent](PaperEvent)


class PaperJournal:
    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(self.connect()) as connection, connection:
            connection.execute(
                "CREATE TABLE IF NOT EXISTS paper_events ("
                "sequence INTEGER PRIMARY KEY, payload TEXT NOT NULL, digest TEXT NOT NULL UNIQUE)"
            )

    def connect(self) -> sqlite3.Connection:
        return sqlite3.connect(self.path, timeout=30)

    @staticmethod
    def read(connection: sqlite3.Connection) -> tuple[PaperEvent, ...]:
        previous = ""
        result = []
        for payload, digest in connection.execute(
            "SELECT payload, digest FROM paper_events ORDER BY sequence"
        ):
            if sha256((previous + payload).encode()).hexdigest() != digest:
                raise ValueError("纸面账本完整性校验失败：历史已被修改")
            result.append(EVENT.validate_json(payload))
            previous = digest
        return tuple(result)

    @contextmanager
    def write(self) -> Iterator[tuple[sqlite3.Connection, tuple[PaperEvent, ...]]]:
        with closing(self.connect()) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            yield connection, self.read(connection)

    @staticmethod
    def append(connection: sqlite3.Connection, event: PaperEvent) -> None:
        payload = event.model_dump_json()
        row = connection.execute(
            "SELECT payload, digest FROM paper_events ORDER BY sequence DESC LIMIT 1"
        ).fetchone()
        if row and event.recorded_at < EVENT.validate_json(row[0]).recorded_at:
            raise ValueError("纸面账本的实际时钟发生倒退")
        previous = row[1] if row else ""
        digest = sha256((previous + payload).encode()).hexdigest()
        connection.execute(
            "INSERT INTO paper_events (payload, digest) VALUES (?, ?)", (payload, digest)
        )

    def history(self) -> tuple[PaperEvent, ...]:
        with closing(self.connect()) as connection:
            return self.read(connection)
