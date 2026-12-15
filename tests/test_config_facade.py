from ruamel.yaml import YAML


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
