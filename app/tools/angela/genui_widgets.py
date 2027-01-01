"""5 种由本地可信运行时驱动的原生 Fluent Qt Generative UI 卡片控件。"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

from PySide6.QtCore import QCoreApplication, Qt
from PySide6.QtGui import QPixmap
from PySide6.QtWidgets import (
    QDialog,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLayout,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)
from qfluentwidgets import (
    BodyLabel,
    CaptionLabel,
    FluentIcon,
    HorizontalSeparator,
    IconWidget,
    LineEdit,
    PlainTextEdit,
    PrimaryPushButton,
    PushButton,
    SimpleCardWidget,
    StrongBodyLabel,
    qconfig,
)

from app.common.theme import Spacing, render_qss, theme_palette
from module.angela.models import (
    ApprovalCard,
    CardAction,
    DraftCard,
    EvidenceCard,
    StatusCard,
    StepsCard,
    UiCard,
)


def _create_action_button(
    action: CardAction,
    on_click: Callable[[str, dict[str, Any]], None],
    parent: QWidget,
) -> QWidget:
    btn: QWidget
    if action.style == "primary":
        btn = PrimaryPushButton(action.label, parent)
    else:
        btn = PushButton(action.label, parent)
    btn.clicked.connect(lambda _checked=False, aid=action.action_id, pl=dict(action.payload): on_click(aid, pl))
    return btn


class StatusCardWidget(SimpleCardWidget):
    """展示任务状态、值守指标与快捷控制按钮的可信状态卡片。"""

    def __init__(
        self,
        card: StatusCard,
        *,
        on_action: Callable[[str, dict[str, Any]], None],
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Minimum)
        layout = QVBoxLayout(self)
        layout.setSizeConstraint(QLayout.SizeConstraint.SetMinimumSize)
        layout.setContentsMargins(Spacing.L, Spacing.M, Spacing.L, Spacing.M)
        layout.setSpacing(Spacing.S)

        header = QHBoxLayout()
        header.setSpacing(Spacing.S)
        title = StrongBodyLabel(card.title, self)
        phase_badge = CaptionLabel(card.phase.value.upper(), self)
        phase_badge.setTextColor(theme_palette(False).text_secondary, theme_palette(True).text_secondary)
        header.addWidget(title)
        header.addStretch(1)
        header.addWidget(phase_badge)
        layout.addLayout(header)

        if card.summary:
            summary = BodyLabel(card.summary, self)
            summary.setWordWrap(True)
            layout.addWidget(summary)

        if card.metrics:
            grid = QGridLayout()
            grid.setHorizontalSpacing(Spacing.L)
            grid.setVerticalSpacing(Spacing.XS)
            for idx, item in enumerate(card.metrics):
                row, col = divmod(idx, 2)
                cell = QVBoxLayout()
                cell.setSpacing(0)
                k = CaptionLabel(item.label, self)
                k.setTextColor(theme_palette(False).text_muted, theme_palette(True).text_muted)
                v = StrongBodyLabel(item.value, self)
                cell.addWidget(k)
                cell.addWidget(v)
                grid.addLayout(cell, row, col)
            layout.addLayout(grid)

        if card.actions:
            layout.addWidget(HorizontalSeparator(self))
            btn_row = QHBoxLayout()
            btn_row.setSpacing(Spacing.S)
            for action in card.actions:
                btn_row.addWidget(_create_action_button(action, on_action, self))
            btn_row.addStretch(1)
            layout.addLayout(btn_row)


class EvidenceCardWidget(SimpleCardWidget):
    """展示 UID 打码截图缩略图（可点看大图）、OCR 与可折叠日志摘录。"""

    def __init__(
        self,
        card: EvidenceCard,
        *,
        on_action: Callable[[str, dict[str, Any]], None],
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._image_path = card.image_path
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Minimum)
        layout = QVBoxLayout(self)
        layout.setSizeConstraint(QLayout.SizeConstraint.SetMinimumSize)
        layout.setContentsMargins(Spacing.L, Spacing.M, Spacing.L, Spacing.M)
        layout.setSpacing(Spacing.S)

        title = StrongBodyLabel(card.title, self)
        layout.addWidget(title)

        if card.summary:
            summary = CaptionLabel(card.summary, self)
            summary.setWordWrap(True)
            summary.setTextColor(theme_palette(False).text_secondary, theme_palette(True).text_secondary)
            layout.addWidget(summary)

        if card.image_path and Path(card.image_path).is_file():
            pix = QPixmap(card.image_path)
            if not pix.isNull():
                thumb = QLabel(self)
                thumb.setPixmap(pix.scaledToWidth(min(440, pix.width()), Qt.TransformationMode.SmoothTransformation))
                thumb.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Maximum)
                layout.addWidget(thumb)

                zoom_btn = PushButton(QCoreApplication.translate("AngelaGenUI", "查看大图"), self)
                zoom_btn.clicked.connect(self._open_full_preview)
                layout.addWidget(zoom_btn, alignment=Qt.AlignmentFlag.AlignLeft)

        if card.ocr_text:
            ocr_label = CaptionLabel(QCoreApplication.translate("AngelaGenUI", "OCR 识别摘录"), self)
            ocr_label.setTextColor(theme_palette(False).text_muted, theme_palette(True).text_muted)
            ocr_box = PlainTextEdit(self)
            ocr_box.setReadOnly(True)
            ocr_box.setPlainText(card.ocr_text)
            ocr_box.setMaximumHeight(96)
            layout.addWidget(ocr_label)
            layout.addWidget(ocr_box)

        if card.log_excerpt:
            self._log_toggle = PushButton(QCoreApplication.translate("AngelaGenUI", "展开日志摘录"), self)
            self._log_box = PlainTextEdit(self)
            self._log_box.setReadOnly(True)
            self._log_box.setPlainText(card.log_excerpt)
            self._log_box.setMaximumHeight(140)
            self._log_box.setVisible(False)
            self._log_toggle.clicked.connect(self._toggle_logs)
            layout.addWidget(self._log_toggle, alignment=Qt.AlignmentFlag.AlignLeft)
            layout.addWidget(self._log_box)

        if card.actions:
            btn_row = QHBoxLayout()
            btn_row.setSpacing(Spacing.S)
            for action in card.actions:
                btn_row.addWidget(_create_action_button(action, on_action, self))
            btn_row.addStretch(1)
            layout.addLayout(btn_row)

    def _toggle_logs(self) -> None:
        visible = not self._log_box.isVisible()
        self._log_box.setVisible(visible)
        self._log_toggle.setText(
            QCoreApplication.translate("AngelaGenUI", "收起日志摘录")
            if visible
            else QCoreApplication.translate("AngelaGenUI", "展开日志摘录")
        )

    def _open_full_preview(self) -> None:
        if not self._image_path or not Path(self._image_path).is_file():
            return
        dlg = QDialog(self)
        dlg.setWindowTitle(QCoreApplication.translate("AngelaGenUI", "画面预览（UID 已遮挡）"))
        vbox = QVBoxLayout(dlg)
        lbl = QLabel(dlg)
        pix = QPixmap(self._image_path)
        lbl.setPixmap(
            pix.scaled(960, 540, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation)
        )
        vbox.addWidget(lbl)
        dlg.exec()


class ApprovalCardWidget(SimpleCardWidget):
    """绑定一次性 approval_id 的本地可信审批卡片，决议后自动锁定防重放。"""

    def __init__(
        self,
        card: ApprovalCard,
        *,
        on_approve: Callable[[str, bool], None],
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.approval_id = card.approval_id
        self._on_approve = on_approve
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Minimum)
        layout = QVBoxLayout(self)
        layout.setSizeConstraint(QLayout.SizeConstraint.SetMinimumSize)
        layout.setContentsMargins(Spacing.L, Spacing.M, Spacing.L, Spacing.M)
        layout.setSpacing(Spacing.S)

        header = QHBoxLayout()
        title = StrongBodyLabel(card.title, self)
        self._status_label = CaptionLabel("", self)
        header.addWidget(title)
        header.addStretch(1)
        header.addWidget(self._status_label)
        layout.addLayout(header)

        if card.summary:
            summary = BodyLabel(card.summary, self)
            summary.setWordWrap(True)
            layout.addWidget(summary)

        for item in card.details:
            row = QHBoxLayout()
            k = CaptionLabel(f"{item.key}:", self)
            k.setTextColor(theme_palette(False).text_muted, theme_palette(True).text_muted)
            v = BodyLabel(item.value, self)
            v.setWordWrap(True)
            row.addWidget(k)
            row.addWidget(v, 1)
            layout.addLayout(row)

        if card.diff_rows:
            diff_grid = QGridLayout()
            diff_grid.setHorizontalSpacing(Spacing.M)
            diff_grid.setVerticalSpacing(Spacing.XS)
            diff_grid.addWidget(CaptionLabel(QCoreApplication.translate("AngelaGenUI", "配置项"), self), 0, 0)
            diff_grid.addWidget(CaptionLabel(QCoreApplication.translate("AngelaGenUI", "原值"), self), 0, 1)
            diff_grid.addWidget(CaptionLabel(QCoreApplication.translate("AngelaGenUI", "新值"), self), 0, 2)
            for idx, diff in enumerate(card.diff_rows, start=1):
                diff_grid.addWidget(BodyLabel(diff.field, self), idx, 0)
                diff_grid.addWidget(CaptionLabel(diff.old_value, self), idx, 1)
                diff_grid.addWidget(StrongBodyLabel(diff.new_value, self), idx, 2)
            layout.addLayout(diff_grid)

        layout.addWidget(HorizontalSeparator(self))
        btn_row = QHBoxLayout()
        btn_row.setSpacing(Spacing.S)
        self._allow_btn = PrimaryPushButton(QCoreApplication.translate("AngelaGenUI", "允许一次"), self)
        self._deny_btn = PushButton(QCoreApplication.translate("AngelaGenUI", "拒绝"), self)
        self._allow_btn.clicked.connect(lambda: self._decide(True))
        self._deny_btn.clicked.connect(lambda: self._decide(False))
        btn_row.addWidget(self._allow_btn)
        btn_row.addWidget(self._deny_btn)
        btn_row.addStretch(1)
        layout.addLayout(btn_row)

        self.update_status(card.resolved_status)

    def _decide(self, approved: bool) -> None:
        self._allow_btn.setEnabled(False)
        self._deny_btn.setEnabled(False)
        self._on_approve(self.approval_id, approved)

    def update_status(self, status: str) -> None:
        """更新审批决议状态并在非 pending 态锁定按钮。"""
        status_map = {
            "pending": QCoreApplication.translate("AngelaGenUI", "等待确认"),
            "approved": QCoreApplication.translate("AngelaGenUI", "已允许"),
            "denied": QCoreApplication.translate("AngelaGenUI", "已拒绝"),
            "expired": QCoreApplication.translate("AngelaGenUI", "已过期"),
        }
        self._status_label.setText(status_map.get(status, status))
        is_pending = status == "pending"
        self._allow_btn.setEnabled(is_pending)
        self._deny_btn.setEnabled(is_pending)
        if status in ("denied", "expired"):
            self._status_label.setTextColor(theme_palette(False).attention, theme_palette(True).attention)
        else:
            self._status_label.setTextColor(theme_palette(False).text_secondary, theme_palette(True).text_secondary)


class StepsCardWidget(SimpleCardWidget):
    """展示 ACP plan 或值守排障步骤清单的实时卡片。"""

    def __init__(self, card: StepsCard, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Minimum)
        self._layout = QVBoxLayout(self)
        self._layout.setSizeConstraint(QLayout.SizeConstraint.SetMinimumSize)
        self._layout.setContentsMargins(Spacing.L, Spacing.M, Spacing.L, Spacing.M)
        self._layout.setSpacing(Spacing.S)
        self._title = StrongBodyLabel(card.title, self)
        self._layout.addWidget(self._title)
        self._rows_container = QWidget(self)
        self._rows_layout = QVBoxLayout(self._rows_container)
        self._rows_layout.setContentsMargins(0, 0, 0, 0)
        self._rows_layout.setSpacing(Spacing.XS)
        self._layout.addWidget(self._rows_container)
        self.update_steps(card)

    def update_steps(self, card: StepsCard) -> None:
        """原地刷新步骤清单内容，避免时间线出现大量重复计划卡片。"""
        self._title.setText(card.title)
        while self._rows_layout.count():
            item = self._rows_layout.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.hide()
                widget.setParent(None)
                widget.deleteLater()

        icon_map = {
            "done": FluentIcon.ACCEPT,
            "in_progress": FluentIcon.SYNC,
            "failed": FluentIcon.CLOSE,
            "pending": FluentIcon.STOP_WATCH,
        }
        for step in card.steps:
            row_widget = QWidget(self._rows_container)
            row = QHBoxLayout(row_widget)
            row.setContentsMargins(0, 0, 0, 0)
            row.setSpacing(Spacing.S)
            icon = IconWidget(icon_map.get(step.status, FluentIcon.STOP_WATCH), row_widget)
            icon.setFixedSize(16, 16)
            lbl = BodyLabel(step.label, row_widget)
            lbl.setWordWrap(True)
            row.addWidget(icon)
            row.addWidget(lbl, 1)
            self._rows_layout.addWidget(row_widget)


class DraftCardWidget(SimpleCardWidget):
    """可编辑的一键报 bug / 源码态一键 PR 草稿卡片（严格受开关控制）。"""

    def __init__(
        self,
        card: DraftCard,
        *,
        on_action: Callable[[str, dict[str, Any]], None],
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._card = card
        self._on_action = on_action
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Minimum)
        layout = QVBoxLayout(self)
        layout.setSizeConstraint(QLayout.SizeConstraint.SetMinimumSize)
        layout.setContentsMargins(Spacing.L, Spacing.M, Spacing.L, Spacing.M)
        layout.setSpacing(Spacing.S)

        header = QHBoxLayout()
        kind_text = (
            QCoreApplication.translate("AngelaGenUI", "一键报 Bug 草稿")
            if card.draft_kind == "bug_report"
            else QCoreApplication.translate("AngelaGenUI", "一键 PR 草稿")
        )
        header.addWidget(StrongBodyLabel(kind_text, self))
        header.addStretch(1)
        if card.target_label:
            target_lbl = CaptionLabel(card.target_label, self)
            target_lbl.setTextColor(theme_palette(False).text_secondary, theme_palette(True).text_secondary)
            header.addWidget(target_lbl)
        layout.addLayout(header)

        self.title_edit = LineEdit(self)
        self.title_edit.setText(card.title)
        layout.addWidget(self.title_edit)

        self.body_edit = PlainTextEdit(self)
        self.body_edit.setPlainText(card.body)
        self.body_edit.setMaximumHeight(160)
        layout.addWidget(self.body_edit)

        if card.commit_sha:
            sha_lbl = CaptionLabel(f"SHA: {card.commit_sha[:12]}  |  Branch: {card.branch_name}", self)
            sha_lbl.setTextColor(theme_palette(False).text_secondary, theme_palette(True).text_secondary)
            layout.addWidget(sha_lbl)

        if card.diff_summary:
            diff_box = PlainTextEdit(self)
            diff_box.setReadOnly(True)
            diff_box.setPlainText(card.diff_summary)
            diff_box.setMaximumHeight(88)
            layout.addWidget(diff_box)

        if card.test_summary:
            test_lbl = CaptionLabel(card.test_summary, self)
            test_lbl.setWordWrap(True)
            layout.addWidget(test_lbl)

        for note in card.privacy_notes:
            note_lbl = CaptionLabel(f"• {note}", self)
            note_lbl.setWordWrap(True)
            note_lbl.setTextColor(theme_palette(False).text_muted, theme_palette(True).text_muted)
            layout.addWidget(note_lbl)

        layout.addWidget(HorizontalSeparator(self))
        btn_row = QHBoxLayout()
        btn_row.setSpacing(Spacing.S)
        for action in card.actions:
            btn = PrimaryPushButton(action.label, self) if action.style == "primary" else PushButton(action.label, self)
            if action.action_id in ("open_bug_report", "submit_pr"):
                btn.setEnabled(card.enabled)
                btn.clicked.connect(
                    lambda _checked=False, aid=action.action_id, pl=dict(action.payload): self._dispatch_with_edits(
                        aid, pl
                    )
                )
            else:
                btn.clicked.connect(
                    lambda _checked=False, aid=action.action_id, pl=dict(action.payload): self._on_action(aid, pl)
                )
            btn_row.addWidget(btn)
        btn_row.addStretch(1)
        layout.addLayout(btn_row)

    def _dispatch_with_edits(self, action_id: str, payload: dict[str, Any]) -> None:
        merged = dict(payload)
        merged["edited_title"] = self.title_edit.text().strip()
        merged["edited_body"] = self.body_edit.toPlainText().strip()
        self._on_action(action_id, merged)


def build_card_widget(
    card: UiCard,
    *,
    on_approve: Callable[[str, bool], None],
    on_action: Callable[[str, dict[str, Any]], None],
    parent: QWidget | None = None,
) -> QWidget:
    """按可信 UiCard 类型构造对应的原生 Fluent Qt 卡片控件。"""
    if isinstance(card, StatusCard):
        return StatusCardWidget(card, on_action=on_action, parent=parent)
    if isinstance(card, EvidenceCard):
        return EvidenceCardWidget(card, on_action=on_action, parent=parent)
    if isinstance(card, ApprovalCard):
        return ApprovalCardWidget(card, on_approve=on_approve, parent=parent)
    if isinstance(card, StepsCard):
        return StepsCardWidget(card, parent=parent)
    return DraftCardWidget(card, on_action=on_action, parent=parent)


def apply_bubble_style(widget: QWidget, *, is_user: bool) -> None:
    """基于 theme.py 动态语义 token 设置气泡样式，无任何硬编码颜色。"""
    qss = (
        """
        #angelaBubble {
            background-color: $surface_subtle;
            border: 1px solid $border;
            border-radius: $radius_overlay;
        }
        """
        if is_user
        else """
        #angelaBubble {
            background-color: $surface;
            border: 1px solid $divider;
            border-radius: $radius_overlay;
        }
        """
    )
    widget.setStyleSheet(render_qss(qss))
    qconfig.themeChanged.connect(lambda _t=None, w=widget, tmpl=qss: _safe_apply_qss(w, tmpl))


def _safe_apply_qss(widget: QWidget, template: str) -> None:
    try:
        widget.setStyleSheet(render_qss(template))
    except RuntimeError:
        pass
