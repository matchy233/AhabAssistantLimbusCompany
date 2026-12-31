from PySide6.QtCore import QT_TRANSLATE_NOOP, QEvent, Qt, QTimer
from PySide6.QtGui import QPixmap
from PySide6.QtWidgets import (
    QFileDialog,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)
from qfluentwidgets import (
    ComboBox,
    ExpandSettingCard,
    InfoBarPosition,
    PrimaryPushButton,
    PushButton,
    ScrollArea,
    SmoothMode,
    ToolButton,
    ToolTipFilter,
    ToolTipPosition,
    qconfig,
)
from qfluentwidgets import FluentIcon as FIF

from app import (
    after_fuse_level_IV,
    all_checkbox_config_name,
    all_combobox_config_name,
    all_sinners_name,
    all_systems,
    all_systems_name,
    all_teams,
    fixed_team_use,
    mediator,
    mirror_floor_options,
    refresh_count_options,
    reward_cards,
    second_system_mode,
    second_systems,
    shop_strategy,
    shopping_strategy,
    skill_replacement_mode,
    skill_replacement_sinner,
    start_gift,
)
from app.base_combination import (
    CheckBoxWithComboBox,
    LabelWithComboBox,
    ObserveGiftSelectionRow,
    SinnerSelect,
)
from app.base_tools import BaseCheckBox, BaseComboBox, BaseLabel, BaseLineEdit, BaseSettingLayout
from app.card.messagebox_custom import BaseInfoBar, MessageBoxConfirm
from app.common.theme import Spacing, render_qss
from app.common.ui_config import (
    STARLIGHT_BONUS_COSTS,
    get_starlight_action_label,
    get_starlight_bonus_name,
    get_starlight_total_cost_qss,
)
from app.language_manager import LanguageManager
from app.observe_ego_gift_selection import (
    MAX_OBSERVE_GIFT_SELECTIONS,
    ObserveGiftSelection,
    ensure_placeholder_row,
    parse_observe_ego_gift_values,
    serialize_observe_ego_gift_values,
)
from app.starlight_bonus import StarlightCard, StarlightLevelSelector
from app.theme_pack_setting_interface import ThemePackSettingDialog
from app.widget.reflow_grid import ColumnGrid, SettingsForm, fit_longest_option
from module.config import TeamSetting, cfg, theme_list
from module.config.team_import_export import (
    TEAM_STATS_FIELDS,
    apply_team_settings,
    export_team_settings,
    generate_team_export_filename,
    import_team_settings,
    keep_name_and_stats,
)


class ContentExpandCard(ExpandSettingCard):
    """内容换行后高度会变，ExpandSettingCard 只在展开时量一次，这里在内容重新布局后再量"""

    def __init__(self, icon, title: str):
        super().__init__(icon=icon, title=title)
        self.viewLayout.setContentsMargins(Spacing.L, Spacing.L, Spacing.L, Spacing.L)
        self.view.installEventFilter(self)

    def eventFilter(self, obj, event):
        if obj is self.view and event.type() == QEvent.Type.LayoutRequest:
            # 布局没生效前 Qt 不会再发 LayoutRequest，先量的话，之后网格换列数就没有下一次机会了
            self.viewLayout.activate()
            self._adjustViewSize()
        return super().eventFilter(obj, event)


