"""一轮运行中每一局镜牢打困难还是普通。

RunConfig 是开始时冻结的快照，而自动困牢的剩余次数在运行中会变（用掉一次、跨入新周期），
所以“本局是否困难”不能只看快照里的 hard_mirror，由这里按快照 + 实时次数决定：

- 永久开启（hard_mirror == 2）：一直打困难；
- 本轮开启：快照里勾选了“仅本次”，或开启了自动困牢且本周期还有剩余次数；
  运行中跨入新周期时开启，用掉本周期最后一次时关闭。

自动困牢只改运行时状态文件里的次数与切换时间，以及本轮的判断，不碰全局会话覆盖里的
“仅本次”困牢（无论手动还是定时运行）。这个覆盖只属于用户在主界面的显式勾选：自动困牢若也写它，
次数被别处（定时任务、其他进程、设置页）用完后就没有人清掉它，之后每次手动运行都会被锁在困难模式。
"""

from __future__ import annotations

from datetime import datetime

from module.config.config import FLAG_PERMANENT, Config
from module.config.run_config import RunConfig
from module.config.runtime_state import DEFAULT_TIMESTAMP
from module.logger import log
from utils.utils import check_hard_mirror_time


class HardMirrorSwitch:
    def __init__(self, run: RunConfig, cfg: Config):
        self._run = run
        self._cfg = cfg
        self._permanent = run.hard_mirror == FLAG_PERMANENT
        self._this_run = bool(run.hard_mirror) or (run.auto_hard_mirror and cfg.hard_mirror_chance > 0)

    @property
    def hard(self) -> bool:
        return self._permanent or self._this_run

    def prepare_start(self) -> None:
        """启动前调用：首次使用自动困牢时记下起始时间，并检查是否跨入新周期"""
        if not self._run.auto_hard_mirror:
            return
        if self._cfg.last_auto_change == DEFAULT_TIMESTAMP:
            self._cfg.set_value("last_auto_change", datetime.now().timestamp())
        self.check_new_period()
        if self._cfg.hard_mirror_chance > 0:
            log.debug(f"困难镜牢模式启用中，剩余次数：{self._cfg.hard_mirror_chance}")

    def check_new_period(self) -> None:
        """开启自动困牢时，若已跨入新的困牢周期，重置剩余次数并在本轮打困难"""
        if self._run.auto_hard_mirror and check_hard_mirror_time(self._cfg.last_auto_change):
            log.info("检测到新的困牢周期，自动切换困难镜牢，设置困牢次数为3")
            self._cfg.start_hard_mirror_period(datetime.now().timestamp(), update_session_override=False)
            self._this_run = True

    def finish_one_run(self) -> None:
        """完成一局后调用：开启自动困牢时，困难局扣减一次剩余次数，用完后本轮之后打普通"""
        if self.hard and self._run.auto_hard_mirror and self._cfg.use_hard_mirror_chance(update_session_override=False):
            self._this_run = False
