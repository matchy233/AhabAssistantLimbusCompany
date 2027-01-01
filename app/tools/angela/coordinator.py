"""挂在主窗口上的共享任务协调器与 GUI 线程安全 RuntimeHost 桥接。"""

from __future__ import annotations

import secrets
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import Future
from typing import Any

from PIL import Image
from PySide6.QtCore import QCoreApplication, QObject, Qt, QThread, Signal, Slot

from app import mediator
from app.workers.script_task import create_ui_task_hooks, my_script_task
from module.angela.models import (
    ConfigDiffRow,
    ExitReason,
    RuntimeSnapshot,
    TaskPhase,
    ToolErrorCode,
    ToolResult,
)
from module.angela.redaction import redact_text
from module.angela.runtime import (
    AngelaLogBuffer,
    MemoryConfigAdapter,
    RunEventBuffer,
    detect_environment_mode,
)
from module.automation import auto
from module.config import cfg
from module.game_and_screen import screen
from module.logger import log
from module.ocr import ocr


class _GuiInvoker(QObject):
    """将后台线程提交的可调用对象通过 QueuedConnection 安全投递到 GUI 主线程执行。"""

    _invoke_signal = Signal(object, object)

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._invoke_signal.connect(self._execute, Qt.ConnectionType.QueuedConnection)

    @Slot(object, object)
    def _execute(self, fn: Callable[[], Any], fut: Future[Any]) -> None:
        if fut.cancelled():
            return
        try:
            result = fn()
        except BaseException as exc:
            fut.set_exception(exc)
        else:
            fut.set_result(result)

    def call_on_gui(self, fn: Callable[[], Any], *, timeout: float = 15.0) -> Any:
        """在 GUI 线程执行 fn 并返回结果；若当前已在 GUI 线程则直接调用避免死锁。"""
        app = QCoreApplication.instance()
        if app is None or QThread.currentThread() == app.thread():
            return fn()
        fut: Future[Any] = Future()
        self._invoke_signal.emit(fn, fut)
        return fut.result(timeout=timeout)


