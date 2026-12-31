from collections.abc import Callable

from PySide6.QtCore import QEvent, QModelIndex, QPoint, QRect, QSize, Qt, Signal
from PySide6.QtGui import QFont, QPainter
from PySide6.QtWidgets import QStyle, QStyleOptionViewItem, QToolTip
from qfluentwidgets import FluentIcon as FIF
from qfluentwidgets import FluentIconBase, ListItemDelegate, themeColor
from qfluentwidgets.common.font import getFont

from app.base_combination import TASK_ROW_BUTTON_SIZE, TASK_ROW_HEIGHT, TASK_ROW_MARGINS
from app.base_tools import GEAR_ICON_SIZE
from app.common.icons import AppIcons
from app.common.theme import Radius, Spacing, ThemePalette, accent_tint, theme_palette

# 与 CheckBoxWithButton 行里 qfluentwidgets CheckBox 的方框和文字位置对齐（方框比行边距多 1px）
CHECK_X = TASK_ROW_MARGINS[0] + 1
CHECK_SIZE = 20
TEXT_X = CHECK_X + CHECK_SIZE + Spacing.S
ACTION_ICON_SIZE = 16


def centered(rect: QRect, size: int, x: int | None = None) -> QRect:
    left = rect.x() + (rect.width() - size) // 2 if x is None else x
    return QRect(left, rect.y() + (rect.height() - size) // 2, size, size)


def indicator_rect(row_rect: QRect) -> QRect:
    return centered(row_rect, CHECK_SIZE, x=row_rect.x() + CHECK_X)


def gear_rect(row_rect: QRect) -> QRect:
    x = row_rect.x() + row_rect.width() - TASK_ROW_MARGINS[2] - TASK_ROW_BUTTON_SIZE
    return centered(row_rect, TASK_ROW_BUTTON_SIZE, x=x)


def paint_row_background(
    painter: QPainter, rect: QRect, palette: ThemePalette, *, hovered: bool, running: bool = False
) -> None:
    if running:
        brush = accent_tint()
    elif hovered:
        brush = palette.fill_hover
    else:
        return
    painter.setPen(Qt.NoPen)
    painter.setBrush(brush)
    painter.drawRoundedRect(rect, Radius.CONTROL, Radius.CONTROL)


def paint_icon(painter: QPainter, icon: FluentIconBase, rect: QRect, color) -> None:
    icon.render(painter, rect, fill=color.name())


def paint_gear(painter: QPainter, gear: QRect, palette: ThemePalette, *, selected: bool, hovered: bool) -> None:
    # 和 ChangePageButton 的齿轮一致：平时灰色空心，悬停强调色空心，选中强调色实心
    icon = AppIcons.SETTING_FILLED if selected else AppIcons.SETTING
    color = themeColor() if selected or hovered else palette.icon_secondary
    paint_icon(painter, icon, centered(gear, GEAR_ICON_SIZE), color)


class TaskItemDelegate(ListItemDelegate):
    """紧凑列表行委托：勾选框、名称、悬停/选中时行内操作按钮与右侧设置齿轮。"""

    actionTriggered = Signal(str, str)

    ACTIONS = ("copy", "rename", "delete")

    def __init__(
        self,
        parent,
        *,
        id_role: int,
        running_role: int,
        action_tooltips: Callable[[], dict[str, str]] | None = None,
    ):
        super().__init__(parent)
        self.margin = 0
        self._id_role = id_role
        self._running_role = running_role
        self._action_tooltips = action_tooltips
        self.actions_enabled = True
        self.hover_action: tuple[int, str] | None = None

    def action_rects(self, row_rect: QRect) -> dict[str, QRect]:
        rects: dict[str, QRect] = {}
        cell = gear_rect(row_rect)
        for name in reversed(self.ACTIONS):
            cell = cell.translated(-TASK_ROW_BUTTON_SIZE, 0)
            rects[name] = cell
        return rects

    def _is_selected(self, option: QStyleOptionViewItem) -> bool:
        return bool(option.state & QStyle.StateFlag.State_Selected)

    def shows_actions(self, index: QModelIndex, selected: bool) -> bool:
        row = index.row()
        return (
            self.actions_enabled
            and index.data(Qt.ItemDataRole.CheckStateRole) is not None
            and (row == self.hoverRow or selected)
        )

    def action_at(self, index: QModelIndex, option_rect: QRect, pos: QPoint, selected: bool) -> str | None:
        if not self.shows_actions(index, selected):
            return None
        for name, rect in self.action_rects(option_rect).items():
            if rect.contains(pos):
                return name
        return None

    def on_checkbox(self, option_rect: QRect, pos: QPoint) -> bool:
        return indicator_rect(option_rect).adjusted(-Spacing.XS, -Spacing.XS, Spacing.XS, Spacing.XS).contains(pos)

    def sizeHint(self, option, index):
        return QSize(option.rect.width(), TASK_ROW_HEIGHT)

    def _paint_actions(self, painter: QPainter, rect: QRect, row: int, palette: ThemePalette) -> int:
        rects = self.action_rects(rect)
        icons = {"copy": FIF.COPY, "rename": FIF.EDIT, "delete": FIF.DELETE}
        for name, icon in icons.items():
            # 整行悬停时已经有浅底，行内按钮只换颜色，不再单独画底
            color = themeColor() if self.hover_action == (row, name) else palette.icon_secondary
            paint_icon(painter, icon, centered(rects[name], ACTION_ICON_SIZE), color)
        return rects["copy"].left()

    def _paint_title(
        self,
        painter: QPainter,
        rect: QRect,
        text_right: int,
        index: QModelIndex,
        running: bool,
        palette: ThemePalette,
    ) -> None:
        x = rect.x() + TEXT_X
        painter.setPen(palette.text_primary)
        painter.setFont(getFont(14, QFont.DemiBold if running else QFont.Normal))
        text_w = max(0, text_right - x)
        title = painter.fontMetrics().elidedText(index.data(Qt.ItemDataRole.DisplayRole) or "", Qt.ElideRight, text_w)
        painter.drawText(QRect(x, rect.y(), text_w, rect.height()), Qt.AlignVCenter, title)

    def paint(self, painter: QPainter, option: QStyleOptionViewItem, index: QModelIndex):
        rect = QRect(option.rect)
        row = index.row()
        selected = self._is_selected(option)
        hovered = self.hoverRow == row
        running = bool(index.data(self._running_role))
        palette = theme_palette()

        painter.save()
        painter.setRenderHint(QPainter.Antialiasing)
        paint_row_background(painter, rect, palette, hovered=hovered, running=running)

        if index.data(Qt.ItemDataRole.CheckStateRole) is not None:
            # ListItemDelegate 把方框画在 rect.x() + 15
            opt = QStyleOptionViewItem(option)
            opt.rect = rect.translated(indicator_rect(rect).x() - rect.x() - 15, 0)
            self._drawCheckBox(painter, opt, index)

        gear = gear_rect(rect)
        paint_gear(painter, gear, palette, selected=selected, hovered=hovered)
        text_right = (
            self._paint_actions(painter, rect, row, palette) if self.shows_actions(index, selected) else gear.left()
        )
        self._paint_title(painter, rect, text_right, index, running, palette)
        painter.restore()

    def editorEvent(self, event, model, option, index):
        etype = event.type()
        if etype not in (
            QEvent.Type.MouseButtonPress,
            QEvent.Type.MouseButtonRelease,
            QEvent.Type.MouseButtonDblClick,
        ):
            return super().editorEvent(event, model, option, index)
        if event.button() != Qt.MouseButton.LeftButton:
            return super().editorEvent(event, model, option, index)

        pos = event.position().toPoint()
        selected = self._is_selected(option)
        action = self.action_at(index, option.rect, pos, selected)
        if action is not None:
            if etype == QEvent.Type.MouseButtonRelease:
                task_id = index.data(self._id_role)
                if task_id:
                    self.actionTriggered.emit(action, str(task_id))
            # 吞掉 Press / Release / DblClick，防止双击行内按钮误进入改名编辑态
            return True

        if self.on_checkbox(option.rect, pos):
            if etype == QEvent.Type.MouseButtonRelease:
                current = index.data(Qt.ItemDataRole.CheckStateRole)
                new_state = Qt.CheckState.Unchecked if current == Qt.CheckState.Checked else Qt.CheckState.Checked
                model.setData(index, new_state, Qt.ItemDataRole.CheckStateRole)
            return True

        return super().editorEvent(event, model, option, index)

    def helpEvent(self, event, view, option, index):
        if event.type() == QEvent.Type.ToolTip and self._action_tooltips is not None:
            action = self.action_at(index, option.rect, event.pos(), self._is_selected(option))
            if action is not None:
                tip = self._action_tooltips().get(action, "")
                if tip:
                    QToolTip.showText(event.globalPos(), tip, view)
                    return True
            QToolTip.hideText()
            return True
        return super().helpEvent(event, view, option, index)
