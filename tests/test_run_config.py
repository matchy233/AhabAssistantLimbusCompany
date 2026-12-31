import os
import subprocess
import sys
from pathlib import Path

import pytest

from module.config.run_config import RunConfig

REPO_ROOT = Path(__file__).resolve().parents[1]


def test_run_snapshot_ignores_settings_changed_after_it_started(config_sandbox: Path, make_config):
    cfg = make_config()
    cfg.set_value("mirror", True)
    run = RunConfig.capture(cfg)

    cfg.set_value("mirror", False)
    run.get_value("teams").clear()

    assert run.mirror is True
    assert run.get_value("teams") == cfg.get_value("teams")
    assert run.source == "manual"


def test_scheduled_run_uses_its_own_tasks_and_exit_without_changing_main_settings(config_sandbox: Path, make_config):
    cfg = make_config()
    for key, value in {
        "daily_task": False,
        "get_reward": True,
        "mirror": False,
        "after_completion_actions": ["exit_game"],
        "autodaily2_task": [True, False, False, True],
        "autodaily2_task_exit": [False, True, False, False, False, False, False],
    }.items():
        cfg.set_value(key, value)

    run = RunConfig.for_schedule(cfg, "autodaily2")
    cfg.flush()

    assert (run.daily_task, run.get_reward, run.buy_enkephalin, run.mirror) == (True, False, False, True)
    assert run.after_completion == (["exit_aalc"], "none")
    assert run.source == "schedule:autodaily2"
    restarted = make_config()
    assert (restarted.daily_task, restarted.get_reward, restarted.mirror) == (False, True, False)
    assert restarted.after_completion_actions == ["exit_game"]


def test_scheduled_run_keeps_session_overrides_but_not_this_session_only_flags(config_sandbox: Path, make_config):
    cfg = make_config()
    cfg.set_value("simulator", True)
    cfg.set_session_overrides({"simulator": False})
    cfg.set_temporary_flag("hard_mirror", True, permanent=False)
    cfg.set_temporary_flag("no_weekly_bonuses", True, permanent=True)

    manual = RunConfig.capture(cfg)
    scheduled = RunConfig.for_schedule(cfg, "autodaily")

    assert manual.simulator is False and scheduled.simulator is False
    assert manual.hard_mirror == 1
    assert not scheduled.hard_mirror
    assert scheduled.no_weekly_bonuses == 2


def test_flag_made_permanent_after_this_session_only_tick_reaches_scheduled_run(config_sandbox: Path, make_config):
    cfg = make_config()
    cfg.set_temporary_flag("hard_mirror", True, permanent=False)
    assert RunConfig.for_schedule(cfg, "autodaily").hard_mirror == 0

    cfg.set_temporary_flag("hard_mirror", True, permanent=True)
    cfg.flush()

    assert cfg.hard_mirror == 2
    assert RunConfig.for_schedule(cfg, "autodaily").hard_mirror == 2
    assert make_config().hard_mirror == 2


def test_scheduled_run_keeps_permanent_flag_under_this_session_only_override(config_sandbox: Path, make_config):
    cfg = make_config()
    cfg.set_temporary_flag("hard_mirror", True, permanent=True)
    cfg.set_session_overrides({"hard_mirror": 1})

    assert RunConfig.for_schedule(cfg, "autodaily").hard_mirror == 2


def test_scheduled_run_with_short_task_list_runs_only_listed_tasks(config_sandbox: Path, make_config):
    cfg = make_config()
    cfg.set_value("mirror", True)
    cfg.set_value("autodaily3_task", [True])

    run = RunConfig.for_schedule(cfg, "autodaily3")

    assert (run.daily_task, run.get_reward, run.buy_enkephalin, run.mirror) == (True, False, False, False)


def test_misspelled_setting_name_raises_instead_of_returning_none(config_sandbox: Path, make_config):
    run = RunConfig.capture(make_config())
    with pytest.raises(AttributeError):
        run.mirorr


def test_run_overrides_are_validated(config_sandbox: Path, make_config):
    cfg = make_config()
    with pytest.raises(KeyError):
        RunConfig.capture(cfg, overrides={"no_such_setting": 1})
    with pytest.raises(ValueError):
        RunConfig.for_schedule(cfg, "autodaily9")


def test_config_layers_load_without_qt_or_app(config_sandbox: Path):
    script = (
        "import sys\n"
        "import module.config.run_config, module.config.runtime_state\n"
        "loaded = {name.split('.')[0] for name in sys.modules}\n"
        "print(sorted(loaded & {'PySide6', 'qfluentwidgets', 'app'}))\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", script],
        cwd=config_sandbox,
        env={**os.environ, "PYTHONPATH": str(REPO_ROOT)},
        capture_output=True,
        text=True,
        check=True,
        timeout=60,
    )
    assert result.stdout.strip() == "[]"
