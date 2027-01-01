"""常驻于主窗口的 AngelaService：解耦服务寿命与聊天窗口，桥接后台 asyncio、值守与诊断。"""

from __future__ import annotations

import asyncio
import os
import threading
from collections.abc import Coroutine
from concurrent.futures import Future
from pathlib import Path
from typing import Any

from PySide6.QtCore import QObject, QUrl, Signal
from PySide6.QtGui import QDesktopServices

from app.tools.angela.coordinator import TaskCoordinator
from module.angela.backends.base import AgentEvent
from module.angela.diagnostics import DiagnosticsService
from module.angela.models import ToolResult, UiCard
from module.angela.redaction import redact_text
from module.angela.secrets import SecretStore
from module.angela.session import AngelaSession
from module.angela.settings import AngelaSettings
from tasks.angela.watchdog import WatchdogEngine


class AngelaAsyncRunner:
    """在独立守护线程运行专属 asyncio 事件循环，避免阻塞 GUI 主线程。"""

    def __init__(self) -> None:
        self._loop: asyncio.AbstractEventLoop | None = None
        self._ready = threading.Event()
        self._thread = threading.Thread(target=self._run_loop, name="AngelaAsyncLoop", daemon=True)
        self._thread.start()
        self._ready.wait(timeout=5.0)

    def _run_loop(self) -> None:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        self._loop = loop
        self._ready.set()
        try:
            loop.run_forever()
        finally:
            pending = asyncio.all_tasks(loop)
            for task in pending:
                task.cancel()
            if pending:
                loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
            loop.close()

    def submit(self, coro: Coroutine[Any, Any, Any]) -> Future[Any]:
        """向后台事件循环提交协程并返回线程安全 Future。"""
        loop = self._loop
        if loop is None or loop.is_closed():
            coro.close()
            fut: Future[Any] = Future()
            fut.set_exception(RuntimeError("安吉拉后台事件循环已关闭"))
            return fut
        return asyncio.run_coroutine_threadsafe(coro, loop)

    def shutdown(self, *, timeout: float = 5.0) -> None:
        """停止后台事件循环并在有界超时内回收线程。"""
        loop = self._loop
        if loop is not None and not loop.is_closed():
            loop.call_soon_threadsafe(loop.stop)
        if self._thread.is_alive() and self._thread is not threading.current_thread():
            self._thread.join(timeout=timeout)


