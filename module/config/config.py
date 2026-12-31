import atexit
import copy
import io
import sys
import threading
import time
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Literal, Optional
from uuid import uuid4

from pydantic import BaseModel, TypeAdapter, ValidationError
from ruamel.yaml import YAML, YAMLError

from module.after_completion_types import (
    LEGACY_AFTER_COMPLETION_TO_CONFIG,
    POWER_ACTION_NONE,
    serialize_after_actions,
    serialize_power_action,
)
from module.logger import log
from utils.singletonmeta import SingletonMeta

from .config_typing import ConfigModel, TeamSetting
from .file_io import atomic_write_text
from .mirror_runs import LegacyRun, MirrorRunStore
from .runtime_state import SEOUL, RuntimeStateStore, current_hard_mirror_cycle

# 三态开关：0/False 关，1 仅本次运行 AALC 期间有效，2 永久。
# config.yaml 里只会出现 0 与 2；“仅本次”的 1 只存在于会话覆盖中，重启即失效。
TEMPORARY_FLAG_KEYS = ("hard_mirror", "no_weekly_bonuses")
FLAG_THIS_SESSION = 1
FLAG_PERMANENT = 2


class Config(metaclass=SingletonMeta):
    def __init__(self, version_path, example_path, config_path, backup_path: str = "config_backup"):
        self.yaml = YAML()
        self._condition = threading.Condition()
        self._write_lock = threading.Lock()
        self._save_at: float | None = None
        self._dirty = False

        # 加载版本信息
        self.version = self._load_version(version_path)
        # 延迟写盘或退出时，工作目录可能已改变。
        self.config_path = Path(config_path).absolute()
        self.example_path = Path(example_path).absolute()
        self.backup_path = Path(backup_path).absolute()
        self.mirror_runs = MirrorRunStore(self.config_path.with_name("mirror_runs.jsonl"))
        self.state = RuntimeStateStore(self.config_path.with_name("runtime_state.yaml"))
        # 整体替换而不原地修改，读取方因此无需加锁
        self._session_overrides: dict[str, Any] = {}

        # 默认值全部来自 example.yaml（单一来源）；ConfigModel 只负责类型与校验，不再硬编码默认值
        self._defaults: dict = self._load_default_config()
        self.config = ConfigModel(**self._defaults)

        # 加载实际配置，此方法会根据实际配置覆盖默认配置
        self._load_config()
        log.debug(f"配置文件已加载，版本号：{self.version}, 配置版本: {self.get_value('config_version', '未知')}")
        threading.Thread(target=self._writer_loop, name="ConfigWriter", daemon=True).start()
        atexit.register(self.flush)

    def _old_version_cfg_upgrade(self, saved_version: int, loaded_config: dict) -> None:
        """旧版本配置升级处理

        本身不进行保存文件操作
        """
        log.info("检测到旧版本配置文件，正在进行升级...")

        # 镜牢历史数据格式转换
        if saved_version < 1768403022:
            team_num = 20

            def _calculate_time_history(time_list: list[float], count: int) -> list[float]:
                """从每局都记录转换为只记录三种平均值"""
                if count == 0:
                    return [0.0, 0.0, 0.0]
                if len(time_list) == 3 and count != 3:
                    return time_list  # 已经是新格式，直接返回
                elif len(time_list) == 3 and count == 3:
                    # 判断是否是巧合
                    if time_list[0] == time_list[1] == time_list[2]:
                        return time_list
                total_avr = 0
                five_avr = 0
                ten_avr = 0
                for index in range(-1, -len(time_list) - 1, -1):
                    total_avr += time_list[index]
                    if index >= -5:
                        five_avr += time_list[index]
                    if index >= -10:
                        ten_avr += time_list[index]
                total_avr /= count
                five_avr /= min(5, count)
                ten_avr /= min(10, count)
                new_time_list = [total_avr, five_avr, ten_avr]

                return new_time_list

            try:
                if team_num > 0:
                    for i in range(1, team_num + 1):
                        history_key = f"team{i}_history"
                        history = loaded_config.get(history_key, {})
                        if not history:
                            continue
                        hard_time = history.get("total_mirror_time_hard", [])
                        hard_count = history.get("mirror_hard_count", 0)
                        normal_time = history.get("total_mirror_time_normal", [])
                        normal_count = history.get("mirror_normal_count", 0)

                        hard_time = _calculate_time_history(hard_time, hard_count)
                        normal_time = _calculate_time_history(normal_time, normal_count)
                        history["total_mirror_time_hard"] = hard_time
                        history["mirror_hard_count"] = hard_count
                        history["total_mirror_time_normal"] = normal_time
                        history["mirror_normal_count"] = normal_count
                        loaded_config[history_key] = history
            except Exception as e:
                log.error(f"镜牢历史数据格式转换失败，错误信息：{e}")

        # 旧配置类型转换
        if saved_version < 1771413380:
            if self.get_value("set_win_position", True) is True:
                loaded_config["set_win_position"] = "free"
        if saved_version < 1771965838:
            if self.get_value("background_click", True) is True:
                loaded_config["win_input_type"] = "background"
            else:
                loaded_config["win_input_type"] = "foreground"
        if saved_version < 1772205660:
            # 迁移旧版结束后动作配置，按字段独立迁移，避免覆盖用户已设置的新字段
            # 映射表统一由 module.after_completion_types 维护；config 层只负责迁移与落盘。
            legacy_value = int(self.get_value("after_completion", 0) or 0)
            legacy_actions, legacy_power = LEGACY_AFTER_COMPLETION_TO_CONFIG.get(legacy_value, ((), POWER_ACTION_NONE))
            migrated = False

            # 仅在 actions 字段缺失或类型错误时补写
            current_actions = self.get_value("after_completion_actions")
            if not isinstance(current_actions, list):
                # 配置文件保持字符串协议，不直接持久化内部 Enum。
                loaded_config["after_completion_actions"] = serialize_after_actions(legacy_actions)
                migrated = True

            # 仅在 power_action 字段缺失或类型错误时补写（与 actions 独立判断）
            current_power = self.get_value("after_completion_power_action")
            if not isinstance(current_power, str):
                loaded_config["after_completion_power_action"] = serialize_power_action(legacy_power)
                migrated = True

            if migrated:
                log.info(f"已将旧版结束后操作配置迁移为组合动作（legacy={legacy_value}）")
        if saved_version < 1775826004:
            teams: dict[str, dict] = {}
            for i in range(1, 21):
                settings: dict | None = loaded_config.get(f"team{i}_setting", None)
                if settings is None:
                    continue
                remark_name: str | None = loaded_config.get(f"team{i}_remark_name", None)
                history: dict = loaded_config.get(f"team{i}_history", {}) or {}

                settings.update(history)
                settings["remark_name"] = remark_name
                teams[f"{i}"] = settings
            loaded_config["teams"] = teams
        if saved_version < 1778889600:
            teams = loaded_config.get("teams", {}) or {}
            for team_key, settings in teams.items():
                if settings.get("choose_opening_bonus", False):
                    opening_bonus: list[int] = settings.get("opening_bonus")
                    opening_bonus_level: list[int] = settings.get("opening_bonus_level")
                    if opening_bonus_level is None:
                        opening_bonus_level = [0] * len(opening_bonus)
                    settings["opening_bonus"] = [
                        bonus * (level + 1) for bonus, level in zip(opening_bonus, opening_bonus_level)
                    ]
                else:
                    settings["opening_bonus"] = TeamSetting().opening_bonus.copy()

                teams[team_key] = settings
            loaded_config["teams"] = teams
        if saved_version < 1779444115:
            current_config_path = Path("config.yaml")
            suffixes = [".yaml.bak", ".yaml.backup", ".yaml.old"]
            for suffix in suffixes:
                file = current_config_path.with_suffix(suffix)
                if file.exists():
                    try:
                        file.unlink()
                    except Exception as e:
                        log.error(f"删除旧备份文件 {file} 失败: {e}")

        if saved_version < 1794153600:
            prize_mode = TypeAdapter(int).validate_python(loaded_config.pop("set_get_prize", 0))
            loaded_config.setdefault("claim_mail_rewards", prize_mode != 1)
            loaded_config.setdefault("claim_mission_rewards", prize_mode in (0, 1))
            loaded_config.setdefault("claim_battle_pass_rewards", False)

        log.info("配置升级完成")

    def _load_version(self, version_path: str) -> str:
        """加载版本信息"""
        try:
            with open(version_path, "r", encoding="utf-8") as file:
                return file.read().strip()
        except FileNotFoundError:
            sys.exit("版本文件未找到")

    def _load_default_config(self, example_path: str | Path | None = None) -> dict:
        """加载默认配置信息"""
        if example_path is None:
            example_path = self.example_path
        else:
            self.example_path = Path(example_path)
        try:
            with open(example_path, "r", encoding="utf-8") as file:
                return self.yaml.load(file) or {}
        except FileNotFoundError:
            sys.exit("默认配置文件未找到")

    def _extract_history(self, teams: dict[str, Any]) -> list[LegacyRun]:
        records = []
        seen = set()
        previous = self.mirror_runs.legacy_records()
        for number, settings in teams.items():
            if not isinstance(settings, dict):
                raise TypeError("队伍设置格式错误")
            team_id = settings.get("id")
            name = settings.get("remark_name") or f"编队{number}"
            if team_id is None or isinstance(team_id, str) and not team_id.strip() or team_id in seen:
                team_id = uuid4().hex
                # 历史已落盘但配置替换失败时，重试须沿用同一队伍 id。
                for record in previous:
                    mode = "hard" if record.hard else "normal"
                    if (
                        record.team_id not in seen
                        and record.team_name == name
                        and settings.get(f"mirror_{mode}_count") == record.count
                    ):
                        team_id = record.team_id
                        break
            seen.add(team_id)
            settings["id"] = team_id
            for mode in ("hard", "normal"):
                count = TypeAdapter(int).validate_python(settings.pop(f"mirror_{mode}_count", 0))
                times = TypeAdapter(list[float]).validate_python(settings.pop(f"total_mirror_time_{mode}", []))
                if count:
                    avg, last5, last10 = (times + [0.0] * 3)[:3]
                    records.append(
                        LegacyRun(
                            id=uuid4().hex,
                            team_id=team_id,
                            team_name=name,
                            hard=mode == "hard",
                            count=count,
                            avg=avg,
                            avg_last5=last5,
                            avg_last10=last10,
                            finished_at=time.time(),
                        )
                    )
        return records

    def _install_config(self, loaded_config: dict[str, Any]) -> None:
        if not isinstance(loaded_config, dict):
            raise TypeError("配置格式错误")
        saved_version = TypeAdapter(int).validate_python(loaded_config.get("config_version", 0), strict=True)
        if saved_version < self._defaults["config_version"]:
            loaded_config["config_version"] = self._defaults["config_version"]
            self._old_version_cfg_upgrade(saved_version, loaded_config)
        teams = loaded_config.setdefault("teams", copy.deepcopy(self._defaults["teams"]))
        if not isinstance(teams, dict):
            raise TypeError("队伍列表格式错误")
        legacy = self._extract_history(teams)
        self._migrate_selection(loaded_config, teams)
        cursors: dict[str, Any] = {}
        if "announcement" in loaded_config:
            cursors["announcement"] = TypeAdapter(float).validate_python(loaded_config.pop("announcement"))
        last_change = loaded_config.pop("last_auto_change", None)
        chances = loaded_config.pop("hard_mirror_chance", None)
        # 旧版自动困牢会临时开启手动开关，升级后由剩余次数决定难度。
        if (
            loaded_config.get("auto_hard_mirror")
            and chances is not None
            and int(chances) > 0
            and loaded_config.get("hard_mirror")
        ):
            loaded_config["hard_mirror"] = False
        if last_change is not None and chances is not None:
            changed = datetime.fromtimestamp(float(last_change), SEOUL)
            cursors["hard_mirror_cycle"] = current_hard_mirror_cycle(changed)
            cursors["hard_mirror_remaining"] = max(0, min(3, int(chances)))
        self._drop_session_flags(loaded_config)
        model = ConfigModel(**{**self._defaults, **loaded_config})
        valid = {team.id for team in model.teams.values()}
        model.enabled_teams = list(dict.fromkeys(key for key in model.enabled_teams if key in valid))
        if (legacy or cursors) and not self.state.data.legacy_runs_migrated:
            if legacy:
                self.mirror_runs.append_legacy_runs(legacy)
            self.state.adopt_legacy(legacy_runs_migrated=True, **cursors)
        self.config = model
        self.backup_config()
        self._save_config()

    @staticmethod
    def _drop_session_flags(loaded_config: dict[str, Any]) -> None:
        """旧版本会把“仅本次”的 1（True）写进 config.yaml，启动时一律视为关闭"""
        for key in TEMPORARY_FLAG_KEYS:
            if key in loaded_config and loaded_config[key] != FLAG_PERMANENT:
                loaded_config[key] = False

    def _load_config(self, path: str | Path | None = None) -> None:
        """加载用户配置文件，如未找到则保存默认配置"""
        if isinstance(path, str):
            path = Path(path)
        path = path or self.config_path
        try:
            if not path.exists():
                backup_files = self._backup_files()
                if backup_files:
                    log.info("配置文件不存在，存在备份配置，尝试从备份文件恢复配置")
                    self._load_config(backup_files[0])
                else:
                    self._save_config()
                return
            # Windows 上必须先关闭读取句柄，才能原子替换原文件。
            with open(path, "r", encoding="utf-8") as file:
                loaded_config: dict = self.yaml.load(file)
            if loaded_config is None:
                log.error("读取到的设置文件为空, 请确认是否因为罕见情况丢失了数据")
                backup_files = self._backup_files()
                if backup_files:
                    with open(backup_files[0], "r", encoding="utf-8") as backup_file:
                        loaded_config = self.yaml.load(backup_file) or {}
                    if loaded_config:
                        log.info(f"已从最新的备份文件 {backup_files[0].name} 恢复配置")
                    else:
                        log.error(
                            f"最新的备份文件 {backup_files[0].name} 无法读取到有效配置，请自行通过 {self.backup_path.name} 文件夹下其他文件恢复数据"
                        )
                        loaded_config = ConfigModel(**self._defaults).model_dump()
                else:
                    loaded_config = ConfigModel(**self._defaults).model_dump()
            self._install_config(loaded_config)
        except (ValidationError, ValueError, TypeError) as e:
            if path == self.config_path:
                log.error("配置文件数据非法，尝试使用备份文件恢复配置")
                if self.backup_path.exists():
                    backup_files = self._backup_files()
                    if not backup_files:
                        log.error("备份目录下没有可用的备份文件，无法恢复配置")
                        raise
                    for i, backup_file in enumerate(backup_files):
                        try:
                            self._load_config(backup_file)
                            if i > 0:
                                log.info(f"已从较早的备份文件 {backup_file.name} 恢复配置")
                            break
                        except (ValidationError, ValueError, TypeError):
                            if i < len(backup_files) - 1:
                                log.info(f"备份文件 {backup_file.name} 恢复失败，尝试下一个备份文件")
                            else:
                                log.error("所有备份文件均无法恢复配置")
                                raise
                else:
                    log.error("备份目录不存在，无法恢复配置")
                    raise
            else:
                log.error(f"配置文件 {path} 数据非法，错误信息：{e}", exc_info=True)
                raise
        except YAMLError as e:
            log.error(f"配置文件 {path} 解析错误: {e}", exc_info=True)
            if path == self.config_path:
                log.error("配置文件解析错误，尝试使用备份文件恢复配置")
                if self.backup_path.exists():
                    backup_files = self._backup_files()
                    if not backup_files:
                        log.error("备份目录下没有可用的备份文件，无法恢复配置")
                        raise
                    for i, backup_file in enumerate(backup_files):
                        try:
                            self._load_config(backup_file)
                            if i > 0:
                                log.info(f"已从较早的备份文件 {backup_file.name} 恢复配置")
                            break
                        except YAMLError:
                            if i < len(backup_files) - 1:
                                log.info(f"备份文件 {backup_file.name} 恢复失败，尝试下一个备份文件")
                            else:
                                log.error("所有备份文件均无法恢复配置")
                                raise
                else:
                    log.error("备份目录不存在，无法恢复配置")
                    raise
            else:
                raise
        except Exception as e:
            log.error(f"配置文件{path}加载错误: {e}", exc_info=True)
            raise

    def _save_config(self, mode: Literal["instant", "flush", "scheduled"] = "instant") -> None:
        # flush 必须等正在写的快照完成，才能判断是否还要补写。
        with self._write_lock:
            with self._condition:
                if mode == "flush" and not self._dirty:
                    return
                # 等待写锁时，用户可能又改了配置，或已经手动保存。
                if mode == "scheduled" and (self._save_at is None or self._save_at > time.monotonic()):
                    return
                self._save_at = None
                self._dirty = True
                snapshot = self.config.model_dump()

            # 保留模板注释，不能将用户设置写回默认值。
            example_yaml = copy.deepcopy(self._defaults)
            example_yaml.update(snapshot)
            atomic_write_text(self.config_path, self._dump_yaml(example_yaml))

            with self._condition:
                # 失败时保留待保存状态，成功时只清除本次快照包含的修改。
                self._dirty = self._save_at is not None

    def _dump_yaml(self, data: Any) -> str:
        buffer = io.StringIO()
        self.yaml.dump(data, buffer)
        return buffer.getvalue()

    def _backup_files(self) -> list[Path]:
        """备份目录下的 .yaml 文件，从新到旧排列"""
        if not self.backup_path.exists():
            return []
        files = (f for f in self.backup_path.iterdir() if f.is_file() and f.suffix == ".yaml")
        return sorted(files, key=lambda f: f.stat().st_mtime, reverse=True)

    @property
    def announcement(self) -> float:
        return self.state.data.announcement

    def remaining_hard_mirror_chances(self, now: datetime | None = None) -> int:
        return self.state.remaining_hard_mirror_chances(now)

    def consume_hard_mirror_chance(self, now: datetime | None = None) -> int:
        return self.state.consume_hard_mirror_chance(now)

    def set_hard_mirror_chances(self, value: int, now: datetime | None = None) -> bool:
        return self.state.set_hard_mirror_chances(value, now)

    def should_run_hard_mirror(self) -> bool:
        return bool(self.get_value("hard_mirror")) or (
            self.config.auto_hard_mirror and self.remaining_hard_mirror_chances() > 0
        )

    def get_value(self, key: str | None, default: Any = None, *, config_obj: Optional[BaseModel] = None) -> Any:
        """获取配置项的值, 如果是可变对象，则返回其指针"""
        if not isinstance(key, str):
            return default
        if config_obj is not None:
            return getattr(config_obj, key, default)
        overrides = self._session_overrides
        if key in overrides:
            return copy.deepcopy(overrides[key])
        if key == "announcement":
            return self.announcement
        if key == "hard_mirror_chance":
            return self.remaining_hard_mirror_chances()
        return getattr(self.config, key, default)

    @staticmethod
    def _migrate_selection(loaded: dict[str, Any], teams: dict[str, Any]) -> None:
        queue = loaded.pop("teams_active_queue", None)
        order = loaded.pop("teams_order", []) or []
        checked = loaded.pop("teams_be_select", []) or []
        loaded.pop("teams_be_select_num", None)
        if "enabled_teams" in loaded:
            return
        if queue is None:
            positions = {}
            for number, rank in enumerate(order, 1):
                if type(rank) is int and rank > 0 and str(number) in teams:
                    positions.setdefault(rank, number)
            queue = [positions[rank] for rank in sorted(positions)]
            queue.extend(i for i, selected in enumerate(checked, 1) if selected is True)
        loaded["enabled_teams"] = list(
            dict.fromkeys(teams[str(i)]["id"] for i in queue if type(i) is int and str(i) in teams)
        )

    def enabled_team_numbers(self) -> list[int]:
        with self._condition:
            slots = {team.id: int(num) for num, team in self.config.teams.items()}
            ids = [key for key in self.config.enabled_teams if key in slots]
            last = self.state.last_team_id
            if last in ids:
                start = ids.index(last) + 1
                ids = ids[start:] + ids[:start]
            return [slots[key] for key in ids]

    def team_display_order(self) -> dict[int, int]:
        return {num: order for order, num in enumerate(self.enabled_team_numbers(), 1)}

    def is_team_enabled(self, team_num: int) -> bool:
        team = self.config.teams.get(str(team_num))
        return team is not None and team.id in self.config.enabled_teams

    def set_team_enabled(self, team_num: int, enabled: bool) -> None:
        with self._condition:
            team = self.config.teams.get(str(team_num))
            if not team or self.is_team_enabled(team_num) == enabled:
                return
            if enabled:
                self.config.enabled_teams.append(team.id)
            else:
                self.config.enabled_teams.remove(team.id)
            self.save()

    def add_team(self, team_num: int) -> bool:
        with self._condition:
            if not 1 <= team_num <= 20 or str(team_num) in self.config.teams:
                return False
            self.config.teams[str(team_num)] = TeamSetting()
            self.save()
            return True

    def delete_team(self, team_num: int) -> dict[int, int]:
        with self._condition:
            deleted = self.config.teams.pop(str(team_num), None)
            if not deleted:
                return {}
            self.config.enabled_teams = [key for key in self.config.enabled_teams if key != deleted.id]
            numbers = sorted(map(int, self.config.teams))
            slots = {old: new for new, old in enumerate(numbers, 1)}
            self.config.teams = {str(new): self.config.teams[str(old)] for old, new in slots.items()}
            self.mirror_runs.delete_team_runs(deleted.id)
            self.save()
            return slots

    def pick_next_team(self, hard: bool) -> tuple[int, TeamSetting] | None:
        with self._condition:
            for number in self.enabled_team_numbers():
                team = self.config.teams[str(number)]
                if not team.fixed_team_use or team.fixed_team_use_select == (0 if hard else 1):
                    return number, team
        return None

    def advance_team_cursor(self, team_id: str) -> None:
        self.state.update(last_team_id=team_id)

    def set_session_overrides(self, overrides: Mapping[str, Any]) -> None:
        """设置只在本进程读取时生效、永不写入 config.yaml 的临时值，与已有覆盖合并。

        用于“仅本次”的勾选、一次性的结束后操作、桌面分身的键鼠方式等。键必须是
        config.yaml 中的设置项（否则 KeyError），值按字段类型校验（否则 ValidationError），
        任一项不合法时整批都不生效。
        """
        with self._condition:
            probe = self.config.model_copy()
            validated: dict[str, Any] = {}
            for key, value in overrides.items():
                if key not in ConfigModel.model_fields:
                    raise KeyError(f"没有设置项 {key!r}；会话覆盖只能用于 config.yaml 中的设置")
                setattr(probe, key, copy.deepcopy(value))
                validated[key] = getattr(probe, key)
            self._session_overrides = {**self._session_overrides, **validated}

    def clear_session_overrides(self, *keys: str) -> None:
        """清除指定键的会话覆盖；不传键时全部清除"""
        with self._condition:
            if keys:
                self._session_overrides = {k: v for k, v in self._session_overrides.items() if k not in keys}
            else:
                self._session_overrides = {}

    def get_session_overrides(self) -> dict[str, Any]:
        return copy.deepcopy(self._session_overrides)

    @contextmanager
    def session_overrides(self, overrides: Mapping[str, Any]) -> Iterator[None]:
        """在 with 块内叠加会话覆盖，退出时恢复为进入前的覆盖"""
        with self._condition:
            previous = self._session_overrides
            self.set_session_overrides(overrides)
        try:
            yield
        finally:
            with self._condition:
                self._session_overrides = previous

    def effective_settings(self) -> ConfigModel:
        """当前生效设置（已叠加会话覆盖）的独立深拷贝，修改它不影响 cfg"""
        with self._condition:
            return self.config.model_copy(update=copy.deepcopy(self._session_overrides), deep=True)

    def set_temporary_flag(self, key: str, checked: bool, *, permanent: bool) -> None:
        """写入三态开关（见 TEMPORARY_FLAG_KEYS）。

        勾选且 permanent 时写盘为 2；只勾选本次时放进会话覆盖、不写盘；取消勾选时写盘为关。
        取消勾选只用于用户在界面上的操作；程序自动结束本次开启时用 clear_session_overrides，
        否则会改掉用户永久开启的设置。
        """
        if key not in TEMPORARY_FLAG_KEYS:
            raise KeyError(f"{key!r} 不是三态开关")
        if checked and not permanent:
            # 已永久开启时不降级为仅本次
            if getattr(self.config, key) != FLAG_PERMANENT:
                self.set_session_overrides({key: FLAG_THIS_SESSION})
            return
        self.clear_session_overrides(key)
        self.set_value(key, FLAG_PERMANENT if checked else False)

    def set_value(self, key: str, value: Any, *, config_obj: Optional[BaseModel | dict] = None) -> bool:
        if config_obj is None and key == "announcement":
            try:
                self.state.update(announcement=value)
            except ValidationError:
                return False
            return True
        if config_obj is None and key == "hard_mirror_chance":
            return self.set_hard_mirror_chances(value)
        with self._condition:
            if not self.unsaved_set_value(key, value, config_obj=config_obj, stacklevel=3):
                return False
            self.save()
        return True

    def save(self, instant: bool = False) -> None:
        if instant:
            self._save_config()
            return
        with self._condition:
            self._dirty = True
            self._save_at = time.monotonic() + 1.0
            self._condition.notify()

    def flush(self) -> None:
        self.mirror_runs.flush()
        self.state.flush()
        self._save_config("flush")

    def _writer_loop(self) -> None:
        while True:
            with self._condition:
                while self._save_at is None:
                    self._condition.wait()
                remaining = self._save_at - time.monotonic()
                if remaining > 0:
                    self._condition.wait(remaining)
                    continue
            try:
                self._save_config("scheduled")
            except Exception as e:
                log.error(f"配置保存失败，错误信息：{e}")

    def just_load_config(self, path: Optional[Path | str] = None) -> None:
        self._load_config(path)

    def replace_team(self, team_num: int, team: TeamSetting) -> None:
        with self._condition:
            old = self.config.teams.get(str(team_num))
            self.config.teams[str(team_num)] = team
            if old:
                self.config.enabled_teams = [team.id if key == old.id else key for key in self.config.enabled_teams]
                self.mirror_runs.delete_team_runs(old.id)
            self.save()

    def unsaved_set_value(
        self, key: str, value: Any, *, config_obj: Optional[BaseModel | dict] = None, stacklevel: int = 2
    ) -> bool:
        """仅设置配置项的值 不保存。

        写入模型字段时按字段类型校验（宽松模式，"150" 会转成 150）；字段不存在或校验失败时
        记录日志、保持原值并返回 False。
        """
        if self.config is None:
            self.just_load_config()
        if isinstance(value, (list, dict, set)):
            value = copy.deepcopy(value)
        if isinstance(config_obj, dict):
            config_obj[key] = value
        else:
            target = config_obj if isinstance(config_obj, BaseModel) else self.config
            if key not in type(target).model_fields:
                log.error(f"拒绝写入设置 {key}: {type(target).__name__} 没有这个字段", stacklevel=stacklevel)
                return False
            try:
                setattr(target, key, value)
            except ValidationError as e:
                # 错误详情不带输入值，避免把 cdk 等敏感值写进日志
                reasons = [err["msg"] for err in e.errors(include_url=False, include_input=False)]
                log.error(f"拒绝写入设置 {type(target).__name__}::{key}: {reasons}", stacklevel=stacklevel)
                return False

        shown = "已加密" if key == "mirrorchyan_cdk" else value  # 防止 cdk 泄露
        owner = f"{type(config_obj).__name__}::" if config_obj is not None else ""
        log.debug(f"{owner}{key} change to: {shown}", stacklevel=stacklevel)
        return True

    def backup_config(self) -> None:
        """备份当前配置到备份目录"""
        self.backup_path.mkdir(parents=True, exist_ok=True)
        now = datetime.now()
        files = self._backup_files()
        if files and datetime.fromtimestamp(files[0].stat().st_mtime).date() == now.date():
            return
        backup_file = self.backup_path / f"config_{now:%Y%m%d_%H%M%S}.yaml"
        atomic_write_text(backup_file, self._dump_yaml(self.config.model_dump()))
        # 删除旧备份文件，保留最近的10个
        for stale in self._backup_files()[10:]:
            try:
                stale.unlink()
            except Exception as e:
                log.error(f"删除旧备份文件 {stale} 失败: {e}")

    def unsaved_del_key(self, key: str, *, config_obj: Optional[BaseModel | dict] = None) -> None:
        """仅删除配置项 不保存"""
        if self.config is None:
            self.just_load_config()
        if isinstance(config_obj, BaseModel):
            delattr(config_obj, key)
        elif isinstance(config_obj, dict):
            if key in config_obj:
                del config_obj[key]
        else:
            delattr(self.config, key)

    def del_key(self, key: str, *, config_obj: Optional[BaseModel | dict] = None) -> None:
        """删除配置项并保存"""
        self.unsaved_del_key(key, config_obj=config_obj)
        self.save()

    def __getitem__(self, key: str):
        """通过键名访问配置项的值"""
        if not hasattr(self.config, key):
            raise KeyError(f"配置项 '{key}' 不存在")
        return self.get_value(key)

    def __setitem__(self, key: str, value: Any):
        """通过键名设置配置项的值

        **注意该方法不请求保存**"""
        self.unsaved_set_value(key, value)

    def __getattr__(self, name):
        """允许通过属性访问配置项的值"""
        if hasattr(self.config, name):
            return self.get_value(name)
        raise AttributeError(f"'{type(self).__name__}' 对象没有属性 ‘{name}'")


