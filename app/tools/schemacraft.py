from PySide6.QtCore import Qt, QThread, Signal
from PySide6.QtWidgets import QVBoxLayout, QWidget
from qfluentwidgets import BodyLabel, PrimaryPushButton, qconfig

from app.common.theme import Spacing
from app.tools.ui_style import apply_tool_window_theme
from tasks.tools.schemacraft import SchemacraftRunner


class SchemacraftRun(QThread):
    """图式构筑后台 Qt 信号桥。"""

    status = Signal(str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self._runner = SchemacraftRunner(on_status=self.status.emit)
        self.stop_requested = self._runner.stop_requested

    @property
    def finish_reason(self) -> str | None:
        return self._runner.finish_reason

    @property
    def completed_rounds(self) -> int:
        return self._runner.completed_rounds

    @property
    def last_error(self) -> str | None:
        return self._runner.last_error

    @property
    def waiting_for_foreground(self) -> bool:
        return self._runner.waiting_for_foreground

    def run(self):
        self._runner.run()


class SchemacraftTool(QWidget):
    run_finished = Signal(object)

    def __init__(self):
        super().__init__()
        self.worker = None
        self.can_start = None
        self.closing = False
        self.last_finish_reason: str | None = None
        self.last_completed_rounds: int = 0
        self.last_error: str | None = None
        self.setAttribute(Qt.WA_DeleteOnClose)
        self.setWindowTitle("图式构筑")
        self.status = BodyLabel("击败第一层首领后结算并自动重开。前台模式需保持游戏在前台。")
        self.status.setWordWrap(True)
        self.button = PrimaryPushButton("开始")
        self.button.clicked.connect(self.toggle_run)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(Spacing.XL, Spacing.XL, Spacing.XL, Spacing.XL)
        layout.setSpacing(Spacing.L)
        layout.addWidget(self.status)
        layout.addWidget(self.button)
        self.resize(380, 160)
        self._apply_theme_style()
        qconfig.themeChanged.connect(self._apply_theme_style)

    def _apply_theme_style(self):
        apply_tool_window_theme(self, "SchemacraftTool")

    def is_running(self):
        return self.worker is not None and self.worker.isRunning()

    def start_run(self) -> tuple[bool, str]:
        """显式单向启动图式构筑，不会把正在运行的任务切换成停止。"""
        if self.worker is not None:
            return False, "图式构筑正在运行中。"
        if self.can_start is not None and not self.can_start():
            msg = "请先停止主任务并关闭其他小工具。"
            self.status.setText(msg)
            return False, msg
        self.last_finish_reason = None
        self.last_error = None
        self.worker = SchemacraftRun(self)
        self.worker.status.connect(self.status.setText)
        self.worker.finished.connect(self.on_finished)
        self.button.setText("停止")
        self.worker.start()
        return True, "图式构筑已启动。"

    def request_stop(self) -> bool:
        """显式单向请求停止图式构筑，空闲时保持幂等无副作用。"""
        if self.worker is None:
            return False
        self.worker.stop_requested.set()
        self.button.setEnabled(False)
        return True

    def toggle_run(self):
        if self.worker is not None:
            self.request_stop()
            return
        self.start_run()

    def on_finished(self):
        worker = self.worker
        if worker is not None:
            self.last_finish_reason = worker.finish_reason
            self.last_completed_rounds = worker.completed_rounds
            self.last_error = worker.last_error
            worker.deleteLater()
        self.worker = None
        self.run_finished.emit(
            {
                "finish_reason": self.last_finish_reason,
                "completed_rounds": self.last_completed_rounds,
                "last_error": self.last_error,
            }
        )
        if self.closing:
            self.close()
            return
        self.button.setText("开始")
        self.button.setEnabled(True)

    def closeEvent(self, event):
        if self.is_running():
            self.closing = True
            self.worker.stop_requested.set()
            event.ignore()
            return
        super().closeEvent(event)
