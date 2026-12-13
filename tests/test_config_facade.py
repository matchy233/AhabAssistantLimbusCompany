"""cfg 门面的写入校验与会话覆盖。"""

from __future__ import annotations

from pathlib import Path

from ruamel.yaml import YAML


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
