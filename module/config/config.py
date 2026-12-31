import atexit
import copy
import threading
from dataclasses import dataclass
from pathlib import Path
from time import localtime, strftime, time
from typing import Any, Optional

from pydantic import BaseModel, TypeAdapter, ValidationError
from ruamel.yaml import YAML, YAMLError

from module.after_completion_types import (
    LEGACY_AFTER_COMPLETION_TO_CONFIG,
    POWER_ACTION_NONE,
    serialize_after_actions,
    serialize_power_action,
)
from module.logger import log

from .config_typing import ConfigModel, TeamSetting


@dataclass
class _PreparedConfig:
    writable: bool
    version_path: Path
    example_path: Path
    config_path: Path
    backup_path: Path
    version: str
    defaults: dict
    model: ConfigModel
    needs_backup: bool
    needs_save: bool
    legacy_backups: list[Path]


@dataclass
class _PreparedThemePack:
    writable: bool
    example_path: str
    theme_pack_list_path: str
    theme_pack_weight_path: Path
    config: dict
    team_configs: dict[Path, dict]
    pending_writes: list[tuple[Path, dict]]


class Config:
    def __init__(
        self,
        version_path: str | Path,
        example_path: str | Path,
        config_path: str | Path,
        backup_path: str | Path = "config_backup",
        *,
        writable: bool = True,
        _defer_init: bool = False,
    ):
        self.version_path = Path(version_path)
        # 用户配置文件路径
        self.config_path = Path(config_path)
        # example.yaml：既是带注释的模板，也是默认值的唯一来源
        self.example_path = Path(example_path)
        self.backup_path = Path(backup_path)

        self.yaml = YAML()
        self._init_lock = threading.Lock()
        self._initialized = False
        self._writable = False
        self._version: str | None = None
        self._defaults: dict = {}
        self._config: ConfigModel | None = None

        # 并发与延迟写控制
        self._lock = threading.RLock()
        self._save_timer: threading.Timer | None = None
        self._save_interval = 1.0  # 秒：在此时间窗口内的多次修改合并为一次写盘
        self._pending_save = False
        # 后台写盘线程
        self._writer_event: threading.Event | None = None
        self._writer_thread: threading.Thread | None = None
        self._atexit_registered = False

        if not _defer_init:
            self._initialize(writable=writable)

    @classmethod
    def _create_uninitialized(
        cls,
        version_path: str | Path,
        example_path: str | Path,
        config_path: str | Path,
        backup_path: str | Path = "config_backup",
    ) -> "Config":
        return cls(version_path, example_path, config_path, backup_path=backup_path, _defer_init=True)

    @property
    def is_initialized(self) -> bool:
        return self._initialized

    @property
    def is_writable(self) -> bool:
        self._require_initialized("is_writable")
        return self._writable

    @property
    def config(self) -> ConfigModel:
        self._require_initialized("config")
        assert self._config is not None
        return self._config

    @config.setter
    def config(self, value: ConfigModel) -> None:
        self._config = value

    @property
    def version(self) -> str:
        self._require_initialized("version")
        assert self._version is not None
        return self._version

    def _require_initialized(self, accessor: str | None = None) -> None:
        if not self._initialized:
            if accessor:
                raise RuntimeError(f"配置尚未初始化，访问 {accessor!r} 前需要先调用 init_config()")
            raise RuntimeError("配置尚未初始化，访问配置前需要先调用 init_config()")

    def _initialize(self, *, writable: bool = True) -> None:
        writable = bool(writable)
        with self._init_lock:
            if self._initialized:
                if self._writable != writable:
                    raise RuntimeError(
                        f"配置已以 writable={self._writable} 初始化，禁止重复初始化为 writable={writable}"
                    )
                return
            prepared = self._prepare(writable=writable)
            self._persist_prepared(prepared)
            self._activate_prepared(prepared)

    def _prepare(self, *, writable: bool) -> _PreparedConfig:
        version_path = self.version_path.resolve()
        example_path = self.example_path.resolve()
        config_path = self.config_path.resolve()
        backup_path = self.backup_path.resolve()

        # 加载版本信息
        version = self._load_version(version_path)
        # 默认值全部来自 example.yaml（单一来源）；ConfigModel 只负责类型与校验，不再硬编码默认值
        defaults = self._load_default_config(example_path)
        default_model = ConfigModel(**defaults)

        # 加载实际配置，此方法会根据实际配置覆盖默认配置
        model, needs_backup, needs_save, legacy_backups = self._prepare_config_model(
            config_path=config_path,
            backup_path=backup_path,
            defaults=defaults,
            default_model=default_model,
        )
        return _PreparedConfig(
            writable=writable,
            version_path=version_path,
            example_path=example_path,
            config_path=config_path,
            backup_path=backup_path,
            version=version,
            defaults=defaults,
            model=model,
            needs_backup=needs_backup,
            needs_save=needs_save,
            legacy_backups=legacy_backups,
        )

    def _persist_prepared(self, prepared: _PreparedConfig) -> None:
        if not prepared.writable:
            return
        for legacy_file in prepared.legacy_backups:
            if legacy_file.exists():
                try:
                    legacy_file.unlink()
                except Exception as e:
                    log.error(f"删除旧备份文件 {legacy_file} 失败: {e}")
        # 成功加载后保存当前文件为备份
        if prepared.needs_backup:
            self._write_backup(prepared.model, prepared.backup_path)
        if prepared.needs_save:
            self._write_config_file(prepared.model, prepared.config_path, prepared.example_path)

    def _activate_prepared(self, prepared: _PreparedConfig) -> None:
        self.version_path = prepared.version_path
        self.example_path = prepared.example_path
        self.config_path = prepared.config_path
        self.backup_path = prepared.backup_path
        self._version = prepared.version
        self._defaults = prepared.defaults
        self._config = prepared.model
        self._writable = prepared.writable

        if self._writable:
            # 后台写盘线程
            self._writer_event = threading.Event()
            self._writer_thread = threading.Thread(target=self._writer_loop, name="ConfigWriter", daemon=True)
            self._writer_thread.start()
            # 进程退出前确保落盘
            if not self._atexit_registered:
                atexit.register(self.flush)
                self._atexit_registered = True

        self._initialized = True
        log.debug(f"配置文件已加载，版本号：{self._version}, 配置版本: {prepared.model.config_version}")

    @property
    def useragent(self) -> dict[str, str]:
        # 用户代理是HTTP请求中的一部分，服务器可以使用它来识别客户端的类型和特性
        return {"User-Agent": f"AhabLimbusCompany/{self.version}"}

    def _old_version_cfg_upgrade(
        self,
        saved_version: int,
        loaded_config: dict,
        *,
        default_model: ConfigModel | None = None,
        config_path: Path | None = None,
    ) -> list[Path]:
        """旧版本配置升级处理

        本身不进行保存文件操作，返回待清理的旧备份路径列表
        """
        log.info("检测到旧版本配置文件，正在进行升级...")
        legacy_backups: list[Path] = []

        def _read_value(key: str, fallback=None):
            if key in loaded_config:
                return loaded_config[key]
            if default_model is not None:
                return getattr(default_model, key, fallback)
            return self.get_value(key, fallback)

        # 镜牢历史数据格式转换
        if saved_version < 1768403022:
            team_num = len(_read_value("teams_be_select", []) or [])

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
            if _read_value("set_win_position", True) is True:
                loaded_config["set_win_position"] = "free"
        if saved_version < 1771965838:
            if _read_value("background_click", True) is True:
                loaded_config["win_input_type"] = "background"
            else:
                loaded_config["win_input_type"] = "foreground"
        if saved_version < 1772205660:
            # 迁移旧版结束后动作配置，按字段独立迁移，避免覆盖用户已设置的新字段
            # 映射表统一由 module.after_completion_types 维护；config 层只负责迁移与落盘。
            legacy_value = int(_read_value("after_completion", 0) or 0)
            legacy_actions, legacy_power = LEGACY_AFTER_COMPLETION_TO_CONFIG.get(legacy_value, ((), POWER_ACTION_NONE))
            migrated = False

            # 仅在 actions 字段缺失或类型错误时补写
            current_actions = _read_value("after_completion_actions")
            if not isinstance(current_actions, list):
                # 配置文件保持字符串协议，不直接持久化内部 Enum。
                loaded_config["after_completion_actions"] = serialize_after_actions(legacy_actions)
                migrated = True

            # 仅在 power_action 字段缺失或类型错误时补写（与 actions 独立判断）
            current_power = _read_value("after_completion_power_action")
            if not isinstance(current_power, str):
                loaded_config["after_completion_power_action"] = serialize_power_action(legacy_power)
                migrated = True

            if migrated:
                log.info(f"已将旧版结束后操作配置迁移为组合动作（legacy={legacy_value}）")
        if saved_version < 1775826004:
            teams = {}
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
                    opening_bonus: list[int] = settings.get("opening_bonus") or []
                    opening_bonus_level: list[int] | None = settings.get("opening_bonus_level")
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
            current_config_path = config_path or self.config_path
            suffixes = [".yaml.bak", ".yaml.backup", ".yaml.old"]
            for suffix in suffixes:
                file = current_config_path.with_suffix(suffix)
                if file.exists():
                    legacy_backups.append(file)

        if saved_version < 1794153600:
            prize_mode = TypeAdapter(int).validate_python(loaded_config.pop("set_get_prize", 0))
            loaded_config.setdefault("claim_mail_rewards", prize_mode != 1)
            loaded_config.setdefault("claim_mission_rewards", prize_mode in (0, 1))
            loaded_config.setdefault("claim_battle_pass_rewards", False)

        log.info("配置升级完成")
        return legacy_backups

    def _load_version(self, version_path: str | Path) -> str:
        """加载版本信息"""
        try:
            with open(version_path, "r", encoding="utf-8") as file:
                return file.read().strip()
        except FileNotFoundError:
            log.error(f"版本文件未找到: {version_path}")
            raise

    def _load_default_config(self, example_path: str | Path | None = None) -> dict:
        """加载默认配置信息"""
        target = self.example_path if example_path is None else Path(example_path)
        try:
            with open(target, "r", encoding="utf-8") as file:
                return self.yaml.load(file) or {}
        except FileNotFoundError:
            log.error(f"默认配置文件未找到: {target}")
            raise

    @staticmethod
    def _backup_sort_key(path: Path) -> float:
        stat = path.stat()
        return getattr(stat, "st_birthtime", stat.st_mtime)

    @classmethod
    def _list_backup_files(cls, backup_path: Path) -> list[Path]:
        if not backup_path.exists():
            return []
        files = [f for f in backup_path.iterdir() if f.is_file() and f.suffix == ".yaml"]
        files.sort(key=cls._backup_sort_key, reverse=True)
        return files

    def _load_model_from_file(
        self,
        path: Path,
        *,
        config_path: Path,
        backup_path: Path,
        defaults: dict,
        default_model: ConfigModel,
        is_primary: bool,
    ) -> tuple[ConfigModel, list[Path]]:
        with open(path, "r", encoding="utf-8") as file:
            loaded_config = self.yaml.load(file)
        if loaded_config is None:
            if not is_primary:
                raise ValueError(f"备份配置文件 {path} 内容为空")
            log.error("读取到的设置文件为空, 请确认是否因为罕见情况丢失了数据")
            backup_files = self._list_backup_files(backup_path)
            if backup_files:
                with open(backup_files[0], "r", encoding="utf-8") as backup_file:
                    loaded_config = self.yaml.load(backup_file) or {}
                if loaded_config:
                    log.info(f"已从最新的备份文件 {backup_files[0].name} 恢复配置")
                else:
                    log.error(
                        f"最新的备份文件 {backup_files[0].name} 无法读取到有效配置，请自行通过 {backup_path.name} 文件夹下其他文件恢复数据"
                    )
                    loaded_config = default_model.model_dump()
            else:
                loaded_config = default_model.model_dump()
        if not isinstance(loaded_config, dict):
            raise TypeError("配置文件顶层内容不是映射类型")
        if type(loaded_config.get("config_version", 0)) is not int:
            raise TypeError("配置文件版本号不是 int 类型")
        legacy_backups: list[Path] = []
        if loaded_config.get("config_version", 0) < default_model.config_version:
            saved_version = loaded_config.get("config_version", 0)
            loaded_config["config_version"] = default_model.config_version
            legacy_backups = self._old_version_cfg_upgrade(
                saved_version,
                loaded_config,
                default_model=default_model,
                config_path=config_path,
            )
        # 使用更新后的配置初始化 Config 对象
        model = ConfigModel(**{**defaults, **loaded_config})
        queue_in_loaded_config = loaded_config.get("teams_active_queue")
        if queue_in_loaded_config is None:
            normalized_queue = self._normalize_team_queue(
                self.migrate_legacy_team_queue(model=model),
                model=model,
            )
        else:
            normalized_queue = self._normalize_team_queue(queue_in_loaded_config, model=model)
        self._sync_legacy_team_state(normalized_queue, model=model)
        return model, legacy_backups

    def _recover_from_backups(
        self,
        *,
        config_path: Path,
        backup_path: Path,
        defaults: dict,
        default_model: ConfigModel,
    ) -> tuple[ConfigModel, list[Path]]:
        if not backup_path.exists():
            log.error("备份目录不存在，无法恢复配置")
            raise FileNotFoundError(f"备份目录不存在: {backup_path}")
        backup_files = self._list_backup_files(backup_path)
        if not backup_files:
            log.error("备份目录下没有可用的备份文件，无法恢复配置")
            raise FileNotFoundError(f"备份目录下没有可用的备份文件: {backup_path}")
        last_err: Exception | None = None
        for i, backup_file in enumerate(backup_files):
            try:
                model, legacy_backups = self._load_model_from_file(
                    backup_file,
                    config_path=config_path,
                    backup_path=backup_path,
                    defaults=defaults,
                    default_model=default_model,
                    is_primary=False,
                )
                if i > 0:
                    log.info(f"已从较早的备份文件 {backup_file.name} 恢复配置")
                return model, legacy_backups
            except (ValidationError, ValueError, TypeError, YAMLError) as err:
                last_err = err
                if i < len(backup_files) - 1:
                    log.info(f"备份文件 {backup_file.name} 恢复失败，尝试下一个备份文件")
                else:
                    log.error("所有备份文件均无法恢复配置")
                    raise
        assert last_err is not None
        raise last_err

    def _prepare_config_model(
        self,
        *,
        config_path: Path,
        backup_path: Path,
        defaults: dict,
        default_model: ConfigModel,
    ) -> tuple[ConfigModel, bool, bool, list[Path]]:
        """加载用户配置文件，如未找到则准备默认配置"""
        if not config_path.exists():
            backup_files = self._list_backup_files(backup_path)
            if backup_files:
                log.info("配置文件不存在，存在备份配置，尝试从备份文件恢复配置")
                model, legacy_backups = self._recover_from_backups(
                    config_path=config_path,
                    backup_path=backup_path,
                    defaults=defaults,
                    default_model=default_model,
                )
                return model, True, True, legacy_backups
            model = ConfigModel(**defaults)
            self._sync_legacy_team_state(
                self._normalize_team_queue(model.teams_active_queue, model=model),
                model=model,
            )
            return model, False, True, []
        try:
            model, legacy_backups = self._load_model_from_file(
                config_path,
                config_path=config_path,
                backup_path=backup_path,
                defaults=defaults,
                default_model=default_model,
                is_primary=True,
            )
            return model, True, True, legacy_backups
        except (ValidationError, ValueError, TypeError, YAMLError) as e:
            if isinstance(e, YAMLError):
                log.error(f"配置文件 {config_path} 解析错误: {e}", exc_info=True)
                log.error("配置文件解析错误，尝试使用备份文件恢复配置")
            else:
                log.error("配置文件数据非法，尝试使用备份文件恢复配置")
            try:
                model, legacy_backups = self._recover_from_backups(
                    config_path=config_path,
                    backup_path=backup_path,
                    defaults=defaults,
                    default_model=default_model,
                )
            except FileNotFoundError:
                raise e from None
            return model, True, True, legacy_backups
        except Exception as e:
            log.error(f"配置文件{config_path}加载错误: {e}", exc_info=True)
            raise

    def _write_config_file(self, model: ConfigModel, config_path: Path, example_path: Path) -> None:
        # 拷贝快照后在锁外写盘，避免长时间持锁
        with self._lock:
            snapshot = model.model_dump()
        example_yaml = self._load_default_config(example_path)
        # 从快照更新到yaml对象，保持注释不变
        example_yaml.update(snapshot)

        config_path.parent.mkdir(parents=True, exist_ok=True)
        with open(config_path, "w", encoding="utf-8") as file:
            self.yaml.dump(example_yaml, file)

    def _save_config(self) -> None:
        """保存到配置文件（立即写盘）"""
        self._require_initialized("_save_config")
        if not self._writable:
            return
        self._write_config_file(self.config, self.config_path, self.example_path)

    def get_value(self, key: str, default: Any = None, *, config_obj: Optional[BaseModel] = None) -> Any:
        """获取配置项的值, 如果是可变对象，则返回其指针"""
        if config_obj is not None:
            value = getattr(config_obj, key, default)
        else:
            config = self.config
            try:
                value = getattr(config, key, default)
            except TypeError:
                # 不绑定配置的控件会以 config_name=None 调用（如主题包对话框的 BaseSpinBox(None)），按原行为返回默认值
                value = default
        return value

    def get_team_numbers(self, *, model: ConfigModel | None = None) -> list[int]:
        """获取所有已配置的队伍编号，返回排序后的列表"""
        teams = (self.config if model is None else model).teams or {}
        team_numbers: list[int] = []
        for team_key in teams:
            try:
                team_num = int(team_key)
            except (TypeError, ValueError):
                continue
            if team_num > 0:
                team_numbers.append(team_num)
        return sorted(team_numbers)

    def _normalize_team_queue(self, queue: list[int], *, model: ConfigModel | None = None) -> list[int]:
        """去重并过滤无效队伍编号，返回干净的队列"""
        valid_team_numbers = set(self.get_team_numbers(model=model))
        normalized_queue: list[int] = []
        seen: set[int] = set()
        for team_num in queue or []:
            if type(team_num) is not int:
                continue
            if team_num not in valid_team_numbers or team_num in seen:
                continue
            normalized_queue.append(team_num)
            seen.add(team_num)
        return normalized_queue

    def migrate_legacy_team_queue(self, *, model: ConfigModel | None = None) -> list[int]:
        """从旧的 teams_order/teams_be_select 迁移出队列顺序"""
        target = self.config if model is None else model
        team_numbers = self.get_team_numbers(model=target)
        if not team_numbers:
            return []

        teams_order = target.teams_order or []
        order_pairs: list[tuple[int, int]] = []
        used_orders: set[int] = set()
        for team_num in team_numbers:
            order_index = team_num - 1
            if order_index >= len(teams_order):
                continue
            order = teams_order[order_index]
            if not isinstance(order, int) or order <= 0 or order in used_orders:
                continue
            order_pairs.append((order, team_num))
            used_orders.add(order)

        teams_be_select = target.teams_be_select or []
        migrated_queue = [team_num for _, team_num in sorted(order_pairs)]
        queued_team_numbers = set(migrated_queue)
        for team_num in team_numbers:
            select_index = team_num - 1
            if select_index >= len(teams_be_select):
                continue
            if teams_be_select[select_index] is not True or team_num in queued_team_numbers:
                continue
            migrated_queue.append(team_num)
        return migrated_queue

    def _sync_legacy_team_state(self, queue: list[int], *, model: ConfigModel | None = None) -> None:
        """将队列状态写回 teams_be_select / teams_order 等旧字段"""
        max_team_num = max(self.get_team_numbers(model=model), default=0)
        teams_be_select = [False] * max_team_num
        teams_order = [0] * max_team_num
        for order, team_num in enumerate(queue, start=1):
            if team_num <= 0 or team_num > max_team_num:
                continue
            teams_be_select[team_num - 1] = True
            teams_order[team_num - 1] = order

        if model is not None:
            model.teams_active_queue = copy.deepcopy(queue)
            model.teams_be_select = copy.deepcopy(teams_be_select)
            model.teams_order = copy.deepcopy(teams_order)
            model.teams_be_select_num = len(queue)
            return

        self.unsaved_set_value("teams_active_queue", queue)
        self.unsaved_set_value("teams_be_select", teams_be_select)
        self.unsaved_set_value("teams_order", teams_order)
        self.unsaved_set_value("teams_be_select_num", len(queue))

    def normalize_and_sync_team_state(self, persist: bool = True) -> None:
        """归一化队伍队列并同步到旧字段，persist=True 时写入磁盘"""
        queue = self.get_value("teams_active_queue")
        if queue is None:
            queue = self._normalize_team_queue(self.migrate_legacy_team_queue())
        else:
            queue = self._normalize_team_queue(queue)
        self._sync_legacy_team_state(queue)
        if persist:
            self.save()

    def reindex_team_queue(self, old_to_new: dict[int, int]) -> None:
        """根据 old_to_new 映射重新索引队列（队伍编号压缩后调用）"""
        queue = []
        for team_num in self.get_value("teams_active_queue", []) or []:
            new_team_num = old_to_new.get(team_num)
            if isinstance(new_team_num, int):
                queue.append(new_team_num)
        self._sync_legacy_team_state(self._normalize_team_queue(queue))
        self.save()

    def rotate_team_queue(self) -> None:
        """将队首队伍轮转到队尾"""
        queue = self._normalize_team_queue(self.get_value("teams_active_queue", []))
        if len(queue) > 1:
            queue = queue[1:] + queue[:1]
        self._sync_legacy_team_state(queue)
        self.save()

    def remove_team_from_queue(self, team_num: int) -> None:
        """从队列中移除指定队伍"""
        queue = [value for value in self.get_value("teams_active_queue", []) or [] if value != team_num]
        self._sync_legacy_team_state(self._normalize_team_queue(queue))
        self.save()

    def set_team_enabled(self, team_num: int, enabled: bool) -> None:
        """启用/禁用指定队伍（将其加入或移出队列）"""
        queue = self._normalize_team_queue(self.get_value("teams_active_queue", []))
        if enabled:
            if team_num not in queue:
                queue.append(team_num)
        else:
            queue = [value for value in queue if value != team_num]
        self._sync_legacy_team_state(self._normalize_team_queue(queue))
        self.save()

    def set_value(self, key: str, value: Any, *, config_obj: Optional[BaseModel | dict] = None) -> bool:
        """设置配置项的值并延迟保存"""
        self._require_initialized("set_value")
        with self._lock:
            self.unsaved_set_value(key, value, config_obj=config_obj, stacklevel=3)

            # 安排一次延迟保存
            self._schedule_save()
        return True

    def _schedule_save(self) -> None:
        """在时间窗口内合并多次修改，只触发一次写盘。"""
        self._require_initialized("_schedule_save")
        if not self._writable:
            return
        with self._lock:
            self._pending_save = True
            # 取消已有的定时器，重新计时
            if self._save_timer is not None:
                try:
                    self._save_timer.cancel()
                except Exception:
                    pass
            self._save_timer = threading.Timer(self._save_interval, self._flush_save)
            self._save_timer.daemon = True
            self._save_timer.start()

    def save(self, instant: bool = False) -> None:
        """公开方法：请求一次保存

        Args:
            instant (bool): 是否立即保存（跳过延迟机制, 但会阻塞线程）
        """
        self._require_initialized("save")
        if not self._writable:
            return
        if instant:
            self._save_config()
        else:
            self._schedule_save()

    def _flush_save(self) -> None:
        """定时器回调：触发一次后台写盘信号。"""
        with self._lock:
            if not self._pending_save or not self._writable:
                return
            self._pending_save = False
            self._save_timer = None
            if self._writer_event is not None:
                self._writer_event.set()

    def flush(self) -> None:
        """立即将挂起的更改写入磁盘。"""
        if not self._initialized or not self._writable:
            return
        with self._lock:
            if self._save_timer is not None:
                try:
                    self._save_timer.cancel()
                except Exception:
                    pass
                self._save_timer = None
            pending = self._pending_save
            self._pending_save = False
        if pending:
            self._save_config()

    def _writer_loop(self) -> None:
        """后台写盘线程：收到事件后把当前config写入文件"""
        assert self._writer_event is not None
        while True:
            self._writer_event.wait()
            # 等待下一次（先清除再写盘，避免写盘期间的新信号被吞）
            self._writer_event.clear()
            try:
                self._save_config()
            except Exception as e:
                log.error(f"配置保存失败，错误信息：{e}")

    def just_load_config(self, path: Optional[Path | str] = None) -> None:
        """仅加载配置文件，不保存"""
        self._require_initialized("just_load_config")
        target = self.config_path if path is None else Path(path).resolve()
        try:
            with open(target, "r", encoding="utf-8") as file:
                loaded_config = self.yaml.load(file)
            if loaded_config:
                model = ConfigModel(**{**self._defaults, **loaded_config})
                queue_in_loaded_config = loaded_config.get("teams_active_queue")
                if queue_in_loaded_config is None:
                    normalized_queue = self._normalize_team_queue(
                        self.migrate_legacy_team_queue(model=model),
                        model=model,
                    )
                else:
                    normalized_queue = self._normalize_team_queue(queue_in_loaded_config, model=model)
                self._sync_legacy_team_state(normalized_queue, model=model)
                with self._lock:
                    self.config = model
        except FileNotFoundError:
            self._schedule_save()
        except Exception as e:
            log.error(f"配置文件{target}加载错误: {e}", exc_info=True)
            raise

    def unsaved_set_value(
        self, key: str, value: Any, *, config_obj: Optional[BaseModel | dict] = None, stacklevel: int = 2
    ):
        """仅设置配置项的值 不保存"""
        self._require_initialized("unsaved_set_value")
        if isinstance(value, (list, dict, set)):
            value = copy.deepcopy(value)
        if isinstance(config_obj, BaseModel):
            setattr(config_obj, key, value)
        elif isinstance(config_obj, dict):
            config_obj[key] = value
        else:
            setattr(self.config, key, value)

        # 防止 cdk 泄露
        if key == "mirrorchyan_cdk":
            value = "已加密"
        if config_obj:
            if isinstance(config_obj, dict):
                value_obj: BaseModel | None | Any = config_obj.get(key, None)
                if isinstance(value_obj, BaseModel):
                    cls = value_obj.__class__.__name__
                else:
                    cls = "None"
                log.debug(f"{cls}::{key} change to: {value}", stacklevel=stacklevel)
            else:
                log.debug(f"{config_obj.__class__.__name__}::{key} change to: {value}", stacklevel=stacklevel)
        else:
            log.debug(f"{key} change to: {value}", stacklevel=stacklevel)  # 增加设置修改的信息

    def _write_backup(self, model: ConfigModel, backup_path: Path) -> None:
        if not backup_path.exists():
            backup_path.mkdir(parents=True, exist_ok=True)
        now_time = localtime(time())
        files = [f for f in backup_path.iterdir() if f.is_file() and f.suffix == ".yaml"]
        if files:
            files.sort(key=self._backup_sort_key)
            # 确保上次保存的文件日期不同于今天，避免重复备份
            latest_time = localtime(self._backup_sort_key(files[-1]))
            if latest_time.tm_mday != now_time.tm_mday:
                backup_file = backup_path / f"config_{strftime('%Y%m%d_%H%M%S', now_time)}.yaml"
                with open(backup_file, "w", encoding="utf-8") as f:
                    self.yaml.dump(model.model_dump(), f)
            # 删除旧备份文件，保留最近的10个
            files = [f for f in backup_path.iterdir() if f.is_file() and f.suffix == ".yaml"]
            files.sort(key=self._backup_sort_key)
            while len(files) > 10:
                try:
                    files[0].unlink()
                    files.pop(0)
                except Exception as e:
                    log.error(f"删除旧备份文件 {files[0]} 失败: {e}")
                    break
        else:
            backup_file = backup_path / f"config_{strftime('%Y%m%d_%H%M%S', now_time)}.yaml"
            with open(backup_file, "w", encoding="utf-8") as f:
                self.yaml.dump(model.model_dump(), f)

    def backup_config(self) -> None:
        """备份当前配置到备份目录"""
        self._require_initialized("backup_config")
        if not self._writable:
            return
        self._write_backup(self.config, self.backup_path)

    def unsaved_del_key(self, key: str, *, config_obj: Optional[BaseModel | dict] = None):
        """仅删除配置项 不保存"""
        self._require_initialized("unsaved_del_key")
        if isinstance(config_obj, BaseModel):
            delattr(config_obj, key)
        elif isinstance(config_obj, dict):
            if key in config_obj:
                del config_obj[key]
        else:
            delattr(self.config, key)

    def del_key(self, key: str, *, config_obj: Optional[BaseModel | dict] = None):
        """删除配置项并保存"""
        self.unsaved_del_key(key, config_obj=config_obj)
        self._schedule_save()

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
        if name.startswith("__") and name.endswith("__"):
            raise AttributeError(name)
        self._require_initialized(name)
        if hasattr(self.config, name):
            return self.get_value(name)
        raise AttributeError(f"'{type(self).__name__}' 对象没有属性 ‘{name}'")


