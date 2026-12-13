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
