"""「安吉拉」AI Agent 主工作台窗口（纯视图层，关闭不中断后台值守与 MCP 服务）。"""

from __future__ import annotations

from PySide6.QtCore import QCoreApplication, QEvent, Qt, Slot
from PySide6.QtGui import QIcon, QKeyEvent
from PySide6.QtWidgets import QApplication, QDialog, QHBoxLayout, QVBoxLayout, QWidget
from qfluentwidgets import (
    BodyLabel,
    CaptionLabel,
    ComboBox,
    FluentIcon,
    HorizontalSeparator,
    PlainTextEdit,
    PrimaryPushButton,
    PushButton,
    StrongBodyLabel,
    TransparentToolButton,
    qconfig,
)

from app.common.theme import Spacing, theme_palette
from app.tools.angela.chat_timeline import ChatTimeline
from app.tools.angela.service import AngelaService
from app.tools.angela.settings_dialog import AngelaSettingsDialog
from app.tools.ui_style import apply_tool_window_theme
from module.angela.backends.base import AgentEvent
from module.angela.models import BackendKind, CardAction, MetricItem, StatusCard


class _ComposerEdit(PlainTextEdit):
    """支持 Enter 发送、Shift+Enter 换行的多行输入框。"""

    def __init__(self, on_submit, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._on_submit = on_submit
        self.setFixedHeight(78)

    def keyPressEvent(self, event: QKeyEvent) -> None:
        if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter) and not (
            event.modifiers() & Qt.KeyboardModifier.ShiftModifier
        ):
            event.accept()
            self._on_submit()
            return
        super().keyPressEvent(event)


