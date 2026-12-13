import time
from unittest.mock import MagicMock

import pytest

from module.config.run_config import RunConfig

WEEK = 7 * 24 * 3600


@pytest.fixture
def scheme(make_config, monkeypatch: pytest.MonkeyPatch):
    import tasks.base.script_task_scheme as scheme

    monkeypatch.setattr(scheme, "cfg", make_config())
    monkeypatch.setattr(scheme, "mediator", MagicMock())
    return scheme


def test_mirror_task_stops_after_saved_hard_run_when_new_hard_period_starts_mid_task(scheme, monkeypatch):
    cfg = scheme.cfg
    cfg.set_team_enabled(1, True)
    for key, value in {
        "set_mirror_count": 3,
        "save_rewards": True,
        "auto_hard_mirror": True,
        "hard_mirror_chance": 0,
        "last_auto_change": time.time(),
        "re_claim_rewards": False,
    }.items():
        cfg.set_value(key, value)
    played = []

    def play_one(team_setting, team_num, run, *, hard):
        played.append(hard)
        cfg.set_value("last_auto_change", time.time() - 2 * WEEK)  # 打完第一局后到了周四，进入新困牢周期
        return True

    monkeypatch.setattr(scheme, "onetime_mir_process", play_one)

    scheme.Mirror_task(RunConfig.capture(cfg))

    assert played == [False, True]


def test_mirror_task_skips_team_added_after_start(scheme, monkeypatch):
    cfg = scheme.cfg
    cfg.set_team_enabled(1, True)
    cfg.set_value("set_mirror_count", 3)
    cfg.set_value("re_claim_rewards", False)
    used_teams = []

    def play_one(team_setting, team_num, run, *, hard):
        used_teams.append(team_num)
        if cfg.add_team(2):  # 第一局时在界面上新建并启用了 2 队
            cfg.set_team_enabled(2, True)
        return True

    monkeypatch.setattr(scheme, "onetime_mir_process", play_one)

    scheme.Mirror_task(RunConfig.capture(cfg))

    assert used_teams == [1, 1, 1]


def _fake_game(scheme, monkeypatch):
    screen = MagicMock()
    screen.init_handle.return_value = True
    monkeypatch.setattr(scheme, "screen", screen)
    monkeypatch.setattr(scheme, "auto", MagicMock())
    monkeypatch.setattr(scheme, "game_process", MagicMock())
    return screen


def test_init_game_sets_window_by_run_snapshot_not_settings_changed_after_start(scheme, monkeypatch):
    cfg = scheme.cfg
    cfg.set_value("simulator", False)
    cfg.set_value("set_windows", True)
    run = RunConfig.capture(cfg)
    screen = _fake_game(scheme, monkeypatch)

    cfg.set_value("set_windows", False)
    scheme.init_game(run)

    screen.set_win.assert_called_once()


def test_init_game_outside_a_run_uses_current_settings(scheme, monkeypatch):
    # 工具页和掉线重连不在一轮任务里，直接调用 init_game()
    scheme.cfg.set_value("simulator", False)
    scheme.cfg.set_value("set_windows", True)
    screen = _fake_game(scheme, monkeypatch)

    scheme.init_game()

    screen.set_win.assert_called_once()
