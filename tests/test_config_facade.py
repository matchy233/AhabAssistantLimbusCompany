import ast
import re
from pathlib import Path

import pytest
from pydantic import ValidationError
from ruamel.yaml import YAML

REPO_ROOT = Path(__file__).resolve().parents[1]


def saved(cfg) -> dict:
    return YAML().load(cfg.config_path)


def test_rejected_settings_leave_config_intact_and_secrets_out_of_logs(make_config, caplog):
    cfg = make_config()
    assert cfg.set_value("zoom_scale", "150")
    assert cfg.get_value("zoom_scale") == 150

    caplog.clear()
    with caplog.at_level("DEBUG", logger="AALC"):
        assert cfg.set_value("zoom_scale", "secret-token") is False
        assert cfg.set_value("no_such_setting", 1) is False
        assert cfg.set_value("mirrorchyan_cdk", "secret-cdk")
    cfg.flush()

    saved = YAML().load(cfg.config_path)
    assert cfg.get_value("zoom_scale") == saved["zoom_scale"] == 150
    assert "no_such_setting" not in saved
    assert "zoom_scale" in caplog.text
    assert "mirrorchyan_cdk" in caplog.text
    assert "secret-" not in caplog.text


def test_session_overrides_apply_on_read_and_never_reach_disk(make_config):
    cfg = make_config()

    cfg.set_session_overrides({"hard_mirror": 1, "after_completion_actions": ["exit_game"]})
    # 之后任何一次正常保存都不能把覆盖值带进 config.yaml
    cfg.set_value("zoom_scale", 125)
    cfg.flush()

    assert cfg.hard_mirror == 1
    assert cfg.get_value("after_completion_actions") == ["exit_game"]
    assert not saved(cfg)["hard_mirror"]
    assert saved(cfg)["after_completion_actions"] == []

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


def test_this_session_only_flag_is_forgotten_on_restart(make_config):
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
    assert not restarted.no_weekly_bonuses
    restarted.flush()
    assert saved(restarted)["no_weekly_bonuses"] is False
    assert not make_config().no_weekly_bonuses


def test_this_session_only_hard_mirror_runs_hard_until_restart(make_config):
    cfg = make_config()
    cfg.set_value("auto_hard_mirror", False)
    assert not cfg.should_run_hard_mirror()

    cfg.set_temporary_flag("hard_mirror", True, permanent=False)
    cfg.flush()

    assert cfg.should_run_hard_mirror()
    assert not make_config().should_run_hard_mirror()


def test_session_value_left_on_disk_by_older_versions_is_cleared(make_config):
    # 旧版本把“仅本次”的 1（True）写进了 config.yaml，下次启动时应视为关闭
    cfg = make_config()
    cfg.flush()
    text = cfg.config_path.read_text(encoding="utf-8")
    text = re.sub(r"^hard_mirror: \w+", "hard_mirror: true", text, count=1, flags=re.MULTILINE)
    cfg.config_path.write_text(text, encoding="utf-8")

    assert not make_config().hard_mirror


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
