"""旧版 config.yaml 升级：运行时字段迁到 runtime_state.yaml，用户设置原样保留。"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from ruamel.yaml import YAML

yaml = YAML()


def write_old_config(sandbox: Path, **overrides) -> None:
    """以当前 example.yaml 为底，加上旧版本保存在 config.yaml 里的运行时字段。"""
    data = yaml.load((sandbox / "assets/config/config.example.yaml").read_text(encoding="utf-8"))
    data["game_path"] = "D:/Games/LimbusCompany.exe"
    data["announcement"] = 1790000000.0
    data["last_auto_change"] = 1790000001.0
    data["hard_mirror_chance"] = 2
    data["teams"]["2"] = dict(data["teams"]["1"])
    data["teams"]["3"] = dict(data["teams"]["1"])
    data["teams"]["2"].update(
        total_mirror_time_hard=[1500.0, 1400.0, 1450.0], mirror_hard_count=7, mirror_normal_count=1
    )
    data["teams_active_queue"] = [3, 2]
    data["teams_be_select"] = [False, True, True]
    data["teams_order"] = [0, 2, 1]
    data["teams_be_select_num"] = 2
    data.update(overrides)
    with open(sandbox / "config.yaml", "w", encoding="utf-8") as file:
        yaml.dump(data, file)


def load_yaml(path: Path) -> dict[str, Any]:
    return yaml.load(path.read_text(encoding="utf-8"))


def test_runtime_fields_move_to_state_file_without_loss(tmp_path: Path, make_config):
    write_old_config(tmp_path)

    cfg = make_config()

    state = load_yaml(tmp_path / "runtime_state.yaml")
    assert state["announcement"] == 1790000000.0
    assert state["last_auto_change"] == 1790000001.0
    assert state["hard_mirror_chance"] == 2
    assert state["teams_active_queue"] == [3, 2]
    assert state["team_stats"]["2"]["mirror_hard_count"] == 7
    assert state["team_stats"]["2"]["total_mirror_time_hard"] == [1500.0, 1400.0, 1450.0]

    saved = load_yaml(tmp_path / "config.yaml")
    for key in ("announcement", "last_auto_change", "hard_mirror_chance", "teams_active_queue", "teams_be_select"):
        assert key not in saved
    assert "mirror_hard_count" not in saved["teams"]["2"]
    assert saved["game_path"] == "D:/Games/LimbusCompany.exe"
    # example.yaml 的注释仍在
    assert "# 配置文件版本号" in (tmp_path / "config.yaml").read_text(encoding="utf-8")

    # 旧调用方式照常可用
    assert cfg.hard_mirror_chance == 2
    assert cfg.get_value("teams_active_queue") == [3, 2]
    assert cfg.teams_be_select == [False, True, True]
    assert cfg.teams_order == [0, 2, 1]
    assert cfg.teams_be_select_num == 2
    assert cfg.state.team_stats(2).mirror_normal_count == 1


def test_queue_is_rebuilt_from_flags_of_older_versions(tmp_path: Path, make_config):
    write_old_config(tmp_path, teams_active_queue=None, teams_order=[0, 2, 1], teams_be_select=[False, True, True])

    cfg = make_config()

    assert cfg.get_value("teams_active_queue") == [3, 2]


def test_queue_from_flags_shorter_than_team_list(tmp_path: Path, make_config):
    # 旧配置里队伍数可能多于开关列表的长度，多出的队伍视为未启用
    write_old_config(tmp_path, teams_active_queue=None, teams_order=[0, 1], teams_be_select=[False, True])

    assert make_config().get_value("teams_active_queue") == [2]


def test_invalid_config_migrates_only_the_recovered_backup(tmp_path: Path, make_config):
    write_old_config(tmp_path, hard_mirror_chance=2, teams_active_queue=[2, 3])
    backup = tmp_path / "config_backup"
    backup.mkdir()
    (tmp_path / "config.yaml").rename(backup / "config.yaml")
    write_old_config(tmp_path, game_path=None, hard_mirror_chance=1, teams_active_queue=[3])

    cfg = make_config()

    assert cfg.game_path == "D:/Games/LimbusCompany.exe"
    assert cfg.hard_mirror_chance == 2
    state = load_yaml(tmp_path / "runtime_state.yaml")
    assert state["hard_mirror_chance"] == 2
    assert state["teams_active_queue"] == [2, 3]
    assert "hard_mirror_chance" not in load_yaml(tmp_path / "config.yaml")


def test_existing_state_file_wins_over_leftover_fields(tmp_path: Path, make_config):
    # 上次迁移写完状态文件、还没写回 config.yaml 就崩溃：config.yaml 里留着旧值
    write_old_config(tmp_path)
    (tmp_path / "runtime_state.yaml").write_text("hard_mirror_chance: 1\n", encoding="utf-8")

    cfg = make_config()

    assert cfg.hard_mirror_chance == 1
    assert "hard_mirror_chance" not in load_yaml(tmp_path / "config.yaml")


def test_queue_operations_and_stats_survive_restart(tmp_path: Path, make_config):
    write_old_config(tmp_path)
    cfg = make_config()

    cfg.rotate_team_queue()
    cfg.set_team_enabled(1, True)
    cfg.state.record_mirror_run(3, 900.0, hard=False)
    cfg.set_value("hard_mirror_chance", 1)

    restarted = make_config()
    assert restarted.get_value("teams_active_queue") == [2, 3, 1]
    assert restarted.state.team_stats(3).mirror_normal_count == 1
    assert restarted.hard_mirror_chance == 1


def test_compacting_team_numbers_moves_queue_and_stats(tmp_path: Path, make_config):
    write_old_config(tmp_path)
    cfg = make_config()

    # 删除 1 号队伍后，界面把 2、3 号压缩为 1、2 号
    cfg.remove_team_from_queue(1)
    teams = cfg.config.teams
    cfg.config.teams = {"1": teams["2"], "2": teams["3"]}
    cfg.reindex_team_queue({2: 1, 3: 2})

    assert cfg.get_value("teams_active_queue") == [2, 1]
    assert cfg.state.team_stats(1).mirror_hard_count == 7
    assert cfg.state.team_stats(2).mirror_hard_count == 0


def test_derived_queue_fields_are_read_only(tmp_path: Path, make_config):
    write_old_config(tmp_path)
    cfg = make_config()

    assert cfg.set_value("teams_be_select", [True, True, True]) is False
    assert cfg.teams_be_select == [False, True, True]


def test_per_run_history_from_very_old_versions_becomes_averaged_team_stats(tmp_path: Path, make_config):
    data = yaml.load((tmp_path / "assets/config/config.example.yaml").read_text(encoding="utf-8"))
    team_setting = dict(data.pop("teams")["1"])
    data["config_version"] = 1768403021
    data["team2_setting"] = team_setting
    data["team2_history"] = {
        "total_mirror_time_hard": [100.0, 200.0, 300.0, 400.0, 500.0, 600.0],
        "mirror_hard_count": 6,
        "total_mirror_time_normal": [],
        "mirror_normal_count": 0,
    }
    with open(tmp_path / "config.yaml", "w", encoding="utf-8") as file:
        yaml.dump(data, file)

    stats = make_config().state.team_stats(2)

    assert stats.total_mirror_time_hard == [350.0, 400.0, 350.0]
    assert stats.mirror_hard_count == 6


def test_disabled_team_leaves_the_queue_after_restart(tmp_path: Path, make_config):
    write_old_config(tmp_path)
    cfg = make_config()

    cfg.set_team_enabled(3, False)

    assert make_config().get_value("teams_active_queue") == [2]
