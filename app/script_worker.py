"""脚本子进程：由界面进程以 `main.py --script-worker <模块:函数> <管道 handle>` 启动，跑完一次就退出。

和界面进程之间通过 multiprocessing 管道传消息（见 app/script_process.py）：
子进程 → 界面：("log", LogRecord)、("signal", 信号名, 参数)、("hdr_warning",)、("config", 改动)、("paused", bool)
界面 → 子进程：("toggle_pause",)、("hdr_ack",)、("config", 改动)
"""

import copy
import importlib
import logging
import os
import sys
import threading
from functools import partial
from multiprocessing.connection import PipeConnection
from typing import Any


class _Channel:
    # 不能用 stdin/stdout 传消息：一个线程阻塞读同步 pipe 时，之后首次加载的 DLL（如 numpy）
    # 初始化 CRT 会查询 std handle 并跟着卡住。multiprocessing 的管道是 overlapped I/O，没有这个问题。
    def __init__(self, handle: int) -> None:
        self._conn = PipeConnection(handle)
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
        # 同 QueueHandler.prepare：先格式化好（含异常堆栈），去掉可能无法 pickle 的 args 和 exc_info。
        record = copy.copy(record)
        record.msg = self.format(record)
        record.args = None
        record.exc_info = None
        record.exc_text = None
        record.stack_info = None
        self._channel.send(("log", record))


class _Worker:
    def __init__(self, channel: _Channel) -> None:
        self._channel = channel
        self._hdr_acknowledged: threading.Event | None = None

    def forward_mediator(self) -> None:
        from PySide6.QtCore import Qt, Signal

        from app import mediator
        from app.mediator import Mediator

        # 子进程没有事件循环，必须直连，否则从脚本线程发出的信号永远不会送达。
        direct = Qt.ConnectionType.DirectConnection
        for name, attr in vars(Mediator).items():
            if isinstance(attr, Signal) and name != "hdr_warning":
                getattr(mediator, name).connect(partial(self._forward_signal, name), direct)
        mediator.hdr_warning.connect(self._forward_hdr_warning, direct)

    def _forward_signal(self, name: str, *args: Any) -> None:
        self._channel.send(("signal", name, args))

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


def worker_main(target: str, handle: int) -> None:
    channel = _Channel(handle)
    log = logging.getLogger("AALC")
    log.setLevel(logging.DEBUG)
    log.addHandler(_ForwardLogHandler(channel))

    from module.config import cfg

    cfg.redirect_saves(lambda changes: channel.send(("config", changes)))

    worker = _Worker(channel)
    worker.forward_mediator()
    threading.Thread(target=worker.serve_commands, name="ScriptCommands", daemon=True).start()

    exit_code = 0
    try:
        module_name, func_name = target.split(":")
        getattr(importlib.import_module(module_name), func_name)()
    except BaseException:
        log.exception("脚本子进程异常退出")
        exit_code = 1
    finally:
        cfg.flush()
        if sys.stdout is not None:
            sys.stdout.flush()
    # 跳过解释器正常退出：MuMu 截图线程池等非守护线程卡住时会让进程一直不退出。
    os._exit(exit_code)