class AngelaWindow(QWidget):
    """类 Chat + 可信 Generative UI 的安吉拉工作台窗口。"""

    def __init__(self, *, service: AngelaService, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._service = service
        self.setObjectName("AngelaWindow")
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, True)
        self.setWindowIcon(QIcon("./assets/logo/my_icon_256X256.ico"))
        self.resize(880, 680)
        self.setMinimumSize(680, 520)

        self._build_ui()
        self._connect_signals()
        self._apply_theme()
        qconfig.themeChanged.connect(self._apply_theme)
        self.retranslateUi()
        self._refresh_header_status()
        self._load_initial_timeline()

    def _apply_theme(self) -> None:
        apply_tool_window_theme(self, "AngelaWindow")

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(Spacing.L, Spacing.M, Spacing.L, Spacing.L)
        root.setSpacing(Spacing.M)

        # 顶栏：后端状态、值守快捷按钮与设置入口
        top_bar = QHBoxLayout()
        top_bar.setSpacing(Spacing.S)

        title_col = QVBoxLayout()
        title_col.setSpacing(0)
        self._title_label = StrongBodyLabel("", self)
        self._status_badge = CaptionLabel("", self)
        self._status_badge.setTextColor(theme_palette(False).text_secondary, theme_palette(True).text_secondary)
        title_col.addWidget(self._title_label)
        title_col.addWidget(self._status_badge)
        top_bar.addLayout(title_col)
        top_bar.addStretch(1)

        self.watch_mirror_btn = PushButton("", self)
        self.watch_schemacraft_btn = PushButton("", self)
        self.stop_watch_btn = PushButton("", self)
        self.stop_watch_btn.setVisible(False)
        self.bug_btn = PushButton("", self)

        self.ext_mcp_btn = TransparentToolButton(FluentIcon.SHARE, self)
        self.clear_btn = TransparentToolButton(FluentIcon.DELETE, self)
        self.settings_btn = TransparentToolButton(FluentIcon.SETTING, self)

        for btn in (
            self.watch_mirror_btn,
            self.watch_schemacraft_btn,
            self.stop_watch_btn,
            self.bug_btn,
            self.ext_mcp_btn,
            self.clear_btn,
            self.settings_btn,
        ):
            top_bar.addWidget(btn)
        root.addLayout(top_bar)
        root.addWidget(HorizontalSeparator(self))

        # 中部：对话与可信卡片时间线
        self.timeline = ChatTimeline(
            on_approve=self._on_card_approve,
            on_action=self._service.dispatch_card_action,
            parent=self,
        )
        root.addWidget(self.timeline, 1)

        # 底部：快捷指令预设 + 多行输入框 + 发送/中止
        root.addWidget(HorizontalSeparator(self))
        preset_row = QHBoxLayout()
        preset_row.setSpacing(Spacing.S)
        self._preset_combo = ComboBox(self)
        self._preset_prompts = [
            "",
            "请先读取当前 AALC 状态和最近日志，然后帮我开启镜牢值守。",
            "请检查当前状态并开启图式构筑值守，如果达到本周经验上限就正常停止。",
            "请查看最近日志和最新缓存画面，帮我排查为什么任务停住了。",
            "请整理当前脱敏诊断信息，帮我准备一份 Bug 报告草稿。",
        ]
        self._preset_combo.activated.connect(self._apply_preset)
        preset_row.addWidget(self._preset_combo, 1)
        self.shot_btn = PushButton("", self)
        preset_row.addWidget(self.shot_btn)
        root.addLayout(preset_row)

        composer_row = QHBoxLayout()
        composer_row.setSpacing(Spacing.S)
        self.composer = _ComposerEdit(self._send_current_input, self)
        composer_row.addWidget(self.composer, 1)

        send_col = QVBoxLayout()
        send_col.setSpacing(Spacing.XS)
        self.send_btn = PrimaryPushButton("", self)
        self.cancel_btn = PushButton("", self)
        self.cancel_btn.setEnabled(False)
        send_col.addWidget(self.send_btn)
        send_col.addWidget(self.cancel_btn)
        composer_row.addLayout(send_col)
        root.addLayout(composer_row)

    def _connect_signals(self) -> None:
        self.watch_mirror_btn.clicked.connect(lambda: self._service.dispatch_card_action("start_watchdog_mirror", {}))
        self.watch_schemacraft_btn.clicked.connect(
            lambda: self._service.dispatch_card_action("start_watchdog_schemacraft", {})
        )
        self.stop_watch_btn.clicked.connect(lambda: self._service.dispatch_card_action("stop_watchdog", {}))
        self.bug_btn.clicked.connect(self._trigger_quick_bug_draft)
        self.shot_btn.clicked.connect(lambda: self._service.dispatch_card_action("capture_frame", {}))
        self.ext_mcp_btn.clicked.connect(self._open_external_mcp_dialog)
        self.clear_btn.clicked.connect(self._clear_conversation)
        self.settings_btn.clicked.connect(self._open_settings)
        self.send_btn.clicked.connect(self._send_current_input)
        self.cancel_btn.clicked.connect(self._service.cancel_active_turn)

        self._service.agent_event.connect(self._on_agent_event)
        self._service.card_emitted.connect(self._on_card_emitted)
        self._service.notice_emitted.connect(self._on_notice)
        self._service.busy_changed.connect(self._on_busy_changed)
        self._service.watchdog_changed.connect(self._on_watchdog_changed)

    def _load_initial_timeline(self) -> None:
        history = self._service.session.list_history()
        if history:
            for item in history[-20:]:
                self.timeline.add_message(role=item["role"], text=item["text"])
            return

        snap = self._service.coordinator.get_snapshot()
        welcome = StatusCard(
            title=QCoreApplication.translate("AngelaWindow", "欢迎使用安吉拉 AI 助手"),
            phase=snap.phase,
            summary=QCoreApplication.translate(
                "AngelaWindow",
                "可直接用自然语言控制 AALC、开启镜牢或图式构筑值守，或在异常时导出脱敏诊断并一键报 bug。",
            ),
            metrics=[
                MetricItem(
                    label=QCoreApplication.translate("AngelaWindow", "运行模式"),
                    value=QCoreApplication.translate("AngelaWindow", "源码态")
                    if snap.environment_mode.value == "source_repo"
                    else QCoreApplication.translate("AngelaWindow", "打包态"),
                ),
                MetricItem(
                    label=QCoreApplication.translate("AngelaWindow", "当前状态"),
                    value=snap.target or snap.phase.value,
                ),
            ],
            actions=[
                CardAction(
                    action_id="start_watchdog_mirror",
                    label=QCoreApplication.translate("AngelaWindow", "值守镜牢"),
                    style="primary",
                ),
                CardAction(
                    action_id="start_watchdog_schemacraft",
                    label=QCoreApplication.translate("AngelaWindow", "值守图式构筑"),
                ),
                CardAction(
                    action_id="capture_frame",
                    label=QCoreApplication.translate("AngelaWindow", "读取当前画面"),
                ),
            ],
        )
        self.timeline.add_or_update_card(welcome)

    def _refresh_header_status(self) -> None:
        s = self._service.get_settings()
        if s.backend_kind == BackendKind.ACP:
            backend_desc = f"ACP · {s.acp_preset}"
        elif s.backend_kind == BackendKind.BYOK_GEMINI:
            backend_desc = f"BYOK · {s.byok_gemini_model}"
        else:
            backend_desc = f"BYOK · {s.byok_model}"
        wd = self._service.watchdog.status_dict()
        wd_active = bool(wd.get("active"))
        wd_desc = (
            QCoreApplication.translate("AngelaWindow", "值守中: {target}").format(target=wd.get("target"))
            if wd_active
            else QCoreApplication.translate("AngelaWindow", "值守空闲")
        )
        self._status_badge.setText(f"{backend_desc}  |  {wd_desc}")
        self.stop_watch_btn.setVisible(wd_active)
        self.watch_mirror_btn.setEnabled(not wd_active)
        self.watch_schemacraft_btn.setEnabled(not wd_active)

    def _apply_preset(self, index: int) -> None:
        if 0 < index < len(self._preset_prompts):
            self.composer.setPlainText(self._preset_prompts[index])
            self._preset_combo.setCurrentIndex(0)

    def _send_current_input(self) -> None:
        text = self.composer.toPlainText().strip()
        if not text:
            return
        self.composer.clear()
        self.timeline.add_message(role="user", text=text)
        self._service.send_message(text)

    def _on_card_approve(self, approval_id: str, approved: bool) -> None:
        self._service.resolve_approval(approval_id, approved=approved)

    def _trigger_quick_bug_draft(self) -> None:
        self._service.run_tool_async(
            "aalc_prepare_bug_report",
            {
                "title": "安吉拉诊断报告",
                "description": "请在此补充遇到的现象，脱敏日志与打码截图已随诊断包自动导出。",
            },
        )

    def _open_settings(self) -> None:
        dlg = AngelaSettingsDialog(service=self._service, parent=self)
        if dlg.exec():
            self._refresh_header_status()

    def _open_external_mcp_dialog(self) -> None:
        settings = self._service.get_settings()
        if not settings.enable_external_mcp:
            self.timeline.add_notice(
                QCoreApplication.translate(
                    "AngelaWindow", "外部 Agent 接入默认关闭，请先在设置中开启「允许外部本机 Agent 接入 MCP」。"
                )
            )
            return

        def _show_bundle(bundle: dict) -> None:
            from PySide6.QtCore import QTimer

            def _render() -> None:
                dlg = QDialog(self)
                dlg.setWindowTitle(QCoreApplication.translate("AngelaWindow", "外部 Agent 接入（MCP 与 Skill）"))
                dlg.resize(620, 500)
                vbox = QVBoxLayout(dlg)
                vbox.setContentsMargins(Spacing.L, Spacing.L, Spacing.L, Spacing.L)
                vbox.setSpacing(Spacing.S)

                note = CaptionLabel(str(bundle.get("security_note") or ""), dlg)
                note.setWordWrap(True)
                note.setTextColor(theme_palette(False).attention, theme_palette(True).attention)
                vbox.addWidget(note)

                vbox.addWidget(
                    BodyLabel(QCoreApplication.translate("AngelaWindow", "MCP JSON 配置（本机 127.0.0.1）："), dlg)
                )
                cfg_box = PlainTextEdit(dlg)
                cfg_box.setReadOnly(True)
                cfg_box.setPlainText(str(bundle.get("mcp_config_json") or ""))
                cfg_box.setMaximumHeight(170)
                vbox.addWidget(cfg_box)

                vbox.addWidget(
                    BodyLabel(
                        QCoreApplication.translate(
                            "AngelaWindow", "Skill 提示词（可粘贴给外部 Claude Code / Codex / agy）："
                        ),
                        dlg,
                    )
                )
                skill_box = PlainTextEdit(dlg)
                skill_box.setReadOnly(True)
                skill_box.setPlainText(str(bundle.get("skill_prompt") or ""))
                vbox.addWidget(skill_box, 1)

                row = QHBoxLayout()
                copy_cfg = PushButton(QCoreApplication.translate("AngelaWindow", "复制 MCP 配置"), dlg)
                copy_skill = PrimaryPushButton(QCoreApplication.translate("AngelaWindow", "复制 Skill 提示词"), dlg)
                copy_cfg.clicked.connect(lambda: QApplication.clipboard().setText(cfg_box.toPlainText()))
                copy_skill.clicked.connect(lambda: QApplication.clipboard().setText(skill_box.toPlainText()))
                row.addWidget(copy_cfg)
                row.addWidget(copy_skill)
                row.addStretch(1)
                vbox.addLayout(row)
                dlg.exec()

            QTimer.singleShot(0, self, _render)

        self._service.export_external_mcp_bundle(_show_bundle)

    def _clear_conversation(self) -> None:
        self._service.session.clear_history()
        self.timeline.clear_all()
        self._load_initial_timeline()

    @Slot(object)
    def _on_agent_event(self, event: AgentEvent) -> None:
        if event.kind == "text_delta":
            self.timeline.append_assistant_delta(event.text)
        elif event.kind == "tool_status":
            self.timeline.add_tool_status(event.tool_name, event.tool_status)
        elif event.kind == "turn_done":
            self.timeline.finish_assistant_stream()
        elif event.kind == "error":
            self.timeline.finish_assistant_stream()
            self.timeline.add_notice(event.text, is_error=True)
        elif event.kind == "info":
            self.timeline.add_notice(event.text)

    @Slot(object)
    def _on_card_emitted(self, card) -> None:
        self.timeline.add_or_update_card(card)

    @Slot(str)
    def _on_notice(self, message: str) -> None:
        self.timeline.add_notice(message)

    @Slot(bool)
    def _on_busy_changed(self, busy: bool) -> None:
        self.send_btn.setEnabled(not busy)
        self.cancel_btn.setEnabled(busy)

    @Slot(bool, str)
    def _on_watchdog_changed(self, _active: bool, _target: str) -> None:
        self._refresh_header_status()

    def changeEvent(self, event: QEvent) -> None:
        if event.type() == QEvent.Type.LanguageChange:
            self.retranslateUi()
        super().changeEvent(event)

    def retranslateUi(self) -> None:
        self.setWindowTitle(QCoreApplication.translate("AngelaWindow", "安吉拉 AI 助手"))
        self._title_label.setText(QCoreApplication.translate("AngelaWindow", "安吉拉 (Angela)"))
        self.watch_mirror_btn.setText(QCoreApplication.translate("AngelaWindow", "值守镜牢"))
        self.watch_schemacraft_btn.setText(QCoreApplication.translate("AngelaWindow", "值守图式构筑"))
        self.stop_watch_btn.setText(QCoreApplication.translate("AngelaWindow", "停止值守"))
        self.bug_btn.setText(QCoreApplication.translate("AngelaWindow", "一键报 bug"))
        self.shot_btn.setText(QCoreApplication.translate("AngelaWindow", "读取当前画面"))
        self.send_btn.setText(QCoreApplication.translate("AngelaWindow", "发送"))
        self.cancel_btn.setText(QCoreApplication.translate("AngelaWindow", "中止"))
        self.composer.setPlaceholderText(
            QCoreApplication.translate(
                "AngelaWindow",
                "用自然语言指挥安吉拉，例如「帮我值守 3 局镜牢」或「排查刚才的报错」（Enter 发送，Shift+Enter 换行）",
            )
        )
        self.ext_mcp_btn.setToolTip(QCoreApplication.translate("AngelaWindow", "导出外部 Agent 接入配置与 Skill"))
        self.clear_btn.setToolTip(QCoreApplication.translate("AngelaWindow", "清空对话"))
        self.settings_btn.setToolTip(QCoreApplication.translate("AngelaWindow", "安吉拉设置"))
        self._preset_combo.clear()
        self._preset_combo.addItems(
            [
                QCoreApplication.translate("AngelaWindow", "快捷指令模板..."),
                QCoreApplication.translate("AngelaWindow", "检查状态并值守镜牢"),
                QCoreApplication.translate("AngelaWindow", "检查状态并值守图式构筑"),
                QCoreApplication.translate("AngelaWindow", "排查近期报错与停滞画面"),
                QCoreApplication.translate("AngelaWindow", "生成脱敏 Bug 报告草稿"),
            ]
        )
        self._refresh_header_status()
