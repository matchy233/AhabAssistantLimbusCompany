import re
from html import escape

from PySide6.QtCore import QEvent, QSize, Qt, Signal
from PySide6.QtGui import QColor
from PySide6.QtWidgets import QFrame, QHBoxLayout, QPushButton, QSizePolicy, QVBoxLayout
from qfluentwidgets import BodyLabel, CaptionLabel, ToolTipFilter, qconfig, themeColor

from app import mediator
from app.common.theme import AccentTone, Spacing, on_accent, render_qss, theme_palette
from app.common.ui_config import (
    STARLIGHT_BONUS_COSTS,
    STARLIGHT_BONUS_TIPS,
    get_starlight_bonus_tips,
)
from module.config import cfg

_SEGMENT_QSS = """
    QPushButton {
        color: $text_primary;
        background: $fill_subtle;
        border: 1px solid $border;
        border-radius: 0;
        padding: 0 $spacing_s;
        font-size: $font_body;
    }
    QPushButton:hover { background: $fill_hover; }
    QPushButton:pressed { background: $fill_selected; }
    QPushButton[segment="left"] {
        border-right: none;
        border-top-left-radius: $radius_control;
        border-bottom-left-radius: $radius_control;
    }
    QPushButton[segment="right"] {
        border-left: none;
        border-top-right-radius: $radius_control;
        border-bottom-right-radius: $radius_control;
    }
"""

_CHECKED_SEGMENT_QSS = """
    QPushButton[segment="$segment"]:checked { color: $text; background: $rest; }
    QPushButton[segment="$segment"]:checked:hover { background: $hover; }
    QPushButton[segment="$segment"]:checked:pressed { background: $pressed; }
"""


def _blend(top: QColor, bottom: QColor, percent: int) -> QColor:
    channels = zip(top.getRgb()[:3], bottom.getRgb()[:3])
    return QColor(*(round((a * percent + b * (100 - percent)) / 100) for a, b in channels))


def _render_selector_qss() -> str:
    # 等级越高强调色越浓。底色混 surface 而不是白色，深色主题下才不会变成一片亮粉色
    qss = render_qss(_SEGMENT_QSS)
    surface = theme_palette().surface
    for segment, tone in (("left", AccentTone.PALE), ("middle", AccentTone.SOFT), ("right", AccentTone.FULL)):
        rest = _blend(themeColor(), surface, tone)
        text = on_accent(rest)
        qss += render_qss(
            _CHECKED_SEGMENT_QSS,
            segment=segment,
            text=text,
            rest=rest,
            hover=_blend(text, rest, 10),
            pressed=_blend(text, rest, 20),
        )
    return qss


def _format_starlight_tip(title: str, tip_text: str) -> str:
    highlight = theme_palette().highlight.name()
    body = escape("\n".join(tip_text.splitlines()[1:]))
    body = re.sub(r"\\yellow\{([^{}]*)\}", rf'<b style="color:{highlight}">\1</b>', body)
    return f"<b>{escape(title)}</b><br>" + body.replace("\n", "<br>")


class StarlightToolTipFilter(ToolTipFilter):
    """点击会收起提示；鼠标还停在按钮上时重新计时，再显示一次"""

    def eventFilter(self, obj, event):
        if event.type() == QEvent.Type.MouseButtonRelease and obj.underMouse():
            super().eventFilter(obj, QEvent(QEvent.Type.Enter))
        return super().eventFilter(obj, event)


class StarlightNameButton(QPushButton):
    def __init__(self, name: str, cost: int, parent=None):
        super().__init__(parent)
        self.name_label = BodyLabel(name, self)
        self.name_label.setWordWrap(True)
        self.name_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.cost_label = CaptionLabel(str(cost), self)
        self._highest_cost = cost * 3
        for label in (self.name_label, self.cost_label):
            label.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.setAccessibleName(name)

        self.name_layout = QHBoxLayout(self)
        self.name_layout.setContentsMargins(Spacing.S, Spacing.XS, Spacing.XS, Spacing.XS)
        self.name_layout.setSpacing(Spacing.XS)
        self.name_layout.addWidget(self.name_label, 1)
        self.name_layout.addWidget(self.cost_label, 0, Qt.AlignmentFlag.AlignTop)

    # 高度固定按两行名称算，不随宽度和语言变化；否则布局会按标签实际折成的行数压缩按钮
    def hasHeightForWidth(self) -> bool:
        return False

    # 名称只在空格处折成最多两行；数字按最高等级留位置，点击升级时宽度不变
    def sizeHint(self) -> QSize:
        self.name_label.ensurePolished()
        self.cost_label.ensurePolished()
        metrics = self.name_label.fontMetrics()
        name = self.name_label.text()
        words = name.split(" ") if self.name_label.wordWrap() else [name]
        name_width = min(
            max(metrics.horizontalAdvance(" ".join(words[:i])), metrics.horizontalAdvance(" ".join(words[i:])))
            for i in range(1, len(words) + 1)
        )
        cost_width = self.cost_label.fontMetrics().horizontalAdvance(str(self._highest_cost))
        margins = self.name_layout.contentsMargins()
        return QSize(
            name_width + self.name_layout.spacing() + cost_width + margins.left() + margins.right(),
            2 * metrics.height() + margins.top() + margins.bottom(),
        )

    def set_name(self, name: str):
        self.name_label.setText(name)
        self.setAccessibleName(name)
        self.updateGeometry()

    def set_cost(self, cost: int):
        self.cost_label.setText(str(cost))


