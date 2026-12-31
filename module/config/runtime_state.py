"""任务运行时自动维护、需要跨重启保留的数据（``runtime_state.yaml``）。

不和用户设置一起放在 ``config.yaml``：主桌面与桌面分身两个进程都会在跑任务时改统计与队列，
若和用户设置混在一份文件里整份写回，后写的进程会用自己内存里的旧值覆盖另一个进程刚写的统计或设置。

每次写入都是一个短事务：拿 ``file_lock`` → 从磁盘读最新内容 → 只应用本次改动
→ 校验 → 原子替换写回。内存里不存在“未保存的改动”，读取时若发现文件被别的进程改过
就直接重新加载，所以两个进程不会互相冲掉对方的统计。
"""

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

from .file_io import atomic_write_text, file_lock, file_signature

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
        """返回记入一局完整计时镜牢后的新统计，不修改自身。"""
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
    """runtime_state.yaml 的内容。字段默认值即首次启动、尚无任何记录时的状态。"""

    model_config = ConfigDict(validate_assignment=True)

    state_version: int = 1
    """状态文件格式版本，供以后迁移使用"""

    announcement: float = DEFAULT_TIMESTAMP
    """已读公告的时间戳"""

    last_auto_change: float = DEFAULT_TIMESTAMP
    """上次自动切换困难镜牢的时间戳"""

    hard_mirror_chance: int = 0
    """本周困难镜牢剩余次数"""

    teams_active_queue: list[int] = Field(default_factory=list)
    """镜牢启用队伍的执行队列：队首是下一局要用的队伍，每完成一局轮转到队尾"""

    team_stats: dict[str, TeamMirrorStats] = Field(default_factory=dict)
    """按队伍编号（字符串）记录的镜牢统计"""


# 通过 Config 兼容门面（cfg.get_value / cfg.set_value / cfg.<key>）可直接读写的状态键
FACADE_KEYS: frozenset[str] = frozenset(
    {"announcement", "last_auto_change", "hard_mirror_chance", "teams_active_queue"}
)

# 旧版 config.yaml 中由 teams_active_queue 派生、现已不再保存的字段
LEGACY_QUEUE_FIELDS: tuple[str, ...] = ("teams_be_select", "teams_order", "teams_be_select_num")


