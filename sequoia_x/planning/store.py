"""追加式计划存档；计算幂等，同日修订保留父版本和完整历史。"""

import sqlite3
from datetime import date
from hashlib import sha256
from pathlib import Path

from .models import DailyPlan, FrozenPlan


class PlanStore:
    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with sqlite3.connect(self.path) as connection:
            connection.execute(
                "CREATE TABLE IF NOT EXISTS plans ("
                "sequence INTEGER PRIMARY KEY, plan_id TEXT NOT NULL UNIQUE, "
                "payload TEXT NOT NULL, digest TEXT NOT NULL UNIQUE)"
            )

    @staticmethod
    def _read(connection: sqlite3.Connection) -> list[FrozenPlan]:
        result = []
        previous = ""
        latest: dict[tuple[str, date], FrozenPlan] = {}
        for plan_id, payload, digest in connection.execute(
            "SELECT plan_id, payload, digest FROM plans ORDER BY sequence"
        ):
            if sha256((previous + payload).encode()).hexdigest() != digest:
                raise ValueError("计划存档完整性校验失败：历史已被修改")
            frozen = FrozenPlan.model_validate_json(payload)
            request = frozen.plan.request
            key = (request.study_id, request.signal_date)
            parent = latest.get(key)
            if (
                frozen.plan_id != plan_id
                or frozen.plan.plan_id != plan_id
                or frozen.revision != (parent.revision + 1 if parent else 1)
                or frozen.parent_id != (parent.plan_id if parent else None)
            ):
                raise ValueError("计划内容指纹或修订链不一致")
            result.append(frozen)
            latest[key] = frozen
            previous = digest
        return result

    def freeze(self, plan: DailyPlan) -> FrozenPlan:
        plan = DailyPlan.model_validate_json(plan.model_dump_json())
        with sqlite3.connect(self.path) as connection:
            connection.execute("BEGIN IMMEDIATE")
            history = self._read(connection)
            for existing in history:
                if existing.plan_id == plan.plan_id:
                    return existing
            same_day = [
                existing
                for existing in history
                if existing.plan.request.study_id == plan.request.study_id
                and existing.plan.request.signal_date == plan.request.signal_date
            ]
            parent = same_day[-1] if same_day else None
            frozen = FrozenPlan(
                plan_id=plan.plan_id,
                revision=parent.revision + 1 if parent else 1,
                parent_id=parent.plan_id if parent else None,
                plan=plan,
            )
            payload = frozen.model_dump_json()
            row = connection.execute(
                "SELECT digest FROM plans ORDER BY sequence DESC LIMIT 1"
            ).fetchone()
            previous = row[0] if row else ""
            digest = sha256((previous + payload).encode()).hexdigest()
            connection.execute(
                "INSERT INTO plans (plan_id, payload, digest) VALUES (?, ?, ?)",
                (frozen.plan_id, payload, digest),
            )
            return frozen

    def get(self, plan_id: str) -> FrozenPlan:
        with sqlite3.connect(self.path) as connection:
            for frozen in self._read(connection):
                if frozen.plan_id == plan_id:
                    return frozen
        raise KeyError(f"未知计划：{plan_id}")

    def history(self, study_id: str, signal_date: date) -> tuple[FrozenPlan, ...]:
        with sqlite3.connect(self.path) as connection:
            return tuple(
                frozen
                for frozen in self._read(connection)
                if frozen.plan.request.study_id == study_id
                and frozen.plan.request.signal_date == signal_date
            )
