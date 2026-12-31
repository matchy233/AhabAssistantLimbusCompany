import time
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from module.config.run_config import RunConfig
from tasks.base.hard_mirror import HardMirrorSwitch
from utils.utils import check_hard_mirror_time

WEEK = 7 * 24 * 3600


def _play(switch: HardMirrorSwitch, rounds: int) -> list[bool]:
    """按 Mirror_task 的顺序模拟每局：先查新周期，按当前难度打完一局，再结算次数"""
    played = []
    for _ in range(rounds):
        switch.check_new_period()
        played.append(switch.hard)
        switch.finish_one_run()
    return played


def _scheduled_mirror_config(make_config, *, chance: int, last_auto_change: float, hard_mirror: bool | int = False):
    cfg = make_config()
    cfg.set_value("auto_hard_mirror", True)
    cfg.set_value("hard_mirror", hard_mirror)
    cfg.set_value("autodaily_task", [False, False, False, True])
    cfg.set_value("hard_mirror_chance", chance)
    cfg.set_value("last_auto_change", last_auto_change)
    cfg.flush()
    return cfg


@pytest.mark.parametrize("chance", [1, 2])
def test_scheduled_run_plays_remaining_hard_chances_then_normal(config_sandbox: Path, make_config, chance):
    cfg = _scheduled_mirror_config(make_config, chance=chance, last_auto_change=time.time())
    saved = (config_sandbox / "config.yaml").read_bytes()

    played = _play(HardMirrorSwitch(RunConfig.for_schedule(cfg, "autodaily"), cfg), chance + 1)
    cfg.flush()

    assert played == [True] * chance + [False]
    assert cfg.hard_mirror_chance == 0
    assert (config_sandbox / "config.yaml").read_bytes() == saved


def test_scheduled_run_starts_new_hard_period_when_it_begins(config_sandbox: Path, make_config):
    cfg = _scheduled_mirror_config(make_config, chance=0, last_auto_change=time.time() - 2 * WEEK)
    saved = (config_sandbox / "config.yaml").read_bytes()

    played = _play(HardMirrorSwitch(RunConfig.for_schedule(cfg, "autodaily"), cfg), 1)
    cfg.flush()

    assert played == [True]
    assert cfg.hard_mirror_chance == 2
    assert (config_sandbox / "config.yaml").read_bytes() == saved
    assert make_config().hard_mirror_chance == 2


def test_using_up_chances_keeps_permanent_hard_mirror(config_sandbox: Path, make_config):
    cfg = _scheduled_mirror_config(make_config, chance=1, last_auto_change=time.time(), hard_mirror=2)
    saved = (config_sandbox / "config.yaml").read_bytes()

    played = _play(HardMirrorSwitch(RunConfig.for_schedule(cfg, "autodaily"), cfg), 2)
    cfg.flush()

    assert played == [True, True]
    assert cfg.hard_mirror == 2
    assert (config_sandbox / "config.yaml").read_bytes() == saved


def test_manual_run_with_this_session_tick_and_no_chances_stays_hard(config_sandbox: Path, make_config):
    cfg = _scheduled_mirror_config(make_config, chance=0, last_auto_change=time.time())
    cfg.set_temporary_flag("hard_mirror", True, permanent=False)

    assert _play(HardMirrorSwitch(RunConfig.capture(cfg), cfg), 2) == [True, True]
    assert _play(HardMirrorSwitch(RunConfig.for_schedule(cfg, "autodaily"), cfg), 1) == [False]


def test_scheduled_run_using_up_chances_keeps_this_session_tick_from_main_window(config_sandbox: Path, make_config):
    cfg = _scheduled_mirror_config(make_config, chance=1, last_auto_change=time.time())
    cfg.set_temporary_flag("hard_mirror", True, permanent=False)  # 主界面为下次手动运行勾了“仅本次”

    switch = HardMirrorSwitch(RunConfig.for_schedule(cfg, "autodaily"), cfg)
    switch.prepare_start()

    assert _play(switch, 2) == [True, False]
    assert cfg.hard_mirror_chance == 0
    assert RunConfig.capture(cfg).hard_mirror == 1


def test_manual_run_after_schedule_used_up_auto_hard_chances_plays_normal(config_sandbox: Path, make_config):
    cfg = _scheduled_mirror_config(make_config, chance=0, last_auto_change=time.time() - 2 * WEEK)

    manual = HardMirrorSwitch(RunConfig.capture(cfg), cfg)
    manual.prepare_start()
    assert _play(manual, 1) == [True]  # 新周期 3 次，手动打 1 次后停下

    scheduled = HardMirrorSwitch(RunConfig.for_schedule(cfg, "autodaily"), cfg)
    scheduled.prepare_start()
    assert _play(scheduled, 3) == [True, True, False]
    assert cfg.hard_mirror_chance == 0

    next_manual = HardMirrorSwitch(RunConfig.capture(cfg), cfg)
    next_manual.prepare_start()
    assert _play(next_manual, 1) == [False]
    assert RunConfig.capture(cfg).hard_mirror == 0


def test_run_without_auto_hard_mirror_leaves_auto_switch_state_alone(config_sandbox: Path, make_config):
    cfg = make_config()
    cfg.set_value("auto_hard_mirror", False)
    cfg.set_value("hard_mirror_chance", 0)
    before = cfg.last_auto_change

    switch = HardMirrorSwitch(RunConfig.capture(cfg), cfg)
    switch.prepare_start()

    assert _play(switch, 1) == [False]
    assert (cfg.last_auto_change, cfg.hard_mirror_chance) == (before, 0)


def _latest_seoul_thursday_5am() -> datetime:
    seoul = ZoneInfo("Asia/Seoul")
    now = datetime.now(seoul)
    candidate = datetime.combine(now.date(), datetime.min.time(), tzinfo=seoul).replace(hour=5)
    candidate -= timedelta(days=(candidate.weekday() - 3) % 7)
    return candidate if candidate <= now else candidate - timedelta(days=7)


@pytest.mark.parametrize(
    ("offset_from_thursday", "crossed"),
    [
        (-timedelta(hours=1), True),
        (-timedelta(days=3), True),
        (-timedelta(days=6), True),  # 上周五 05:00：下一个周四就是最近这个
        (-timedelta(days=7), True),
        (-timedelta(days=8), True),
        (timedelta(0), False),  # 正好在周四 05:00 记下的，要等下一个周四
    ],
)
def test_new_hard_mirror_period_starts_at_seoul_thursday_5am(offset_from_thursday, crossed):
    last_auto_change = (_latest_seoul_thursday_5am() + offset_from_thursday).timestamp()

    assert check_hard_mirror_time(last_auto_change) is crossed


def test_hard_mirror_period_does_not_restart_within_the_same_week():
    thursday = _latest_seoul_thursday_5am()
    halfway = thursday + (datetime.now(thursday.tzinfo) - thursday) / 2

    assert check_hard_mirror_time(halfway.timestamp()) is False
    assert check_hard_mirror_time(time.time() + 3600) is False  # 记录的时间不会晚于现在