class TaskCoordinator(QObject):
    """随主窗口启动即创建的唯一任务协调器，统一跟踪所有任务与单向启停。"""

    snapshot_changed = Signal(object)
    _snapshot_refresh_signal = Signal()

    def __init__(
        self,
        *,
        main_window: Any = None,
        config_obj: Any = None,
        source_repo_path: str = "",
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self._window = main_window
        self._cfg = cfg if config_obj is None else config_obj
        self._source_repo_path = source_repo_path
        self._invoker = _GuiInvoker(self)
        self._lock = threading.RLock()

        self.log_buffer = AngelaLogBuffer()
        self.log_buffer.attach()
        self.event_buffer = RunEventBuffer()
        self._config_adapter = MemoryConfigAdapter(self._cfg, on_applied=self._on_config_applied)

        self._phase: TaskPhase = TaskPhase.IDLE
        self._run_id: str = ""
        self._owner: str = ""
        self._target: str = ""
        self._started_at: float | None = None
        self._completed_rounds: int = 0
        self._target_rounds: int = 0
        self._exit_reason: ExitReason | None = None
        self._forced_terminated: bool = False
        self._detail: str = ""
        self._watchdog_active: bool = False
        self._watchdog_target: str = ""

        self._active_mirror_worker: my_script_task | None = None
        self._active_schemacraft_tool: Any = None
        self._ocr_lock = threading.Lock()

        self._snapshot_refresh_signal.connect(self._emit_snapshot_on_gui, Qt.ConnectionType.QueuedConnection)
        mediator.script_finished.connect(self._on_external_main_script_finished)
        mediator.mirror_signal.connect(self._on_mirror_progress)

    def is_busy(self) -> bool:
        """检查安吉拉托管任务当前是否正占用游戏控制权（供主界面与小工具双向互斥使用）。"""
        with self._lock:
            if self._phase in (TaskPhase.STARTING, TaskPhase.RUNNING, TaskPhase.PAUSED, TaskPhase.STOPPING):
                return True
        if self._active_mirror_worker is not None and self._active_mirror_worker.isRunning():
            return True
        return self._active_schemacraft_tool is not None and self._active_schemacraft_tool.is_running()

    def has_managed_running_task(self) -> bool:
        """检查是否存在尚未退出的安吉拉托管工作线程（供主窗口关闭确认使用）。"""
        return self.is_busy()

    def set_source_repo_path(self, path: str) -> None:
        """同步用户配置的本地源码路径以更新运行态探测结果。"""
        with self._lock:
            self._source_repo_path = path

    def set_watchdog_state(self, *, active: bool, target: str = "") -> None:
        """同步值守器运行标记至统一快照。"""
        with self._lock:
            self._watchdog_active = active
            self._watchdog_target = target if active else ""
        self._emit_snapshot()

    def record_event(
        self,
        *,
        event_type: str,
        phase: TaskPhase | None = None,
        target: str | None = None,
        progress: str = "",
        reason: ExitReason | None = None,
        detail: str = "",
    ) -> None:
        """记录一条结构化运行事件并广播快照更新。"""
        with self._lock:
            run_id = self._run_id or "idle"
            resolved_phase = self._phase if phase is None else phase
            resolved_target = self._target if target is None else target
        self.event_buffer.record(
            run_id=run_id,
            event_type=event_type,
            phase=resolved_phase,
            target=resolved_target,
            progress=progress,
            reason=reason,
            detail=detail,
        )
        self._emit_snapshot()

    def _emit_snapshot(self) -> None:
        # 绝不在后台线程直接访问 Qt 控件，统一排队到 GUI 主线程构造快照并广播。
        app = QCoreApplication.instance()
        if app is None or QThread.currentThread() == app.thread():
            self._emit_snapshot_on_gui()
            return
        try:
            self._snapshot_refresh_signal.emit()
        except RuntimeError:
            pass

    @Slot()
    def _emit_snapshot_on_gui(self) -> None:
        try:
            self.snapshot_changed.emit(self._build_snapshot_unlocked())
        except RuntimeError:
            pass

    def _inspect_live_external_tasks(self) -> tuple[bool, str]:
        """从现有主窗口、小工具及保留的托管窗口线程存活状态推导真实占用。"""
        if self._active_mirror_worker is not None and self._active_mirror_worker.isRunning():
            return True, "mirror"
        if self._active_schemacraft_tool is not None and self._active_schemacraft_tool.is_running():
            return True, "schemacraft"

        if self._window is None:
            return False, ""
        farming = getattr(self._window, "farming_interface", None)
        left = getattr(farming, "interface_left", None) or getattr(farming, "left", None)
        main_script = getattr(left, "my_script", None)
        if main_script is not None and main_script is not self._active_mirror_worker and main_script.isRunning():
            return True, "main_script"

        tools_iface = getattr(self._window, "tools_interface", None)
        tools_map = getattr(tools_iface, "tools", None)
        if isinstance(tools_map, dict):
            for name, handle in tools_map.items():
                widget = getattr(handle, "w", None)
                if name == "schemacraft" and widget is not None and widget is not self._active_schemacraft_tool:
                    if hasattr(widget, "is_running") and widget.is_running():
                        return True, "schemacraft"
                elif name in ("battle", "production") and widget is not None:
                    worker = getattr(widget, "worker", None)
                    if worker is not None and hasattr(worker, "isRunning") and worker.isRunning():
                        return True, name
        return False, ""

    def _build_snapshot_unlocked(self) -> RuntimeSnapshot:
        with self._lock:
            phase = self._phase
            run_id = self._run_id
            owner = self._owner
            target = self._target
            started_at = self._started_at
            completed_rounds = self._completed_rounds
            target_rounds = self._target_rounds
            exit_reason = self._exit_reason
            forced_terminated = self._forced_terminated
            detail = self._detail
            watchdog_active = self._watchdog_active
            watchdog_target = self._watchdog_target
            source_path = self._source_repo_path

        if phase == TaskPhase.IDLE:
            ext_running, ext_target = self._inspect_live_external_tasks()
            if ext_running:
                phase = TaskPhase.RUNNING
                owner = "manual_ui"
                target = ext_target
                detail = f"检测到主界面或小工具正在运行 {ext_target}"

        if phase == TaskPhase.RUNNING:
            if auto.check_pause():
                phase = TaskPhase.PAUSED
                exit_reason = ExitReason.PAUSED
            elif self._active_schemacraft_tool is not None:
                sc_worker = getattr(self._active_schemacraft_tool, "worker", None)
                if sc_worker is not None and getattr(sc_worker, "waiting_for_foreground", False):
                    exit_reason = ExitReason.WAITING_FOR_USER

        env_mode, _ = detect_environment_mode(source_repo_path=source_path)
        game_connected = bool(getattr(screen.handle, "hwnd", 0)) or bool(getattr(self._cfg, "simulator", False))
        aalc_version = str(getattr(self._cfg, "version", "") or "")
        return RuntimeSnapshot(
            phase=phase,
            run_id=run_id,
            owner=owner,
            target=target,
            started_at=started_at,
            completed_rounds=completed_rounds,
            target_rounds=target_rounds,
            exit_reason=exit_reason,
            forced_terminated=forced_terminated,
            game_connected=game_connected,
            watchdog_active=watchdog_active,
            watchdog_target=watchdog_target,
            environment_mode=env_mode,
            aalc_version=aalc_version,
            detail=redact_text(detail)[:512],
        )

    def get_snapshot(self) -> RuntimeSnapshot:
        """线程安全获取当前统一运行快照。"""
        return self._invoker.call_on_gui(self._build_snapshot_unlocked)

    def read_logs(self, cursor: int = 0, limit: int = 80) -> dict[str, Any]:
        """从独立环形日志缓冲读取脱敏增量日志。"""
        return self.log_buffer.read_since(cursor=cursor, limit=limit)

    def read_events(self, sequence: int = 0, limit: int = 100) -> dict[str, Any]:
        """读取结构化运行事件序列。"""
        return self.event_buffer.read_since(sequence=sequence, limit=limit)

    def get_config_summary(self, fields: Sequence[str] | None = None) -> dict[str, Any]:
        """读取安全字段白名单配置摘要与内存 revision。"""
        return self._config_adapter.read_safe_summary(fields=fields)

    def preview_config_patch(self, patch: Mapping[str, Any]) -> tuple[list[ConfigDiffRow], list[str]]:
        """预览配置修改 Diff 与非法字段列表。"""
        return self._config_adapter.preview_patch(patch)

    def apply_config_patch(self, patch: Mapping[str, Any], expected_revision: str) -> ToolResult:
        """仅在空闲态按白名单与内存 revision 原子应用配置变更。"""

        def _apply() -> ToolResult:
            snap = self._build_snapshot_unlocked()
            return self._config_adapter.apply_patch(
                patch,
                expected_revision=expected_revision,
                is_idle=snap.phase == TaskPhase.IDLE,
            )

        return self._invoker.call_on_gui(_apply)

    def _on_config_applied(self, applied: dict[str, Any]) -> None:
        self.record_event(
            event_type="config_updated",
            detail=f"已通过安吉拉更新配置字段: {', '.join(sorted(applied))}",
        )
        try:
            mediator.refresh_teams_order.emit()
        except Exception:
            pass

    def get_latest_frame(self) -> tuple[Image.Image | None, float, str]:
        """只读读取内存缓存帧副本（不触发截屏、移动窗口或初始化）。"""
        image, ts = auto.get_cached_screenshot()
        age = max(0.0, time.monotonic() - ts) if image is not None and ts > 0 else 0.0
        with self._lock:
            run_id = self._run_id or "idle"
        return image, age, run_id

    def ocr_image(self, image: Image.Image, box: tuple[int, int, int, int] | None = None) -> str:
        """在互斥锁保护下对指定图像或裁剪区域执行 OCR。"""
        target = image
        if box is not None:
            left, top, right, bottom = box
            width, height = image.size
            clamped = (
                max(0, min(left, width - 1)),
                max(0, min(top, height - 1)),
                max(1, min(right, width)),
                max(1, min(bottom, height)),
            )
            if clamped[2] > clamped[0] and clamped[3] > clamped[1]:
                target = image.crop(clamped)
        with self._ocr_lock:
            result = ocr.run(target)
        txts = getattr(result, "txts", None)
        if not txts:
            return ""
        return " ".join(str(t) for t in txts)

    def perform_verified_game_click(
        self,
        *,
        x: int,
        y: int,
        verifier: Callable[[Image.Image, str], tuple[bool, str]],
    ) -> tuple[bool, str, str]:
        """在交互门禁保护下原子执行：实时复拍 -> 令牌与画面一致性校验 -> 单次恢复点击。"""
        auto.suspend_interactions()
        try:
            fresh_frame = auto.take_monitor_screenshot(gray=False, max_age=0.0)
            if fresh_frame is None:
                return False, ToolErrorCode.NO_FRAME_AVAILABLE.value, "点击前实时复拍失败，已中止点击。"
            with self._lock:
                run_id = self._run_id or "idle"
            ok_token, token_code = verifier(fresh_frame, run_id)
            if not ok_token:
                return False, token_code, f"点击前复拍校验失败 ({token_code})，画面可能已变化，已中止点击。"
            auto.monitor_mouse_click(int(x), int(y))
            return True, "OK", f"已通过复拍校验并执行恢复点击 ({int(x)}, {int(y)})"
        except Exception as exc:
            return False, ToolErrorCode.INTERNAL_ERROR.value, f"恢复点击失败: {exc}"
        finally:
            auto.resume_interactions()

    def _reserve_slot_on_gui(
        self, *, owner: str, target: str, target_rounds: int = 0
    ) -> tuple[str | None, ToolResult | None]:
        with self._lock:
            if self._phase in (TaskPhase.STARTING, TaskPhase.RUNNING, TaskPhase.PAUSED, TaskPhase.STOPPING):
                return None, ToolResult(
                    ok=False,
                    error_code=ToolErrorCode.TASK_BUSY,
                    message=f"当前已有运行中的任务（phase={self._phase.value}, target={self._target}），无法并发启动。",
                    recoverable=True,
                )
            ext_running, ext_target = self._inspect_live_external_tasks()
            if ext_running:
                return None, ToolResult(
                    ok=False,
                    error_code=ToolErrorCode.TASK_BUSY,
                    message=f"主界面或小工具正在运行 {ext_target}，请先停止后再启动。",
                    recoverable=True,
                )
            run_id = f"run_{secrets.token_hex(6)}"
            self._phase = TaskPhase.STARTING
            self._run_id = run_id
            self._owner = owner
            self._target = target
            self._started_at = time.monotonic()
            self._completed_rounds = 0
            self._target_rounds = max(0, target_rounds)
            self._exit_reason = None
            self._forced_terminated = False
            self._detail = f"正在启动 {target}"
        self.record_event(event_type="task_starting", phase=TaskPhase.STARTING, target=target)
        return run_id, None

    def _complete_run_on_gui(
        self,
        *,
        run_id: str,
        phase: TaskPhase,
        exit_reason: ExitReason,
        completed_rounds: int | None = None,
        forced_terminated: bool = False,
        detail: str = "",
    ) -> bool:
        """按 run_id 完结任务，自动丢弃过期的迟到信号。"""
        with self._lock:
            if self._run_id != run_id:
                return False
            if completed_rounds is not None:
                self._completed_rounds = completed_rounds
            self._exit_reason = exit_reason
            self._forced_terminated = self._forced_terminated or forced_terminated
            self._detail = detail
            self._phase = phase
            target = self._target
        self.record_event(
            event_type="task_finished",
            phase=phase,
            target=target,
            progress=f"rounds={self._completed_rounds}",
            reason=exit_reason,
            detail=detail,
        )
        with self._lock:
            if self._run_id == run_id:
                self._phase = TaskPhase.IDLE
        self._emit_snapshot()
        return True

    def start_mirror(self, max_rounds: int | None = None) -> ToolResult:
        """显式单向启动定向镜牢运行（不触发日常/购体/关机）。"""

        def _start() -> ToolResult:
            desired_rounds = self._cfg.set_mirror_count if max_rounds is None else max(1, int(max_rounds))
            run_id, err = self._reserve_slot_on_gui(owner="angela", target="mirror", target_rounds=desired_rounds)
            if err is not None or run_id is None:
                return err or ToolResult(ok=False, error_code=ToolErrorCode.TASK_BUSY, message="任务槽繁忙")

            worker = my_script_task(
                hooks=create_ui_task_hooks(),
                run_mode="mirror_only",
                max_rounds=desired_rounds,
            )
            self._active_mirror_worker = worker
            worker.finished.connect(lambda rid=run_id, w=worker: self._on_mirror_worker_finished(rid, w))
            with self._lock:
                self._phase = TaskPhase.RUNNING
                self._detail = f"定向镜牢运行中（目标 {desired_rounds} 局）"
            self.record_event(event_type="task_started", phase=TaskPhase.RUNNING, target="mirror")
            worker.start()
            return ToolResult(
                ok=True,
                message=f"已启动定向镜牢（run_id={run_id}，目标 {desired_rounds} 局）。",
                data={"run_id": run_id, "target": "mirror", "target_rounds": desired_rounds},
            )

        return self._invoker.call_on_gui(_start)

    def _on_mirror_worker_finished(self, run_id: str, worker: my_script_task) -> None:
        if self._active_mirror_worker is worker:
            self._active_mirror_worker = None
        reason_str = worker.exit_reason or ("forced_terminated" if worker.forced_terminated else "completed")
        try:
            exit_reason = ExitReason(reason_str)
        except ValueError:
            exit_reason = ExitReason.FATAL_FAILURE
        phase = (
            TaskPhase.CANCELLED
            if exit_reason in (ExitReason.USER_CANCELLED, ExitReason.FORCED_TERMINATED)
            else TaskPhase.FINISHED
            if exit_reason in (ExitReason.COMPLETED, ExitReason.LIMIT_REACHED)
            else TaskPhase.FAILED
        )
        detail = worker.exit_message or (str(worker.exception) if worker.exception is not None else "")
        self._complete_run_on_gui(
            run_id=run_id,
            phase=phase,
            exit_reason=exit_reason,
            completed_rounds=worker.completed_rounds,
            forced_terminated=worker.forced_terminated,
            detail=detail,
        )
        worker.deleteLater()

    def start_schemacraft(self) -> ToolResult:
        """显式单向启动图式构筑（通过 SchemacraftTool.start_run，不走开关 toggle）。"""

        def _start() -> ToolResult:
            run_id, err = self._reserve_slot_on_gui(owner="angela", target="schemacraft")
            if err is not None or run_id is None:
                return err or ToolResult(ok=False, error_code=ToolErrorCode.TASK_BUSY, message="任务槽繁忙")

            from app.tools.schemacraft import SchemacraftTool

            tool = self._active_schemacraft_tool
            if tool is None:
                tool = SchemacraftTool()
                tool.can_start = (
                    lambda: self._active_mirror_worker is None and not self._inspect_live_external_tasks()[0]
                )
                tool.destroyed.connect(lambda _obj=None: self._clear_schemacraft_ref())
                self._active_schemacraft_tool = tool
            tool.show()

            def _on_sc_finished(info: dict[str, Any], rid: str = run_id) -> None:
                try:
                    tool.run_finished.disconnect(_on_sc_finished)
                except Exception:
                    pass
                reason_str = str(info.get("finish_reason") or "completed")
                try:
                    exit_reason = ExitReason(reason_str)
                except ValueError:
                    exit_reason = ExitReason.FATAL_FAILURE
                phase = (
                    TaskPhase.CANCELLED
                    if exit_reason == ExitReason.USER_CANCELLED
                    else TaskPhase.FINISHED
                    if exit_reason in (ExitReason.COMPLETED, ExitReason.LIMIT_REACHED)
                    else TaskPhase.FAILED
                )
                self._complete_run_on_gui(
                    run_id=rid,
                    phase=phase,
                    exit_reason=exit_reason,
                    completed_rounds=int(info.get("completed_rounds") or 0),
                    detail=str(info.get("last_error") or ""),
                )

            tool.run_finished.connect(_on_sc_finished)
            started, msg = tool.start_run()
            if started and tool.worker is not None:
                tool.worker.status.connect(
                    lambda status_text, rid=run_id: self._on_schemacraft_status(rid, status_text)
                )
            if not started:
                try:
                    tool.run_finished.disconnect(_on_sc_finished)
                except Exception:
                    pass
                self._complete_run_on_gui(
                    run_id=run_id,
                    phase=TaskPhase.FAILED,
                    exit_reason=ExitReason.FATAL_FAILURE,
                    detail=msg,
                )
                return ToolResult(ok=False, error_code=ToolErrorCode.TASK_BUSY, message=msg, recoverable=True)

            with self._lock:
                self._phase = TaskPhase.RUNNING
                self._detail = "图式构筑运行中"
            self.record_event(event_type="task_started", phase=TaskPhase.RUNNING, target="schemacraft")
            return ToolResult(
                ok=True,
                message=f"已启动图式构筑（run_id={run_id}）。",
                data={"run_id": run_id, "target": "schemacraft"},
            )

        return self._invoker.call_on_gui(_start)

    def _on_schemacraft_status(self, run_id: str, status_text: str) -> None:
        with self._lock:
            if self._run_id != run_id:
                return
            self._detail = status_text
        if "等待游戏窗口回到前台" in status_text:
            self.record_event(
                event_type="waiting_for_user",
                reason=ExitReason.WAITING_FOR_USER,
                detail=status_text,
            )
            return
        # 停止/报错类状态文本不能冒充正常业务进展事件。
        if status_text.startswith("图式构筑已停止"):
            self.record_event(event_type="schemacraft_status", detail=status_text)
            return
        self.record_event(event_type="schemacraft_progress", progress=status_text, detail=status_text)

    def _clear_schemacraft_ref(self) -> None:
        self._active_schemacraft_tool = None

    def stop_run(self, run_id: str | None = None) -> ToolResult:
        """幂等地请求协作停止当前运行中的任务，不强杀线程也不误启动空闲任务。"""

        def _stop() -> ToolResult:
            with self._lock:
                if self._phase == TaskPhase.IDLE:
                    return ToolResult(ok=True, message="当前没有安吉拉托管的运行中任务。", data={"phase": "idle"})
                if run_id and self._run_id and run_id != self._run_id:
                    return ToolResult(
                        ok=False,
                        error_code=ToolErrorCode.INVALID_ARGUMENT,
                        message=f"run_id 不匹配（当前={self._run_id}，请求={run_id}），已拒绝停止。",
                        recoverable=True,
                    )
                if self._phase == TaskPhase.STOPPING:
                    return ToolResult(ok=True, message="任务正在停止中，等待清理完成。", data={"run_id": self._run_id})
                self._phase = TaskPhase.STOPPING
                self._detail = "正在等待任务协作停止"
                active_run_id = self._run_id

            self.record_event(event_type="task_stopping", phase=TaskPhase.STOPPING)
            if self._active_mirror_worker is not None and self._active_mirror_worker.isRunning():
                self._active_mirror_worker.request_stop()
                return ToolResult(ok=True, message="已向定向镜牢发送协作停止信号。", data={"run_id": active_run_id})
            if self._active_schemacraft_tool is not None and self._active_schemacraft_tool.is_running():
                self._active_schemacraft_tool.request_stop()
                return ToolResult(ok=True, message="已向图式构筑发送协作停止信号。", data={"run_id": active_run_id})

            self._complete_run_on_gui(
                run_id=active_run_id,
                phase=TaskPhase.CANCELLED,
                exit_reason=ExitReason.USER_CANCELLED,
                detail="任务已结束。",
            )
            return ToolResult(ok=True, message="任务已停止。", data={"run_id": active_run_id})

        return self._invoker.call_on_gui(_stop)

    @Slot(int, int)
    def _on_mirror_progress(self, finished: int, remaining: int) -> None:
        with self._lock:
            self._completed_rounds = int(finished)
            if remaining >= 0:
                self._target_rounds = int(finished) + int(remaining)
        if finished > 0:
            self.record_event(
                event_type="mirror_progress",
                progress=f"{finished}/{finished + max(0, remaining)}",
                detail=f"镜牢已完成 {finished} 局，剩余 {remaining} 局",
            )
        else:
            self.record_event(
                event_type="mirror_initialized",
                progress=f"0/{max(0, remaining)}",
                detail=f"镜牢已初始化，目标 {remaining} 局",
            )

    @Slot()
    def _on_external_main_script_finished(self) -> None:
        self._emit_snapshot()

    def shutdown(self, *, timeout_ms: int = 3000, force_terminate: bool = False) -> None:
        """在主窗口关闭时有界停止托管任务、关闭独立小工具窗口并卸载日志缓冲。"""
        try:
            self.stop_run()
            if self._active_mirror_worker is not None and self._active_mirror_worker.isRunning():
                if not self._active_mirror_worker.wait(timeout_ms) and force_terminate:
                    self._active_mirror_worker.terminate()
                    self._active_mirror_worker.wait(1000)
            if self._active_schemacraft_tool is not None:
                worker = getattr(self._active_schemacraft_tool, "worker", None)
                stopped = True
                if worker is not None and worker.isRunning():
                    self._active_schemacraft_tool.request_stop()
                    stopped = bool(worker.wait(timeout_ms))
                    if not stopped and force_terminate:
                        worker.terminate()
                        stopped = bool(worker.wait(1000))
                if stopped:
                    try:
                        self._active_schemacraft_tool.close()
                    except Exception:
                        pass
                    self._active_schemacraft_tool = None
        except Exception as exc:
            log.debug(f"关闭 TaskCoordinator 时忽略异常: {exc}")
        finally:
            self.log_buffer.detach()
