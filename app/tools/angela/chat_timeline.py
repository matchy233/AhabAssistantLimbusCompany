"""流式对话时间线控件：限频安全 Markdown 气泡、工具状态条与内联可信卡片。"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from markdown_it import MarkdownIt
from PySide6.QtCore import QCoreApplication, Qt, QTimer
from PySide6.QtWidgets import QHBoxLayout, QLayout, QSizePolicy, QVBoxLayout, QWidget
from qfluentwidgets import (
    BodyLabel,
    CaptionLabel,
    ScrollArea,
    StrongBodyLabel,
)

from app.common.theme import Spacing, theme_palette
from app.tools.angela.genui_widgets import (
    ApprovalCardWidget,
    StepsCardWidget,
    apply_bubble_style,
    build_card_widget,
)
from module.angela.models import ApprovalCard, StepsCard, UiCard

# 禁用原始 HTML 渲染，防止模型输出嵌入不可信标签或加载任意本地资源。
_MARKDOWN = MarkdownIt("commonmark", {"html": False, "breaks": True})


class _MessageBubble(QWidget):
    """单条对话气泡，支持流式文本增量追加与 60ms 限频重绘。"""

    def __init__(self, *, role: str, text: str, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._role = role
        self._raw_text = text
        self._dirty = False
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Minimum)

        outer = QHBoxLayout(self)
        outer.setSizeConstraint(QLayout.SizeConstraint.SetMinimumSize)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(Spacing.S)

        self._box = QWidget(self)
        self._box.setObjectName("angelaBubble")
        apply_bubble_style(self._box, is_user=(role == "user"))
        box_layout = QVBoxLayout(self._box)
        box_layout.setContentsMargins(Spacing.M, Spacing.S, Spacing.M, Spacing.S)
        box_layout.setSpacing(Spacing.XS)

        role_title = (
            QCoreApplication.translate("AngelaTimeline", "你")
            if role == "user"
            else QCoreApplication.translate("AngelaTimeline", "安吉拉")
            if role == "assistant"
            else QCoreApplication.translate("AngelaTimeline", "系统")
        )
        header = CaptionLabel(role_title, self._box)
        header.setTextColor(theme_palette(False).text_muted, theme_palette(True).text_muted)
        box_layout.addWidget(header)

        self._content = BodyLabel("", self._box)
        self._content.setWordWrap(True)
        self._content.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self._content.setOpenExternalLinks(False)
        self._content.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        box_layout.addWidget(self._content)

        if role == "user":
            outer.addStretch(1)
            outer.addWidget(self._box, 4)
        else:
            outer.addWidget(self._box, 5)
            outer.addStretch(1)

        self._flush_timer = QTimer(self)
        self._flush_timer.setSingleShot(True)
        self._flush_timer.setInterval(60)
        self._flush_timer.timeout.connect(self._render_now)
        self._render_now()

    def append_delta(self, delta: str) -> None:
        """追加流式增量并按 60ms 节流刷新富文本内容。"""
        self._raw_text += delta
        self._dirty = True
        if not self._flush_timer.isActive():
            self._flush_timer.start()

    def flush(self) -> None:
        """立即刷新尚在缓冲中的流式文本。"""
        if self._flush_timer.isActive():
            self._flush_timer.stop()
        if self._dirty:
            self._render_now()

    def _render_now(self) -> None:
        self._dirty = False
        if self._role == "user":
            self._content.setTextFormat(Qt.TextFormat.PlainText)
            self._content.setText(self._raw_text)
        else:
            self._content.setTextFormat(Qt.TextFormat.RichText)
            self._content.setText(_MARKDOWN.render(self._raw_text))


class ChatTimeline(ScrollArea):
    """支持用户气泡、流式回复、工具状态行与可信内联卡片的滚动时间线。"""

    def __init__(
        self,
        *,
        on_approve: Callable[[str, bool], None],
        on_action: Callable[[str, dict[str, Any]], None],
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._on_approve = on_approve
        self._on_action = on_action
        self._active_assistant: _MessageBubble | None = None
        self._approval_widgets: dict[str, ApprovalCardWidget] = {}
        self._latest_steps_widget: StepsCardWidget | None = None

        self._container = QWidget(self)
        self._layout = QVBoxLayout(self._container)
        self._layout.setSizeConstraint(QLayout.SizeConstraint.SetMinAndMaxSize)
        self._layout.setContentsMargins(Spacing.M, Spacing.M, Spacing.L, Spacing.M)
        self._layout.setSpacing(Spacing.M)
        self._layout.addStretch(1)

        self.setWidgetResizable(True)
        self.setWidget(self._container)
        # enableTransparentBackground 必须在 setWidget 之后调用，否则深色主题背景会发白。
        self.enableTransparentBackground()

    def _is_near_bottom(self) -> bool:
        bar = self.verticalScrollBar()
        return bar.maximum() - bar.value() <= 40

    def _scroll_to_bottom(self) -> None:
        QTimer.singleShot(0, lambda: self.verticalScrollBar().setValue(self.verticalScrollBar().maximum()))

    def _insert_widget(self, widget: QWidget) -> None:
        stick = self._is_near_bottom()
        insert_pos = max(0, self._layout.count() - 1)
        self._layout.insertWidget(insert_pos, widget)
        if stick:
            self._scroll_to_bottom()

    def add_message(self, *, role: str, text: str) -> None:
        """追加一条完整文本消息。"""
        self.finish_assistant_stream()
        bubble = _MessageBubble(role=role, text=text, parent=self._container)
        self._insert_widget(bubble)

    def append_assistant_delta(self, delta: str) -> None:
        """向当前流式回复气泡追加文本增量。"""
        if not delta:
            return
        stick = self._is_near_bottom()
        if self._active_assistant is None:
            self._active_assistant = _MessageBubble(role="assistant", text=delta, parent=self._container)
            self._insert_widget(self._active_assistant)
        else:
            self._active_assistant.append_delta(delta)
        if stick:
            self._scroll_to_bottom()

    def finish_assistant_stream(self) -> None:
        """结束当前流式气泡并强制刷新尾部字符。"""
        if self._active_assistant is not None:
            self._active_assistant.flush()
            self._active_assistant = None

    def add_tool_status(self, tool_name: str, status: str) -> None:
        """在时间线追加紧凑的工具执行状态提示行。"""
        pill = CaptionLabel(f"[{status}] {tool_name}", self._container)
        pill.setTextColor(theme_palette(False).text_muted, theme_palette(True).text_muted)
        self._insert_widget(pill)

    def add_notice(self, text: str, *, is_error: bool = False) -> None:
        """在时间线追加系统提醒或错误提示条。"""
        lbl = StrongBodyLabel(text, self._container) if is_error else CaptionLabel(text, self._container)
        lbl.setWordWrap(True)
        if is_error:
            lbl.setTextColor(theme_palette(False).attention, theme_palette(True).attention)
        else:
            lbl.setTextColor(theme_palette(False).text_secondary, theme_palette(True).text_secondary)
        self._insert_widget(lbl)

    def add_or_update_card(self, card: UiCard) -> None:
        """渲染可信 Generative UI 卡片；相同 approval_id 或步骤卡片原地更新。"""
        if isinstance(card, ApprovalCard):
            existing = self._approval_widgets.get(card.approval_id)
            if existing is not None:
                existing.update_status(card.resolved_status)
                return
            widget = build_card_widget(
                card,
                on_approve=self._on_approve,
                on_action=self._on_action,
                parent=self._container,
            )
            if isinstance(widget, ApprovalCardWidget):
                self._approval_widgets[card.approval_id] = widget
            self._insert_widget(widget)
            return

        if isinstance(card, StepsCard):
            if self._latest_steps_widget is not None:
                self._latest_steps_widget.update_steps(card)
                return
            widget = build_card_widget(
                card,
                on_approve=self._on_approve,
                on_action=self._on_action,
                parent=self._container,
            )
            if isinstance(widget, StepsCardWidget):
                self._latest_steps_widget = widget
            self._insert_widget(widget)
            return

        self.finish_assistant_stream()
        widget = build_card_widget(
            card,
            on_approve=self._on_approve,
            on_action=self._on_action,
            parent=self._container,
        )
        self._insert_widget(widget)

    def clear_all(self) -> None:
        """清空时间线全部消息与卡片。"""
        self._active_assistant = None
        self._approval_widgets.clear()
        self._latest_steps_widget = None
        while self._layout.count() > 1:
            item = self._layout.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.hide()
                widget.setParent(None)
                widget.deleteLater()
