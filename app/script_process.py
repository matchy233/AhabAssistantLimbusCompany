"""在子进程里跑一次脚本。停止 = 结束子进程，不需要脚本配合。

消息格式见 app/script_worker.py。
"""

import os
import subprocess
import sys
import threading
from multiprocessing import Pipe
from multiprocessing.connection import PipeConnection
from pathlib import Path
from typing import IO, Any

from PySide6.QtCore import QObject, Signal

from app import mediator
from module.config import cfg
from module.logger import log

DEFAULT_TARGET = "tasks.base.script_task_scheme:run_script"


def _worker_command(target: str) -> list[str]:
    if getattr(sys, "frozen", False):
        return [sys.executable, "--script-worker", target]
    main_py = Path(__file__).resolve().parents[1] / "main.py"
    return [sys.executable, str(main_py), "--script-worker", target]


class _HdrAcknowledgement(threading.Event):
    """交给界面的 HDR 提示框；用户确认后通知子进程继续。"""

    def __init__(self, script: "ScriptProcess") -> None:
        super().__init__()
        self._script = script

    def set(self) -> None:
        super().set()
        self._script._send(("hdr_ack",))


class ScriptProcess(QObject):
    finished = Signal(object)  # 发出信号的 ScriptProcess 本身
    paused_changed = Signal(bool)
    _received = Signal(tuple)

    def __init__(self, target: str = DEFAULT_TARGET, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._target = target
        self._process: subprocess.Popen[bytes] | None = None
        self._conn: PipeConnection | None = None
        self._send_lock = threading.Lock()
        self.paused = False
        self._received.connect(self._handle_message)

    def start(self) -> None:
        # 子进程启动时从 config.yaml 读配置，先把还没写盘的改动写下去。
        cfg.flush()
        conn, child_conn = Pipe()
        handle = child_conn.fileno()
        os.set_handle_inheritable(handle, True)
        try:
            process = subprocess.Popen(
                [*_worker_command(self._target), str(handle)],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                # 只让子进程继承管道这一个 handle（外加标准输入输出）。
                startupinfo=subprocess.STARTUPINFO(lpAttributeList={"handle_list": [handle]}),
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
        finally:
            child_conn.close()
        assert process.stdout
        self._process = process
        self._conn = conn
        cfg.set_change_listener(self._forward_config_change)
        threading.Thread(
            target=self._read_messages, args=(process, conn), name="ScriptProcessReader", daemon=True
        ).start()
        threading.Thread(
            target=self._read_output, args=(process.stdout,), name="ScriptProcessOutput", daemon=True
        ).start()

    def is_running(self) -> bool:
        return self._process is not None and self._process.poll() is None

    def stop(self) -> None:
        if self._process is not None and self._process.poll() is None:
            self._process.kill()

    def toggle_pause(self) -> None:
        self._send(("toggle_pause",))

    def _send(self, message: tuple[Any, ...]) -> None:
        with self._send_lock:
            if self._conn is None:
                return
            try:
                self._conn.send(message)
            except OSError:
                pass  # 子进程已经退出

    def _forward_config_change(self, key: str, value: Any) -> None:
        self._send(("config", {key: value}))

    def _read_messages(self, process: subprocess.Popen[bytes], conn: PipeConnection) -> None:
        while True:
            try:
                message = conn.recv()
            except (EOFError, OSError):
                break
            if message[0] == "log":
                log.handle(message[1])
            else:
                self._received.emit(message)
        self._received.emit(("exit", process.wait()))

    def _read_output(self, output: IO[bytes]) -> None:
        for line in output:
            text = line.decode("utf-8", errors="replace").rstrip()
            if text:
                log.debug(f"脚本子进程输出: {text}")

    def _handle_message(self, message: tuple[Any, ...]) -> None:
        kind = message[0]
        if kind == "signal":
            getattr(mediator, message[1]).emit(*message[2])
        elif kind == "config":
            cfg.apply_changes(message[1])
        elif kind == "paused":
            self.paused = message[1]
            self.paused_changed.emit(self.paused)
        elif kind == "hdr_warning":
            mediator.hdr_warning.emit(_HdrAcknowledgement(self))
        elif kind == "exit":
            cfg.remove_change_listener(self._forward_config_change)
            with self._send_lock:
                if self._conn is not None:
                    self._conn.close()
                    self._conn = None
            self.paused = False
            log.debug(f"脚本子进程已退出，返回码 {message[1]}")
            self.finished.emit(self)
