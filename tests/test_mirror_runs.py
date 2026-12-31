from module.config.mirror_runs import MirrorRunStore
from module.config.runtime_state import RuntimeStateStore


def test_restart_after_incomplete_log_line(tmp_path):
    path = tmp_path / "mirror_runs.jsonl"
    path.write_bytes(b'{"type":"run"')
    store = MirrorRunStore(path)
    store.record_run(team_id="a", team_name="A", hard=True, result="completed", elapsed=90, app_version="1")
    assert MirrorRunStore(path).team_stats("a").hard_count == 1


def test_recover_damaged_cursor(tmp_path):
    path = tmp_path / "runtime_state.yaml"
    path.write_text("announcement: [", encoding="utf-8")
    state = RuntimeStateStore(path)
    assert state.last_team_id is None
    assert list(tmp_path.glob("runtime_state.yaml.corrupt-*"))


def test_legacy_slot_twenty_and_partial_runs_after_restart(make_config):
    cfg = make_config()
    cfg.config_path.write_text(
        """config_version: 1
team20_setting: {}
team20_history:
  mirror_hard_count: 2
  total_mirror_time_hard: [100, 200]
""",
        encoding="utf-8",
    )
    cfg = make_config()
    team = cfg.teams["20"]
    for duration in [None, 300]:
        cfg.mirror_runs.record_run(
            team_id=team.id, team_name="A", hard=True, result="completed", elapsed=duration, app_version="1"
        )
    cfg.mirror_runs.record_run(
        team_id=team.id, team_name="A", hard=True, result="defeated", elapsed=20, app_version="1"
    )
    stats = make_config().mirror_runs.team_stats(team.id)
    assert stats.hard_count == 4
    assert stats.average_time_hard == stats.average_time_hard_last5 == 200


def test_migration_retries_after_state_replace_fails(make_config, tmp_path):
    import sys

    import pytest

    if sys.platform != "win32":
        pytest.skip("Windows 文件占用")
    cfg = make_config()
    old = """config_version: 1794153600
teams:
  '1':
    mirror_normal_count: 8
    total_mirror_time_normal: [300, 200, 300]
"""
    cfg.config_path.write_text(old, encoding="utf-8")
    state = tmp_path / "runtime_state.yaml"
    state.write_text("{}", encoding="utf-8")
    with state.open("rb"), pytest.raises(PermissionError):
        make_config()
    assert cfg.config_path.read_text(encoding="utf-8") == old
    cfg = make_config()
    team = cfg.teams["1"]
    assert len((tmp_path / "mirror_runs.jsonl").read_text(encoding="utf-8").splitlines()) == 1
    for elapsed in range(100, 110):
        cfg.mirror_runs.record_run(
            team_id=team.id, team_name="A", hard=False, result="completed", elapsed=elapsed, app_version="1"
        )
        if elapsed == 100:
            assert cfg.mirror_runs.team_stats(team.id).average_time_normal_last5 == 180
    stats = cfg.mirror_runs.team_stats(team.id)
    assert stats.normal_count == 18
    assert stats.average_time_normal_last5 == 107
    assert stats.average_time_normal_last10 == 104.5
    cfg.mirror_runs.delete_team_runs(team.id)
    cfg.config_path.write_text(old, encoding="utf-8")
    assert make_config().mirror_runs.team_stats(team.id).total_count == 0
