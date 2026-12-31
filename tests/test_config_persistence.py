import atexit
import multiprocessing
import os
import sys
import time
from contextlib import chdir
from datetime import datetime, timedelta
from pathlib import Path

import pytest


def test_unbound_theme_pack_weight_spinbox_uses_default(make_config):
    cfg = make_config()
    assert cfg.get_value(None) is None
    assert cfg.get_value(None, 0) == 0


def test_restart_reads_changes_flushed_from_another_directory(make_config):
    cfg = make_config()
    with chdir("assets"):
        cfg.set_value("game_path", "D:/Games/LimbusCompany.exe")
        cfg.flush()
        assert not Path("config.yaml").exists()
    assert make_config().get_value("game_path") == "D:/Games/LimbusCompany.exe"


def wait_until(condition):
    deadline = time.monotonic() + 5
    while not condition():
        assert time.monotonic() < deadline, "等待配置写盘超时"
        time.sleep(0.01)


def test_repeated_edits_delay_the_write_until_one_second_after_the_last_change(make_config):
    cfg = make_config()
    original = cfg.config_path.read_bytes()
    cfg.set_value("set_mirror_count", 7)
    time.sleep(0.25)
    last_edit = time.monotonic()
    cfg.set_value("set_mirror_count", 8)

    wait_until(lambda: cfg.config_path.read_bytes() != original)
    assert time.monotonic() - last_edit >= 1
    assert make_config().get_value("set_mirror_count") == 8


@pytest.mark.skipif(sys.platform != "win32", reason="Windows 打开的文件句柄会阻塞 os.replace")
def test_changes_during_replace_reach_disk_without_flush(make_config, caplog):
    cfg = make_config()
    with cfg.config_path.open("rb"):
        cfg.set_value("game_path", "D:/Games/LimbusCompany.exe")
        wait_until(lambda: any(Path.cwd().glob("*.tmp")))
        # 临时文件出现后还要写入并 fsync；多等一会儿，确保释放句柄前 os.replace 已经失败过。
        time.sleep(0.3)
        cfg.set_value("zoom_scale", 150)

    wait_until(lambda: "zoom_scale: 150" in cfg.config_path.read_text(encoding="utf-8"))
    assert "配置保存失败" not in caplog.text


@pytest.mark.skipif(sys.platform != "win32", reason="Windows 打开的文件句柄会阻塞 os.replace")
def test_failed_replace_preserves_the_previous_config(make_config):
    cfg = make_config()
    previous = cfg.config_path.read_bytes()
    assert cfg.unsaved_set_value("zoom_scale", 150)
    with cfg.config_path.open("rb"), pytest.raises(PermissionError):
        cfg.save(instant=True)
    assert cfg.config_path.read_bytes() == previous
    assert not any(cfg.config_path.parent.glob("*.tmp"))


@pytest.mark.skipif(sys.platform != "win32", reason="Windows 打开的文件句柄会阻塞 os.replace")
def test_flush_retries_a_failed_background_save(make_config, caplog):
    cfg = make_config()
    cfg.set_value("set_mirror_count", 7)
    cfg.flush()
    with cfg.config_path.open("rb"):
        cfg.set_value("set_mirror_count", 8)
        wait_until(lambda: "配置保存失败" in caplog.text)

    cfg.flush()
    assert make_config().get_value("set_mirror_count") == 8


def exit_during_save(writing):
    from module.config import cfg

    # atexit 逆序执行，在退出时先释放文件，再由 Config.flush 完成写盘。
    atexit.register(cfg.config_path.open("rb").close)
    cfg.set_value("set_mirror_count", 8)
    wait_until(lambda: any(Path.cwd().glob("*.tmp")))
    writing.set()


@pytest.mark.skipif(sys.platform != "win32", reason="Windows 打开的文件句柄会阻塞 os.replace")
def test_normal_exit_finishes_a_background_save(make_config):
    cfg = make_config()
    cfg.set_value("set_mirror_count", 7)
    cfg.flush()
    ctx = multiprocessing.get_context("spawn")
    writing = ctx.Event()
    child = ctx.Process(target=exit_during_save, args=(writing,))
    child.start()
    try:
        assert writing.wait(10)
        child.join(5)
    finally:
        if child.is_alive():
            child.kill()
            child.join()
    assert child.exitcode == 0
    assert make_config().get_value("set_mirror_count") == 8


