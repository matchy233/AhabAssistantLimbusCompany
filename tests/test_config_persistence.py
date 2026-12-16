import atexit
import multiprocessing
import os
import sys
import time
from contextlib import chdir
from datetime import datetime, timedelta
from pathlib import Path

import pytest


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
        os.utime(path, (date.timestamp(),) * 2)

    cfg.backup_config()
    (backup,) = folder.glob(f"config_{today:%Y%m%d}_*.yaml")
    earlier = backup.rename(folder / "earlier.yaml")
    kept = {*old[:-1], earlier}
    assert set(folder.iterdir()) == kept
    cfg.backup_config()
    assert set(folder.iterdir()) == kept


def test_new_blank_team_survives_restart(make_config):
    cfg = make_config()
    new_team = len(cfg.config.teams) + 1

    assert cfg.add_team(new_team) is True
    cfg.set_team_enabled(new_team, True)
    cfg.flush()

    restarted = make_config()
    assert str(new_team) in restarted.config.teams
    assert new_team in restarted.team_queue()
    assert restarted.add_team(new_team) is False


def test_saved_team_setting_survives_restart(make_config):
    cfg = make_config()
    team = cfg.config.teams["1"].model_copy(deep=True)
    team.fixed_team_use = not team.fixed_team_use

    cfg.set_value("1", team, config_obj=cfg.config.teams)
    cfg.flush()

    assert make_config().config.teams["1"].fixed_team_use == team.fixed_team_use