class TeamSettingCard(QFrame):
    def __init__(self, team_num=0, parent=None):
        super().__init__(parent)
        self.team_num = team_num
        self.setObjectName("TeamSettingCard")
        self.__init_widget()
        self.__init_card()
        self.__init_layout()
        # self.setStyleSheet("border: 1px solid black;")

        self.team_setting = cfg.config.teams.get(f"{team_num}", TeamSetting()).model_copy(deep=True)
        # 导入的主题包权重，保存队伍设置时才写入文件
        self.imported_theme_pack_weight: dict | None = None

        self.read_settings()
        self.refresh_starlight_select()
        # 载入时防呆会取消队伍体系对应的勾选，所以载入后再记，否则刚打开就算改过
        self._loaded_settings = self._editable_settings()

        self.connect_mediator()
        LanguageManager().register_component(self)
        self.retranslateUi()

    def __init_widget(self):
        self.main_layout = QVBoxLayout(self)
        self.main_layout.setContentsMargins(0, 0, 0, 0)
        self.main_layout.setSpacing(Spacing.L)
        self.scroll_general = ScrollArea()
        self.scroll_general.setSmoothMode(SmoothMode.LINEAR, Qt.Orientation.Vertical)
        self.scroll_general.scrollDelagate.verticalSmoothScroll.duration = 100
        self.scroll_general.setWidgetResizable(True)
        self.scroll_general.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)

        self.page_widget = QWidget()
        self.scroll_general.setWidget(self.page_widget)

        self.layout_ = QVBoxLayout(self.page_widget)
        self.layout_.setContentsMargins(0, 0, Spacing.L, 0)
        self.layout_.setSpacing(Spacing.M)

        self.main_layout.addWidget(self.scroll_general)

        self.combobox_layout = BaseSettingLayout(box_type=1)
        self.selectors = ColumnGrid((3, 2, 1))
        self.sinner_layout = ColumnGrid((6, 4, 3, 2, 1))

        self.gift_system_layout = BaseSettingLayout(box_type=2)
        self.gift_system_list = ColumnGrid((5, 2, 1))

        self.custom_layout = ContentExpandCard(
            icon=FIF.EDIT,
            title=self.tr("自定义设置（设置存在冲突时，将根据优先级覆盖生效）"),
        )

        self.observe_ego_gift_layout = ContentExpandCard(
            icon=FIF.SEARCH,
            title=self.tr("观测EGO饰品"),
        )

        self.custom_layout2 = ContentExpandCard(icon=FIF.INFO, title=self.tr("编队统计数据"))

        self.setting_layout = QHBoxLayout()

        self.scroll_general.enableTransparentBackground()

    def __init_card(self):
        self.select_team = LabelWithComboBox(self.tr("选择队伍名称"), "team_number", all_teams, vbox=False)
        self.select_system = LabelWithComboBox(self.tr("选择队伍体系"), "team_system", all_systems, vbox=False)
        self.select_shop_strategy = LabelWithComboBox(
            self.tr("选择商店策略"), "shop_strategy", shop_strategy, vbox=False
        )

        self.sinner_YiSang = SinnerSelect(
            "YiSang",
            self.tr("李箱"),
            None,
        )
        self.sinner_Faust = SinnerSelect(
            "Faust",
            self.tr("浮士德"),
            None,
        )
        self.sinner_DonQuixote = SinnerSelect(
            "DonQuixote",
            self.tr("堂吉诃德"),
            None,
        )
        self.sinner_Ryoshu = SinnerSelect(
            "Ryoshu",
            self.tr("良秀"),
            None,
        )
        self.sinner_Meursault = SinnerSelect(
            "Meursault",
            self.tr("默尔索"),
            None,
        )
        self.sinner_HongLu = SinnerSelect(
            "HongLu",
            self.tr("鸿璐"),
            None,
        )

        self.sinner_Heathcliff = SinnerSelect(
            "Heathcliff",
            self.tr("希斯克利夫"),
            None,
        )
        self.sinner_Ishmael = SinnerSelect(
            "Ishmael",
            self.tr("以实玛利"),
            None,
        )
        self.sinner_Rodion = SinnerSelect(
            "Rodion",
            self.tr("罗佳"),
            None,
        )
        self.sinner_Sinclair = SinnerSelect(
            "Sinclair",
            self.tr("辛克莱"),
            None,
        )
        self.sinner_Outis = SinnerSelect(
            "Outis",
            self.tr("奥提斯"),
            None,
        )
        self.sinner_Gregor = SinnerSelect(
            "Gregor",
            self.tr("格里高尔"),
            None,
        )

        self.shop_setting = BaseLabel(self.tr("舍弃的体系"))
        self.shop_setting.add_icon(FIF.DELETE)

        self.burn = BaseCheckBox(
            "system_burn",
            "./assets/app/status_effects/burn.png",
            self.tr("烧伤"),
            icon_size=30,
        )
        self.bleed = BaseCheckBox(
            "system_bleed",
            "./assets/app/status_effects/bleed.png",
            self.tr("流血"),
            icon_size=30,
        )
        self.tremor = BaseCheckBox(
            "system_tremor",
            "./assets/app/status_effects/tremor.png",
            self.tr("震颤"),
            icon_size=30,
        )
        self.rupture = BaseCheckBox(
            "system_rupture",
            "./assets/app/status_effects/rupture.png",
            self.tr("破裂"),
            icon_size=30,
        )
        self.sinking = BaseCheckBox(
            "system_sinking",
            "./assets/app/status_effects/sinking.png",
            self.tr("沉沦"),
            icon_size=30,
        )

        self.poise = BaseCheckBox(
            "system_poise",
            "./assets/app/status_effects/poise.png",
            self.tr("呼吸"),
            icon_size=30,
        )
        self.charge = BaseCheckBox(
            "system_charge",
            "./assets/app/status_effects/charge.png",
            self.tr("充能"),
            icon_size=30,
        )
        self.slash = BaseCheckBox(
            "system_slash",
            "./assets/app/status_effects/slash.png",
            self.tr("斩击"),
            icon_size=30,
        )
        self.pierce = BaseCheckBox(
            "system_pierce",
            "./assets/app/status_effects/pierce.png",
            self.tr("突刺"),
            icon_size=30,
        )
        self.blunt = BaseCheckBox(
            "system_blunt",
            "./assets/app/status_effects/blunt.png",
            self.tr("打击"),
            icon_size=30,
        )

        self.customize_settings_module = CustomizeSettingsModule(self.team_num)
        self.observe_ego_gift_module = ObserveEgoGiftModule(self.team_num)
        self.customize_info_module = CustomizeInfoModule(self.team_num)
        self.customize_settings_module.select_theme_pack_weight_button.clicked.connect(
            self.open_theme_pack_weight_dialog
        )

        self.export_button = PrimaryPushButton(self.tr("导出设置"))
        self.export_button.clicked.connect(self.on_export_settings)
        self.import_button = PushButton(self.tr("导入设置"))
        self.import_button.clicked.connect(self.on_import_settings)

        self.cancel_button = PushButton(self.tr("取消"))
        self.cancel_button.clicked.connect(self.cancel_team_setting)
        self.confirm_button = PrimaryPushButton(self.tr("保存"))
        self.confirm_button.clicked.connect(self.save_team_setting)

    def __init_layout(self):
        for selector in (self.select_team, self.select_system, self.select_shop_strategy):
            self.selectors.addWidget(selector, Qt.AlignmentFlag(0))
        self.combobox_layout.add(self.selectors)

        # 鼠标移上去时罪人卡原地放大到 1.1 倍（155x239 每边多 8px 和 12px），边距给它留出位置
        self.sinner_layout.setContentsMargins(Spacing.S, Spacing.M, Spacing.S, Spacing.M)
        for sinner_select in (
            self.sinner_YiSang,
            self.sinner_Faust,
            self.sinner_DonQuixote,
            self.sinner_Ryoshu,
            self.sinner_Meursault,
            self.sinner_HongLu,
            self.sinner_Heathcliff,
            self.sinner_Ishmael,
            self.sinner_Rodion,
            self.sinner_Sinclair,
            self.sinner_Outis,
            self.sinner_Gregor,
        ):
            self.sinner_layout.addWidget(sinner_select, Qt.AlignmentFlag.AlignCenter)

        for check_box in (
            self.burn,
            self.bleed,
            self.tremor,
            self.rupture,
            self.sinking,
            self.poise,
            self.charge,
            self.slash,
            self.pierce,
            self.blunt,
        ):
            self.gift_system_list.addWidget(check_box)
        self.gift_system_layout.add(self.shop_setting)
        self.gift_system_layout.add(self.gift_system_list)

        self.setting_layout.addWidget(self.export_button)
        self.setting_layout.addWidget(self.import_button)
        self.setting_layout.addStretch()
        self.setting_layout.addWidget(self.cancel_button)
        self.setting_layout.addWidget(self.confirm_button)

        self.layout_.addWidget(self.combobox_layout)
        self.layout_.addWidget(self.sinner_layout)
        self.layout_.addWidget(self.gift_system_layout)
        self.layout_.addWidget(self.custom_layout)
        self.layout_.addWidget(self.observe_ego_gift_layout)
        self.layout_.addWidget(self.custom_layout2)
        self.layout_.addStretch()

        self.main_layout.addLayout(self.setting_layout)
        self.setting_layout.setSpacing(Spacing.S)
        self.setting_layout.setContentsMargins(0, 0, Spacing.L, 0)  # 和滚动内容左右对齐

        self.custom_layout.viewLayout.addWidget(self.customize_settings_module)
        self.observe_ego_gift_layout.viewLayout.addWidget(self.observe_ego_gift_module)
        self.custom_layout2.viewLayout.addWidget(self.customize_info_module)

    def connect_mediator(self):
        # 连接所有可能信号
        mediator.team_setting.connect(self.setting_team)
        mediator.sinner_be_selected.connect(self.refresh_sinner_order)

    def disconnect_mediator(self):
        """断开所有 mediator 信号连接"""
        mediator.team_setting.disconnect(self.setting_team)
        mediator.sinner_be_selected.disconnect(self.refresh_sinner_order)

    def setting_team(self, data_dict: dict):
        keys = list(data_dict.keys())[0]
        values = list(data_dict.values())[0]
        if hasattr(self.team_setting, f"{keys}"):
            setattr(self.team_setting, keys, values)
            if keys == "team_system":
                self.foolproof(values)
        elif keys == "observe_ego_gift_selected":
            self.team_setting.observe_ego_gift_selected = values
        elif keys in all_sinners_name:
            sinner_index = all_sinners_name.index(keys)
            if values:
                self.team_setting.sinners_be_select += 1
                self.team_setting.chosen_sinners[sinner_index] = 1
                self.team_setting.sinner_order[sinner_index] = self.team_setting.sinners_be_select
            else:
                order = self.team_setting.sinner_order[sinner_index]
                self.team_setting.sinners_be_select -= 1
                self.team_setting.chosen_sinners[sinner_index] = 0
                for i in range(12):
                    if self.team_setting.sinner_order[i] > order:
                        self.team_setting.sinner_order[i] -= 1
                self.team_setting.sinner_order[sinner_index] = 0
            self.refresh_sinner_order()
        elif keys == "starlight_all_state":
            bonus_value = max(0, min(int(values), 3))
            self.team_setting.opening_bonus = [bonus_value] * 10
            self.refresh_starlight_select()
        elif "starlight_state_" in keys:
            starlight_index = int(keys.split("_")[-1]) - 1
            self.team_setting.opening_bonus[starlight_index] = max(0, min(int(values), 3))
            self.refresh_starlight_select()
        elif keys in second_system_mode:
            mode_index = second_system_mode.index(keys)
            self.team_setting.second_system_action[mode_index] = values
        elif "ignore_shop_" in keys:
            shop_index = int(keys.split("_")[-1]) - 1
            self.team_setting.ignore_shop[shop_index] = values

    def _editable_settings(self) -> dict:
        return self.team_setting.model_dump(exclude={"remark_name", *TEAM_STATS_FIELDS})

    def has_unsaved_changes(self) -> bool:
        if self._editable_settings() != self._loaded_settings:
            return True
        return self.imported_theme_pack_weight is not None and (
            self.imported_theme_pack_weight
            != theme_list.load_config(theme_list.build_team_weight_path(int(self.team_num)))
        )

    def save_team_setting(self):
        # 统计可在编辑期间被清除或更新，备注名在队伍列表里改，保存时保留当前值，避免旧快照覆盖。
        if team := cfg.config.teams.get(f"{self.team_num}"):
            keep_name_and_stats(self.team_setting, team)
        apply_team_settings(self.team_num, self.team_setting, self.imported_theme_pack_weight)
        mediator.close_setting.emit()

    def open_theme_pack_weight_dialog(self):
        # 先确保当前队伍的自定义权重文件已创建
        team_index = int(self.team_num)
        theme_list.create_team_weight_config(team_index)

        # 尝试加载队伍自定义权重文件
        custom_file_path = theme_list.build_team_weight_path(team_index)
        custom_weight_config = self.imported_theme_pack_weight
        if custom_weight_config is None:
            custom_weight_config = theme_list.load_config(custom_file_path)

        dialog = ThemePackSettingDialog(
            self,
            config_data=custom_weight_config,
            save_path=custom_file_path,
        )
        dialog.exec()

    def refresh_starlight_select(self):
        opening_bonus = self.team_setting.opening_bonus
        for i in range(1, 11):
            starlight = self.findChild(StarlightLevelSelector, f"starlight_{i}")
            if starlight is not None:
                bonus_value = opening_bonus[i - 1] if i <= len(opening_bonus) else 0
                starlight.set_state(bonus_value)
        # 单个星光按钮刷新完成后，同步“全选”按钮状态。
        self.refresh_starlight_select_all()
        # 更新总星光消耗
        self.customize_settings_module.update_total_starlight_cost(opening_bonus)

    def refresh_starlight_select_all(self):
        select_all = self.findChild(StarlightLevelSelector, "starlight_all")
        if select_all is None:
            return

        opening_bonus = self.team_setting.opening_bonus
        if len(opening_bonus) < 10:
            select_all.set_state(0)
            return

        if all(opening_bonus[index] >= 3 for index in range(10)):
            select_all.set_state(3)
        elif all(opening_bonus[index] >= 2 for index in range(10)):
            select_all.set_state(2)
        elif all(opening_bonus[index] >= 1 for index in range(10)):
            select_all.set_state(1)
        else:
            select_all.set_state(0)

    def refresh_sinner_order(self):
        sinner_order = self.team_setting.sinner_order
        for i in range(12):
            sinner = self.findChild(SinnerSelect, all_sinners_name[i])
            if sinner is not None:
                if sinner_order[i] != 0:
                    sinner.set_text(str(sinner_order[i]))
                else:
                    sinner.set_text("")

    def read_settings(self):
        chosen_sinners = self.team_setting.chosen_sinners
        for i in range(12):
            sinner = self.findChild(SinnerSelect, all_sinners_name[i])
            if sinner is not None:
                if chosen_sinners[i]:
                    sinner.set_checkbox(True)
                else:
                    sinner.set_checkbox(False)

        self.refresh_sinner_order()

        second_system_action = self.team_setting.second_system_action
        ignore_shop = self.team_setting.ignore_shop
        for i in range(4):
            self.findChild(BaseCheckBox, second_system_mode[i]).set_checked(second_system_action[i])

        for i in range(1, 6):
            self.findChild(BaseCheckBox, f"ignore_shop_{i}").set_checked(ignore_shop[i - 1])

        for checkbox in all_checkbox_config_name:
            if self.findChild(BaseCheckBox, checkbox):
                self.findChild(BaseCheckBox, checkbox).set_checked(getattr(self.team_setting, checkbox))

        for combobox in all_combobox_config_name:
            if self.findChild(BaseComboBox, combobox):
                if combobox == "team_number":
                    self.findChild(BaseComboBox, combobox).set_options(getattr(self.team_setting, combobox) - 1)
                else:
                    self.findChild(BaseComboBox, combobox).set_options(getattr(self.team_setting, combobox))
                    if combobox == "team_system":
                        self.foolproof(getattr(self.team_setting, combobox))

        self.findChild(BaseComboBox, "defense_for_solo_turns").set_options(self.team_setting.defense_for_solo_turns - 1)

        # 读取编队码设置
        if team_code_input := self.findChild(BaseLineEdit, "team_code"):
            team_code_input.setText(self.team_setting.team_code)

        # 回显观测EGO饰品选中状态
        observe_module = self.findChild(ObserveEgoGiftModule, "ObserveEgoGiftModule")
        if observe_module:
            observe_module.load_selected(self.team_setting.observe_ego_gift_selected)

    def foolproof(self, team_system):
        for checkbox in all_checkbox_config_name:
            if check_box := self.findChild(BaseCheckBox, checkbox):
                if checkbox.startswith("system_"):
                    check_box.set_box_enabled(True)
        check_box = self.findChild(BaseCheckBox, f"system_{all_systems_name[team_system]}")
        if check_box:
            check_box.set_checked(False)
            check_box.set_box_enabled(False)
            setattr(self.team_setting, f"system_{all_systems_name[team_system]}", False)

    def cancel_team_setting(self):
        if self.has_unsaved_changes():
            confirm = MessageBoxConfirm(
                self.tr("存在未保存修改"),
                self.tr("关闭后将丢失未保存的修改，是否继续？"),
                self.window(),
            )
            if not confirm.exec():
                return
        mediator.close_setting.emit()

    def on_export_settings(self):
        """导出队伍设置到 YAML 文件"""
        default_filename = generate_team_export_filename(self.team_num)
        file_path, _ = QFileDialog.getSaveFileName(
            self, self.tr("导出队伍设置"), default_filename, "YAML Files (*.yaml *.yml)"
        )

        if file_path:
            success = export_team_settings(self.team_num, self.team_setting, self.imported_theme_pack_weight, file_path)
            if success:
                BaseInfoBar.success(
                    title=self.tr("导出成功"),
                    content=self.tr("队伍设置已导出到: ") + file_path,
                    orient=Qt.Orientation.Horizontal,
                    isClosable=True,
                    position=InfoBarPosition.TOP,
                    duration=3000,
                    parent=self,
                )
            else:
                BaseInfoBar.error(
                    title=self.tr("导出失败"),
                    content=self.tr("无法导出队伍设置，请检查日志"),
                    orient=Qt.Orientation.Horizontal,
                    isClosable=True,
                    position=InfoBarPosition.TOP,
                    duration=3000,
                    parent=self,
                )

    def on_import_settings(self):
        """从 YAML 文件导入队伍设置"""
        file_path, _ = QFileDialog.getOpenFileName(self, self.tr("导入队伍设置"), "", "YAML Files (*.yaml *.yml)")

        if not file_path:
            return

        team_setting, theme_pack_weight, missing_fields = import_team_settings(file_path, self.team_num)

        if team_setting is None:
            BaseInfoBar.error(
                title=self.tr("导入失败"),
                content=self.tr("无法解析导入文件，请检查文件格式"),
                orient=Qt.Orientation.Horizontal,
                isClosable=True,
                position=InfoBarPosition.TOP,
                duration=3000,
                parent=self,
            )
            return

        # 如果有缺失字段则显示警告
        if missing_fields:
            BaseInfoBar.warning(
                title=self.tr("部分字段缺失"),
                content=self.tr("以下字段将使用默认值: ") + ", ".join(missing_fields),
                orient=Qt.Orientation.Horizontal,
                isClosable=True,
                position=InfoBarPosition.TOP,
                duration=5000,
                parent=self,
            )

        # 显示确认对话框
        confirm = MessageBoxConfirm(self.tr("确认导入"), self.tr("导入将覆盖当前队伍设置，是否继续？"), self.window())

        if confirm.exec():
            self.team_setting = team_setting
            self.imported_theme_pack_weight = theme_pack_weight
            self.read_settings()
            self.refresh_starlight_select()

            BaseInfoBar.success(
                title=self.tr("导入成功"),
                content=self.tr("点击「保存」后生效"),
                orient=Qt.Orientation.Horizontal,
                isClosable=True,
                position=InfoBarPosition.TOP,
                duration=3000,
                parent=self,
            )

    def retranslateUi(self):
        self.select_system.retranslateUi()
        self.select_shop_strategy.retranslateUi()
        self.select_team.label.label.setText(self.tr("选择队伍名称"))
        self.select_system.label.label.setText(self.tr("选择队伍体系"))
        self.select_shop_strategy.label.label.setText(self.tr("选择商店策略"))
        self.sinner_YiSang.name_label.setText(self.tr("李箱"))
        self.sinner_Faust.name_label.setText(self.tr("浮士德"))
        self.sinner_DonQuixote.name_label.setText(self.tr("堂吉诃德"))
        self.sinner_Ryoshu.name_label.setText(self.tr("良秀"))
        self.sinner_Meursault.name_label.setText(self.tr("默尔索"))
        self.sinner_HongLu.name_label.setText(self.tr("鸿璐"))
        self.sinner_Heathcliff.name_label.setText(self.tr("希斯克利夫"))
        self.sinner_Ishmael.name_label.setText(self.tr("以实玛利"))
        self.sinner_Rodion.name_label.setText(self.tr("罗佳"))
        self.sinner_Sinclair.name_label.setText(self.tr("辛克莱"))
        self.sinner_Outis.name_label.setText(self.tr("奥提斯"))
        self.sinner_Gregor.name_label.setText(self.tr("格里高尔"))
        self.shop_setting.label.setText(self.tr("舍弃的体系"))
        self.custom_layout.card.setTitle(self.tr("自定义设置（设置存在冲突时，将根据优先级覆盖生效）"))
        self.observe_ego_gift_layout.card.setTitle(self.tr("观测EGO饰品"))
        self.custom_layout2.card.setTitle(self.tr("编队统计数据"))

        self.burn.check_box.setText(self.tr("烧伤"))
        self.bleed.check_box.setText(self.tr("流血"))
        self.tremor.check_box.setText(self.tr("震颤"))
        self.rupture.check_box.setText(self.tr("破裂"))
        self.sinking.check_box.setText(self.tr("沉沦"))
        self.poise.check_box.setText(self.tr("呼吸"))
        self.charge.check_box.setText(self.tr("充能"))
        self.slash.check_box.setText(self.tr("斩击"))
        self.pierce.check_box.setText(self.tr("突刺"))
        self.blunt.check_box.setText(self.tr("打击"))

        for selector in (self.select_team, self.select_system, self.select_shop_strategy):
            fit_longest_option([selector.combo_box.combo_box])

        self.export_button.setText(self.tr("导出设置"))
        self.import_button.setText(self.tr("导入设置"))
        self.cancel_button.setText(self.tr("取消"))
        self.confirm_button.setText(self.tr("保存"))


