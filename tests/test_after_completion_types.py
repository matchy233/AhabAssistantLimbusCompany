"""autodaily 的“退出设置”如何变成结束后操作。"""

from __future__ import annotations

import pytest

from module.after_completion_types import autodaily_exit_to_after_completion_config


@pytest.mark.parametrize(
    ("exit_setting", "expected"),
    [
        # 旧版 6 项设置：退出游戏同时关模拟器
        ([True, False, False, False, False, False], (["exit_game", "exit_emulator"], "none")),
        ([False, True, False, False, False, False], (["exit_aalc"], "none")),
        ([True, True, False, False, True, False], (["exit_game", "exit_emulator", "exit_aalc"], "shutdown")),
        # 新版 7 项设置：模拟器单独勾选
        ([True, False, False, False, False, False, False], (["exit_game"], "none")),
        ([False, False, False, False, False, False, True], (["exit_emulator"], "none")),
        ([True, False, False, False, False, False, True], (["exit_game", "exit_emulator"], "none")),
        # 电源动作同时勾多个时，锁屏 > 关机 > 休眠 > 睡眠
        ([False, False, True, True, True, True], ([], "lock")),
        ([False, False, True, True, True, False], ([], "shutdown")),
        ([False, False, True, True, False, False], ([], "hibernate")),
        ([False, False, True, False, False, False], ([], "sleep")),
        ([], ([], "none")),
        (None, ([], "none")),
    ],
)
def test_autodaily_exit_setting_becomes_after_completion_actions(exit_setting, expected):
    assert autodaily_exit_to_after_completion_config(exit_setting) == expected


def test_system_actions_still_exports_the_conversion():
    from module import system_actions

    assert system_actions.autodaily_exit_to_after_completion_config is autodaily_exit_to_after_completion_config
