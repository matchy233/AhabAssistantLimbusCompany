"""一轮运行中每一局镜牢打困难还是普通。

RunConfig 是开始时冻结的快照，而自动困牢的剩余次数在运行中会变（用掉一次、跨入新周期），
所以“本局是否困难”不能只看快照里的 hard_mirror，由这里按快照 + 实时剩余次数决定：
快照里勾了 hard_mirror（永久或“仅本次”），或开启了自动困牢且本周期还有剩余次数，就打困难。

自动困牢只扣运行时状态文件里的剩余次数，不碰全局会话覆盖里的“仅本次”困牢。
定时任务的快照不带“仅本次”勾选，所以定时任务里的困难镜牢只由永久开启和剩余次数决定。
"""

from __future__ import annotations

from module.config.config import Config
from module.config.run_config import RunConfig


class HardMirrorSwitch:
    def __init__(self, run: RunConfig, cfg: Config):
        self._run = run
        self._cfg = cfg

    @property
    def hard(self) -> bool:
        return bool(self._run.hard_mirror) or (
            self._run.auto_hard_mirror and self._cfg.remaining_hard_mirror_chances() > 0
        )

    def finish_one_run(self, hard: bool) -> None:
        """完成一局后调用：开启自动困牢时，困难局扣减一次本周期剩余次数"""
        if hard and self._run.auto_hard_mirror:
            self._cfg.consume_hard_mirror_chance()