class Theme_pack_list(metaclass=SingletonMeta):
    def __init__(self, example_path, theme_pack_list_path, theme_pack_weight_path):
        self.yaml = YAML()
        # 读取默认配置作为同步模板
        default_config = self._load_default_config(example_path)
        # 获取用户的配置文件路径
        self.theme_pack_list_path = theme_pack_list_path
        self.theme_pack_weight_path = Path(theme_pack_weight_path)
        # 先同步全局和队伍配置文件，再从全局配置文件加载 self.config
        self._sync_team_weight_configs(default_config)
        loaded_config = self.load_config(self.theme_pack_list_path)
        self.config = copy.deepcopy(loaded_config) if loaded_config else copy.deepcopy(default_config)

    def build_setting_key(self, hard_mode: bool, language: str | None) -> list[str]:
        """构建配置项键名列表。开启困难模式时同时返回普通和困难键。"""
        suffix = "_cn" if language == "zh_cn" else ""
        normal_key = f"theme_pack_list{suffix}"
        hard_key = f"theme_pack_list_hard{suffix}"
        if hard_mode:
            return [normal_key, hard_key]
        return [normal_key]

    def build_team_weight_path(self, team_num: int) -> str:
        """构建特定队伍的权重配置文件路径"""
        return str(Path(self.theme_pack_weight_path) / f"theme_pack_weight_team_{team_num}.yaml")

    def delete_team_weight_config(self, team_num: int) -> None:
        """删除指定队伍的自定义主题包权重配置文件。"""
        if team_num < 1:
            return

        path = Path(self.build_team_weight_path(team_num))
        if path.exists():
            path.unlink()

    def set_team_weight_config_from_team(self, target_team_num: int, source_team_num: int) -> None:
        """将 source 队伍的自定义主题包权重配置写入到 target 队伍。"""
        if target_team_num < 1 or source_team_num < 1:
            return
        if target_team_num == source_team_num:
            return

        source_path = Path(self.build_team_weight_path(source_team_num))
        target_path = Path(self.build_team_weight_path(target_team_num))

        if not source_path.exists():
            return

        with open(source_path, "r", encoding="utf-8") as file:
            source_config = self.yaml.load(file) or {}
        self.save_config(path=str(target_path), config_data=source_config)

    def create_team_weight_config(self, team_num: int) -> None:
        """创建指定队伍的自定义主题包权重配置文件（若不存在）。"""
        if team_num < 1:
            return

        target_path = Path(self.build_team_weight_path(team_num))
        if target_path.exists():
            return

        self.save_config(path=str(target_path), config_data=copy.deepcopy(self.config))

    def _sync_team_weight_configs(self, default_config: dict) -> None:
        """初始化时同步全局与已存在的队伍主题包权重配置。"""
        global_loaded_config = self.load_config(self.theme_pack_list_path)
        if global_loaded_config is None:
            self.save_config(path=self.theme_pack_list_path, config_data=default_config)
            global_loaded_config = copy.deepcopy(default_config)

        if global_loaded_config:
            merged_global_config = copy.deepcopy(default_config)
            self._update_config(merged_global_config, global_loaded_config)
            if merged_global_config != global_loaded_config:
                self.save_config(path=self.theme_pack_list_path, config_data=merged_global_config)

        if not self.theme_pack_weight_path.exists():
            return

        for team_weight_path in sorted(
            self.theme_pack_weight_path.glob("theme_pack_weight_team_*.yaml"), key=lambda item: item.name
        ):
            loaded_config = self.load_config(str(team_weight_path))
            if not loaded_config:
                continue

            merged_config = copy.deepcopy(default_config)
            self._update_config(merged_config, loaded_config)
            if merged_config != loaded_config:
                self.save_config(path=str(team_weight_path), config_data=merged_config)

    def get_effective_theme_pack_list(
        self, hard_mode: bool, language: str | None, team_num: int, use_custom_theme_pack_weight: bool
    ) -> tuple[dict]:
        """获取当前生效的主题包名单，考虑难度、语言、队伍和是否启用自定义权重等因素"""
        setting_keys = self.build_setting_key(hard_mode, language)
        theme_pack_list = {}
        for key in setting_keys:
            theme_pack_list.update(self.config.get(key, {}))
        if not use_custom_theme_pack_weight:
            log.debug("未启用自定义权重，返回默认主题包名单")
            return theme_pack_list

        custom_path = self.build_team_weight_path(team_num)
        loaded_data = self.load_config(custom_path)
        if loaded_data is None:
            log.debug(f"自定义文件不存在或读取失败，回退默认配置。path={custom_path}")
            return theme_pack_list

        effective_list = {}
        for key in setting_keys:
            effective_list.update(loaded_data.get(key, self.config.get(key, {})))
        log.debug(f"已加载自定义权重。path={custom_path}, keys={setting_keys}, count={len(effective_list)}")
        return effective_list

    def _load_version(self, version_path: str) -> str:
        """加载版本信息"""
        try:
            with open(version_path, "r", encoding="utf-8") as file:
                return file.read().strip()
        except FileNotFoundError:
            sys.exit("主题包名单文件未找到")

    def _load_default_config(self, example_path: str) -> dict:
        """加载默认配置信息"""
        try:
            with open(example_path, "r", encoding="utf-8") as file:
                return self.yaml.load(file) or {}
        except FileNotFoundError:
            sys.exit("默认主题包配置文件未找到")

    def load_config(self, path: str):
        """纯加载函数：从 path 读取并返回配置内容"""
        try:
            with open(path, "r", encoding="utf-8") as file:
                return self.yaml.load(file) or {}
        except FileNotFoundError:
            return None
        except Exception as e:
            sys.exit(f"配置文件{path}加载错误: {e}")

    @staticmethod
    def _update_config(config: dict, new_config: dict) -> None:
        """把用户配置合并到默认名单上，只沿用用户为既有关键词设置的权重。

        默认名单是主题包关键词的唯一来源。关键词重命名或删除后，用户配置里的
        旧关键词必须一并丢弃：它们仍会参与 OCR 子串匹配，且因为普通名单先于
        困难名单合并，残留的短关键词会抢走困难侧同名系列卡包的权重。
        """
        if config == new_config:
            return
        for key, value in new_config.items():
            if isinstance(value, dict):
                section = config.get(key)
                if not isinstance(section, dict):
                    config[key] = value
                    continue
                for k, v in value.items():
                    if k in section:
                        section[k] = v
            else:
                config[key] = value
        log.debug("主题包名单已更新")

    def save_config(self, path, config_data):
        """保存配置到指定路径，config_data是要保存的配置内容，path是保存路径"""
        config_data = self.config if config_data is None else config_data

        # 确保父目录存在,如果不存在则自动创建
        Path(path).parent.mkdir(parents=True, exist_ok=True)

        with open(path, "w", encoding="utf-8") as file:
            self.yaml.dump(config_data, file)

    def get_value(self, key, default=None):
        """获取配置项的值，如果是可变对象，则返回其拷贝"""
        value = self.config.get(key, default)
        # 如果是可变对象，则返回其拷贝
        if isinstance(value, (list, dict, set)):
            return copy.deepcopy(value)  # 使用深拷贝确保嵌套对象安全
        return value

    def set_value(self, key, value) -> None:
        """设置配置项的值并保存"""
        if isinstance(value, (list, dict, set)):
            self.config[key] = copy.deepcopy(value)
        else:
            self.config[key] = value
        self.save_config(path=self.theme_pack_list_path, config_data=self.config)

    def __getitem__(self, key: str):
        """通过键名访问配置项的值"""
        return self.get_value(key)

    def __setitem__(self, key: str, value: Any):
        """通过键名设置配置项的值"""
        self.set_value(key, value)

    def __getattr__(self, attr: str):
        """允许通过属性访问配置项的值"""
        if attr in self.config:
            value = self.config[attr]
            if isinstance(value, (list, dict, set)):
                return copy.deepcopy(value)
            return value
        raise AttributeError(f"'{type(self).__name__}' 对象没有属性 ‘{attr}'")