class Theme_pack_list:
    def __init__(
        self,
        example_path: str | Path,
        theme_pack_list_path: str | Path,
        theme_pack_weight_path: str | Path,
        *,
        writable: bool = True,
        _defer_init: bool = False,
    ):
        self.example_path = str(example_path)
        # 获取用户的配置文件路径
        self.theme_pack_list_path = str(theme_pack_list_path)
        self.theme_pack_weight_path = Path(theme_pack_weight_path)

        self.yaml = YAML()
        self._init_lock = threading.Lock()
        self._initialized = False
        self._writable = False
        self._config: dict | None = None
        self._team_configs: dict[Path, dict] = {}
        self._deleted_paths: set[Path] = set()

        if not _defer_init:
            self._initialize(writable=writable)

    @classmethod
    def _create_uninitialized(
        cls,
        example_path: str | Path,
        theme_pack_list_path: str | Path,
        theme_pack_weight_path: str | Path,
    ) -> "Theme_pack_list":
        return cls(example_path, theme_pack_list_path, theme_pack_weight_path, _defer_init=True)

    @property
    def is_initialized(self) -> bool:
        return self._initialized

    @property
    def is_writable(self) -> bool:
        self._require_initialized("is_writable")
        return self._writable

    @property
    def config(self) -> dict:
        self._require_initialized("config")
        assert self._config is not None
        return self._config

    def _require_initialized(self, accessor: str | None = None) -> None:
        if not self._initialized:
            if accessor:
                raise RuntimeError(f"主题包名单尚未初始化，访问 {accessor!r} 前需要先调用 init_config()")
            raise RuntimeError("主题包名单尚未初始化，访问主题包名单前需要先调用 init_config()")

    def _initialize(self, *, writable: bool = True) -> None:
        writable = bool(writable)
        with self._init_lock:
            if self._initialized:
                if self._writable != writable:
                    raise RuntimeError(
                        f"主题包名单已以 writable={self._writable} 初始化，禁止重复初始化为 writable={writable}"
                    )
                return
            prepared = self._prepare(writable=writable)
            self._persist_prepared(prepared)
            self._activate_prepared(prepared)

    def _prepare(self, *, writable: bool) -> _PreparedThemePack:
        example_path = Path(self.example_path).resolve()
        theme_pack_list_path = Path(self.theme_pack_list_path).resolve()
        theme_pack_weight_path = self.theme_pack_weight_path.resolve()

        # 读取默认配置作为同步模板
        default_config = self._load_default_config(example_path)
        # 先同步全局和队伍配置文件，再从全局配置文件加载 self.config
        global_config, team_configs, pending_writes = self._sync_team_weight_configs(
            default_config,
            theme_pack_list_path=theme_pack_list_path,
            theme_pack_weight_path=theme_pack_weight_path,
        )
        return _PreparedThemePack(
            writable=writable,
            example_path=str(example_path),
            theme_pack_list_path=str(theme_pack_list_path),
            theme_pack_weight_path=theme_pack_weight_path,
            config=global_config,
            team_configs=team_configs,
            pending_writes=pending_writes,
        )

    def _persist_prepared(self, prepared: _PreparedThemePack) -> None:
        if not prepared.writable:
            return
        for target_path, config_data in prepared.pending_writes:
            self._write_yaml_file(target_path, config_data)

    def _activate_prepared(self, prepared: _PreparedThemePack) -> None:
        self.example_path = prepared.example_path
        self.theme_pack_list_path = prepared.theme_pack_list_path
        self.theme_pack_weight_path = prepared.theme_pack_weight_path
        self._config = prepared.config
        self._team_configs = prepared.team_configs
        self._deleted_paths = set()
        self._writable = prepared.writable
        self._initialized = True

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
        self._require_initialized("build_team_weight_path")
        return str(Path(self.theme_pack_weight_path) / f"theme_pack_weight_team_{team_num}.yaml")

    def load_team_weight_config(self, team_num: int) -> dict | None:
        """读取指定队伍的主题包权重配置。"""
        self._require_initialized("load_team_weight_config")
        if team_num < 1:
            return None
        return self.load_config(self.build_team_weight_path(team_num))

    def save_team_weight_config(self, team_num: int, config_data: dict) -> None:
        """将权重配置保存到指定队伍（只读模式下仅更新内存，不写盘）。"""
        self._require_initialized("save_team_weight_config")
        if team_num < 1:
            return
        self.save_config(path=self.build_team_weight_path(team_num), config_data=config_data)

    def delete_team_weight_config(self, team_num: int) -> None:
        """删除指定队伍的自定义主题包权重配置文件。"""
        self._require_initialized("delete_team_weight_config")
        if team_num < 1:
            return

        path = Path(self.build_team_weight_path(team_num)).resolve()
        self._team_configs.pop(path, None)
        self._deleted_paths.add(path)
        if self._writable and path.exists():
            path.unlink()

    def set_team_weight_config_from_team(self, target_team_num: int, source_team_num: int) -> None:
        """将 source 队伍的自定义主题包权重配置写入到 target 队伍。"""
        self._require_initialized("set_team_weight_config_from_team")
        if target_team_num < 1 or source_team_num < 1:
            return
        if target_team_num == source_team_num:
            return

        source_config = self.load_team_weight_config(source_team_num)
        if source_config is None:
            return
        self.save_team_weight_config(target_team_num, source_config)

    def create_team_weight_config(self, team_num: int) -> None:
        """创建指定队伍的自定义主题包权重配置文件（若不存在）。"""
        self._require_initialized("create_team_weight_config")
        if team_num < 1:
            return

        target_path = Path(self.build_team_weight_path(team_num)).resolve()
        if target_path in self._team_configs:
            return
        if target_path not in self._deleted_paths and target_path.exists():
            return

        self.save_config(path=str(target_path), config_data=copy.deepcopy(self.config))

    def _sync_team_weight_configs(
        self,
        default_config: dict,
        *,
        theme_pack_list_path: Path,
        theme_pack_weight_path: Path,
    ) -> tuple[dict, dict[Path, dict], list[tuple[Path, dict]]]:
        """初始化时同步全局与已存在的队伍主题包权重配置（纯内存计算，返回待落盘列表）。"""
        pending_writes: list[tuple[Path, dict]] = []
        global_loaded_config = self._read_yaml_optional(theme_pack_list_path)
        if global_loaded_config is None:
            global_config = copy.deepcopy(default_config)
            pending_writes.append((theme_pack_list_path, copy.deepcopy(global_config)))
        else:
            global_config = copy.deepcopy(default_config)
            self._update_config(global_config, global_loaded_config)
            if global_config != global_loaded_config:
                pending_writes.append((theme_pack_list_path, copy.deepcopy(global_config)))

        team_configs: dict[Path, dict] = {}
        if theme_pack_weight_path.exists():
            for team_weight_path in sorted(
                theme_pack_weight_path.glob("theme_pack_weight_team_*.yaml"), key=lambda item: item.name
            ):
                resolved = team_weight_path.resolve()
                loaded_config = self._read_yaml_optional(resolved)
                if not loaded_config:
                    continue

                merged_config = copy.deepcopy(default_config)
                self._update_config(merged_config, loaded_config)
                team_configs[resolved] = merged_config
                if merged_config != loaded_config:
                    pending_writes.append((resolved, copy.deepcopy(merged_config)))

        return global_config, team_configs, pending_writes

    def get_effective_theme_pack_list(
        self, hard_mode: bool, language: str | None, team_num: int, use_custom_theme_pack_weight: bool
    ) -> dict[str, int]:
        """获取当前生效的主题包名单，考虑难度、语言、队伍和是否启用自定义权重等因素"""
        setting_keys = self.build_setting_key(hard_mode, language)
        theme_pack_list: dict[str, int] = {}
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

        effective_list: dict[str, int] = {}
        for key in setting_keys:
            effective_list.update(loaded_data.get(key, self.config.get(key, {})))
        log.debug(f"已加载自定义权重。path={custom_path}, keys={setting_keys}, count={len(effective_list)}")
        return effective_list

    def _load_default_config(self, example_path: str | Path) -> dict:
        """加载默认配置信息"""
        try:
            with open(example_path, "r", encoding="utf-8") as file:
                return self.yaml.load(file) or {}
        except FileNotFoundError:
            log.error(f"默认主题包配置文件未找到: {example_path}")
            raise

    def _read_yaml_optional(self, path: Path) -> dict | None:
        try:
            with open(path, "r", encoding="utf-8") as file:
                return self.yaml.load(file) or {}
        except FileNotFoundError:
            return None
        except Exception as e:
            log.error(f"配置文件{path}加载错误: {e}", exc_info=True)
            raise

    def _write_yaml_file(self, path: Path, config_data: dict) -> None:
        # 确保父目录存在,如果不存在则自动创建
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "w", encoding="utf-8") as file:
            self.yaml.dump(config_data, file)

    def load_config(self, path: str | Path) -> dict | None:
        """纯加载函数：从 path 读取并返回配置内容；只读模式下优先返回内存合并结果"""
        self._require_initialized("load_config")
        target = Path(path).resolve()
        if not self._writable:
            if target == Path(self.theme_pack_list_path).resolve():
                return copy.deepcopy(self.config)
            if target in self._deleted_paths:
                return None
            if target in self._team_configs:
                return copy.deepcopy(self._team_configs[target])
        return self._read_yaml_optional(target)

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

    def save_config(self, path: str | Path, config_data: dict | None) -> None:
        """保存配置到指定路径，config_data是要保存的配置内容，path是保存路径"""
        self._require_initialized("save_config")
        data = copy.deepcopy(self.config if config_data is None else config_data)
        target = Path(path).resolve()
        if target == Path(self.theme_pack_list_path).resolve():
            self.config.clear()
            self.config.update(data)
        else:
            self._team_configs[target] = data
            self._deleted_paths.discard(target)
        if self._writable:
            self._write_yaml_file(target, data)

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
        if attr.startswith("__") and attr.endswith("__"):
            raise AttributeError(attr)
        self._require_initialized(attr)
        if attr in self.config:
            value = self.config[attr]
            if isinstance(value, (list, dict, set)):
                return copy.deepcopy(value)
            return value
        raise AttributeError(f"'{type(self).__name__}' 对象没有属性 ‘{attr}'")