class RuntimeStateStore:
    """runtime_state.yaml 的读写入口。线程安全，多进程共享同一文件时也不会互相覆盖。

    满足 ``ValueStore`` 协议（get_value / set_value），界面可以直接绑定。
    """

    def __init__(self, path: str | Path):
        self.path = Path(path)
        self._lock = threading.RLock()
        self._yaml = YAML()
        self._state = RuntimeState()
        self._signature: tuple[int, int] | None = None
        with self._lock:
            self._refresh(force=True)

    @property
    def exists(self) -> bool:
        return self.path.exists()

    # ---- 读 ----

    def get_value(self, key: str, default: Any = None) -> Any:
        with self._lock:
            self._refresh()
            value = getattr(self._state, key, default)
            # 返回拷贝，杜绝调用方原地修改列表、绕过写盘
            return copy.deepcopy(value) if isinstance(value, (list, dict, BaseModel)) else value

    def team_stats(self, team_num: int) -> TeamMirrorStats:
        with self._lock:
            self._refresh()
            stats = self._state.team_stats.get(str(team_num))
            return stats.model_copy(deep=True) if stats is not None else TeamMirrorStats()

    # ---- 写 ----

    def update(self, mutate: Callable[[RuntimeState], None]) -> RuntimeState:
        """在跨进程锁内基于磁盘最新内容执行 mutate 并原子写回，返回写入后的状态拷贝。

        mutate 会拿到一份可修改的 RuntimeState（已开启赋值校验）。内容没有变化时不写盘。
        """
        with self._lock, file_lock(self.path):
            return self._apply(mutate)

    def set_value(self, key: str, value: Any) -> bool:
        """写入单个顶层字段；字段不存在或校验失败时记日志并返回 False，不改动存储。"""
        if key not in RuntimeState.model_fields or key == "state_version":
            log.error(f"运行时状态没有字段 {key!r}")
            return False
        try:
            self.update(lambda state: setattr(state, key, copy.deepcopy(value)))
        except ValidationError as e:
            log.warning(f"拒绝写入运行时状态 {key!r}={value!r}: {e.errors(include_url=False)}")
            return False
        log.debug(f"{key} change to: {value}", stacklevel=2)
        return True

    def record_mirror_run(self, team_num: int, elapsed: float, hard: bool) -> TeamMirrorStats:
        """记入一局完整计时的镜牢，立即落盘，返回该队伍的新统计。"""
        key = str(team_num)

        def mutate(state: RuntimeState) -> None:
            state.team_stats[key] = state.team_stats.get(key, TeamMirrorStats()).with_run(elapsed, hard)

        return self.update(mutate).team_stats[key]

    def reset_team_stats(self, team_num: int) -> None:
        def mutate(state: RuntimeState) -> None:
            state.team_stats.pop(str(team_num), None)

        self.update(mutate)

    def adopt_legacy(self, legacy: Mapping[str, Any]) -> None:
        """把旧 config.yaml 里拆出来的运行时字段写入状态文件。

        只在状态文件还不存在时写入：迁移先写状态文件、再把这些键从 config.yaml 删掉，
        中途崩溃重启后状态文件已存在，旧值不会再次覆盖新记录。
        """
        values = _valid_fields(legacy)
        with self._lock, file_lock(self.path):
            # 必须在锁内判断：另一进程可能在本进程等锁期间已完成迁移并继续写入
            if self.exists:
                return
            self._apply(lambda state: _assign(state, values))
        log.info(f"已将旧配置中的运行时状态迁移到 {self.path.name}: {sorted(values)}")

    # ---- 内部 ----

    def _apply(self, mutate: Callable[[RuntimeState], None]) -> RuntimeState:
        """update 的主体；调用方须持有 self._lock 与 file_lock(self.path)。"""
        self._refresh(force=True)
        draft = self._state.model_copy(deep=True)
        mutate(draft)
        # 重新整体校验一次：mutate 可能原地修改了列表或字典，赋值校验覆盖不到
        draft = RuntimeState.model_validate(draft.model_dump())
        if draft != self._state:
            self._write(draft)
        self._state = draft
        return draft.model_copy(deep=True)

    def _refresh(self, force: bool = False) -> None:
        """文件被（其他进程）改过时重新加载；调用方须持有 self._lock。"""
        signature = file_signature(self.path)
        if not force and signature == self._signature:
            return
        self._signature = signature
        if signature is None:
            self._state = RuntimeState()
            return
        try:
            with open(self.path, "r", encoding="utf-8") as file:
                data = self._yaml.load(file) or {}
            self._state = RuntimeState.model_validate(data)
        except PermissionError:
            # Windows 上别的进程正在原子替换该文件，下次读取再刷新
            self._signature = None
        except (YAMLError, ValidationError, TypeError, ValueError) as e:
            self._quarantine(e)

    def _quarantine(self, error: Exception) -> None:
        corrupt = self.path.with_name(f"{self.path.name}.corrupt-{time.strftime('%Y%m%d_%H%M%S')}")
        log.error(f"运行时状态文件 {self.path} 无法解析，已改名为 {corrupt.name} 并使用默认状态: {error}")
        try:
            self.path.replace(corrupt)
        except OSError as e:
            log.error(f"改名损坏的运行时状态文件失败: {e}")
        self._state = RuntimeState()
        self._signature = file_signature(self.path)

    def _write(self, state: RuntimeState) -> None:
        buffer = io.StringIO()
        buffer.write(STATE_FILE_HEADER)
        self._yaml.dump(state.model_dump(), buffer)
        atomic_write_text(self.path, buffer.getvalue())
        self._signature = file_signature(self.path)


def _valid_fields(values: Mapping[str, Any]) -> dict[str, Any]:
    """逐个字段校验，丢弃（并记录）无法通过校验的旧值，其余照常迁移。"""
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


def _assign(state: RuntimeState, values: Mapping[str, Any]) -> None:
    for key, value in values.items():
        setattr(state, key, value)


def pop_legacy_runtime_state(loaded_config: dict[str, Any]) -> dict[str, Any]:
    """从旧版 config.yaml 的内容中取出（并删除）属于运行时状态的字段。

    返回值可直接交给 ``RuntimeStateStore.adopt_legacy``。``teams_active_queue`` 缺失时
    按更早版本的 ``teams_order`` / ``teams_be_select`` 推导队列顺序。
    """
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
    """取出执行队列及旧版的队列派生字段；没有 teams_active_queue 时按更早版本的开关推导"""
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
    """从每个队伍的设置中取出（并删除）镜牢统计字段"""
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
    """从更早版本的 teams_order（每队的序号）与 teams_be_select（每队是否启用）推导执行队列。"""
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