class CustomizeSettingsModule(QFrame):
    def __init__(self, team_num: int, parent=None):
        super().__init__(parent)
        self.team_num = team_num
        self.setObjectName("CustomizeSettingsModule")
        self.main_layout = QVBoxLayout(self)
        self.main_layout.setContentsMargins(0, 0, 0, 0)
        self.main_layout.setSpacing(Spacing.XL)
        self.__init_widget()
        self.__init_card()
        self.__init_layout()

        LanguageManager().register_component(self)
        self.retranslateUi()

    def __init_widget(self):
        self.switches = ColumnGrid((4, 3, 2, 1))

        self.star_layout = BaseSettingLayout(box_type=2)
        self.star_layout.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self.star_layout.setMaximumHeight(240)
        self.star_layout.setMaximumWidth(950)
        self.star_list = QGridLayout()
        self.star_list.setVerticalSpacing(10)

        self.form = SettingsForm()
        self.second_system_actions = ColumnGrid((4, 2, 1))
        self.floor_shop = ColumnGrid((5, 3, 2, 1))
        self.team_code_label = QWidget()

    def __init_card(self):
        self.do_not_heal = BaseCheckBox("do_not_heal", None, QT_TRANSLATE_NOOP("BaseCheckBox", "不治疗罪人"))
        self.do_not_buy = BaseCheckBox("do_not_buy", None, QT_TRANSLATE_NOOP("BaseCheckBox", "不购买饰品"))
        self.do_not_fuse = BaseCheckBox("do_not_fuse", None, QT_TRANSLATE_NOOP("BaseCheckBox", "不合成饰品"))
        self.do_not_sell = BaseCheckBox("do_not_sell", None, QT_TRANSLATE_NOOP("BaseCheckBox", "不出售饰品"))
        self.do_not_enhance = BaseCheckBox("do_not_enhance", None, QT_TRANSLATE_NOOP("BaseCheckBox", "不升级饰品"))

        self.only_aggressive_fuse = BaseCheckBox(
            "only_aggressive_fuse",
            None,
            QT_TRANSLATE_NOOP("BaseCheckBox", "只激进合成"),
        )
        self.do_not_system_fuse = BaseCheckBox(
            "do_not_system_fuse",
            None,
            QT_TRANSLATE_NOOP("BaseCheckBox", "不使用公式合成"),
        )
        self.only_system_fuse = BaseCheckBox(
            "only_system_fuse",
            None,
            QT_TRANSLATE_NOOP("BaseCheckBox", "只使用公式合成"),
        )

        self.avoid_skill_3 = BaseCheckBox(
            "avoid_skill_3",
            None,
            QT_TRANSLATE_NOOP("BaseCheckBox", "链接战避免使用三技能"),
        )
        self.prioritize_skill_3 = BaseCheckBox(
            "prioritize_skill_3",
            None,
            QT_TRANSLATE_NOOP("BaseCheckBox", "链接战优先使用三技能"),
        )
        self.re_formation_each_floor = BaseCheckBox(
            "re_formation_each_floor",
            None,
            QT_TRANSLATE_NOOP("BaseCheckBox", "每楼层重新编队"),
        )
        self.normal_to_hard_floor = LabelWithComboBox(
            QT_TRANSLATE_NOOP("LabelWithComboBox", "第几层转困牢"),
            "normal_to_hard_floor",
            mirror_floor_options,
            vbox=False,
        )
        self.use_starlight = BaseCheckBox("use_starlight", None, QT_TRANSLATE_NOOP("BaseCheckBox", "开局星光换钱"))

        self.aggressive_also_enhance = BaseCheckBox(
            "aggressive_also_enhance",
            None,
            QT_TRANSLATE_NOOP("BaseCheckBox", "激进合成期间也升级饰品"),
        )
        self.aggressive_save_systems = BaseCheckBox(
            "aggressive_save_systems",
            None,
            QT_TRANSLATE_NOOP("BaseCheckBox", "激进合成保留体系饰品"),
        )
        self.defense_first_round = BaseCheckBox(
            "defense_first_round",
            None,
            QT_TRANSLATE_NOOP("BaseCheckBox", "链接战第一回合全员防御"),
        )
        self.defense_for_solo = BaseCheckBox(
            "defense_for_solo",
            None,
            QT_TRANSLATE_NOOP("BaseCheckBox", "小指良单通杀家人"),
            tips=QT_TRANSLATE_NOOP("BaseCheckBox", "每次镜牢任务内，连续指定回合数全员防御"),
        )
        self.defense_for_solo_turns = BaseComboBox("defense_for_solo_turns", combo_box_width=60)
        self.defense_for_solo_turns.add_items({str(turn): turn for turn in range(1, 6)})
        self.defense_for_solo_turns.set_box_enabled(self.defense_for_solo.check_box.isChecked())
        self.defense_for_solo.check_box.toggled.connect(self.defense_for_solo_turns.set_box_enabled)
        self.defense_first_round.check_box.toggled.connect(
            lambda checked: self.defense_for_solo.set_check_false() if checked else None
        )
        self.defense_for_solo.check_box.toggled.connect(
            lambda checked: self.defense_first_round.set_check_false() if checked else None
        )
        if self.defense_first_round.check_box.isChecked() and self.defense_for_solo.check_box.isChecked():
            self.defense_for_solo.set_check_false()

        self.avoid_skill_3.check_box.toggled.connect(
            lambda checked: self.prioritize_skill_3.set_check_false() if checked else None
        )
        self.prioritize_skill_3.check_box.toggled.connect(
            lambda checked: self.avoid_skill_3.set_check_false() if checked else None
        )
        if self.avoid_skill_3.check_box.isChecked() and self.prioritize_skill_3.check_box.isChecked():
            self.prioritize_skill_3.set_check_false()

        self.fixed_team_use = CheckBoxWithComboBox(
            "fixed_team_use",
            QT_TRANSLATE_NOOP("CheckBoxWithComboBox", "固定队伍用途"),
            None,
            "fixed_team_use_select",
        )
        self.fixed_team_use.add_items(fixed_team_use)
        self.reward_cards = CheckBoxWithComboBox(
            "reward_cards",
            QT_TRANSLATE_NOOP("CheckBoxWithComboBox", "奖励卡优先度"),
            None,
            "reward_cards_select",
        )
        self.reward_cards.add_items(reward_cards)

        QT_TRANSLATE_NOOP("CustomizeSettingsModule", "星光")
        self.starlight_1 = StarlightCard(
            "starlight_1", get_starlight_bonus_name(0, cfg.language_in_program), self.team_num
        )
        self.starlight_2 = StarlightCard(
            "starlight_2", get_starlight_bonus_name(1, cfg.language_in_program), self.team_num
        )
        self.starlight_3 = StarlightCard(
            "starlight_3", get_starlight_bonus_name(2, cfg.language_in_program), self.team_num
        )
        self.starlight_4 = StarlightCard(
            "starlight_4", get_starlight_bonus_name(3, cfg.language_in_program), self.team_num
        )
        self.starlight_5 = StarlightCard(
            "starlight_5", get_starlight_bonus_name(4, cfg.language_in_program), self.team_num
        )

        self.starlight_6 = StarlightCard(
            "starlight_6", get_starlight_bonus_name(5, cfg.language_in_program), self.team_num
        )
        self.starlight_7 = StarlightCard(
            "starlight_7", get_starlight_bonus_name(6, cfg.language_in_program), self.team_num
        )
        self.starlight_8 = StarlightCard(
            "starlight_8", get_starlight_bonus_name(7, cfg.language_in_program), self.team_num
        )
        self.starlight_9 = StarlightCard(
            "starlight_9", get_starlight_bonus_name(8, cfg.language_in_program), self.team_num
        )
        self.starlight_10 = StarlightCard(
            "starlight_10", get_starlight_bonus_name(9, cfg.language_in_program), self.team_num
        )
        self.starlight_select_all = StarlightLevelSelector(
            "starlight_all",
            QT_TRANSLATE_NOOP("CustomizeSettingsModule", "全选"),
            self,
            starlight_index=0,
            base_cost=sum(STARLIGHT_BONUS_COSTS),
            emit_team_setting=False,
        )

        self.starlight_select_all_wrapper = QWidget(self)
        select_all_layout = QVBoxLayout(self.starlight_select_all_wrapper)
        select_all_layout.setContentsMargins(10, 0, 0, 0)
        select_all_layout.setAlignment(Qt.AlignmentFlag.AlignVCenter)
        select_all_layout.addWidget(self.starlight_select_all)

        self.starlight_clear_button = PushButton(QT_TRANSLATE_NOOP("CustomizeSettingsModule", "清空"))

        self.starlight_clear_button_wrapper = QWidget(self)
        clear_btn_layout = QVBoxLayout(self.starlight_clear_button_wrapper)
        clear_btn_layout.setContentsMargins(10, 0, 0, 0)
        clear_btn_layout.setAlignment(Qt.AlignmentFlag.AlignVCenter)
        clear_btn_layout.addWidget(self.starlight_clear_button, 0, Qt.AlignmentFlag.AlignLeft)

        self.starlight_total_cost_label = QLabel(self)
        self.starlight_total_cost_label.setObjectName("starlightTotalCostLabel")
        self.starlight_total_cost_label.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        self._apply_total_cost_style()

        self.starlight_clear_button.clicked.connect(lambda: self.__set_all_starlight(0))
        self.starlight_select_all.stateChangedByClick.connect(self.__set_all_starlight)

        self.after_level_IV = CheckBoxWithComboBox(
            "after_level_IV",
            QT_TRANSLATE_NOOP("CheckBoxWithComboBox", "合成四级以后"),
            None,
            "after_level_IV_select",
        )
        self.after_level_IV.add_items(after_fuse_level_IV)
        self.shopping_strategy = CheckBoxWithComboBox(
            "shopping_strategy",
            QT_TRANSLATE_NOOP("CheckBoxWithComboBox", "购物策略"),
            None,
            "shopping_strategy_select",
        )
        self.shopping_strategy.add_items(shopping_strategy)

        self.opening_items = CheckBoxWithComboBox(
            "opening_items",
            QT_TRANSLATE_NOOP("CheckBoxWithComboBox", "自选开局饰品"),
            None,
            "opening_items_system",
        )
        self.opening_items.add_items(all_systems)
        self.opening_items.add_combobox("opening_items_select")
        self.opening_items.add_times_for_additional(start_gift)

        self.second_system = CheckBoxWithComboBox(
            "second_system",
            QT_TRANSLATE_NOOP("CheckBoxWithComboBox", "第二体系"),
            None,
            "second_system_select",
        )
        self.second_system.add_items(all_systems)
        self.second_system.add_combobox("second_system_setting")
        self.second_system.add_times_for_additional(second_systems)

        self.second_system_fuse_IV = BaseCheckBox(
            "second_system_fuse_IV", None, QT_TRANSLATE_NOOP("BaseCheckBox", "合成四级")
        )
        self.second_system_buy = BaseCheckBox("second_system_buy", None, QT_TRANSLATE_NOOP("BaseCheckBox", "购买"))
        self.second_system_select = BaseCheckBox(
            "second_system_choose",
            None,
            QT_TRANSLATE_NOOP("BaseCheckBox", "选取胜利奖励"),
        )
        self.second_system_power_up = BaseCheckBox(
            "second_system_power_up",
            None,
            QT_TRANSLATE_NOOP("BaseCheckBox", "升级四级"),
        )

        self.skill_replacement = CheckBoxWithComboBox(
            "skill_replacement",
            QT_TRANSLATE_NOOP("CheckBoxWithComboBox", "技能替换"),
            None,
            "skill_replacement_select",
        )
        self.skill_replacement.add_items(skill_replacement_sinner)
        self.skill_replacement.add_combobox("skill_replacement_mode")
        self.skill_replacement.add_times_for_additional(skill_replacement_mode)

        QT_TRANSLATE_NOOP("BaseLabel", "忽略商店")
        self.ignore_shop = BaseLabel("忽略商店")
        self.ignore_shop.add_icon(FIF.CUT)
        self.floor_shop_1 = BaseCheckBox("ignore_shop_1", None, QT_TRANSLATE_NOOP("BaseCheckBox", "第一层"))
        self.floor_shop_2 = BaseCheckBox("ignore_shop_2", None, QT_TRANSLATE_NOOP("BaseCheckBox", "第二层"))
        self.floor_shop_3 = BaseCheckBox("ignore_shop_3", None, QT_TRANSLATE_NOOP("BaseCheckBox", "第三层"))
        self.floor_shop_4 = BaseCheckBox("ignore_shop_4", None, QT_TRANSLATE_NOOP("BaseCheckBox", "第四层"))
        self.floor_shop_5 = BaseCheckBox("ignore_shop_5", None, QT_TRANSLATE_NOOP("BaseCheckBox", "第五层"))

        self.max_keyword_refresh = LabelWithComboBox(
            QT_TRANSLATE_NOOP("LabelWithComboBox", "定向刷新上限"),
            "max_keyword_refresh",
            refresh_count_options,
        )
        self.max_normal_refresh = LabelWithComboBox(
            QT_TRANSLATE_NOOP("LabelWithComboBox", "普通刷新上限"),
            "max_normal_refresh",
            refresh_count_options,
        )

        self.use_custom_theme_pack_weight = BaseCheckBox(
            "use_custom_theme_pack_weight",
            None,
            QT_TRANSLATE_NOOP("BaseCheckBox", "使用自定义主题包权重"),
        )
        self.select_theme_pack_weight_button = PushButton(self.tr("权重选择"))

        self.use_team_code = BaseCheckBox(
            "use_team_code",
            None,
            QT_TRANSLATE_NOOP("BaseCheckBox", "使用编队码"),
        )
        self.team_code_warning = BaseLabel("")
        self.team_code_warning.add_icon(FIF.INFO)
        self.team_code_warning.iconLabel.setToolTipDuration(-1)
        self.team_code_input = BaseLineEdit("team_code", self)

    def __init_layout(self):
        for check_box in (
            self.do_not_heal,
            self.do_not_buy,
            self.do_not_fuse,
            self.do_not_sell,
            self.do_not_enhance,
            self.only_aggressive_fuse,
            self.do_not_system_fuse,
            self.only_system_fuse,
            self.avoid_skill_3,
            self.prioritize_skill_3,
            self.re_formation_each_floor,
            self.use_starlight,
            self.aggressive_also_enhance,
            self.aggressive_save_systems,
            self.defense_first_round,
            self.defense_for_solo,
        ):
            self.switches.addWidget(check_box)
        self.defense_for_solo.hBoxLayout.addWidget(self.defense_for_solo_turns, alignment=Qt.AlignmentFlag.AlignLeft)

        self.star_list.addWidget(self.starlight_select_all_wrapper, 0, 0)
        self.star_list.addWidget(self.starlight_clear_button_wrapper, 0, 1)
        self.star_list.addWidget(
            self.starlight_total_cost_label, 0, 4, Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter
        )

        self.star_list.addWidget(self.starlight_1, 1, 0)
        self.star_list.addWidget(self.starlight_2, 1, 1)
        self.star_list.addWidget(self.starlight_3, 1, 2)
        self.star_list.addWidget(self.starlight_4, 1, 3)
        self.star_list.addWidget(self.starlight_5, 1, 4)
        self.star_list.addWidget(self.starlight_6, 2, 0)
        self.star_list.addWidget(self.starlight_7, 2, 1)
        self.star_list.addWidget(self.starlight_8, 2, 2)
        self.star_list.addWidget(self.starlight_9, 2, 3)
        self.star_list.addWidget(self.starlight_10, 2, 4)
        self.star_layout.add(self.star_list)

        for check_box in (
            self.second_system_fuse_IV,
            self.second_system_buy,
            self.second_system_select,
            self.second_system_power_up,
        ):
            self.second_system_actions.addWidget(check_box)

        for check_box in (
            self.floor_shop_1,
            self.floor_shop_2,
            self.floor_shop_3,
            self.floor_shop_4,
            self.floor_shop_5,
        ):
            self.floor_shop.addWidget(check_box)

        team_code_layout = QHBoxLayout(self.team_code_label)
        team_code_layout.setContentsMargins(0, 0, 0, 0)
        team_code_layout.setSpacing(0)
        team_code_layout.addWidget(self.use_team_code)
        team_code_layout.addWidget(self.team_code_warning)

        for row in (
            self.fixed_team_use,
            self.normal_to_hard_floor,
            self.reward_cards,
            self.after_level_IV,
            self.shopping_strategy,
            self.opening_items,
            self.second_system,
        ):
            self._add_to_form(row)
        self.form.add_wide_row(None, self.second_system_actions)
        self._add_to_form(self.skill_replacement)
        self.form.add_wide_row(self.ignore_shop, self.floor_shop)
        self._add_to_form(self.max_keyword_refresh)
        self._add_to_form(self.max_normal_refresh)
        self.form.add_row(self.use_custom_theme_pack_weight, self.select_theme_pack_weight_button)
        self.form.add_row(self.team_code_label, self.team_code_input)

        self.main_layout.addWidget(self.switches)
        self.main_layout.addWidget(self.star_layout)
        self.main_layout.addWidget(self.form)

    def _add_to_form(self, row: CheckBoxWithComboBox | LabelWithComboBox) -> None:
        """只把 row 里的控件放进网格，各行的下拉框才能对齐；row 自己留着负责翻译和选项"""
        if isinstance(row, LabelWithComboBox):
            self.form.add_row(row.label, row.combo_box)
        elif row.additional_combo_box is None:
            self.form.add_row(row.box, row.combo_box)
        else:
            self.form.add_row(row.box, row.combo_box, row.additional_combo_box)

    def __set_all_starlight(self, bonus_value: int):
        mediator.team_setting.emit({"starlight_all_state": max(0, min(int(bonus_value), 3))})

    def _apply_total_cost_style(self):
        from qfluentwidgets import setCustomStyleSheet

        from app.starlight_bonus import _register_custom_style_widget

        _register_custom_style_widget(self.starlight_total_cost_label)
        light_qss, dark_qss = get_starlight_total_cost_qss()
        setCustomStyleSheet(self.starlight_total_cost_label, light_qss, dark_qss)

    def update_total_starlight_cost(self, opening_bonus: list[int]):
        total = sum(
            STARLIGHT_BONUS_COSTS[i] * opening_bonus[i]
            for i in range(min(len(opening_bonus), len(STARLIGHT_BONUS_COSTS)))
        )
        self.starlight_total_cost_label.setText(str(total))

    def retranslateUi(self):
        self.do_not_heal.retranslateUi()
        self.do_not_buy.retranslateUi()
        self.do_not_fuse.retranslateUi()
        self.do_not_enhance.retranslateUi()
        self.do_not_sell.retranslateUi()
        self.do_not_system_fuse.retranslateUi()
        self.only_aggressive_fuse.retranslateUi()
        self.only_system_fuse.retranslateUi()
        self.avoid_skill_3.retranslateUi()
        self.prioritize_skill_3.retranslateUi()
        self.use_starlight.retranslateUi()
        self.aggressive_also_enhance.retranslateUi()
        self.aggressive_save_systems.retranslateUi()
        self.defense_first_round.retranslateUi()
        self.defense_for_solo.retranslateUi()
        self.fixed_team_use.retranslateUi()
        self.reward_cards.retranslateUi()
        self.re_formation_each_floor.retranslateUi()
        self.normal_to_hard_floor.retranslateUi()
        self.starlight_select_all.set_label_text(get_starlight_action_label(self.tr("全选"), cfg.language_in_program))
        self.starlight_clear_button.setText(get_starlight_action_label(self.tr("清空"), cfg.language_in_program))

        for index in range(1, 11):
            starlight = self.findChild(StarlightLevelSelector, f"starlight_{index}")
            starlight.set_label_text(get_starlight_bonus_name(index - 1, cfg.language_in_program))
            if index <= 5:
                floor_shop = self.findChild(BaseCheckBox, f"ignore_shop_{index}")
                floor_shop.retranslateUi()

        self.after_level_IV.retranslateUi()
        self.shopping_strategy.retranslateUi()
        self.opening_items.retranslateUi()
        self.second_system.retranslateUi()
        self.second_system_fuse_IV.retranslateUi()
        self.second_system_buy.retranslateUi()
        self.second_system_select.retranslateUi()
        self.second_system_power_up.retranslateUi()
        self.skill_replacement.retranslateUi()
        self.ignore_shop.retranslateUi()
        self.max_keyword_refresh.retranslateUi()
        self.max_normal_refresh.retranslateUi()
        self.use_custom_theme_pack_weight.retranslateUi()
        self.select_theme_pack_weight_button.setText(self.tr("权重选择"))
        self.use_team_code.retranslateUi()
        self.team_code_warning.iconLabel.setToolTip(
            self.tr("后台模式下输入编队码可能不稳定\n输入编队码会覆盖原有的队伍配置")
        )
        self.team_code_input.line_edit.setPlaceholderText(self.tr("输入编队码"))

        for widget in (self.max_keyword_refresh.label, self.max_keyword_refresh.combo_box):
            widget.setToolTip(self.tr("每次商店访问时定向刷新商品的次数上限"))
        for widget in (self.max_normal_refresh.label, self.max_normal_refresh.combo_box):
            widget.setToolTip(self.tr("每次商店访问时普通刷新商品的次数上限"))

        fit_longest_option(self.form.findChildren(ComboBox))


