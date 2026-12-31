import io
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict, Field, ValidationError
from ruamel.yaml import YAML, YAMLError

from module.logger import log

from .file_io import atomic_write_text

DEFAULT_TIMESTAMP = 1715990400.0


SEOUL = ZoneInfo("Asia/Seoul")


def current_hard_mirror_cycle(now: datetime | None = None) -> float:
    local = now or datetime.now(SEOUL)
    local = local.astimezone(SEOUL) if local.tzinfo else local.replace(tzinfo=SEOUL)
    reset = local.replace(hour=5, minute=0, second=0, microsecond=0) - timedelta(days=(local.weekday() - 3) % 7)
    if reset > local:
        reset -= timedelta(days=7)
    return reset.timestamp()


class RuntimeState(BaseModel):
    model_config = ConfigDict(frozen=True, allow_inf_nan=False, extra="forbid")
    state_version: int = 1
    announcement: float = DEFAULT_TIMESTAMP
    last_team_id: str | None = None
    hard_mirror_cycle: float | None = None
    hard_mirror_remaining: int = Field(default=3, ge=0, le=3)
    legacy_runs_migrated: bool = False


class RuntimeStateStore:
    def __init__(self, path: Path):
        self.path = path
        self._lock = threading.RLock()
        self._dirty = False
        self.data = RuntimeState()
        if path.exists():
            try:
                self.data = RuntimeState.model_validate(YAML(typ="safe").load(path.read_text(encoding="utf-8")))
            except (YAMLError, ValidationError, UnicodeError) as exc:
                path.rename(path.with_name(f"{path.name}.corrupt-{time.time_ns()}"))
                log.warning(f"运行状态损坏，已改用默认值: {exc}")

    @property
    def last_team_id(self) -> str | None:
        return self.data.last_team_id

    def _remaining(self, cycle: float) -> int:
        state = self.data
        return state.hard_mirror_remaining if state.hard_mirror_cycle == cycle else 3

    def remaining_hard_mirror_chances(self, now: datetime | None = None) -> int:
        return self._remaining(current_hard_mirror_cycle(now))

    def consume_hard_mirror_chance(self, now: datetime | None = None) -> int:
        with self._lock:
            cycle = current_hard_mirror_cycle(now)
            remaining = self._remaining(cycle)
            if remaining:
                remaining -= 1
                self.update(hard_mirror_cycle=cycle, hard_mirror_remaining=remaining)
            return remaining

    def set_hard_mirror_chances(self, value: int, now: datetime | None = None) -> bool:
        if type(value) is not int or not 0 <= value <= 3:
            return False
        with self._lock:
            self.update(hard_mirror_cycle=current_hard_mirror_cycle(now), hard_mirror_remaining=value)
        return True

    def _write(self, state: RuntimeState):
        stream = io.StringIO()
        YAML().dump(state.model_dump(), stream)
        atomic_write_text(self.path, stream.getvalue())
        self._dirty = False

    def adopt_legacy(self, **changes):
        with self._lock:
            state = RuntimeState.model_validate({**self.data.model_dump(), **changes})
            self._write(state)
            self.data = state

    def update(self, **changes):
        with self._lock:
            self.data = RuntimeState.model_validate({**self.data.model_dump(), **changes})
            self._dirty = True
            self.flush()

    def flush(self):
        with self._lock:
            if self._dirty:
                try:
                    self._write(self.data)
                except OSError as exc:
                    log.error(f"保存运行状态失败: {exc}")
