"""命令行 ``start [--exit autodaily*|<0..8>]`` 的解析，以及据此生成本轮运行的 RunConfig（不依赖 Qt）。

定时任务与命令行启动只生成各自的 RunConfig 快照，不改主界面的勾选、结束后操作与 config.yaml。
命名与边界处理与 #1039 的 ``module/start_command.py`` 保持一致。
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from module.after_completion_types import LEGACY_AFTER_COMPLETION_TO_CONFIG, POWER_ACTION_NONE
from module.config.config import Config
from module.config.run_config import SCHEDULE_IDS, RunConfig
from module.logger import log

# --exit 后缺少值或不是数字时的旧行为：退出 AALC
DEFAULT_EXIT_TYPE = 5


@dataclass(frozen=True)
class StartRequest:
    start: bool = False
    schedule_id: str | None = None
    """--exit 后跟 autodaily* 时的定时任务名，只能是 SCHEDULE_IDS 之一"""
    after_completion: tuple[list[str], str] | None = None
    """--exit 后跟数字时对应的结束后操作；None 表示沿用当前设置"""

    def __post_init__(self) -> None:
        if self.schedule_id is not None and self.schedule_id not in SCHEDULE_IDS:
            raise ValueError(f"未知的定时任务 {self.schedule_id!r}")


def _legacy_exit_to_after_completion(exit_type: int) -> tuple[list[str], str]:
    actions, power_action = LEGACY_AFTER_COMPLETION_TO_CONFIG.get(exit_type, ((), POWER_ACTION_NONE))
    return [action.value for action in actions], power_action.value


def _parse_exit_value(value: str | None) -> tuple[int, bool]:
    """返回 (退出类型, 是否消耗了这个参数)"""
    try:
        exit_type = int(value) if value is not None else None
    except ValueError:
        exit_type = None
    if exit_type is None:
        log.info("命令行参数 --exit 后缺少退出类型，默认为5, 即退出AALC")
        return DEFAULT_EXIT_TYPE, False
    if not 0 <= exit_type <= 8:
        log.error(f'命令行参数 --exit 后输入值"{value}"越界')
        return 0, True
    return exit_type, True


def parse_start_command(argv: Sequence[str]) -> StartRequest:
    """解析完整的 argv（argv[0] 是程序路径）；--exit 只在 start 之后才生效。

    定时任务名不存在时记录错误并返回不启动的请求：这样的请求不会排队，
    也就不会挂起正在运行的任务原定的结束后操作。
    """
    start = False
    schedule_id = None
    after_completion = None
    args = list(argv[1:])
    index = 0
    while index < len(args):
        arg = args[index]
        index += 1
        if arg == "start":
            start = True
        elif arg == "--exit" and start:
            value = args[index] if index < len(args) else None
            if value is not None and value.startswith("autodaily"):
                if value not in SCHEDULE_IDS:
                    log.error(f"找不到定时任务 {value}，本次启动已跳过")
                    return StartRequest()
                schedule_id = value
                index += 1
                continue
            exit_type, consumed = _parse_exit_value(value)
            index += int(consumed)
            after_completion = _legacy_exit_to_after_completion(exit_type)
    return StartRequest(start=start, schedule_id=schedule_id, after_completion=after_completion)


def run_config_for_request(cfg: Config, request: StartRequest) -> RunConfig:
    """按启动请求生成本轮 RunConfig"""
    if request.schedule_id is not None:
        return RunConfig.for_schedule(cfg, request.schedule_id)
    overrides = None
    if request.after_completion is not None:
        actions, power_action = request.after_completion
        overrides = {"after_completion_actions": actions, "after_completion_power_action": power_action}
    return RunConfig.capture(cfg, source="cli", overrides=overrides)