class SystemIconButton(QLabel):
    """体系图标按钮"""

    ICON_SIZE = 48

    def __init__(self, system: str, icon_path: str, tooltip: str, parent=None, force_text: bool = False):
        super().__init__(parent)
        self.system = system
        self._active = False
        self._force_text = force_text
        self._normal_pixmap = QPixmap(icon_path)
        if not self._force_text and not self._normal_pixmap.isNull():
            self.setPixmap(
                self._normal_pixmap.scaled(self.ICON_SIZE, self.ICON_SIZE, Qt.KeepAspectRatio, Qt.SmoothTransformation)
            )
        else:
            self.setText(tooltip)
        self.setFixedSize(self.ICON_SIZE + Spacing.S, self.ICON_SIZE + Spacing.S)
        self.setAlignment(Qt.AlignCenter)
        qconfig.themeChanged.connect(self._refresh_style)
        self._refresh_style()

    def _refresh_style(self):
        border = "2px solid $border_strong" if self._active else "1px solid $border"
        self.setStyleSheet(
            render_qss(
                "SystemIconButton {"
                f"border: {border}; border-radius: $radius_control; background-color: transparent;"
                "font-size: $font_caption; color: $text_primary; }"
            )
        )

    def set_active(self, active: bool):
        self._active = active
        self._refresh_style()

    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton:
            module = self._find_module()
            if module:
                module.on_system_clicked(self)
        super().mousePressEvent(event)

    def _find_module(self):
        w = self.parent()
        while w:
            if isinstance(w, ObserveEgoGiftModule):
                return w
            w = w.parent()
        return None


