from __future__ import annotations

from threading import Event

from PySide6.QtCore import QT_TRANSLATE_NOOP, QMutex, QThread

from app import mediator
from app.windows_toast import TemplateToast, send_toast
from module.automation import auto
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
from tasks.base.retry_monitor import retry_monitor
from tasks.base.script_task_scheme import run_mirror_only, script_task
from tasks.base.task_hooks import TaskHooks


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


class my_script_task(QThread):
    def __init__(
        self,
        hooks: TaskHooks | None = None,
        *,
        run_mode: str = "all",
        max_rounds: int | None = None,
        stop_event: Event | None = None,
    ):
        super().__init__()
        self.mutex = QMutex()
        self._hooks = hooks or create_ui_task_hooks()
        self._run_mode = run_mode
        self._max_rounds = max_rounds
        self._stop_event = stop_event or Event()
        self.exception: BaseException | None = None
        self.exit_reason: str | None = None
        self.exit_message: str = ""
        self.completed_rounds: int = 0
        self.forced_terminated: bool = False

    def request_stop(self) -> None:
        """发出协作式停止信号，优先让循环在安全边界自行退出。"""
        self._stop_event.set()

    def run(self):
        self.mutex.lock()

        try:
            self._run()
        except userStopError as e:
            self.exception = e
            self.exit_reason = "user_cancelled"
            self.exit_message = str(e)
        except unableToFindTeamError as e:
            self.exception = e
            self.exit_reason = "no_eligible_team"
            self.exit_message = str(e)
        except (
            ConnectionError,
            unexpectNumError,
            cannotOperateGameError,
            netWorkUnstableError,
            backMainWinError,
            withOutGameWinError,
            notWaitError,
            withOutPicError,
            withOutAdminError,
        ) as e:
            self.exception = e
            self.exit_reason = "transient_failure"
            self.exit_message = str(e)
        except Exception as e:
            self.exception = e
            self.exit_reason = "fatal_failure"
            self.exit_message = str(e)
            log.exception("脚本线程执行失败")
        finally:
            retry_monitor.stop()
            self.mutex.unlock()

    def terminate(self):
        self.forced_terminated = True
        self.exit_reason = "forced_terminated"
        self._stop_event.set()
        retry_monitor.stop()
        super().terminate()
        # TerminateThread 不会释放被杀线程持有的 RLock,换新锁防止后续任务取锁永久阻塞
        auto.reset_safety_locks()

    def _run(self):
        keep_awake_enabled = bool(cfg.get_value("experimental_keep_screen_awake", False))
        try:
            if keep_awake_enabled:
                apply_power_keep_awake(True)
            if self._run_mode == "mirror_only":
                reason, completed, detail = run_mirror_only(
                    max_rounds=self._max_rounds,
                    stop_event=self._stop_event,
                    hooks=self._hooks,
                )
                self.exit_reason = reason
                self.completed_rounds = completed
                self.exit_message = detail
                return
            ret = script_task(hooks=self._hooks)
            self.exit_reason = "completed"
            if ret == 0:
                mediator.kill_signal.emit()
        finally:
            if keep_awake_enabled:
                # 先切回 AALC 再释放线程级防息屏，避免游戏仍持有前台时继续阻止息屏。
                mediator.request_focus.emit()
                self.msleep(800)  # 覆盖 WinRT toast 异步归还焦点（延迟约 600ms），再释放防息屏
                apply_power_keep_awake(False)
            auto.clear_img_cache()
