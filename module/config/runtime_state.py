from __future__ import annotations

import copy
import io
import threading
import time
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, ValidationError
from ruamel.yaml import YAML, YAMLError

from module.logger import log

from .file_io import atomic_write_text

# 旧版 example.yaml 里公告与自动困牢时间戳的初始值；业务代码把它当作“从未记录过”的哨兵值
DEFAULT_TIMESTAMP = 1715990400.0

STATE_FILE_HEADER = "# AALC 运行时状态：由程序自动维护（镜牢统计、困牢剩余次数、队伍轮转等），请勿手动编辑\n"


class TeamMirrorStats(BaseModel):
    """单支队伍的镜牢统计。三个用时依次是：总平均、最近 5 局平均、最近 10 局平均（秒）。"""

    model_config = ConfigDict(validate_assignment=True)

    total_mirror_time_hard: list[float] = Field(default_factory=lambda: [0.0, 0.0, 0.0])
    mirror_hard_count: int = 0
    total_mirror_time_normal: list[float] = Field(default_factory=lambda: [0.0, 0.0, 0.0])
    mirror_normal_count: int = 0

    def with_run(self, elapsed: float, hard: bool) -> TeamMirrorStats:
        if hard:
            times, count = self.total_mirror_time_hard, self.mirror_hard_count
        else:
            times, count = self.total_mirror_time_normal, self.mirror_normal_count
        new_times = _running_averages(times, elapsed, count)
        if hard:
            return self.model_copy(update={"total_mirror_time_hard": new_times, "mirror_hard_count": count + 1})
        return self.model_copy(update={"total_mirror_time_normal": new_times, "mirror_normal_count": count + 1})


def _running_averages(times: list[float], elapsed: float, count: int) -> list[float]:
    # 只保存三个平均值而不保存每局用时，最近 5/10 局按“旧平均 × 窗口内局数”近似回推
    total_avr = times[0] if len(times) > 0 else 0.0
    last_five = times[1] if len(times) > 1 else 0.0
    last_ten = times[2] if len(times) > 2 else 0.0
    return [
        (total_avr * count + elapsed) / (count + 1),
        (last_five * min(count, 4) + elapsed) / min(count + 1, 5),
        (last_ten * min(count, 9) + elapsed) / min(count + 1, 10),
    ]


TEAM_STATS_FIELDS: tuple[str, ...] = tuple(TeamMirrorStats.model_fields)


class RuntimeState(BaseModel):
    model_config = ConfigDict(validate_assignment=True)

    state_version: int = 1

    announcement: float = DEFAULT_TIMESTAMP
    """已读公告的时间戳"""

    last_auto_change: float = DEFAULT_TIMESTAMP
    """上次自动切换困难镜牢的时间戳"""

    hard_mirror_chance: int = 0

    teams_active_queue: list[int] = Field(default_factory=list)
    """镜牢启用队伍的执行队列：队首是下一局要用的队伍，每完成一局轮转到队尾"""

    team_stats: dict[str, TeamMirrorStats] = Field(default_factory=dict)


# 通过 Config 兼容门面（cfg.get_value / cfg.set_value / cfg.<key>）可直接读写的状态键
FACADE_KEYS: frozenset[str] = frozenset(
    {"announcement", "last_auto_change", "hard_mirror_chance", "teams_active_queue"}
)

# 旧版 config.yaml 中由 teams_active_queue 派生、现已不再保存的字段
LEGACY_QUEUE_FIELDS: tuple[str, ...] = ("teams_be_select", "teams_order", "teams_be_select_num")


