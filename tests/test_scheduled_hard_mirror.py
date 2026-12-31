from pathlib import Path

import pytest

from module.config.run_config import RunConfig
from tasks.base.hard_mirror import HardMirrorSwitch


def _play(switch: HardMirrorSwitch, rounds: int) -> list[bool]:
    """按 Mirror_task 的顺序模拟每局：先看本局难度，打完一局再结算次数"""
    played = []
    for _ in range(rounds):
        hard = switch.hard
        played.append(hard)
        switch.finish_one_run(hard)
    return played


def _scheduled_mirror_config(make_config, *, chance: int, hard_mirror=False):
    cfg = make_config()
    cfg.set_value("auto_hard_mirror", True)
    cfg.set_value("hard_mirror", hard_mirror)
    cfg.set_value("autodaily_task", [False, False, False, True])
    cfg.set_value("hard_mirror_chance", chance)
    cfg.flush()
    return cfg


@pytest.mark.parametrize("chance", [1, 2])
def test_scheduled_run_plays_remaining_hard_chances_then_normal(tmp_path: Path, make_config, chance):
    cfg = _scheduled_mirror_config(make_config, chance=chance)
    saved = cfg.config_path.read_bytes()

    played = _play(HardMirrorSwitch(RunConfig.for_schedule(cfg, "autodaily"), cfg), chance + 1)
    cfg.flush()

    assert played == [True] * chance + [False]
    assert cfg.remaining_hard_mirror_chances() == 0
    assert cfg.config_path.read_bytes() == saved


def test_using_up_chances_keeps_permanent_hard_mirror(tmp_path: Path, make_config):
    cfg = _scheduled_mirror_config(make_config, chance=1, hard_mirror=2)
    saved = cfg.config_path.read_bytes()

    played = _play(HardMirrorSwitch(RunConfig.for_schedule(cfg, "autodaily"), cfg), 2)
    cfg.flush()

    assert played == [True, True]
    assert cfg.hard_mirror == 2
    assert cfg.config_path.read_bytes() == saved


def test_manual_run_with_this_session_tick_and_no_chances_stays_hard(tmp_path: Path, make_config):
    cfg = _scheduled_mirror_config(make_config, chance=0)
    cfg.set_temporary_flag("hard_mirror", True, permanent=False)

    assert _play(HardMirrorSwitch(RunConfig.capture(cfg), cfg), 2) == [True, True]
    assert _play(HardMirrorSwitch(RunConfig.for_schedule(cfg, "autodaily"), cfg), 1) == [False]


def test_scheduled_run_using_up_chances_keeps_this_session_tick_from_main_window(tmp_path: Path, make_config):
    cfg = _scheduled_mirror_config(make_config, chance=1)
    cfg.set_temporary_flag("hard_mirror", True, permanent=False)  # 主界面为下次手动运行勾了“仅本次”

    switch = HardMirrorSwitch(RunConfig.for_schedule(cfg, "autodaily"), cfg)

    assert _play(switch, 2) == [True, False]
    assert cfg.remaining_hard_mirror_chances() == 0
    assert RunConfig.capture(cfg).hard_mirror == 1


def test_manual_run_after_schedule_used_up_auto_hard_chances_plays_normal(tmp_path: Path, make_config):
    cfg = _scheduled_mirror_config(make_config, chance=3)

    assert _play(HardMirrorSwitch(RunConfig.capture(cfg), cfg), 1) == [True]  # 新周期 3 次，手动打 1 次后停下
    assert _play(HardMirrorSwitch(RunConfig.for_schedule(cfg, "autodaily"), cfg), 3) == [True, True, False]
    assert cfg.remaining_hard_mirror_chances() == 0

    assert _play(HardMirrorSwitch(RunConfig.capture(cfg), cfg), 1) == [False]
    assert RunConfig.capture(cfg).hard_mirror == 0


def test_run_without_auto_hard_mirror_does_not_touch_remaining_chances(make_config):
    cfg = make_config()
    cfg.set_value("auto_hard_mirror", False)
    cfg.set_value("hard_mirror_chance", 2)

    assert _play(HardMirrorSwitch(RunConfig.capture(cfg), cfg), 2) == [False, False]
    assert cfg.remaining_hard_mirror_chances() == 2