class PreviewGiftLabel(QLabel):
    """预览区体系图标，点击后定位到对应控件组"""

    ICON_SIZE = 32

    def __init__(self, parent=None):
        super().__init__(parent)
        self.row_index: int | None = None
        self.setFixedSize(self.ICON_SIZE + Spacing.XS, self.ICON_SIZE + Spacing.XS)
        self.setAlignment(Qt.AlignCenter)
        qconfig.themeChanged.connect(self._refresh_style)
        self._refresh_style()

    def _refresh_style(self):
        self.setStyleSheet(
            render_qss(
                "PreviewGiftLabel {"
                "border: 1px solid $border; border-radius: $radius_small; background-color: $fill_subtle; }"
            )
        )

    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton and self.row_index is not None:
            module = self._find_module()
            if module:
                module.on_preview_clicked(self.row_index)
        super().mousePressEvent(event)

    def _find_module(self):
        w = self.parent()
        while w:
            if isinstance(w, ObserveEgoGiftModule):
                return w
            w = w.parent()
        return None


class ObserveEgoGiftModule(QFrame):
    """观测饰品"""

    def __init__(self, team_num: int, parent=None):
        super().__init__(parent)
        self.team_num = team_num
        self.setObjectName("ObserveEgoGiftModule")
        self.main_layout = QVBoxLayout(self)
        self.main_layout.setContentsMargins(0, 0, 0, 0)
        self.main_layout.setSpacing(Spacing.S)

        self._row_selections = ensure_placeholder_row([])
        self._row_widgets: list[ObserveGiftSelectionRow] = []

        self.__init_widget()
        self.__init_card()
        self.__init_layout()
        self._rebuild_rows()
        self._refresh_preview()

        LanguageManager().register_component(self)
        self.retranslateUi()

    def __init_widget(self):
        self.top_row_widget = QWidget()
        self.top_row_layout = QHBoxLayout(self.top_row_widget)
        self.top_row_layout.setContentsMargins(0, 0, 0, 0)
        self.top_row_layout.setSpacing(Spacing.S)
        self.top_row_layout.setAlignment(Qt.AlignLeft)

        self.observe_ego_gift_checkbox = BaseCheckBox(
            "observe_ego_gift",
            None,
            self.tr("启用观测"),
            icon_size=30,
        )

        self.selected_preview_widget = QWidget()
        self.selected_preview_layout = QHBoxLayout(self.selected_preview_widget)
        self.selected_preview_layout.setContentsMargins(0, 0, 0, 0)
        self.selected_preview_layout.setSpacing(Spacing.XS)
        self.selected_preview_layout.setAlignment(Qt.AlignLeft)
        self._preview_labels: list[PreviewGiftLabel] = []
        for _ in range(MAX_OBSERVE_GIFT_SELECTIONS):
            lbl = PreviewGiftLabel()
            self._preview_labels.append(lbl)
            self.selected_preview_layout.addWidget(lbl)
        self.selected_preview_layout.addSpacing(Spacing.XS)

        self.preview_hint_button = ToolButton(FIF.INFO, self.selected_preview_widget)
        self.preview_hint_button.setCursor(Qt.ArrowCursor)
        self.preview_hint_button.setToolTip(self._preview_hint_tooltip())
        self.preview_hint_button.installEventFilter(
            ToolTipFilter(self.preview_hint_button, showDelay=0, position=ToolTipPosition.TOP_LEFT)
        )
        self.selected_preview_layout.addWidget(self.preview_hint_button)

        self.system_select_widget = QWidget()
        self.system_select_layout = QHBoxLayout(self.system_select_widget)
        self.system_select_layout.setContentsMargins(0, 0, 0, 0)
        self.system_select_layout.setSpacing(Spacing.S)
        self.system_select_layout.setAlignment(Qt.AlignLeft)

        self.selection_rows_widget = QWidget()
        self.selection_rows_layout = QVBoxLayout(self.selection_rows_widget)
        self.selection_rows_layout.setContentsMargins(0, 0, 0, 0)
        self.selection_rows_layout.setSpacing(Spacing.S)
        self.selection_rows_layout.setAlignment(Qt.AlignTop)

    def __init_card(self):
        self.observe_systems = [
            ("burn", self.tr("烧伤")),
            ("bleed", self.tr("流血")),
            ("tremor", self.tr("震颤")),
            ("rupture", self.tr("破裂")),
            ("sinking", self.tr("沉沦")),
            ("poise", self.tr("呼吸")),
            ("charge", self.tr("充能")),
            ("slash", self.tr("斩击")),
            ("pierce", self.tr("突刺")),
            ("blunt", self.tr("打击")),
            ("general", self.tr("泛用")),
        ]

        self._system_buttons: dict[str, SystemIconButton] = {}
        for system, label in self.observe_systems:
            icon_path = f"./assets/app/status_effects/{system}.png"
            btn = SystemIconButton(system, icon_path, label, self.system_select_widget, force_text=system == "general")
            self._system_buttons[system] = btn
            self.system_select_layout.addWidget(btn)

    def __init_layout(self):
        self.top_row_layout.addWidget(self.observe_ego_gift_checkbox)
        self.top_row_layout.addWidget(self.selected_preview_widget)
        self.top_row_layout.addStretch()

        self.main_layout.addWidget(self.top_row_widget)
        self.main_layout.addWidget(self.system_select_widget)
        self.main_layout.addWidget(self.selection_rows_widget)

    def _row_labels(self) -> dict[str, str]:
        return {
            "system": self.tr("体系"),
            "level": self.tr("等级"),
            "row": self.tr("所在行"),
            "col": self.tr("所在列"),
        }

    def _preview_hint_tooltip(self) -> str:
        return self.tr(
            '<div style="font-size: 15px; line-height: 1.6;">'
            "知道你们想要什么<br>"
            "2026-06 蜘蛛巢良秀专武在泛用-3级-4行-8列"
            "</div>"
        )

    def _find_scroll_area(self):
        w = self.parent()
        while w:
            if isinstance(w, ScrollArea):
                return w
            w = w.parent()
        return None

    def _scroll_to_row(self, row_index: int):
        if not (0 <= row_index < len(self._row_widgets)):
            return

        target_widget = self._row_widgets[row_index]
        if scroll_area := self._find_scroll_area():
            scroll_area.ensureWidgetVisible(target_widget, 0, 40)

    def _completed_rows(self) -> list[tuple[int, ObserveGiftSelection]]:
        return [(index, row) for index, row in enumerate(self._row_selections) if row.is_complete()]

    def _first_row_with_system(self, system: str) -> int | None:
        for index, row in enumerate(self._row_selections):
            if row.system == system:
                return index
        return None

    def _first_fillable_row(self) -> int | None:
        for index, row in enumerate(self._row_selections):
            if row.system is None and not row.is_complete():
                return index
        return None

    def _normalize_row_selections(self, rows: list[ObserveGiftSelection]) -> list[ObserveGiftSelection]:
        return ensure_placeholder_row(rows, max_completed=MAX_OBSERVE_GIFT_SELECTIONS)

    def _emit_selected_rows(self):
        mediator.team_setting.emit(
            {"observe_ego_gift_selected": serialize_observe_ego_gift_values(self._row_selections)}
        )

    def _rebuild_rows(self, target_row_index: int | None = None, emit: bool = False):
        while self.selection_rows_layout.count():
            item = self.selection_rows_layout.takeAt(0)
            if item.widget():
                item.widget().deleteLater()

        self._row_widgets.clear()
        labels = self._row_labels()
        for index, selection in enumerate(self._row_selections):
            row_widget = ObserveGiftSelectionRow(index, self.observe_systems, labels, self.selection_rows_widget)
            row_widget.set_selection(selection)
            row_widget.selectionChanged.connect(self._on_row_selection_changed)
            row_widget.removeRequested.connect(self._on_row_remove_requested)
            self._row_widgets.append(row_widget)
            self.selection_rows_layout.addWidget(row_widget)

        self._refresh_preview()

        if target_row_index is not None:
            QTimer.singleShot(0, lambda index=target_row_index: self._scroll_to_row(index))

        if emit:
            self._emit_selected_rows()

    def on_system_clicked(self, btn: SystemIconButton):
        for system_button in self._system_buttons.values():
            system_button.set_active(system_button is btn)

        row_index = self._first_row_with_system(btn.system)
        if row_index is not None:
            self._scroll_to_row(row_index)
            return

        fillable_index = self._first_fillable_row()
        if fillable_index is not None:
            new_rows = [ObserveGiftSelection(row.system, row.level, row.row, row.col) for row in self._row_selections]
            row = new_rows[fillable_index]
            new_rows[fillable_index] = ObserveGiftSelection(btn.system, row.level, row.row, row.col)
            self._row_selections = self._normalize_row_selections(new_rows)
            self._rebuild_rows(target_row_index=fillable_index, emit=True)
            return

        if len(self._completed_rows()) < MAX_OBSERVE_GIFT_SELECTIONS:
            new_rows = [ObserveGiftSelection(row.system, row.level, row.row, row.col) for row in self._row_selections]
            new_rows.append(ObserveGiftSelection(system=btn.system))
            self._row_selections = self._normalize_row_selections(new_rows)
            self._rebuild_rows(target_row_index=len(self._row_selections) - 1, emit=True)

    def _on_row_selection_changed(self, row_index: int, selection: ObserveGiftSelection):
        if not (0 <= row_index < len(self._row_selections)):
            return

        new_rows = [ObserveGiftSelection(row.system, row.level, row.row, row.col) for row in self._row_selections]
        new_rows[row_index] = selection
        self._row_selections = self._normalize_row_selections(new_rows)
        self._rebuild_rows(target_row_index=row_index, emit=True)

    def _on_row_remove_requested(self, row_index: int):
        if not (0 <= row_index < len(self._row_selections)):
            return

        new_rows = [ObserveGiftSelection(row.system, row.level, row.row, row.col) for row in self._row_selections]
        if new_rows[row_index].is_complete():
            new_rows.pop(row_index)
            target_row_index = min(row_index, len(new_rows) - 1) if new_rows else 0
        else:
            new_rows[row_index] = ObserveGiftSelection()
            target_row_index = row_index

        self._row_selections = self._normalize_row_selections(new_rows)
        self._rebuild_rows(target_row_index=target_row_index, emit=True)

    def on_preview_clicked(self, row_index: int):
        self._scroll_to_row(row_index)

    def _refresh_preview(self):
        completed_rows = self._completed_rows()
        for index, label in enumerate(self._preview_labels):
            if index < len(completed_rows):
                row_index, selection = completed_rows[index]
                label.row_index = row_index
                pixmap = QPixmap(f"./assets/app/status_effects/{selection.system}.png")
                if not pixmap.isNull():
                    label.setPixmap(
                        pixmap.scaled(label.ICON_SIZE, label.ICON_SIZE, Qt.KeepAspectRatio, Qt.SmoothTransformation)
                    )
                    continue

            label.row_index = None
            label.clear()

    def load_selected(self, selected: list[str]):
        self._row_selections = parse_observe_ego_gift_values(selected)
        self._rebuild_rows()

    def retranslateUi(self):
        self.observe_ego_gift_checkbox.check_box.setText(self.tr("启用观测"))
        self.preview_hint_button.setToolTip(self._preview_hint_tooltip())
        self.observe_systems = [
            ("burn", self.tr("烧伤")),
            ("bleed", self.tr("流血")),
            ("tremor", self.tr("震颤")),
            ("rupture", self.tr("破裂")),
            ("sinking", self.tr("沉沦")),
            ("poise", self.tr("呼吸")),
            ("charge", self.tr("充能")),
            ("slash", self.tr("斩击")),
            ("pierce", self.tr("突刺")),
            ("blunt", self.tr("打击")),
            ("general", self.tr("泛用")),
        ]
        for system, label in self.observe_systems:
            if system in self._system_buttons:
                if self._system_buttons[system]._force_text or self._system_buttons[system]._normal_pixmap.isNull():
                    self._system_buttons[system].setText(label)
        self._rebuild_rows()