class RuntimeStateStore:
    def __init__(self, path: str | Path):
        self.path = Path(path)
        self._lock = threading.RLock()
        self._yaml = YAML()
        self._state = self._load()
        self._dirty = False

    @property
    def exists(self) -> bool:
        return self.path.exists()

    def get_value(self, key: str, default: Any = None) -> Any:
        with self._lock:
            return copy.deepcopy(getattr(self._state, key, default))

    def team_stats(self, team_num: int) -> TeamMirrorStats:
        with self._lock:
            stats = self._state.team_stats.get(str(team_num))
            return stats.model_copy(deep=True) if stats is not None else TeamMirrorStats()

    def update(self, mutate: Callable[[RuntimeState], None]) -> RuntimeState:
        with self._lock:
            draft = self._state.model_copy(deep=True)
            mutate(draft)
            # 赋值校验覆盖不到列表和字典的原地修改。
            validated = RuntimeState.model_validate(draft.model_dump())
            if validated == self._state and not self._dirty:
                return self._state.model_copy(deep=True)
            self._state = validated
            self._dirty = True
            self._persist()
            return self._state.model_copy(deep=True)

    def flush(self) -> None:
        with self._lock:
            if self._dirty:
                self._persist()

    def _persist(self) -> None:
        try:
            self._write_to_disk(self._state)
        except OSError as e:
            log.error(f"运行时状态保存失败: {e}")
        else:
            self._dirty = False

    def set_value(self, key: str, value: Any) -> bool:
        if key not in RuntimeState.model_fields or key == "state_version":
            log.error(f"不可写入运行时字段 {key!r}")
            return False
        try:
            self.update(lambda state: setattr(state, key, copy.deepcopy(value)))
        except ValidationError as e:
            log.warning(f"拒绝写入运行时状态 {key!r}: {e.errors(include_url=False, include_input=False)}")
            return False
        log.debug(f"{key} change to: {value}", stacklevel=2)
        return True

    def record_mirror_run(self, team_num: int, elapsed: float, hard: bool) -> TeamMirrorStats:
        key = str(team_num)

        def mutate(state: RuntimeState) -> None:
            state.team_stats[key] = state.team_stats.get(key, TeamMirrorStats()).with_run(elapsed, hard)

        return self.update(mutate).team_stats[key]

    def reset_team_stats(self, team_num: int) -> None:
        def mutate(state: RuntimeState) -> None:
            state.team_stats.pop(str(team_num), None)

        self.update(mutate)

    def adopt_legacy(self, legacy: Mapping[str, Any]) -> None:
        with self._lock:
            # 迁移中断后 config.yaml 可能还留有旧值，不能覆盖已写入的新记录。
            if self.exists:
                if legacy:
                    log.warning(f"{self.path.name} 已存在，跳过旧配置中的运行时字段")
                return
            values = _valid_fields(legacy)
            if values:
                state = RuntimeState(**values)
                # 迁移失败必须中止配置回写，否则旧记录会被删除。
                self._write_to_disk(state)
                self._state = state
                self._dirty = False
                log.info(f"已将旧配置中的运行时状态迁移到 {self.path.name}: {sorted(values)}")

    def _load(self) -> RuntimeState:
        try:
            with self.path.open(encoding="utf-8") as file:
                data = self._yaml.load(file)
            return RuntimeState.model_validate(data)
        except FileNotFoundError:
            return RuntimeState()
        except (YAMLError, ValidationError, TypeError, ValueError) as e:
            self._quarantine(e)
            return RuntimeState()

    def _quarantine(self, error: Exception) -> None:
        corrupt = self.path.with_name(f"{self.path.name}.corrupt-{time.strftime('%Y%m%d_%H%M%S')}")
        try:
            self.path.replace(corrupt)
        except OSError as e:
            log.error(f"改名损坏的运行时状态文件失败: {e}")
        else:
            log.error(f"运行时状态文件 {self.path} 无法解析，已改名为 {corrupt.name} 并使用默认状态: {error}")

    def _write_to_disk(self, state: RuntimeState) -> None:
        buffer = io.StringIO()
        buffer.write(STATE_FILE_HEADER)
        self._yaml.dump(state.model_dump(), buffer)
        atomic_write_text(self.path, buffer.getvalue())


def _valid_fields(values: Mapping[str, Any]) -> dict[str, Any]:
    valid: dict[str, Any] = {}
    probe = RuntimeState()
    for key, value in values.items():
        try:
            setattr(probe, key, value)
        except (ValidationError, ValueError) as e:
            log.warning(f"旧配置中的运行时字段 {key!r} 无效，已忽略: {e}")
            continue
        valid[key] = getattr(probe, key)
    return valid


def pop_legacy_runtime_state(loaded_config: dict[str, Any]) -> dict[str, Any]:
    legacy: dict[str, Any] = {}
    for key in ("announcement", "last_auto_change", "hard_mirror_chance"):
        if key in loaded_config:
            legacy[key] = loaded_config.pop(key)

    teams = loaded_config.get("teams") or {}
    queue = _pop_legacy_queue(loaded_config, teams)
    if queue is not None:
        legacy["teams_active_queue"] = queue
    team_stats = _pop_team_stats(teams)
    if team_stats:
        legacy["team_stats"] = team_stats
    return legacy


def _pop_legacy_queue(loaded_config: dict[str, Any], teams: Mapping[str, Any]) -> list[int] | None:
    teams_order = loaded_config.pop("teams_order", None) or []
    teams_be_select = loaded_config.pop("teams_be_select", None) or []
    loaded_config.pop("teams_be_select_num", None)
    queue = loaded_config.pop("teams_active_queue", None)
    if queue is not None:
        return list(queue)
    if teams_order or teams_be_select:
        return legacy_queue_from_flags(_team_numbers(teams), teams_order, teams_be_select)
    return None


def _pop_team_stats(teams: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    team_stats: dict[str, dict[str, Any]] = {}
    for team_key, settings in teams.items():
        if not isinstance(settings, dict):
            continue
        stats = {field: settings.pop(field) for field in TEAM_STATS_FIELDS if field in settings}
        if stats:
            team_stats[str(team_key)] = stats
    return team_stats


def _team_numbers(teams: Mapping[str, Any]) -> list[int]:
    numbers = []
    for key in teams:
        try:
            number = int(key)
        except (TypeError, ValueError):
            continue
        if number > 0:
            numbers.append(number)
    return sorted(numbers)


def legacy_queue_from_flags(team_numbers: list[int], teams_order: list[Any], teams_be_select: list[Any]) -> list[int]:
    order_pairs: list[tuple[int, int]] = []
    used_orders: set[int] = set()
    for team_num in team_numbers:
        index = team_num - 1
        if index >= len(teams_order):
            continue
        order = teams_order[index]
        if not isinstance(order, int) or order <= 0 or order in used_orders:
            continue
        order_pairs.append((order, team_num))
        used_orders.add(order)

    queue = [team_num for _, team_num in sorted(order_pairs)]
    for team_num in team_numbers:
        index = team_num - 1
        if index < len(teams_be_select) and teams_be_select[index] is True and team_num not in queue:
            queue.append(team_num)
    return queue