def test_daily_backup_distinguishes_months_and_keeps_ten_files(make_config):
    cfg = make_config()
    folder = cfg.backup_path
    folder.mkdir()
    today = datetime.now()
    previous = today.replace(year=today.year - 1, month=3 if today.month == 1 else 1)
    old = []
    for days in range(10):
        date = previous - timedelta(days=days)
        path = folder / f"config_{date:%Y%m%d_%H%M%S}.yaml"
        old.append(path)
        path.write_bytes(b"zoom_scale: 100")
        timestamp = date.timestamp()
        os.utime(path, (timestamp, timestamp))

    cfg.backup_config()
    (backup,) = folder.glob(f"config_{today:%Y%m%d}_*.yaml")
    earlier = backup.rename(folder / "earlier.yaml")
    kept = {*old[:-1], earlier}
    assert set(folder.iterdir()) == kept
    cfg.backup_config()
    assert set(folder.iterdir()) == kept


def test_rotation_skips_ineligible_teams_and_survives_slot_compaction(make_config):
    cfg = make_config()
    cfg.config_path.write_text(
        """config_version: 1794153600
teams:
  '1': {id: null}
  '2': {id: same, fixed_team_use: true, fixed_team_use_select: 1}
  '3': {id: same}
teams_active_queue: [2, 3, 1, 2, 4]
""",
        encoding="utf-8",
    )
    cfg = make_config()
    assert cfg.enabled_team_numbers() == [2, 3, 1]
    before = cfg.config_path.stat().st_mtime_ns
    number, team = cfg.pick_next_team(hard=True)
    assert number == 3
    cfg.advance_team_cursor(team.id)
    cfg.flush()
    assert cfg.config_path.stat().st_mtime_ns == before
    cfg = make_config()
    assert cfg.team_display_order() == {1: 1, 2: 2, 3: 3}
    cfg.delete_team(1)
    cfg.flush()
    cfg = make_config()
    assert cfg.teams["2"].id == team.id
    assert cfg.pick_next_team(hard=False)[0] == 1


def test_replacing_enabled_team_keeps_selection_without_copying_history(make_config):
    from module.config import TeamSetting

    cfg = make_config()
    cfg.set_team_enabled(1, True)
    old = cfg.teams["1"]
    cfg.mirror_runs.record_run(
        team_id=old.id, team_name="A", hard=False, result="completed", elapsed=120, app_version="1"
    )
    new = TeamSetting()
    cfg.replace_team(1, new)
    cfg.flush()
    cfg = make_config()
    assert cfg.enabled_teams == [new.id]
    assert cfg.mirror_runs.team_stats(old.id).total_count == 0


def test_weekly_chances_reset_at_seoul_five_and_stop_at_zero(make_config):
    from concurrent.futures import ThreadPoolExecutor
    from zoneinfo import ZoneInfo

    cfg = make_config()
    reset = datetime(2026, 12, 17, 5, tzinfo=ZoneInfo("Asia/Seoul"))
    before = reset - timedelta(seconds=1)
    assert cfg.set_hard_mirror_chances(0, now=before)
    assert cfg.remaining_hard_mirror_chances(before) == 0
    assert cfg.remaining_hard_mirror_chances(reset) == 3
    with ThreadPoolExecutor(max_workers=4) as workers:
        remaining = list(workers.map(cfg.consume_hard_mirror_chance, [reset] * 4))
    assert sorted(remaining) == [0, 0, 1, 2]
    assert make_config().remaining_hard_mirror_chances(reset) == 0


