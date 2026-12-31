import os
import threading
import time
from collections import defaultdict
from pathlib import Path
from typing import Annotated, Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError

from module.logger import log

from .file_io import atomic_write_text


class Record(BaseModel):
    model_config = ConfigDict(strict=True, allow_inf_nan=False, frozen=True)
    id: str = Field(min_length=1)
    team_id: str = Field(min_length=1)
    team_name: str
    hard: bool
    finished_at: float


class Run(Record):
    type: Literal["run"] = "run"
    result: Literal["completed", "defeated"]
    elapsed: float | None
    app_version: str


class LegacyRun(Record):
    type: Literal["legacy"] = "legacy"
    count: int = Field(ge=0)
    avg: float
    avg_last5: float
    avg_last10: float


record_adapter = TypeAdapter(Annotated[Run | LegacyRun, Field(discriminator="type")])


class TeamStatsSummary(BaseModel):
    hard_count: int = 0
    normal_count: int = 0
    average_time_hard: float = 0
    average_time_hard_last5: float = 0
    average_time_hard_last10: float = 0
    average_time_normal: float = 0
    average_time_normal_last5: float = 0
    average_time_normal_last10: float = 0

    @property
    def total_count(self) -> int:
        return self.hard_count + self.normal_count


def recent(times: list[float], n: int, count: int, avg: float) -> float:
    tail = times[-n:]
    weight = min(count, n - len(tail))
    return (sum(tail) + avg * weight) / max(1, len(tail) + weight)


class MirrorRunStore:
    def __init__(self, path: Path):
        self.path = path
        self._lock = threading.RLock()
        self._dirty = False
        self._records: list[Run | LegacyRun] = []
        self._by_team: dict[str, list[Run | LegacyRun]] = defaultdict(list)
        if path.exists():
            with path.open("rb") as file:
                for number, line in enumerate(file, 1):
                    try:
                        self._add(record_adapter.validate_json(line))
                    except ValidationError as exc:
                        log.warning(f"跳过镜牢记录第 {number} 行: {exc}")
                    self._dirty = not line.endswith(b"\n")

    def _add(self, record: Run | LegacyRun):
        self._records.append(record)
        self._by_team[record.team_id].append(record)

    def _rewrite(self, records: list[Run | LegacyRun]):
        atomic_write_text(self.path, "".join(r.model_dump_json() + "\n" for r in records))

    def legacy_records(self) -> list[LegacyRun]:
        with self._lock:
            return [r for r in self._records if isinstance(r, LegacyRun)]

    def append_legacy_runs(self, records: list[LegacyRun]):
        with self._lock:
            existing = {(r.team_id, r.hard) for r in self._records if isinstance(r, LegacyRun)}
            new = [r for r in records if (r.team_id, r.hard) not in existing]
            self._rewrite([*self._records, *new])
            for record in new:
                self._add(record)
            self._dirty = False

    def record_run(
        self,
        *,
        team_id: str,
        team_name: str,
        hard: bool,
        result: Literal["completed", "defeated"],
        elapsed: float | None,
        app_version: str,
    ):
        run = Run(
            id=uuid4().hex,
            team_id=team_id,
            team_name=team_name,
            hard=hard,
            result=result,
            elapsed=elapsed,
            app_version=app_version,
            finished_at=time.time(),
        )
        with self._lock:
            self._add(run)
            if self._dirty:
                self.flush()
                return
            try:
                with self.path.open("a", encoding="utf-8") as file:
                    file.write(run.model_dump_json() + "\n")
                    file.flush()
                    os.fsync(file.fileno())
            except OSError as exc:
                self._dirty = True
                log.error(f"追加镜牢记录失败: {exc}")

    def delete_team_runs(self, team_id: str):
        with self._lock:
            self._by_team.pop(team_id, None)
            self._records = [r for r in self._records if r.team_id != team_id]
            self._dirty = True
            self.flush()

    def flush(self):
        with self._lock:
            if self._dirty:
                try:
                    self._rewrite(self._records)
                    self._dirty = False
                except OSError as exc:
                    log.error(f"保存镜牢记录失败: {exc}")

    def team_stats(self, team_id: str) -> TeamStatsSummary:
        with self._lock:
            records = self._by_team.get(team_id, [])
            stats = TeamStatsSummary()
            for hard, mode in ((True, "hard"), (False, "normal")):
                times = []
                completed = count = 0
                avg = last5 = last10 = 0.0
                for record in records:
                    if record.hard != hard:
                        continue
                    if isinstance(record, LegacyRun):
                        count, avg, last5, last10 = record.count, record.avg, record.avg_last5, record.avg_last10
                    elif record.result == "completed":
                        completed += 1
                        if record.elapsed is not None:
                            times.append(record.elapsed)
                setattr(stats, f"{mode}_count", count + completed)
                setattr(stats, f"average_time_{mode}", (avg * count + sum(times)) / max(1, count + len(times)))
                setattr(stats, f"average_time_{mode}_last5", recent(times, 5, count, last5))
                setattr(stats, f"average_time_{mode}_last10", recent(times, 10, count, last10))
            return stats
