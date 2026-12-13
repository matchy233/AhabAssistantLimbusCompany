"""单次运行的配置快照：开始运行时从 cfg 取一份，之后整轮任务只读它。

快照 = config.yaml 中的设置 + 会话覆盖 + 本次运行自己的覆盖（如定时任务的任务开关与结束后操作）。
它不写盘、不导入 Qt；运行期间在界面上改设置，或其他进程保存 config.yaml，都不影响已经开始的这一轮。
source 的取值与 #1039 的 RunPlan.source 一致："manual"、"cli"、"schedule:<schedule_id>"。
"""

from __future__ import annotations

import copy
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from module.after_completion_types import (
    autodaily_exit_to_after_completion_config,
    normalize_after_completion_config,
)

from .config import FLAG_PERMANENT, TEMPORARY_FLAG_KEYS, Config
from .config_typing import ConfigModel

# 顺序与 autodaily*_task 列表中的四个开关一一对应
RUN_TASK_KEYS = ("daily_task", "get_reward", "buy_enkephalin", "mirror")
SCHEDULE_IDS = ("autodaily", "autodaily2", "autodaily3", "autodaily4")


@dataclass(frozen=True)
class RunConfig:
    _settings: ConfigModel = field(repr=False)
    source: str = "manual"

    @classmethod
    def capture(cls, cfg: Config, *, source: str = "manual", overrides: Mapping[str, Any] | None = None) -> RunConfig:
        """取当前生效设置的快照，再叠加只属于这一轮的 overrides（按字段类型校验，未知键抛 KeyError）"""
        settings = cfg.effective_settings()
        for key, value in (overrides or {}).items():
            if key not in ConfigModel.model_fields:
                raise KeyError(f"没有设置项 {key!r}")
            setattr(settings, key, copy.deepcopy(value))
        return cls(settings, source)

    @classmethod
    def for_schedule(cls, cfg: Config, schedule_id: str) -> RunConfig:
        """定时任务的快照：任务开关与结束后操作取自该定时任务自己的设置，不改动主界面的设置"""
        if schedule_id not in SCHEDULE_IDS:
            raise ValueError(f"未知的定时任务 {schedule_id!r}")
        actions, power_action = autodaily_exit_to_after_completion_config(cfg.get_value(f"{schedule_id}_task_exit"))
        # 列表比任务种类短时，没列出的任务视为关闭
        overrides: dict[str, Any] = dict.fromkeys(RUN_TASK_KEYS, False)
        overrides.update(zip(RUN_TASK_KEYS, map(bool, cfg.get_value(f"{schedule_id}_task"))))
        overrides["after_completion_actions"] = actions
        overrides["after_completion_power_action"] = power_action
        # 与 #1039 的 reset_session_flags 一致：定时任务不继承界面上“仅本次”的勾选，只看是否永久开启
        for key in TEMPORARY_FLAG_KEYS:
            overrides[key] = FLAG_PERMANENT if getattr(cfg.config, key) == FLAG_PERMANENT else False
        return cls.capture(cfg, source=f"schedule:{schedule_id}", overrides=overrides)

    @property
    def is_schedule(self) -> bool:
        return self.source.startswith("schedule:")

    @property
    def after_completion(self) -> tuple[list[str], str]:
        return normalize_after_completion_config(
            self._settings.after_completion_actions, self._settings.after_completion_power_action
        )

    def get_value(self, key: str, default: Any = None) -> Any:
        return copy.deepcopy(getattr(self._settings, key, default))

    def __getattr__(self, name: str) -> Any:
        if name not in ConfigModel.model_fields:
            raise AttributeError(name)
        return self.get_value(name)