def test_manual_remaining_and_announcement_survive_without_settings_writes(make_config):
    cfg = make_config()
    cfg.set_value("auto_hard_mirror", True)
    cfg.flush()
    before = cfg.config_path.stat().st_mtime_ns
    assert cfg.set_value("hard_mirror_chance", 3)
    assert cfg.remaining_hard_mirror_chances() == 3
    assert cfg.set_value("hard_mirror_chance", 1)
    assert cfg.should_run_hard_mirror()
    assert cfg.consume_hard_mirror_chance() == 0
    assert not cfg.should_run_hard_mirror()
    assert cfg.set_value("announcement", 1800000000.0)
    cfg.flush()
    assert cfg.config_path.stat().st_mtime_ns == before
    cfg = make_config()
    assert cfg.announcement == 1800000000.0
    assert cfg.get_value("hard_mirror_chance") == 0
    cfg.set_value("hard_mirror", True)
    assert cfg.should_run_hard_mirror()
    cfg.flush()


def test_old_settings_restore_only_valid_progress(make_config, tmp_path):
    cfg = make_config()
    cfg.backup_config()
    old = f"""config_version: 1794153600
announcement: 1800000000
last_auto_change: {time.time()}
hard_mirror_chance: 1
teams:
  '1': {{mirror_normal_count: 4, total_mirror_time_normal: [100,100,100]}}
teams_order: [1]
"""
    cfg.config_path.write_text(old + "zoom_scale: invalid", encoding="utf-8")
    cfg = make_config()
    assert not (tmp_path / "mirror_runs.jsonl").exists()
    assert not (tmp_path / "runtime_state.yaml").exists()
    cfg.config_path.write_text(old, encoding="utf-8")
    cfg.just_load_config()
    assert cfg.enabled_team_numbers() == [1]
    assert cfg.announcement == 1800000000
    assert cfg.remaining_hard_mirror_chances() == 1
    assert cfg.mirror_runs.team_stats(cfg.teams["1"].id).normal_count == 4
    assert "announcement" not in cfg.config_path.read_text(encoding="utf-8")


@pytest.mark.skipif(sys.platform != "win32", reason="Windows 文件占用阻止替换")
def test_busy_runtime_files_retry_on_flush(make_config, tmp_path):
    cfg = make_config()
    team = cfg.teams["1"]
    cfg.set_hard_mirror_chances(2)
    cfg.mirror_runs.record_run(
        team_id=team.id, team_name="A", hard=True, result="completed", elapsed=120, app_version="1"
    )
    with (tmp_path / "runtime_state.yaml").open("rb"), (tmp_path / "mirror_runs.jsonl").open("rb"):
        assert cfg.consume_hard_mirror_chance() == 1
        cfg.mirror_runs.delete_team_runs(team.id)
    cfg.flush()
    cfg = make_config()
    assert cfg.remaining_hard_mirror_chances() == 1
    assert cfg.mirror_runs.team_stats(team.id).total_count == 0


def test_midweek_upgrade_returns_to_normal_after_remaining_hard_runs(make_config):
    cfg = make_config()
    cfg.config_path.write_text(
        f"""config_version: 1794153600
auto_hard_mirror: true
hard_mirror: true
last_auto_change: {time.time()}
hard_mirror_chance: 2
""",
        encoding="utf-8",
    )

    cfg = make_config()
    assert cfg.should_run_hard_mirror()
    assert cfg.consume_hard_mirror_chance() == 1
    assert cfg.should_run_hard_mirror()
    assert cfg.consume_hard_mirror_chance() == 0
    assert not cfg.should_run_hard_mirror()
    saved = cfg.yaml.load(cfg.config_path.read_text(encoding="utf-8"))
    assert saved["hard_mirror"] is False
    assert not make_config().should_run_hard_mirror()


def test_blank_team_survives_restart_without_opening_the_editor(make_config):
    cfg = make_config()
    assert cfg.add_team(2)
    team_id = cfg.teams["2"].id
    assert team_id != cfg.teams["1"].id
    cfg.flush()
    reopened = make_config()
    assert reopened.teams["2"].id == team_id
    assert not reopened.is_team_enabled(2)
    assert not reopened.add_team(2)
    assert reopened.teams["2"].id == team_id
