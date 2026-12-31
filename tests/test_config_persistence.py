"""配置落盘的回归测试：原子写盘、跨进程文件锁、写盘线程、备份与路径。"""

from __future__ import annotations

import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from module.config.file_io import atomic_write_text, file_lock


def test_failed_write_keeps_previous_file_intact(tmp_path: Path) -> None:
    target = tmp_path / "config.yaml"
    target.write_text("game_path: old\n", encoding="utf-8")

    # 孤立代理字符无法编码为 UTF-8，模拟写到一半出错（磁盘满、进程被结束等）
    with pytest.raises(UnicodeEncodeError):
        atomic_write_text(target, "game_path: \ud800\n")

    assert target.read_text(encoding="utf-8") == "game_path: old\n"
    assert [p.name for p in tmp_path.iterdir()] == ["config.yaml"]


def test_restart_reads_back_saved_settings(make_config) -> None:
    cfg = make_config()
    cfg.set_value("game_path", "D:/Games/LimbusCompany.exe")
    cfg.flush()

    # 第二次启动时 config.yaml 已存在：加载后写回不能因文件仍被打开而失败（Windows）
    restarted = make_config()

    assert restarted.get_value("game_path") == "D:/Games/LimbusCompany.exe"


def test_new_blank_team_survives_restart(make_config) -> None:
    cfg = make_config()
    new_team = len(cfg.config.teams) + 1

    assert cfg.add_team(new_team) is True
    cfg.set_team_enabled(new_team, True)
    cfg.flush()

    restarted = make_config()
    assert str(new_team) in restarted.config.teams
    assert new_team in restarted.team_queue()
    assert restarted.add_team(new_team) is False


def test_pending_save_lands_in_the_original_directory(
    config_sandbox: Path, make_config, tmp_path_factory, monkeypatch
) -> None:
    cfg = make_config()
    cfg.set_value("game_path", "D:/Games/LimbusCompany.exe")

    # 延迟写盘与退出时的 flush 可能发生在工作目录已经切换之后
    elsewhere = tmp_path_factory.mktemp("elsewhere")
    monkeypatch.chdir(elsewhere)
    cfg.flush()

    assert not (elsewhere / "config.yaml").exists()
    assert "LimbusCompany.exe" in (config_sandbox / "config.yaml").read_text(encoding="utf-8")


def test_save_requested_during_a_write_still_reaches_disk(config_sandbox: Path, make_config, monkeypatch) -> None:
    from module.config.config import Config

    cfg = make_config()
    cfg._save_interval = 0.05
    first_write_done = threading.Event()
    release = threading.Event()
    real_save = Config._save_config
    calls = []

    def slow_first_save(self) -> None:
        real_save(self)
        calls.append(1)
        if len(calls) == 1:
            first_write_done.set()
            release.wait(5)

    monkeypatch.setattr(Config, "_save_config", slow_first_save)
    cfg.set_value("game_path", "D:/Games/LimbusCompany.exe")
    assert first_write_done.wait(5)
    # 后台写盘线程仍在第一次写盘里时，用户又改了一项
    cfg.set_value("zoom_scale", 150)
    time.sleep(0.3)
    release.set()

    deadline = time.monotonic() + 5
    while time.monotonic() < deadline and "zoom_scale: 150" not in (config_sandbox / "config.yaml").read_text(
        encoding="utf-8"
    ):
        time.sleep(0.05)
    assert "zoom_scale: 150" in (config_sandbox / "config.yaml").read_text(encoding="utf-8")


def test_second_process_waits_for_the_config_lock(tmp_path: Path) -> None:
    repo_root = Path(__file__).resolve().parents[1]
    holder = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "import importlib.util, sys\n"
            "spec = importlib.util.spec_from_file_location('file_io', sys.argv[2])\n"
            "file_io = importlib.util.module_from_spec(spec)\n"
            "spec.loader.exec_module(file_io)\n"
            "with file_io.file_lock(sys.argv[1]):\n"
            "    print('locked', flush=True)\n"
            "    sys.stdin.readline()\n",
            str(tmp_path / "config.yaml"),
            str(repo_root / "module" / "config" / "file_io.py"),
        ],
        # 不 import module.config 包：它在导入时会在当前目录创建真实的 config.yaml
        cwd=tmp_path,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert holder.stdout.readline().strip() == "locked"

        started = time.monotonic()
        with pytest.raises(TimeoutError):
            with file_lock(tmp_path / "config.yaml", timeout=0.3):
                pass
        assert time.monotonic() - started >= 0.3

        holder.stdin.write("\n")
        holder.stdin.flush()
        holder.wait(10)
        with file_lock(tmp_path / "config.yaml", timeout=5):
            pass
    finally:
        holder.kill()


def test_daily_backup_keeps_only_the_ten_newest(config_sandbox: Path, make_config) -> None:
    cfg = make_config()
    backups = config_sandbox / "config_backup"
    backups.mkdir(exist_ok=True)
    day = 24 * 3600
    for index in range(12):
        path = backups / f"config_old_{index:02d}.yaml"
        path.write_text("zoom_scale: 100\n", encoding="utf-8")
        os.utime(path, (time.time() - (20 - index) * day,) * 2)

    cfg.backup_config()
    cfg.backup_config()  # 同一天只备份一次

    kept = sorted(p.name for p in backups.iterdir())
    assert len(kept) == 10
    assert "config_old_00.yaml" not in kept and "config_old_11.yaml" in kept
    assert sum(not name.startswith("config_old_") for name in kept) == 1


def test_rejected_value_is_not_written_to_the_log(make_config, caplog) -> None:
    cfg = make_config()

    with caplog.at_level("DEBUG", logger="AALC"):
        assert cfg.set_value("zoom_scale", "super-secret-token") is False
        cfg.set_value("mirrorchyan_cdk", "super-secret-cdk")

    assert "zoom_scale" in caplog.text
    assert "super-secret" not in caplog.text


def test_saved_team_setting_survives_restart(config_sandbox: Path, make_config):
    cfg = make_config()
    team = cfg.config.teams["1"].model_copy(deep=True)
    team.fixed_team_use = not team.fixed_team_use

    cfg.set_value("1", team, config_obj=cfg.config.teams)
    cfg.flush()

    assert make_config().config.teams["1"].fixed_team_use == team.fixed_team_use
