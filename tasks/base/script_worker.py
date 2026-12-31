"""脚本子进程：由界面进程以 `main.py --script-worker <模块:函数> <管道 handle>` 启动，跑完一次就退出。

这里不 import app，子进程不加载 Qt。和界面进程之间通过 multiprocessing 管道传消息（见 app/workers/script_process.py）：
子进程 → 界面：("log", LogRecord)、("hook", TaskHooks 字段名, 参数)、("hdr_warning",)、
               ("request_focus",)、("stop",)、("kill",)、("config", 改动)、("paused", bool)
界面 → 子进程：("toggle_pause",)、("hdr_ack",)、("config", 改动)
"""

import copy
import importlib
import logging
import os
import pickle
import sys
import threading
from time import sleep
from typing import Any

from tasks.base.task_hooks import TaskHooks

if sys.platform != "win32":
    from multiprocessing.connection import Connection as PipeEnd
else:
    from multiprocessing.connection import PipeConnection as PipeEnd


class _Channel:
    # 不能用 stdin/stdout 传消息：一个线程阻塞读同步 pipe 时，之后首次加载的 DLL（如 numpy）
    # 初始化 CRT 会查询 std handle 并跟着卡住。multiprocessing 的管道是 overlapped I/O，没有这个问题。
    def __init__(self, handle: int) -> None:
        self._conn = PipeEnd(handle)
        self._lock = threading.Lock()

    def send(self, message: tuple[Any, ...]) -> None:
        try:
            with self._lock:
                self._conn.send(message)
        except OSError:
            os._exit(1)

    def receive(self) -> tuple[Any, ...]:
        try:
            return self._conn.recv()
        except (EOFError, OSError):
            # 界面进程已经退出，不再有人接收结果。
            os._exit(1)


class _ForwardLogHandler(logging.Handler):
    def __init__(self, channel: _Channel) -> None:
        super().__init__()
        self._channel = channel

    def emit(self, record: logging.LogRecord) -> None:
        # 界面进程按 msg 模板翻译日志，所以尽量原样保留 msg 和 args；异常堆栈先格式化成文本。
        record = copy.copy(record)
        if record.exc_info:
            record.exc_text = logging.Formatter().formatException(record.exc_info)
            record.exc_info = None
        try:
            pickle.dumps(record.args)
        except Exception:
            record.msg = record.getMessage()
            record.args = None
        self._channel.send(("log", record))


class _Worker:
    def __init__(self, channel: _Channel) -> None:
        self._channel = channel
        self._hdr_acknowledged: threading.Event | None = None

    def task_hooks(self) -> TaskHooks:
        def forward(name: str):
            return lambda *args: self._channel.send(("hook", name, args))

        return TaskHooks(
            on_hdr_warning=self._forward_hdr_warning,
            on_mirror_progress=forward("on_mirror_progress"),
            on_mirror_finished=forward("on_mirror_finished"),
            on_task_completed=forward("on_task_completed"),
            on_enkephalin_stall=forward("on_enkephalin_stall"),
        )

    def _forward_hdr_warning(self, acknowledged: threading.Event) -> None:
        self._hdr_acknowledged = acknowledged
        self._channel.send(("hdr_warning",))

    def serve_commands(self) -> None:
        while True:
            message = self._channel.receive()
            kind = message[0]
            if kind == "toggle_pause":
                from module.automation import auto

                auto.set_pause()
                self._channel.send(("paused", auto.check_pause()))
            elif kind == "hdr_ack" and self._hdr_acknowledged is not None:
                self._hdr_acknowledged.set()
            elif kind == "config":
                from module.config import cfg

                cfg.apply_changes(message[1])


def run_script(channel: _Channel, hooks: TaskHooks) -> None:
    # 业务模块在这里才 import：worker_main 挂好日志 handler 之后再加载，它们 import 期打的日志才不会丢。
    from module.config import cfg
    from module.logger import log
    from module.my_error.my_error import (
        backMainWinError,
        cannotOperateGameError,
        netWorkUnstableError,
        notWaitError,
        unableToFindTeamError,
        unexpectNumError,
        userStopError,
        withOutAdminError,
        withOutGameWinError,
        withOutPicError,
    )
    from module.system_actions import apply_power_keep_awake
    from tasks.base.script_task_scheme import script_task

    keep_awake_enabled = bool(cfg.get_value("experimental_keep_screen_awake", False))
    try:
        if keep_awake_enabled:
            apply_power_keep_awake(True)
        if script_task(hooks=hooks) == 0:
            channel.send(("kill",))
    except (
        ConnectionError,
        userStopError,
        unableToFindTeamError,
        unexpectNumError,
        cannotOperateGameError,
        netWorkUnstableError,
        backMainWinError,
        withOutGameWinError,
        notWaitError,
        withOutPicError,
        withOutAdminError,
    ):
        pass
    except Exception:
        log.exception("脚本执行失败")
    finally:
        if keep_awake_enabled:
            # 先切回 AALC 再释放防息屏，避免游戏仍持有前台时继续阻止息屏。
            channel.send(("request_focus",))
            sleep(0.8)  # 覆盖 WinRT toast 异步归还焦点（延迟约 600ms），再释放防息屏
            apply_power_keep_awake(False)


def worker_main(target: str, handle: int) -> None:
    channel = _Channel(handle)
    log = logging.getLogger("AALC")
    log.setLevel(logging.DEBUG)
    log.addHandler(_ForwardLogHandler(channel))

    from module.config import cfg
    from module.game_and_screen import screen
    from tasks.base.task_hooks import set_task_hooks

    cfg.start_sync(lambda changes: channel.send(("config", changes)))
    screen.set_stop_callback(lambda: channel.send(("stop",)))
    worker = _Worker(channel)
    hooks = worker.task_hooks()
    set_task_hooks(hooks)
    threading.Thread(target=worker.serve_commands, name="ScriptCommands", daemon=True).start()

    exit_code = 0
    try:
        module_name, func_name = target.split(":")
        getattr(importlib.import_module(module_name), func_name)(channel, hooks)
    except BaseException:
        log.exception("脚本子进程异常退出")
        exit_code = 1
    finally:
        cfg.flush()
        if sys.stdout is not None:
            sys.stdout.flush()
    # 跳过解释器正常退出：MuMu 截图线程池等非守护线程卡住时会让进程一直不退出。
    os._exit(exit_code)