class CustomizeInfoModule(QFrame):
    def __init__(self, team_num=0, parent=None):
        super().__init__(parent)
        self.setObjectName("CustomizeInfoModule")
        self.main_layout = QVBoxLayout(self)
        self.main_layout.setContentsMargins(0, 0, 0, 0)
        self.main_layout.setSpacing(Spacing.L)
        self.__init_widget()
        self.__init_card()
        self.__init_layout()

        self.team_num = team_num
        self.info = self.get_info(team_num)

        LanguageManager().register_component(self)
        self.retranslateUi()

    def __init_widget(self):
        self.statistics = ColumnGrid((3, 1))
        self.button_layout = QHBoxLayout()
        self.button_layout.setSpacing(Spacing.S)

    def __init_card(self):
        self.total_count = BaseLabel(self.tr("总镜牢次数: 统计数据不足"), parent=self)
        self.hard_count = BaseLabel(self.tr("困难镜牢次数: 统计数据不足"), parent=self)
        self.normal_count = BaseLabel(self.tr("普通镜牢次数: 统计数据不足"), parent=self)
        self.average_time_hard = BaseLabel(self.tr("困难平均用时: 统计数据不足"), parent=self)
        self.average_time_hard_last5 = BaseLabel(self.tr("困难最近5次平均用时: 统计数据不足"), parent=self)
        self.average_time_hard_last10 = BaseLabel(self.tr("困难最近10次平均用时: 统计数据不足"), parent=self)
        self.average_time_normal = BaseLabel(self.tr("普通平均用时: 统计数据不足"), parent=self)
        self.average_time_normal_last5 = BaseLabel(self.tr("普通最近5次平均用时: 统计数据不足"), parent=self)
        self.average_time_normal_last10 = BaseLabel(self.tr("普通最近10次平均用时: 统计数据不足"), parent=self)

        self.refesh_button = PushButton(self.tr("刷新数据"))
        self.refesh_button.clicked.connect(self.fresh_data)
        self.clear_data_button = PushButton(self.tr("清除历史统计数据"))
        self.clear_data_button.clicked.connect(self.clear_data)

    def __init_layout(self):
        for label in (
            self.total_count,
            self.hard_count,
            self.normal_count,
            self.average_time_hard,
            self.average_time_hard_last5,
            self.average_time_hard_last10,
            self.average_time_normal,
            self.average_time_normal_last5,
            self.average_time_normal_last10,
        ):
            self.statistics.addWidget(label)
        self.button_layout.addWidget(self.refesh_button)
        self.button_layout.addWidget(self.clear_data_button)
        self.button_layout.addStretch()

        self.main_layout.addWidget(self.statistics)
        self.main_layout.addLayout(self.button_layout)

    def retranslateUi(self):
        self.update_data()
        self.refesh_button.setText(self.tr("刷新数据"))
        self.clear_data_button.setText(self.tr("清除历史统计数据"))

    def get_info(self, team_num: int):
        return_dict = {}
        team = cfg.config.teams.get(f"{team_num}")
        if team:
            team_total_mirror_time_hard = team.total_mirror_time_hard
            team_total_mirror_hard_count = team.mirror_hard_count
            team_total_mirror_time_normal = team.total_mirror_time_normal
            team_total_mirror_normal_count = team.mirror_normal_count

            return_dict["total_count"] = team_total_mirror_hard_count + team_total_mirror_normal_count
            return_dict["hard_count"] = team_total_mirror_hard_count
            return_dict["normal_count"] = team_total_mirror_normal_count
            return_dict["average_time_hard"] = (
                team_total_mirror_time_hard[0] if len(team_total_mirror_time_hard) > 0 else 0
            )
            return_dict["average_time_hard_last5"] = (
                team_total_mirror_time_hard[1] if len(team_total_mirror_time_hard) > 1 else 0
            )
            return_dict["average_time_hard_last10"] = (
                team_total_mirror_time_hard[2] if len(team_total_mirror_time_hard) > 2 else 0
            )
            return_dict["average_time_normal"] = (
                team_total_mirror_time_normal[0] if len(team_total_mirror_time_normal) > 0 else 0
            )
            return_dict["average_time_normal_last5"] = (
                team_total_mirror_time_normal[1] if len(team_total_mirror_time_normal) > 1 else 0
            )
            return_dict["average_time_normal_last10"] = (
                team_total_mirror_time_normal[2] if len(team_total_mirror_time_normal) > 2 else 0
            )
        return return_dict

    def clear_data(self):
        confirm = MessageBoxConfirm(
            self.tr("清除历史统计数据"),
            self.tr("将清除该队伍的镜牢次数和用时，无法恢复，是否继续？"),
            self.window(),
        )
        if not confirm.exec():
            return
        if team := cfg.config.teams.get(f"{self.team_num}"):
            team.total_mirror_time_hard = [0.0, 0.0, 0.0]
            team.mirror_hard_count = 0
            team.total_mirror_time_normal = [0.0, 0.0, 0.0]
            team.mirror_normal_count = 0
            cfg.save()
        self.fresh_data()

    def update_data(self):
        self.total_count.setText(self.tr("总镜牢次数: ") + str(self.info.get("total_count", 0)))
        self.hard_count.setText(self.tr("困难镜牢次数: ") + str(self.info.get("hard_count", 0)))
        self.normal_count.setText(self.tr("普通镜牢次数: ") + str(self.info.get("normal_count", 0)))
        average_time_hard = self.info.get("average_time_hard", 0.0)
        if average_time_hard >= 0.005:
            self.average_time_hard.setText(
                self.tr("困难平均用时: {min:.0f} : {sec:.2f} ").format(
                    min=average_time_hard // 60, sec=average_time_hard % 60
                )
            )
        else:
            self.average_time_hard.setText(self.tr("困难平均用时: 统计数据不足"))
        average_time_hard_last5 = self.info.get("average_time_hard_last5", 0.0)
        if average_time_hard_last5 >= 0.005:
            self.average_time_hard_last5.setText(
                self.tr("困难最近5次平均用时: {min:.0f} : {sec:.2f} ").format(
                    min=average_time_hard_last5 // 60, sec=average_time_hard_last5 % 60
                )
            )
        else:
            self.average_time_hard_last5.setText(self.tr("困难最近5次平均用时: 统计数据不足"))
        average_time_hard_last10 = self.info.get("average_time_hard_last10", 0.0)
        if average_time_hard_last10 >= 0.005:
            self.average_time_hard_last10.setText(
                self.tr("困难最近10次平均用时: {min:.0f} : {sec:.2f} ").format(
                    min=average_time_hard_last10 // 60,
                    sec=average_time_hard_last10 % 60,
                )
            )
        else:
            self.average_time_hard_last10.setText(self.tr("困难最近10次平均用时: 统计数据不足"))
        average_time_normal = self.info.get("average_time_normal", 0.0)
        if average_time_normal >= 0.005:
            self.average_time_normal.setText(
                self.tr("普通平均用时: {min:.0f} : {sec:.2f} ").format(
                    min=average_time_normal // 60, sec=average_time_normal % 60
                )
            )
        else:
            self.average_time_normal.setText(self.tr("普通平均用时: 统计数据不足"))
        average_time_normal_last5 = self.info.get("average_time_normal_last5", 0.0)
        if average_time_normal_last5 >= 0.005:
            self.average_time_normal_last5.setText(
                self.tr("普通最近5次平均用时: {min:.0f} : {sec:.2f} ").format(
                    min=average_time_normal_last5 // 60,
                    sec=average_time_normal_last5 % 60,
                )
            )
        else:
            self.average_time_normal_last5.setText(self.tr("普通最近5次平均用时: 统计数据不足"))
        average_time_normal_last10 = self.info.get("average_time_normal_last10", 0.0)
        if average_time_normal_last10 >= 0.005:
            self.average_time_normal_last10.setText(
                self.tr("普通最近10次平均用时: {min:.0f} : {sec:.2f} ").format(
                    min=average_time_normal_last10 // 60,
                    sec=average_time_normal_last10 % 60,
                )
            )
        else:
            self.average_time_normal_last10.setText(self.tr("普通最近10次平均用时: 统计数据不足"))

    def fresh_data(self):
        self.info = self.get_info(self.team_num)
        self.update_data()
