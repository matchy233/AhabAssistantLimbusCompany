"""cfg 门面的写入校验与会话覆盖。"""

from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest
from pydantic import ValidationError
from ruamel.yaml import YAML

from tests.conftest import REPO_ROOT


def saved(sandbox: Path) -> dict:
    return YAML().load((sandbox / "config.yaml").read_text(encoding="utf-8"))


def test_invalid_value_is_rejected_and_never_saved(config_sandbox: Path, make_config):
    cfg = make_config()
    before = cfg.get_value("zoom_scale")

    assert cfg.set_value("zoom_scale", "not a number") is False
    assert cfg.set_value("no_such_setting", 1) is False
    cfg.flush()

    assert cfg.get_value("zoom_scale") == before
    assert saved(config_sandbox)["zoom_scale"] == before
    assert "no_such_setting" not in saved(config_sandbox)


def test_valid_value_is_coerced_to_the_field_type(make_config):
    cfg = make_config()

    assert cfg.set_value("zoom_scale", "150") is True
    assert cfg.get_value("zoom_scale") == 150


def test_session_overrides_apply_on_read_and_never_reach_disk(config_sandbox: Path, make_config):
    cfg = make_config()

    cfg.set_session_overrides({"hard_mirror": 1, "after_completion_actions": ["exit_game"]})
    # 之后任何一次正常保存都不能把覆盖值带进 config.yaml
    cfg.set_value("zoom_scale", 125)
    cfg.flush()

    assert cfg.hard_mirror == 1
    assert cfg.get_value("after_completion_actions") == ["exit_game"]
    assert not saved(config_sandbox)["hard_mirror"]
    assert saved(config_sandbox)["after_completion_actions"] == []

    cfg.clear_session_overrides("hard_mirror")
    assert not cfg.hard_mirror
    assert cfg.get_value("after_completion_actions") == ["exit_game"]


def test_session_override_context_restores_previous_values(make_config):
    cfg = make_config()
    cfg.set_session_overrides({"win_input_type": "foreground"})

    with cfg.session_overrides({"win_input_type": "background", "simulator": True}):
        assert cfg.get_value("win_input_type") == "background"
        assert cfg.simulator is True

    assert cfg.get_value("win_input_type") == "foreground"
    assert cfg.get_session_overrides() == {"win_input_type": "foreground"}


def test_session_overrides_reject_unknown_keys_and_bad_values(make_config):
    cfg = make_config()

    with pytest.raises(KeyError):
        cfg.set_session_overrides({"no_such_setting": 1})
    with pytest.raises(ValidationError):
        cfg.set_session_overrides({"zoom_scale": "large"})
    assert cfg.get_session_overrides() == {}


def test_effective_settings_snapshot_includes_overrides_and_is_detached(make_config):
    cfg = make_config()
    cfg.set_session_overrides({"hard_mirror": 1})

    snapshot = cfg.effective_settings()
    cfg.clear_session_overrides()

    snapshot.teams["1"].fixed_team_use = not snapshot.teams["1"].fixed_team_use

    assert snapshot.hard_mirror == 1
    assert cfg.config.teams["1"].fixed_team_use != snapshot.teams["1"].fixed_team_use


def test_this_session_only_flag_is_forgotten_on_restart(config_sandbox: Path, make_config):
    cfg = make_config()
    cfg.set_temporary_flag("hard_mirror", True, permanent=False)
    cfg.set_temporary_flag("no_weekly_bonuses", True, permanent=True)
    cfg.flush()

    assert cfg.hard_mirror == 1
    assert cfg.no_weekly_bonuses == 2

    restarted = make_config()
    assert not restarted.hard_mirror
    assert restarted.no_weekly_bonuses == 2

    restarted.set_temporary_flag("no_weekly_bonuses", True, permanent=False)
    assert restarted.no_weekly_bonuses == 2

    restarted.set_temporary_flag("no_weekly_bonuses", False, permanent=False)
    restarted.flush()
    assert not make_config().no_weekly_bonuses


def test_flag_made_permanent_by_another_process_replaces_this_session_only_tick(config_sandbox: Path, make_config):
    main_desktop = make_config()
    twin = make_config()
    main_desktop.set_temporary_flag("hard_mirror", True, permanent=False)
    twin.set_temporary_flag("hard_mirror", True, permanent=True)
    twin.flush()

    main_desktop.reload_from_disk()

    assert main_desktop.hard_mirror == 2


def test_session_value_left_on_disk_by_older_versions_is_cleared(config_sandbox: Path, make_config):
    # 旧版本把“仅本次”的 1（True）写进了 config.yaml，下次启动时应视为关闭
    make_config().flush()
    text = (config_sandbox / "config.yaml").read_text(encoding="utf-8")
    text = re.sub(r"^hard_mirror: \w+", "hard_mirror: true", text, count=1, flags=re.MULTILINE)
    (config_sandbox / "config.yaml").write_text(text, encoding="utf-8")

    assert not make_config().hard_mirror


def test_auto_hard_mirror_period_lasts_three_runs_and_is_not_saved_as_permanent(config_sandbox: Path, make_config):
    cfg = make_config()
    cfg.start_hard_mirror_period(1_800_000_000.0)
    cfg.flush()
    assert cfg.hard_mirror == 1

    restarted = make_config()
    assert not restarted.hard_mirror
    assert restarted.hard_mirror_chance == 3
    assert restarted.last_auto_change == 1_800_000_000.0

    for _ in range(3):
        assert cfg.hard_mirror
        cfg.use_hard_mirror_chance()
    assert not cfg.hard_mirror
    assert cfg.hard_mirror_chance == 0


def test_auto_hard_mirror_period_ending_keeps_permanently_enabled_hard_mirror(config_sandbox: Path, make_config):
    cfg = make_config()
    cfg.set_temporary_flag("hard_mirror", True, permanent=True)
    cfg.start_hard_mirror_period(1_800_000_000.0)

    for _ in range(3):
        cfg.use_hard_mirror_chance()
    cfg.flush()

    assert cfg.hard_mirror == 2
    assert saved(config_sandbox)["hard_mirror"] == 2
    assert make_config().hard_mirror == 2


def test_running_out_of_chances_does_not_turn_off_manually_enabled_hard_mirror(config_sandbox: Path, make_config):
    cfg = make_config()
    cfg.set_temporary_flag("hard_mirror", True, permanent=False)

    cfg.use_hard_mirror_chance()

    assert cfg.hard_mirror == 1
    assert cfg.hard_mirror_chance == 0


def _settings_read_past_session_overrides(path: Path) -> list[str]:
    found = []
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        inner = getattr(node, "value", None)
        if (
            isinstance(node, ast.Attribute)
            and isinstance(inner, ast.Attribute)
            and inner.attr == "config"
            and isinstance(inner.value, ast.Name)
            and inner.value.id == "cfg"
            and node.attr != "teams"  # 队伍设置由界面直接读写持久化的字典
        ):
            found.append(f"{path.relative_to(REPO_ROOT).as_posix()}:{node.lineno} cfg.config.{node.attr}")
    return found


def test_tasks_and_ui_read_settings_through_session_overrides():
    sources = [
        path
        for folder in ("app", "module", "tasks")
        for path in sorted((REPO_ROOT / folder).rglob("*.py"))
        if not path.is_relative_to(REPO_ROOT / "module" / "config")
    ]

    assert [hit for path in sources for hit in _settings_read_past_session_overrides(path)] == []