class StarlightLevelSelector(QFrame):
    """A three-part selector for default, +, and ++ starlight levels."""

    stateChangedByClick = Signal(int)

    def __init__(
        self,
        config_name: str,
        label_text: str,
        parent=None,
        *,
        starlight_index: int | None = None,
        base_cost: int | None = None,
        emit_team_setting: bool = True,
    ):
        super().__init__(parent)
        self.setObjectName(config_name)
        self.config_name = config_name
        self.starlight_index = starlight_index if starlight_index is not None else int(config_name.split("_")[-1])
        self.base_cost = base_cost if base_cost is not None else STARLIGHT_BONUS_COSTS[self.starlight_index - 1]
        self.emit_team_setting = emit_team_setting
        self.bonus_value = 0

        self.segment_layout = QHBoxLayout(self)
        self.segment_layout.setContentsMargins(0, 0, 0, 0)
        self.segment_layout.setSpacing(0)

        self.default_button = self.__create_button(label_text, "left")
        self.level_one_button = self.__create_button("+", "middle")
        self.level_two_button = self.__create_button("++", "right")

        self.segment_layout.addWidget(self.default_button, 13)
        self.segment_layout.addWidget(self.level_one_button, 4)
        self.segment_layout.addWidget(self.level_two_button, 4)

        self.default_button.clicked.connect(lambda _checked=False: self.__on_segment_clicked(0))
        self.level_one_button.clicked.connect(lambda _checked=False: self.__on_segment_clicked(1))
        self.level_two_button.clicked.connect(lambda _checked=False: self.__on_segment_clicked(2))
        self.__apply_theme()
        qconfig.themeChanged.connect(self.__apply_theme)
        qconfig.themeColorChanged.connect(self.__apply_theme)

    def __create_button(self, text: str, segment: str) -> QPushButton:
        if segment == "left":
            button = StarlightNameButton(text, self.base_cost, self)
        else:
            button = QPushButton(text, self)
        button.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        button.setCheckable(True)
        button.setProperty("segment", segment)
        button.installEventFilter(StarlightToolTipFilter(button, showDelay=1000))
        return button

    def __apply_theme(self):
        self.setStyleSheet(_render_selector_qss())
        self.__refresh_tooltips()

    def __refresh_tooltips(self):
        if not 1 <= self.starlight_index <= len(STARLIGHT_BONUS_TIPS):
            return
        tips = get_starlight_bonus_tips(self.starlight_index - 1)
        title = self.default_button.name_label.text()
        self.default_button.setToolTip(_format_starlight_tip(title, tips["buff"]))
        self.level_one_button.setToolTip(_format_starlight_tip(f"{title}+", tips["buff+"]))
        self.level_two_button.setToolTip(_format_starlight_tip(f"{title}++", tips["buff++"]))

    def __on_segment_clicked(self, target_level: int):
        target_value = target_level + 1
        if target_value > self.bonus_value:
            bonus_value = target_value
        else:
            bonus_value = target_level

        self.stateChangedByClick.emit(bonus_value)
        if self.emit_team_setting:
            mediator.team_setting.emit({f"starlight_state_{self.starlight_index}": bonus_value})

    def set_state(self, bonus_value: int):
        self.bonus_value = max(0, min(int(bonus_value), 3))

        self.default_button.setChecked(self.bonus_value >= 1)
        self.level_one_button.setChecked(self.bonus_value >= 2)
        self.level_two_button.setChecked(self.bonus_value >= 3)
        self.default_button.set_cost(self.base_cost * max(1, self.bonus_value))

    def set_label_text(self, text: str):
        self.default_button.set_name(text)
        self.__refresh_tooltips()


class StarlightCard(QFrame):
    def __init__(self, class_name: str, label_text: str, team_num: int, parent=None):
        super().__init__(parent)
        self.starlight_index: int = int(class_name.split("_")[-1])
        self.bonus_value = 0
        if team_config := cfg.config.teams.get(str(team_num)):
            self.bonus_value = team_config.opening_bonus[self.starlight_index - 1]

        self.label_text = label_text
        self.main_layout = QVBoxLayout(self)
        self.main_layout.setContentsMargins(0, 0, 0, 0)
        self.starlight_checkbox = StarlightLevelSelector(class_name, label_text, self)
        self.starlight_checkbox.set_state(self.bonus_value)
        self.main_layout.addWidget(self.starlight_checkbox)
