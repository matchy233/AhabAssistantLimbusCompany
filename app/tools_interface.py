from time import sleep

from PySide6.QtCore import QT_TRANSLATE_NOOP, Qt, QThread
from PySide6.QtWidgets import QApplication, QWidget
from qfluentwidgets import (
    ExpandLayout,
    InfoBarPosition,
    ScrollArea,
)
from qfluentwidgets import FluentIcon as FIF

from app.base_combination import BasePushSettingCard, BaseSettingCardGroup
from app.card.messagebox_custom import BaseInfoBar
from app.common.theme import Spacing
from app.language_manager import LanguageManager
from app.tools import manager as tool_manager


class ToolsInterface(ScrollArea):
    def __init__(self, parent=None):
        super().__init__(parent=parent)
        self.setObjectName("ToolsInterface")
        self.tools = {}
        self.__init_widget()
        self.__init_card()
        self.__initLayout()
        self.__connect_signal()
        self.setWidget(self.scroll_widget)
        self.enableTransparentBackground()  # 设置滚动区域和内容容器的透明背景，使显示主窗口背景色

        LanguageManager().register_component(self)

    def __init_widget(self):
        self.scroll_widget = QWidget()
        self.scroll_widget.setObjectName("scrollWidget")
        self.expand_layout = ExpandLayout(self.scroll_widget)
        # 右边距给悬浮滚动条留位置
        self.expand_layout.setContentsMargins(0, 0, Spacing.L, Spacing.L)
        self.setWidgetResizable(True)

    def __init_card(self):
        self.tools_group = BaseSettingCardGroup(QT_TRANSLATE_NOOP("BaseSettingCardGroup", "工具箱"), self.scroll_widget)
        self.auto_battle_card = BasePushSettingCard(
            QT_TRANSLATE_NOOP("BasePushSettingCard", "运行"),
            FIF.CAFE,
            QT_TRANSLATE_NOOP("BasePushSettingCard", "自动战斗"),
            QT_TRANSLATE_NOOP(
                "BasePushSettingCard",
                "这只是一个为你自动按下P键和Enter键的小工具，不要怀抱太多期待",
            ),
            parent=self.tools_group,
            running_text=QT_TRANSLATE_NOOP("BasePushSettingCard", "运行中"),
        )
        self.auto_production_card = BasePushSettingCard(
            QT_TRANSLATE_NOOP("BasePushSettingCard", "运行"),
            FIF.CAFE,
            QT_TRANSLATE_NOOP("BasePushSettingCard", "自动体力换饼"),
            QT_TRANSLATE_NOOP("BasePushSettingCard", "辅助自动换饼小工具，防止体力溢出"),
            parent=self.tools_group,
            running_text=QT_TRANSLATE_NOOP("BasePushSettingCard", "运行中"),
        )
        self.schemacraft_card = BasePushSettingCard(
            QT_TRANSLATE_NOOP("BasePushSettingCard", "运行"),
            FIF.CAFE,
            QT_TRANSLATE_NOOP("BasePushSettingCard", "图式构筑"),
            QT_TRANSLATE_NOOP("BasePushSettingCard", "击败第一层首领后结算图式构筑通行证经验，并自动重开"),
            parent=self.tools_group,
            running_text=QT_TRANSLATE_NOOP("BasePushSettingCard", "运行中"),
        )
        self.get_screenshot_card = BasePushSettingCard(
            QT_TRANSLATE_NOOP("BasePushSettingCard", "运行"),
            FIF.CAFE,
            QT_TRANSLATE_NOOP("BasePushSettingCard", "截图小工具"),
            QT_TRANSLATE_NOOP("BasePushSettingCard", "辅助截图小工具"),
            parent=self.tools_group,
            running_text=QT_TRANSLATE_NOOP("BasePushSettingCard", "运行中"),
        )
        self.angela_card = BasePushSettingCard(
            QT_TRANSLATE_NOOP("BasePushSettingCard", "打开"),
            FIF.ROBOT,
            QT_TRANSLATE_NOOP("BasePushSettingCard", "安吉拉 (AI Agent)"),
            QT_TRANSLATE_NOOP(
                "BasePushSettingCard",
                "接入 ACP / BYOK 与 MCP，用自然语言值守镜牢、图式构筑、排查报错与一键报 bug",
            ),
            parent=self.tools_group,
            running_text=QT_TRANSLATE_NOOP("BasePushSettingCard", "已打开"),
        )

    def __initLayout(self):
        self.tools_group.addSettingCard(self.auto_battle_card)
        self.tools_group.addSettingCard(self.auto_production_card)
        self.tools_group.addSettingCard(self.schemacraft_card)
        self.tools_group.addSettingCard(self.get_screenshot_card)
        self.tools_group.addSettingCard(self.angela_card)

        self.expand_layout.addWidget(self.tools_group)

    def __connect_signal(self):
        self.auto_battle_card.clicked.connect(
            lambda: self._tool_start(
                "battle",
                self.auto_battle_card,
            )
        )
        self.auto_production_card.clicked.connect(lambda: self._tool_start("production", self.auto_production_card))
        self.schemacraft_card.clicked.connect(lambda: self._tool_start("schemacraft", self.schemacraft_card))
        self.get_screenshot_card.clicked.connect(lambda: self._tool_start("screenshot", self.get_screenshot_card))
        self.angela_card.clicked.connect(self._open_angela)

    def _open_angela(self):
        # 安吉拉窗口由 MainWindow 持有的 AngelaService 独立管理，不进入 self.tools，
        # 避免与图式构筑互斥锁死或在主窗口退出时误报工具占用。
        win = self.window()
        open_fn = getattr(win, "open_angela", None)
        if callable(open_fn):
            open_fn()

    def _tool_start(self, tool_name: str, card: BasePushSettingCard):
        if tool_name in self.tools:
            tool = self.tools[tool_name]
            if isinstance(tool.w, QWidget):
                tool.w.activateWindow()
                tool.w.raise_()
            return
        if self.schemacraft_running():
            return
        if tool_name in ("battle", "production", "schemacraft"):
            coordinator = getattr(self.window(), "task_coordinator", None)
            if coordinator is not None and coordinator.is_busy():
                return
        tool = tool_manager.start(tool_name)
        self.tools[tool_name] = tool
        while tool.initialized is False:
            QApplication.processEvents()
            sleep(0.01)
        if tool.initialized is None:
            self.tools.pop(tool_name, None)
            return
        if tool_name == "schemacraft":
            tool.w.can_start = lambda: not self.window()._has_running_script() and not (
                self.tools.keys() - {"schemacraft"}
            )
        elif tool_name in ("battle", "production"):
            tool.w.can_start = lambda: not self.window()._has_running_script()
        card.update_button(is_running=True)
        tool.w.destroyed.connect(lambda _: self.tools.pop(tool_name, None))
        tool.w.destroyed.connect(lambda _: card.update_button(is_running=False))
        if tool_name == "screenshot":
            tool.w.on_saved_timestr.connect(self._onScreenshotToolButtonPressed)
        if isinstance(tool.w, QThread):
            tool.w.start()

    def schemacraft_running(self) -> bool:
        tool = self.tools.get("schemacraft")
        return tool is not None and tool.w is not None and tool.w.is_running()

    def _onScreenshotToolButtonPressed(self, time_str: str):
        title = QT_TRANSLATE_NOOP("BaseInfoBar", "截图完成")
        msg = QT_TRANSLATE_NOOP("BaseInfoBar", "图片保存为 AALC > screenshot_{time_str}.png")
        BaseInfoBar.success(
            title=title,
            content=msg,
            content_kwargs={"time_str": time_str},
            orient=Qt.Horizontal,
            isClosable=True,
            position=InfoBarPosition.BOTTOM_RIGHT,
            duration=-1,
            parent=self,
        )

    def retranslateUi(self):
        self.tools_group.retranslateUi()
        self.auto_battle_card.retranslateUi()
        self.auto_production_card.retranslateUi()
        self.schemacraft_card.retranslateUi()
        self.get_screenshot_card.retranslateUi()
        self.angela_card.retranslateUi()
