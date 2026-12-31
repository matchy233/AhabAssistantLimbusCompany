from unittest.mock import MagicMock

import pytest

from module.config import runtime_state
from module.config.run_config import RunConfig
from tasks.base.task_hooks import TaskHooks

WEEK = 7 * 24 * 3600


@pytest.fixture
def scheme(make_config, monkeypatch: pytest.MonkeyPatch):
    import tasks.base.script_task_scheme as scheme

    monkeypatch.setattr(scheme, "cfg", make_config())
    return scheme


def test_mirror_task_stops_after_saved_hard_run_when_new_hard_period_starts_mid_task(scheme, monkeypatch):
    cfg = scheme.cfg
    cfg.set_team_enabled(1, True)
    for key, value in {
        "set_mirror_count": 3,
        "save_rewards": True,
        "auto_hard_mirror": True,
        "hard_mirror_chance": 0,
        "re_claim_rewards": False,
    }.items():
        cfg.set_value(key, value)
    this_cycle = runtime_state.current_hard_mirror_cycle()
    played = []

    def play_one(team_setting, team_num, run, *, hard):
        played.append(hard)
        # 打完第一局后到了周四，进入新困牢周期，剩余次数回到 3
        monkeypatch.setattr(runtime_state, "current_hard_mirror_cycle", lambda now=None: this_cycle + WEEK)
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


@pytest.mark.parametrize(
    ("hard_mirror", "team_1_use_select", "used_teams"),
    [(2, 1, [2, 2]), (False, 0, [2, 2]), (2, 0, [1, 2]), (False, 1, [1, 2])],
    ids=[
        "hard run skips normal-only team",
        "normal run skips hard-only team",
        "hard run uses hard-only team",
        "normal run uses normal-only team",
    ],
)
def test_mirror_task_uses_teams_fixed_to_this_difficulty_only(
    scheme, monkeypatch, hard_mirror, team_1_use_select, used_teams
):
    cfg = scheme.cfg
    assert cfg.add_team(2)
    cfg.set_team_enabled(1, True)
    cfg.set_team_enabled(2, True)
    cfg.set_value("set_mirror_count", 2)
    cfg.set_value("re_claim_rewards", False)
    cfg.set_value("hard_mirror", hard_mirror)
    cfg.config.teams["1"].fixed_team_use = True
    cfg.config.teams["1"].fixed_team_use_select = team_1_use_select
    played = []

    def play_one(team_setting, team_num, run, *, hard):
        played.append((team_num, hard))
        return True

    monkeypatch.setattr(scheme, "onetime_mir_process", play_one)

    scheme.Mirror_task(RunConfig.capture(cfg))

    assert played == [(team, bool(hard_mirror)) for team in used_teams]


@pytest.mark.parametrize(
    ("hard_mirror", "use_select"),
    [(False, 0), (2, 1)],
    ids=["normal run, hard-only team", "hard run, normal-only team"],
)
def test_mirror_task_plays_nothing_when_every_team_is_fixed_to_the_other_difficulty(
    scheme, monkeypatch, hard_mirror, use_select
):
    cfg = scheme.cfg
    cfg.set_team_enabled(1, True)
    cfg.set_value("set_mirror_count", 2)
    cfg.set_value("hard_mirror", hard_mirror)
    cfg.config.teams["1"].fixed_team_use = True
    cfg.config.teams["1"].fixed_team_use_select = use_select
    played = []
    monkeypatch.setattr(scheme, "onetime_mir_process", lambda *args, **kwargs: played.append(args) or True)

    scheme.Mirror_task(RunConfig.capture(cfg))

    assert played == []


