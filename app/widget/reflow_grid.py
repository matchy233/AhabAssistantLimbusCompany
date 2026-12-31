from collections.abc import Iterable, Sequence

from PySide6.QtCore import QEvent, QSize, Qt
from PySide6.QtWidgets import QGridLayout, QSizePolicy, QWidget
from qfluentwidgets import ComboBox

from app.common.theme import Spacing

# Qt 的 QWIDGETSIZE_MAX，PySide6 没有导出
_QWIDGETSIZE_MAX = (1 << 24) - 1
_LEFT = Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter


def _needed_width(widget: QWidget) -> int:
    return max(widget.sizeHint().width(), widget.minimumWidth())


def fit_longest_option(combos: Iterable[ComboBox]) -> None:
    """ComboBox 的宽度只看当前选项；按最长的选项定最小宽，换选项时布局不跳，这组下拉框也一样宽。"""
    width = 0
    combos = list(combos)
    for combo in combos:
        combo.ensurePolished()
        metrics = combo.fontMetrics()
        chrome = combo.sizeHint().width() - metrics.horizontalAdvance(combo.text())
        texts = (combo.itemText(index) for index in range(combo.count()))
        width = max(width, chrome + max(map(metrics.horizontalAdvance, texts), default=0))
    for combo in combos:
        combo.setMinimumWidth(width)


class ReflowGrid(QWidget):
    """列数随宽度变化的网格：从 columns 里取放得下的最大一个，控件不会窄过自己的文字。"""

    def __init__(self, columns: Sequence[int], parent: QWidget | None = None):
        super().__init__(parent)
        self._columns = sorted(columns, reverse=True)
        self._current = self._columns[0]
        self._grid = QGridLayout(self)
        self._grid.setContentsMargins(0, 0, 0, 0)
        self._grid.setSpacing(Spacing.S)

    def _width_for(self, columns: int) -> int:
        raise NotImplementedError

    def _place(self, columns: int) -> None:
        raise NotImplementedError

    def _refit(self) -> None:
        width = self.contentsRect().width()
        columns = next((n for n in self._columns if self._width_for(n) <= width), self._columns[-1])
        if columns != self._current:
            self._current = columns
            self._place_all()

    def _place_all(self) -> None:
        while self._grid.count():
            self._grid.takeAt(0)
        self._place(self._current)

    # 不能用布局自己的最小宽：那是当前列数的宽度，外层滚动区会按它撑住，窗口变窄时就不会减少列数
    def minimumSizeHint(self) -> QSize:
        margins = self.contentsMargins()
        width = self._width_for(self._columns[-1]) + margins.left() + margins.right()
        return QSize(width, super().minimumSizeHint().height())

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._refit()

    def event(self, event: QEvent) -> bool:
        handled = super().event(event)
        if event.type() == QEvent.Type.LayoutRequest:
            self._refit()
        return handled


class ColumnGrid(ReflowGrid):
    """一组同类控件从左到右、从上到下排列，各行按列对齐。"""

    def __init__(self, columns: Sequence[int], parent: QWidget | None = None):
        super().__init__(columns, parent)
        self._cells: list[tuple[QWidget, Qt.AlignmentFlag]] = []

    def addWidget(self, widget: QWidget, alignment: Qt.AlignmentFlag = _LEFT) -> None:
        widget.setSizePolicy(QSizePolicy.Policy.Minimum, widget.sizePolicy().verticalPolicy())
        self._cells.append((widget, alignment))
        self._place_all()

    def _width_for(self, columns: int) -> int:
        widths = [0] * columns
        for index, (widget, _) in enumerate(self._cells):
            column = index % columns
            widths[column] = max(widths[column], _needed_width(widget))
        return sum(widths) + self._grid.horizontalSpacing() * (columns - 1)

    def _place(self, columns: int) -> None:
        for column in range(self._columns[0]):
            self._grid.setColumnStretch(column, int(column < columns))
        for index, (widget, alignment) in enumerate(self._cells):
            self._grid.addWidget(widget, *divmod(index, columns), alignment)


class SettingsForm(ReflowGrid):
    """左边一列勾选框或标签，右边最多两列控件；放不下两列时第二个控件换到下一行。"""

    def __init__(self, parent: QWidget | None = None):
        super().__init__((2, 1), parent)
        self._rows: list[tuple[QWidget | None, tuple[QWidget, ...], bool]] = []

    def add_row(self, label: QWidget | None, *controls: QWidget) -> None:
        self._add(label, controls, spans=False)

    def add_wide_row(self, label: QWidget | None, control: QWidget) -> None:
        """control 占满右边两列"""
        self._add(label, (control,), spans=True)

    def _add(self, label: QWidget | None, controls: tuple[QWidget, ...], spans: bool) -> None:
        # CheckBoxWithComboBox 给勾选框和下拉框写死了宽度，进了网格由列宽决定
        for widget in (label, *controls):
            if widget is not None:
                widget.setMinimumWidth(0)
                widget.setMaximumWidth(_QWIDGETSIZE_MAX)
        if label is not None:
            label.setSizePolicy(QSizePolicy.Policy.Minimum, label.sizePolicy().verticalPolicy())
        self._rows.append((label, controls, spans))
        self._place_all()

    def _width_for(self, columns: int) -> int:
        label_width = max((_needed_width(label) for label, _, _ in self._rows if label is not None), default=0)
        control_width = max((_needed_width(c) for _, cs, spans in self._rows if not spans for c in cs), default=0)
        spanning = max((c.minimumSizeHint().width() for _, cs, spans in self._rows if spans for c in cs), default=0)
        spacing = self._grid.horizontalSpacing()
        controls_width = max(control_width * columns + spacing * (columns - 1), spanning)
        return label_width + spacing + controls_width

    def _place(self, columns: int) -> None:
        self._grid.setColumnStretch(1, 1)
        self._grid.setColumnStretch(2, int(columns == 2))
        row = 0
        for label, controls, spans in self._rows:
            if label is not None:
                self._grid.addWidget(label, row, 0, _LEFT)
            if spans:
                self._grid.addWidget(controls[0], row, 1, 1, columns)
                row += 1
                continue
            for index, control in enumerate(controls):
                line, column = divmod(index, columns)
                self._grid.addWidget(control, row + line, column + 1)
            row += -(-len(controls) // columns)
