"""安吉拉配置窗口：管理 ACP/BYOK 接入、系统凭据、权限边界、值守预算与一键报 bug / PR 开关。"""

from __future__ import annotations

from PySide6.QtCore import QCoreApplication, QEvent
from PySide6.QtWidgets import QDialog, QFormLayout, QHBoxLayout, QVBoxLayout, QWidget
from qfluentwidgets import (
    BodyLabel,
    CaptionLabel,
    ComboBox,
    HorizontalSeparator,
    LineEdit,
    PasswordLineEdit,
    PrimaryPushButton,
    PushButton,
    ScrollArea,
    SpinBox,
    StrongBodyLabel,
    SwitchButton,
    qconfig,
)

from app.common.theme import Spacing, theme_palette
from app.tools.angela.service import AngelaService
from app.tools.ui_style import apply_tool_window_theme
from module.angela.backends.discovery import discover_local_tools
from module.angela.models import BackendKind, PermissionMode
from module.angela.secrets import SECRET_GEMINI_API_KEY, SECRET_OPENAI_API_KEY
from module.angela.settings import AngelaSettings
from module.angela.win_deelevate import check_external_execution_allowed


def _make_switch(checked: bool, parent: QWidget) -> SwitchButton:
    btn = SwitchButton(parent)
    btn.setOnText(QCoreApplication.translate("AngelaSettingsDialog", "开"))
    btn.setOffText(QCoreApplication.translate("AngelaSettingsDialog", "关"))
    btn.setChecked(checked)
    return btn