def test_mirror_task_reports_progress_with_the_difficulty_of_each_run_and_reclaims_rewards(scheme, monkeypatch):
    cfg = scheme.cfg
    cfg.set_team_enabled(1, True)
    cfg.set_value("set_mirror_count", 3)
    cfg.set_value("re_claim_rewards", True)
    cfg.set_value("auto_hard_mirror", True)
    cfg.set_value("hard_mirror_chance", 1)
    events = []
    monkeypatch.setattr(scheme, "onetime_mir_process", lambda *args, hard: events.append(("play", hard)) or True)
    monkeypatch.setattr(scheme, "to_get_reward", lambda run: events.append(("claim",)))
    hooks = TaskHooks(on_mirror_progress=lambda *args: events.append(("progress", *args)))

    scheme.Mirror_task(RunConfig.capture(cfg), hooks=hooks)

    # 进度信号第三项是下一局的难度：剩余的 1 次自动困牢用完后转为普通
    assert events == [
        ("progress", 0, 3, True),
        ("play", True),
        ("progress", 1, 2, False),
        ("claim",),
        ("play", False),
        ("progress", 2, 1, False),
        ("play", False),
        ("progress", 3, 0, False),
        ("claim",),
    ]


def test_mirror_task_with_one_run_reclaims_rewards_once(scheme, monkeypatch):
    cfg = scheme.cfg
    cfg.set_team_enabled(1, True)
    cfg.set_value("set_mirror_count", 1)
    cfg.set_value("re_claim_rewards", True)
    claimed = []
    monkeypatch.setattr(scheme, "onetime_mir_process", lambda *args, hard: True)
    monkeypatch.setattr(scheme, "to_get_reward", lambda run: claimed.append(run.source))

    scheme.Mirror_task(RunConfig.capture(cfg))

    assert claimed == ["manual"]


def test_mirror_task_with_saved_hard_rewards_plays_one_run_and_stops(scheme, monkeypatch):
    cfg = scheme.cfg
    cfg.set_team_enabled(1, True)
    for key, value in {
        "hard_mirror": 2,
        "save_rewards": True,
        "set_mirror_count": 3,
        "re_claim_rewards": False,
    }.items():
        cfg.set_value(key, value)
    played = []
    monkeypatch.setattr(scheme, "onetime_mir_process", lambda *args, hard: played.append(hard) or True)

    scheme.Mirror_task(RunConfig.capture(cfg))

    assert played == [True]


@pytest.mark.parametrize(("exit_aalc", "returned"), [(False, None), (True, 0)])
def test_script_task_runs_scheduled_tasks_and_exit_not_the_main_window_ones(scheme, monkeypatch, exit_aalc, returned):
    cfg = scheme.cfg
    for key, value in {
        "daily_task": True,
        "mirror": True,
        "simulator": False,
        "set_reduce_miscontact": True,
        "after_completion_actions": ["exit_game"],
        "autodaily2_task": [False, True, False, False],
        "autodaily2_task_exit": [False, False, False, False, True, False, False],
    }.items():
        cfg.set_value(key, value)
    ran = []
    exits = []
    for name in ("Daily_task_wrapper", "to_get_reward", "Buy_enkephalin", "Mirror_task"):
        monkeypatch.setattr(scheme, name, lambda *args, _n=name, **kwargs: ran.append(_n))
    monkeypatch.setattr(scheme, "init_game", lambda run: None)
    monkeypatch.setattr(scheme, "_warn_if_game_monitor_hdr_enabled", lambda run, hooks=None: None)
    monkeypatch.setattr(scheme, "_get_game_rendering_scale", lambda: 0)
    for name in ("path_manager", "retry_monitor", "screen"):
        monkeypatch.setattr(scheme, name, MagicMock())
    monkeypatch.setattr(scheme, "auto", MagicMock(click_element=lambda *args, **kwargs: False))  # 不在战斗中
    monkeypatch.setattr(scheme, "battle", MagicMock(fight=MagicMock(side_effect=AssertionError("不该进战斗"))))
    monkeypatch.setattr(scheme.platform, "system", lambda: "Windows")
    monkeypatch.setattr(
        scheme, "execute_after_completion", lambda actions, power: exits.append((actions, power)) or exit_aalc
    )

    result = scheme.script_task(RunConfig.for_schedule(cfg, "autodaily2"))

    assert ran == ["to_get_reward"]
    assert exits == [([], "shutdown")]
    assert result == returned
    scheme.screen.reset_win.assert_called_once_with(activate=False)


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
