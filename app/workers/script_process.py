"""在子进程里跑一次主任务。停止 = 结束子进程，不需要脚本配合。

消息格式见 tasks/base/script_worker.py。
"""

from __future__ import annotations

import os
import subprocess
import sys
import threading
from multiprocessing.connection import Pipe
from pathlib import Path
from threading import Event
from typing import IO, Any

from PySide6.QtCore import QT_TRANSLATE_NOOP, QObject, Signal

from app import mediator
from app.windows_toast import TemplateToast, send_toast
from module.config import cfg
from module.config.config import ConfigChanges
from module.logger import log
from tasks.base.script_worker import PipeEnd
from tasks.base.task_hooks import TaskHooks

DEFAULT_TARGET = "tasks.base.script_worker:run_script"


def _on_hdr_warning(acknowledged: Event) -> None:
    mediator.hdr_warning.emit(acknowledged)


def _on_mirror_progress(finished: int, remaining: int) -> None:
    mediator.mirror_signal.emit(finished, remaining)


def _on_mirror_finished() -> None:
    mediator.mirror_bar_kill_signal.emit()


def _on_task_completed(run_time: str) -> None:
    QT_TRANSLATE_NOOP("WindowsToast", "AALC 运行结束")
    QT_TRANSLATE_NOOP("WindowsToast", "所有任务已完成")
    send_toast(
        "AALC 运行结束",
        ["所有任务已完成", run_time],
        template=TemplateToast.NormalTemplate,
    )


def _on_enkephalin_stall(message: str) -> None:
    mediator.link_start.emit()
    mediator.warning.emit(message)


def create_ui_task_hooks() -> TaskHooks:
    """构建将无头任务事件转发至主窗口与系统通知的回调集合。"""
    return TaskHooks(
        on_hdr_warning=_on_hdr_warning,
        on_mirror_progress=_on_mirror_progress,
        on_mirror_finished=_on_mirror_finished,
        on_task_completed=_on_task_completed,
        on_enkephalin_stall=_on_enkephalin_stall,
    )


def _worker_command(target: str, handle: int) -> list[str]:
    if getattr(sys, "frozen", False):
        return [sys.executable, "--script-worker", target, str(handle)]
    main_py = Path(__file__).resolve().parents[2] / "main.py"
    return [sys.executable, str(main_py), "--script-worker", target, str(handle)]


class _HdrAcknowledgement(Event):
    """交给界面的 HDR 提示框；用户确认后通知子进程继续。"""

    def __init__(self, script: ScriptProcess) -> None:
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
        self._hooks = create_ui_task_hooks()
        self._process: subprocess.Popen[bytes] | None = None
        self._conn: PipeEnd | None = None
        self._send_lock = threading.Lock()
        self._stopped = False
        self.paused = False
        self._received.connect(self._handle_message)

    def start(self) -> None:
        # 子进程启动时从 config.yaml 读配置，先把还没写盘的改动写下去。
        cfg.flush()
        conn, child_conn = Pipe()
        handle = child_conn.fileno()
        # 只让子进程继承管道这一个 handle（外加标准输入输出）。
        startupinfo, creationflags, pass_fds = None, 0, ()
        if sys.platform == "win32":
            os.set_handle_inheritable(handle, True)
            startupinfo = subprocess.STARTUPINFO(lpAttributeList={"handle_list": [handle]})
            creationflags = subprocess.CREATE_NO_WINDOW
        else:
            pass_fds = (handle,)
        try:
            process = subprocess.Popen(
                _worker_command(self._target, handle),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                startupinfo=startupinfo,
                creationflags=creationflags,
                pass_fds=pass_fds,
            )
        finally:
            child_conn.close()
        assert process.stdout
        self._process = process
        self._conn = conn
        cfg.start_sync(self._send_config)
        threading.Thread(
            target=self._read_messages, args=(process, conn), name="ScriptProcessReader", daemon=True
        ).start()
        threading.Thread(
            target=self._read_output, args=(process.stdout,), name="ScriptProcessOutput", daemon=True
        ).start()

    def is_running(self) -> bool:
        return self._process is not None and self._process.poll() is None

    def stop(self) -> None:
        self._stopped = True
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

    def _send_config(self, changes: ConfigChanges) -> None:
        self._send(("config", changes))

    def _read_messages(self, process: subprocess.Popen[bytes], conn: PipeEnd) -> None:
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
        if self._stopped and kind not in ("config", "exit"):
            # 用户停止时管道里可能还有没处理的消息：再执行一次“停止”会变成重新开始，“kill”会触发完成后动作。
            return
        if kind == "hook":
            getattr(self._hooks, message[1])(*message[2])
        elif kind == "hdr_warning":
            _on_hdr_warning(_HdrAcknowledgement(self))
        elif kind == "stop":
            mediator.link_start.emit()
        elif kind == "request_focus":
            mediator.request_focus.emit()
        elif kind == "kill":
            mediator.kill_signal.emit()
        elif kind == "config":
            cfg.apply_changes(message[1])
        elif kind == "paused":
            self.paused = message[1]
            self.paused_changed.emit(self.paused)
        elif kind == "exit":
            cfg.stop_sync(self._send_config)
            with self._send_lock:
                if self._conn is not None:
                    self._conn.close()
                    self._conn = None
            self.paused = False
            log.debug(f"脚本子进程已退出，返回码 {message[1]}")
            self.finished.emit(self)