class AngelaSettingsDialog(QDialog):
    """安吉拉独立设置弹窗（不写入主程序 config.yaml，密钥存系统凭据库）。"""

    def __init__(self, *, service: AngelaService, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._service = service
        self._settings = service.get_settings()
        self.setObjectName("AngelaSettingsDialog")
        self.resize(620, 640)
        self._build_ui()
        self._apply_theme()
        qconfig.themeChanged.connect(self._apply_theme)
        self.retranslateUi()

    def _apply_theme(self) -> None:
        apply_tool_window_theme(self, "AngelaSettingsDialog")

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(Spacing.L, Spacing.L, Spacing.L, Spacing.L)
        root.setSpacing(Spacing.M)

        scroll = ScrollArea(self)
        content = QWidget(scroll)
        form_root = QVBoxLayout(content)
        form_root.setContentsMargins(0, 0, Spacing.L, 0)
        form_root.setSpacing(Spacing.M)

        # 1. 后端接入与本机 ACP 探测
        self._sec_backend = StrongBodyLabel("", content)
        form_root.addWidget(self._sec_backend)

        ext_ok, ext_msg = check_external_execution_allowed()
        self._elev_hint = CaptionLabel(ext_msg, content)
        self._elev_hint.setWordWrap(True)
        if not ext_ok:
            self._elev_hint.setTextColor(theme_palette(False).attention, theme_palette(True).attention)
        else:
            self._elev_hint.setTextColor(theme_palette(False).text_secondary, theme_palette(True).text_secondary)
        form_root.addWidget(self._elev_hint)

        detected = discover_local_tools()
        detect_lines = [
            f"• {tool.label}: {tool.note}"
            for key in ("agy", "claude", "codex", "git", "gh")
            if (tool := detected.get(key))
        ]
        self._detect_lbl = CaptionLabel("\n".join(detect_lines), content)
        self._detect_lbl.setWordWrap(True)
        self._detect_lbl.setTextColor(theme_palette(False).text_muted, theme_palette(True).text_muted)
        form_root.addWidget(self._detect_lbl)

        backend_form = QFormLayout()
        backend_form.setSpacing(Spacing.S)

        self.backend_combo = ComboBox(content)
        self._backend_values = [BackendKind.ACP, BackendKind.BYOK_OPENAI, BackendKind.BYOK_GEMINI]
        for label in (
            QCoreApplication.translate("AngelaSettingsDialog", "本地 ACP 代理 (agy / Claude / Codex)"),
            QCoreApplication.translate("AngelaSettingsDialog", "BYOK：OpenAI 兼容 API"),
            QCoreApplication.translate("AngelaSettingsDialog", "BYOK：Google Gemini API"),
        ):
            self.backend_combo.addItem(label)
        self.backend_combo.setCurrentIndex(self._backend_values.index(self._settings.backend_kind))
        backend_form.addRow(
            BodyLabel(QCoreApplication.translate("AngelaSettingsDialog", "接入方式"), content), self.backend_combo
        )

        self.acp_preset_combo = ComboBox(content)
        self._preset_values = ["agy", "claude", "codex", "custom"]
        self.acp_preset_combo.addItems(
            ["Antigravity (agy acp)", "Claude Code (claude-agent-acp)", "Codex (codex-acp)", "Custom ACP"]
        )
        self.acp_preset_combo.setCurrentIndex(self._preset_values.index(self._settings.acp_preset))
        backend_form.addRow(
            BodyLabel(QCoreApplication.translate("AngelaSettingsDialog", "ACP 预设"), content), self.acp_preset_combo
        )

        self.acp_cmd_edit = LineEdit(content)
        self.acp_cmd_edit.setText(self._settings.acp_command)
        self.acp_cmd_edit.setPlaceholderText(
            QCoreApplication.translate("AngelaSettingsDialog", "仅 Custom ACP 时填写绝对路径")
        )
        backend_form.addRow(
            BodyLabel(QCoreApplication.translate("AngelaSettingsDialog", "自定义 ACP 路径"), content), self.acp_cmd_edit
        )

        self.acp_args_edit = LineEdit(content)
        self.acp_args_edit.setText(" ".join(self._settings.acp_args))
        backend_form.addRow(
            BodyLabel(QCoreApplication.translate("AngelaSettingsDialog", "自定义参数"), content), self.acp_args_edit
        )

        self.byok_url_edit = LineEdit(content)
        self.byok_url_edit.setText(self._settings.byok_base_url)
        backend_form.addRow(
            BodyLabel(QCoreApplication.translate("AngelaSettingsDialog", "OpenAI Base URL"), content),
            self.byok_url_edit,
        )

        self.byok_model_edit = LineEdit(content)
        self.byok_model_edit.setText(self._settings.byok_model)
        backend_form.addRow(
            BodyLabel(QCoreApplication.translate("AngelaSettingsDialog", "OpenAI 模型名"), content),
            self.byok_model_edit,
        )

        self.openai_key_edit = PasswordLineEdit(content)
        if self._service.session.secret_store.has(SECRET_OPENAI_API_KEY):
            self.openai_key_edit.setPlaceholderText(
                QCoreApplication.translate("AngelaSettingsDialog", "已保存到系统凭据库（留空保持不变）")
            )
        backend_form.addRow(
            BodyLabel(QCoreApplication.translate("AngelaSettingsDialog", "OpenAI API Key"), content),
            self.openai_key_edit,
        )

        self.gemini_model_edit = LineEdit(content)
        self.gemini_model_edit.setText(self._settings.byok_gemini_model)
        backend_form.addRow(
            BodyLabel(QCoreApplication.translate("AngelaSettingsDialog", "Gemini 模型名"), content),
            self.gemini_model_edit,
        )

        self.gemini_key_edit = PasswordLineEdit(content)
        if self._service.session.secret_store.has(SECRET_GEMINI_API_KEY):
            self.gemini_key_edit.setPlaceholderText(
                QCoreApplication.translate("AngelaSettingsDialog", "已保存到系统凭据库（留空保持不变）")
            )
        backend_form.addRow(
            BodyLabel(QCoreApplication.translate("AngelaSettingsDialog", "Gemini API Key"), content),
            self.gemini_key_edit,
        )

        form_root.addLayout(backend_form)
        form_root.addWidget(HorizontalSeparator(content))

        # 2. 安全边界、值守预算与一键报 bug / 一键 PR 开关
        self._sec_safety = StrongBodyLabel("", content)
        form_root.addWidget(self._sec_safety)

        safety_form = QFormLayout()
        safety_form.setSpacing(Spacing.S)

        self.perm_combo = ComboBox(content)
        self._perm_values = [PermissionMode.ASK, PermissionMode.WATCHDOG_AUTO]
        self.perm_combo.addItems(
            [
                QCoreApplication.translate("AngelaSettingsDialog", "逐次确认 (ask)"),
                QCoreApplication.translate("AngelaSettingsDialog", "值守自动启停 (watchdog_auto)"),
            ]
        )
        self.perm_combo.setCurrentIndex(self._perm_values.index(self._settings.permission_mode))
        safety_form.addRow(
            BodyLabel(QCoreApplication.translate("AngelaSettingsDialog", "权限模式"), content), self.perm_combo
        )

        self.sw_send_shot = _make_switch(self._settings.allow_send_screenshot_to_ai, content)
        safety_form.addRow(
            BodyLabel(QCoreApplication.translate("AngelaSettingsDialog", "允许向 AI 发送打码截图"), content),
            self.sw_send_shot,
        )

        self.sw_game_click = _make_switch(self._settings.allow_game_click_recovery, content)
        safety_form.addRow(
            BodyLabel(QCoreApplication.translate("AngelaSettingsDialog", "允许帧绑定恢复点击"), content),
            self.sw_game_click,
        )

        self.sw_ext_mcp = _make_switch(self._settings.enable_external_mcp, content)
        safety_form.addRow(
            BodyLabel(QCoreApplication.translate("AngelaSettingsDialog", "允许外部本机 Agent 接入 MCP"), content),
            self.sw_ext_mcp,
        )

        self.sw_bug_report = _make_switch(self._settings.enable_one_click_bug_report, content)
        safety_form.addRow(
            BodyLabel(QCoreApplication.translate("AngelaSettingsDialog", "启用「一键报 bug」"), content),
            self.sw_bug_report,
        )

        self.sw_auto_fix = _make_switch(self._settings.allow_auto_fix, content)
        safety_form.addRow(
            BodyLabel(QCoreApplication.translate("AngelaSettingsDialog", "启用源码态隔离自动修复"), content),
            self.sw_auto_fix,
        )

        self.sw_auto_test = _make_switch(self._settings.allow_auto_test, content)
        safety_form.addRow(
            BodyLabel(QCoreApplication.translate("AngelaSettingsDialog", "允许隔离副本运行检查与测试"), content),
            self.sw_auto_test,
        )

        self.sw_pr = _make_switch(self._settings.enable_one_click_pr, content)
        safety_form.addRow(
            BodyLabel(QCoreApplication.translate("AngelaSettingsDialog", "启用「一键 PR」（仅源码态）"), content),
            self.sw_pr,
        )

        self.source_repo_edit = LineEdit(content)
        self.source_repo_edit.setText(self._settings.source_repo_path)
        self.source_repo_edit.setPlaceholderText(
            QCoreApplication.translate("AngelaSettingsDialog", "可选：打包版指向本地 AALC 源码仓库目录")
        )
        safety_form.addRow(
            BodyLabel(QCoreApplication.translate("AngelaSettingsDialog", "本地源码路径"), content),
            self.source_repo_edit,
        )

        self.pr_remote_edit = LineEdit(content)
        self.pr_remote_edit.setText(self._settings.pr_remote_name)
        safety_form.addRow(
            BodyLabel(QCoreApplication.translate("AngelaSettingsDialog", "PR 推送远端 (fork)"), content),
            self.pr_remote_edit,
        )

        self.stall_margin_spin = SpinBox(content)
        self.stall_margin_spin.setRange(10, 600)
        self.stall_margin_spin.setValue(self._settings.watchdog_stall_margin_sec)
        safety_form.addRow(
            BodyLabel(QCoreApplication.translate("AngelaSettingsDialog", "值守停滞余量（秒）"), content),
            self.stall_margin_spin,
        )

        self.max_rec_spin = SpinBox(content)
        self.max_rec_spin.setRange(0, 20)
        self.max_rec_spin.setValue(self._settings.watchdog_max_recoveries)
        safety_form.addRow(
            BodyLabel(QCoreApplication.translate("AngelaSettingsDialog", "单次值守最大恢复次数"), content),
            self.max_rec_spin,
        )

        form_root.addLayout(safety_form)
        form_root.addStretch(1)

        scroll.setWidgetResizable(True)
        scroll.setWidget(content)
        scroll.enableTransparentBackground()
        root.addWidget(scroll, 1)

        footer = QHBoxLayout()
        footer.setSpacing(Spacing.S)
        footer.addStretch(1)
        self.cancel_btn = PushButton("", self)
        self.save_btn = PrimaryPushButton("", self)
        self.cancel_btn.clicked.connect(self.reject)
        self.save_btn.clicked.connect(self._on_save)
        footer.addWidget(self.cancel_btn)
        footer.addWidget(self.save_btn)
        root.addLayout(footer)

    def _on_save(self) -> None:
        raw_args = [token for token in self.acp_args_edit.text().strip().split() if token]
        updated = AngelaSettings(
            backend_kind=self._backend_values[self.backend_combo.currentIndex()],
            acp_preset=self._preset_values[self.acp_preset_combo.currentIndex()],  # type: ignore[arg-type]
            acp_command=self.acp_cmd_edit.text().strip(),
            acp_args=raw_args,
            byok_base_url=self.byok_url_edit.text().strip() or "https://api.openai.com/v1",
            byok_model=self.byok_model_edit.text().strip() or "gpt-4.1-mini",
            byok_gemini_model=self.gemini_model_edit.text().strip() or "gemini-2.5-flash",
            permission_mode=self._perm_values[self.perm_combo.currentIndex()],
            allow_send_screenshot_to_ai=self.sw_send_shot.isChecked(),
            allow_game_click_recovery=self.sw_game_click.isChecked(),
            enable_external_mcp=self.sw_ext_mcp.isChecked(),
            enable_one_click_bug_report=self.sw_bug_report.isChecked(),
            enable_one_click_pr=self.sw_pr.isChecked(),
            allow_auto_fix=self.sw_auto_fix.isChecked(),
            allow_auto_test=self.sw_auto_test.isChecked(),
            source_repo_path=self.source_repo_edit.text().strip(),
            pr_remote_name=self.pr_remote_edit.text().strip() or "origin",
            watchdog_stall_margin_sec=self.stall_margin_spin.value(),
            watchdog_max_recoveries=self.max_rec_spin.value(),
        )
        self._service.apply_settings(updated)

        openai_key = self.openai_key_edit.text().strip()
        if openai_key:
            self._service.session.secret_store.set(SECRET_OPENAI_API_KEY, openai_key)
        gemini_key = self.gemini_key_edit.text().strip()
        if gemini_key:
            self._service.session.secret_store.set(SECRET_GEMINI_API_KEY, gemini_key)
        self.accept()

    def changeEvent(self, event: QEvent) -> None:
        if event.type() == QEvent.Type.LanguageChange:
            self.retranslateUi()
        super().changeEvent(event)

    def retranslateUi(self) -> None:
        self.setWindowTitle(QCoreApplication.translate("AngelaSettingsDialog", "安吉拉设置"))
        self._sec_backend.setText(QCoreApplication.translate("AngelaSettingsDialog", "模型与 ACP 代理接入"))
        self._sec_safety.setText(QCoreApplication.translate("AngelaSettingsDialog", "权限边界、值守预算与一键上报开关"))
        self.cancel_btn.setText(QCoreApplication.translate("AngelaSettingsDialog", "取消"))
        self.save_btn.setText(QCoreApplication.translate("AngelaSettingsDialog", "保存"))
