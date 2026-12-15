"""配置与运行时状态落盘的回归测试：原子写盘、跨进程合并与旧配置迁移。"""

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


def test_stale_process_save_keeps_settings_changed_by_another_process(make_config) -> None:
    # 两个实例各有一份内存配置，等同主桌面与桌面分身两个进程共用一个 config.yaml
    main_desktop = make_config()
    twin = make_config()

    main_desktop.set_value("game_path", "D:/Games/LimbusCompany.exe")
    main_desktop.flush()
    twin.set_value("zoom_scale", 150)
    twin.flush()

    on_disk = make_config()
    assert on_disk.get_value("game_path") == "D:/Games/LimbusCompany.exe"
    assert on_disk.get_value("zoom_scale") == 150
    # 分身写盘时顺带采纳了主桌面的新值，之后再写也不会把它改回去
    assert twin.get_value("game_path") == "D:/Games/LimbusCompany.exe"


def test_startup_save_keeps_setting_another_process_saved_while_loading(make_config, monkeypatch) -> None:
    from module.config.config import Config

    main_desktop = make_config()
    backup_then_main_desktop_saves = Config.backup_config

    # 分身启动时在读盘之后、首次写盘之前，主桌面保存了一项设置
    def main_desktop_saves_meanwhile(self) -> None:
        monkeypatch.setattr(Config, "backup_config", backup_then_main_desktop_saves)
        backup_then_main_desktop_saves(self)
        main_desktop.set_value("game_path", "D:/Games/LimbusCompany.exe")
        main_desktop.flush()

    monkeypatch.setattr(Config, "backup_config", main_desktop_saves_meanwhile)
    twin = make_config()

    assert twin.get_value("game_path") == "D:/Games/LimbusCompany.exe"
    assert make_config().get_value("game_path") == "D:/Games/LimbusCompany.exe"


def test_reload_from_disk_keeps_unsaved_local_changes(make_config) -> None:
    main_desktop = make_config()
    twin = make_config()
    twin.unsaved_set_value("zoom_scale", 125)

    main_desktop.set_value("game_path", "E:/Limbus/LimbusCompany.exe")
    main_desktop.flush()
    twin.reload_from_disk()

    assert twin.get_value("game_path") == "E:/Limbus/LimbusCompany.exe"
    assert twin.get_value("zoom_scale") == 125
    # 只采纳不写盘：本进程未保存的改动不能因为重新读取就落盘
    assert make_config().get_value("zoom_scale") != 125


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
