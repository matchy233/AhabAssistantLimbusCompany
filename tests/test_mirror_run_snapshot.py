from unittest.mock import MagicMock

import pytest

from module.config import TeamSetting
from module.config.run_config import RunConfig


@pytest.fixture
def mirror_cfg(make_config, monkeypatch: pytest.MonkeyPatch):
    import tasks.mirror.mirror as mirror_module

    cfg = make_config()
    monkeypatch.setattr(mirror_module, "cfg", cfg)
    return cfg


@pytest.mark.parametrize("save_rewards", [True, False])
def test_changing_settings_mid_run_does_not_change_started_mirror_settlement(mirror_cfg, save_rewards):
    from tasks.mirror.mirror import Mirror

    mirror_cfg.set_value("save_rewards", save_rewards)
    mirror_cfg.set_value("hard_mirror_single_bonuses", save_rewards)
    mirror = Mirror(TeamSetting(), 1, RunConfig.capture(mirror_cfg), hard_mode=True)

    # 运行中在界面上改了设置
    mirror_cfg.set_value("save_rewards", not save_rewards)
    mirror_cfg.set_value("hard_mirror_single_bonuses", not save_rewards)

    assert mirror.saves_hard_rewards is save_rewards
    assert mirror.single_bonuses is save_rewards


class _StopMirror(Exception):
    pass


class _FakeAuto:
    """只记录点击的假 auto：点到 stop_on 里的图片或截图次数用完就停下"""

    def __init__(self, stop_on=(), screenshots=3):
        self.clicked = []
        self.stop_on = stop_on
        self.screenshots = screenshots
        self.model = "clam"
        self.screenshot = None

    def take_screenshot(self):
        self.screenshots -= 1
        if self.screenshots < 0:
            raise _StopMirror
        return True

    def click_element(self, name, *args, **kwargs):
        self.clicked.append(name)
        if name in self.stop_on:
            raise _StopMirror
        return False

    def find_element(self, name, *args, **kwargs):
        return (0, 0) if name == "mirror/road_to_mir/dreaming_star/coins_assets.png" else None

    def __getattr__(self, name):
        return lambda *args, **kwargs: None


def _started_mirror(mirror_cfg, monkeypatch, fake_auto):
    import tasks.mirror.mirror as mirror_module

    monkeypatch.setattr(mirror_module, "auto", fake_auto)
    team = mirror_cfg.config.teams["1"]
    return mirror_module.Mirror(team, 1, RunConfig.capture(mirror_cfg), hard_mode=False), team


def test_changing_team_code_mid_run_loads_code_the_mirror_started_with(mirror_cfg, monkeypatch):
    import tasks.mirror.mirror as mirror_module

    mirror_cfg.config.teams["1"].use_team_code = True
    mirror_cfg.config.teams["1"].team_code = "CODE-AT-START"
    mirror, team = _started_mirror(mirror_cfg, monkeypatch, _FakeAuto())
    loaded = []
    monkeypatch.setattr(mirror_module, "select_battle_team", lambda _: True)
    monkeypatch.setattr(mirror_module, "load_team_code_in_game", lambda code: loaded.append(code) or True)

    team.team_code = "CODE-EDITED-MID-RUN"
    mirror.select_mirror_team()

    assert loaded == ["CODE-AT-START"]


def test_changing_floor_3_exit_mid_run_still_forfeits_after_floor_3(mirror_cfg, monkeypatch):
    import tasks.mirror.mirror as mirror_module

    forfeit = "mirror/road_in_mir/towindow&forfeit_confirm_assets.png"
    fake_auto = _FakeAuto(stop_on=(forfeit,))
    mirror_cfg.set_value("floor_3_exit", True)
    mirror, _ = _started_mirror(mirror_cfg, monkeypatch, fake_auto)
    monkeypatch.setattr(mirror_module, "retry", lambda: True)
    monkeypatch.setattr(mirror_module, "ImageUtils", MagicMock())

    mirror_cfg.set_value("floor_3_exit", False)
    mirror.floor = 4
    with pytest.raises(_StopMirror):
        mirror.run()

    assert forfeit in fake_auto.clicked


def test_changing_keyboard_pathfinding_mid_run_keeps_started_choice(mirror_cfg, monkeypatch):
    import tasks.mirror.mirror as mirror_module

    mirror_cfg.set_value("mirror_keyboard_navigation", True)
    mirror_cfg.set_value("mirror_keyboard_simple_pathfinding", True)
    mirror, _ = _started_mirror(mirror_cfg, monkeypatch, _FakeAuto())
    calls = []
    monkeypatch.setattr(mirror_module, "search_road_simple_keyboard", lambda **kw: calls.append(kw) or True)

    mirror_cfg.set_value("mirror_keyboard_navigation", False)
    mirror_cfg.set_value("mirror_keyboard_simple_pathfinding", False)
    mirror.mirror_map.get_next_step = lambda: True

    assert mirror.search_road() is True
    assert calls == [{"keyboard_navigation": True}]