class AngelaService(QObject):
    """挂在 MainWindow 的常驻服务，持有会话、值守、诊断与按需打开的 AngelaWindow。"""

    agent_event = Signal(object)
    card_emitted = Signal(object)
    notice_emitted = Signal(str)
    busy_changed = Signal(bool)
    watchdog_changed = Signal(bool, str)

    def __init__(
        self,
        *,
        coordinator: TaskCoordinator,
        data_dir: Path | None = None,
        secret_store: SecretStore | None = None,
        elevated_override: bool | None = None,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self.coordinator = coordinator
        self.runner = AngelaAsyncRunner()
        self.session = AngelaSession(
            host=self.coordinator,
            data_dir=data_dir,
            secret_store=secret_store,
            on_event=self._on_backend_event,
            elevated_override=elevated_override,
        )
        self.coordinator.set_source_repo_path(self.session.get_settings().source_repo_path)

        self.watchdog = WatchdogEngine(
            host=self.coordinator,
            settings_provider=self.session.get_settings,
            on_incident=self._on_watchdog_incident,
            on_state_changed=self._on_watchdog_state_changed,
        )
        self.diagnostics = DiagnosticsService(
            host=self.coordinator,
            settings_provider=self.session.get_settings,
            data_dir=self.session.data_dir,
            elevated_override=elevated_override,
        )

        self.session.registry.register_watchdog_handlers(self.watchdog.mcp_handlers())
        self.session.registry.register_diagnostic_handlers(self.diagnostics.mcp_handlers())

        self._window: Any = None
        self._shutdown_done = False

    def open_window(self) -> Any:
        """创建或唤起安吉拉对话窗口；窗口仅作视图，关闭后服务继续保活。"""
        if self._window is not None:
            self._window.showNormal()
            self._window.raise_()
            self._window.activateWindow()
            return self._window

        from app.tools.angela.window import AngelaWindow

        window = AngelaWindow(service=self)
        window.destroyed.connect(lambda _obj=None: self._clear_window_ref())
        self._window = window
        window.show()
        return window

    def _clear_window_ref(self) -> None:
        self._window = None

    def get_settings(self) -> AngelaSettings:
        """读取当前安吉拉设置。"""
        return self.session.get_settings()

    def apply_settings(self, settings: AngelaSettings) -> None:
        """持久化并应用新设置，按需启停外部 MCP 接入。"""
        self.session.update_settings(settings)
        self.coordinator.set_source_repo_path(settings.source_repo_path)
        if not settings.enable_external_mcp:
            self.runner.submit(self.session.disable_external_mcp_access())

    def send_message(self, text: str) -> None:
        """异步发送用户消息至当前后端并流式广播回复事件。"""
        cleaned = text.strip()
        if not cleaned:
            return
        self.busy_changed.emit(True)

        async def _run() -> None:
            try:
                await self.session.send_user_message(cleaned)
            finally:
                self.busy_changed.emit(False)

        self.runner.submit(_run())

    def cancel_active_turn(self) -> None:
        """取消当前模型回复与挂起审批。"""
        self.runner.submit(self.session.cancel_turn())

    def resolve_approval(self, approval_id: str, *, approved: bool) -> str:
        """响应可信审批卡片上的用户点击。"""
        return self.session.resolve_approval(approval_id, approved=approved)

    def export_external_mcp_bundle(self, callback) -> None:
        """异步开启本机外部 MCP 接入并把连接配置与 Skill 回调到界面。"""

        async def _prepare() -> None:
            bundle = await self.session.enable_external_mcp_access()
            callback(bundle)

        self.runner.submit(_prepare())

    def run_tool_async(self, tool_name: str, arguments: dict[str, Any] | None = None) -> None:
        """在后台线程调用受控工具，避免审批等待或 IO 阻塞 GUI 主线程。"""

        async def _invoke() -> None:
            result = await asyncio.to_thread(self.session.registry.call_tool, tool_name, arguments or {})
            if result.message:
                self.notice_emitted.emit(result.message)

        self.runner.submit(_invoke())

    def dispatch_card_action(self, action_id: str, payload: dict[str, Any]) -> None:
        """统一路由可信卡片按钮动作，不接受未注册命令。"""
        if action_id == "start_watchdog_mirror":
            self.run_tool_async("aalc_start_watchdog", {"target": "mirror"})
            return
        if action_id == "start_watchdog_schemacraft":
            self.run_tool_async("aalc_start_watchdog", {"target": "schemacraft"})
            return
        if action_id == "stop_watchdog":
            self.run_tool_async("aalc_stop_watchdog", {"stop_active_task": False})
            return
        if action_id == "stop_task":
            self.run_tool_async("aalc_stop_task", {"run_id": payload.get("run_id", "")})
            return
        if action_id == "capture_frame":
            self.run_tool_async("aalc_get_latest_frame", {"ocr": True})
            return
        if action_id == "open_bundle_dir":
            path = str(payload.get("path") or "").strip()
            if path and Path(path).exists():
                if os.name == "nt":
                    os.startfile(path)
                else:
                    QDesktopServices.openUrl(QUrl.fromLocalFile(path))
            return
        if action_id == "open_bug_report":
            draft_id = str(payload.get("draft_id") or "")
            res = self.diagnostics.submit_bug_report(
                draft_id,
                edited_title=payload.get("edited_title"),
                edited_body=payload.get("edited_body"),
            )
            self.notice_emitted.emit(res.message)
            return
        if action_id == "submit_pr":
            draft_id = str(payload.get("draft_id") or "")
            commit_sha = str(payload.get("commit_sha") or "")

            async def _submit() -> None:
                res: ToolResult = await asyncio.to_thread(
                    self.diagnostics.submit_pr,
                    draft_id,
                    expected_commit_sha=commit_sha,
                    edited_title=payload.get("edited_title"),
                    edited_body=payload.get("edited_body"),
                )
                self.notice_emitted.emit(res.message)

            self.runner.submit(_submit())

    def _on_backend_event(self, event: AgentEvent) -> None:
        try:
            self.agent_event.emit(event)
            if event.kind == "card" and event.card is not None:
                self.card_emitted.emit(event.card)
        except RuntimeError:
            pass

    def _on_watchdog_state_changed(self, active: bool, target: str) -> None:
        self.coordinator.set_watchdog_state(active=active, target=target)
        try:
            self.watchdog_changed.emit(active, target)
        except RuntimeError:
            pass

    def _on_watchdog_incident(self, message: str, card: UiCard, trigger_ai: bool = False) -> None:
        try:
            self.notice_emitted.emit(message)
            self.card_emitted.emit(card)
        except RuntimeError:
            return
        if trigger_ai:
            safe_msg = redact_text(message)
            prompt = (
                f"值守器检测到异常事件：{safe_msg}\n"
                "请调用 aalc_get_logs 与 aalc_get_latest_frame 分析原因，给出简洁结论；"
                "若怀疑是软件 bug，请按当前运行模式准备脱敏报 bug 草稿或修复建议。"
            )
            self.send_message(prompt)

    def shutdown(self, *, timeout: float = 5.0) -> None:
        """主窗口退出时有界关闭值守、ACP 子进程、本机 MCP 监听与后台线程。"""
        if self._shutdown_done:
            return
        self._shutdown_done = True
        if self._window is not None:
            try:
                self._window.close()
            except Exception:
                pass
            self._window = None
        try:
            self.watchdog.stop(stop_active_task=False)
        except Exception:
            pass
        try:
            fut = self.runner.submit(self.session.shutdown())
            fut.result(timeout=timeout)
        except Exception:
            pass
        self.runner.shutdown(timeout=timeout)
