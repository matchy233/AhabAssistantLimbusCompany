"""Real-process regression tests for config initialization lifecycle and read-only persistence."""

from __future__ import annotations

import multiprocessing
import os
import shutil
import threading
from collections.abc import Callable
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

import pytest
from ruamel.yaml import YAML

from module.config import Config

REPO_ROOT = Path(__file__).resolve().parents[1]
ASSETS_CONFIG = REPO_ROOT / "assets" / "config"


def _prepare_workdir(workdir: Path) -> Path:
    shutil.copytree(ASSETS_CONFIG, workdir / "assets" / "config")
    return workdir


def _snapshot_tree(root: Path) -> dict[str, bytes]:
    return {path.relative_to(root).as_posix(): path.read_bytes() for path in sorted(root.rglob("*")) if path.is_file()}


def _writer_thread_count() -> int:
    return sum(1 for thread in threading.enumerate() if thread.name == "ConfigWriter")


def _run_in_process(worker: Callable[..., dict[str, str | int | bool]], *args: str) -> dict[str, str | int | bool]:
    # 不用 Pool：worker 里 pytest.raises 失败抛的是 BaseException，Pool 收不到结果会一直等
    with ProcessPoolExecutor(1, mp_context=multiprocessing.get_context("spawn")) as executor:
        return executor.submit(worker, *args).result()


def _worker_failed_init_then_retry(workdir: str) -> dict[str, str | int | bool]:
    os.chdir(workdir)
    from module.config import cfg, init_config, theme_list

    with pytest.raises(TypeError):
        init_config(writable=True)

    with pytest.raises(RuntimeError):
        _ = cfg.zoom_scale
    with pytest.raises(RuntimeError):
        _ = cfg.config
    with pytest.raises(RuntimeError):
        theme_list.get_value("preferred_thresholds")

    writers_after_fail = _writer_thread_count()

    yaml = YAML()
    valid = yaml.load(Path("assets/config/config.example.yaml").read_text(encoding="utf-8"))
    valid["zoom_scale"] = 150
    with Path("config.yaml").open("w", encoding="utf-8") as file:
        yaml.dump(valid, file)

    init_config(writable=True)
    return {
        "writers_after_fail": writers_after_fail,
        "zoom_scale": cfg.zoom_scale,
        "writers_after_retry": _writer_thread_count(),
        "theme_initialized": bool(theme_list.get_value("theme_pack_list")),
    }


def _worker_repeated_init_and_mode_switch(workdir: str, other_dir: str) -> dict[str, str | int | bool]:
    os.chdir(workdir)
    from module.config import cfg, init_config, theme_list

    init_config(writable=True)
    cfg.set_value("zoom_scale", 125)
    init_config(writable=True)

    with pytest.raises(RuntimeError):
        init_config(writable=False)
    for load in (cfg.load, theme_list.load):
        with pytest.raises(RuntimeError):
            load(writable=True)

    os.chdir(other_dir)
    cfg.flush()
    return {
        "mem_zoom_scale": cfg.zoom_scale,
        "writer_count": _writer_thread_count(),
        "config_path_is_abs": cfg.config_path.is_absolute(),
        "theme_path_is_abs": Path(theme_list.theme_pack_list_path).is_absolute(),
    }


def _worker_readonly_operations(workdir: str, import_file: str, export_file: str) -> dict[str, str | int | bool]:
    os.chdir(workdir)
    from module.config import TeamSetting, cfg, init_config, theme_list
    from module.config.team_import_export import apply_team_settings, export_team_settings
    from module.config.theme_pack_import_export import import_theme_pack_weight

    init_config(writable=False)

    migrated_input_type = cfg.win_input_type
    global_has_und = "und" in theme_list.get_value("theme_pack_list", {})
    team_has_und = "und" in theme_list.get_effective_theme_pack_list(False, None, 1, True)

    cfg.set_value("zoom_scale", 125)
    cfg.save(instant=True)
    cfg.flush()
    cfg.backup_config()
    theme_list.create_team_weight_config(2)
    theme_list.delete_team_weight_config(1)

    with pytest.raises(RuntimeError):
        init_config(writable=True)
    with pytest.raises(PermissionError):
        apply_team_settings(1, TeamSetting(remark_name="ro"), {"preferred_thresholds": 9})

    return {
        "migrated_input_type": migrated_input_type,
        "migrated_win_position": cfg.set_win_position,
        "global_has_und": global_has_und,
        "team_has_und": team_has_und,
        "mem_zoom_scale": cfg.zoom_scale,
        "import_ok": import_theme_pack_weight(import_file, 1),
        "export_ok": export_team_settings(1, export_file),
        "writer_count": _writer_thread_count(),
    }


def test_failed_init_leaves_no_partial_state_and_allows_retry(tmp_path: Path) -> None:
    """配置校验失败时不得暴露默认模型或遗留写盘线程，修复配置后可重试成功。"""
    _prepare_workdir(tmp_path)
    (tmp_path / "config.yaml").write_text('config_version: "invalid"\nzoom_scale: 125\n', encoding="utf-8")

    result = _run_in_process(_worker_failed_init_then_retry, str(tmp_path))

    assert result == {
        "writers_after_fail": 0,
        "zoom_scale": 150,
        "writers_after_retry": 1,
        "theme_initialized": True,
    }


def test_repeated_init_preserves_pending_edits_and_rejects_mode_switch(tmp_path: Path) -> None:
    """同模式重复初始化保留未落盘修改并锁定绝对路径，切换写入模式或直接再次 load() 抛 RuntimeError。"""
    _prepare_workdir(tmp_path)
    other_dir = tmp_path / "other_cwd"
    other_dir.mkdir()

    result = _run_in_process(_worker_repeated_init_and_mode_switch, str(tmp_path), str(other_dir))

    assert result == {
        "mem_zoom_scale": 125,
        "writer_count": 1,
        "config_path_is_abs": True,
        "theme_path_is_abs": True,
    }
    saved = YAML().load((tmp_path / "config.yaml").read_text(encoding="utf-8"))
    assert saved["zoom_scale"] == 125
    assert list(other_dir.iterdir()) == []


def test_readonly_config_and_imports_never_write_disk(tmp_path: Path) -> None:
    """只读模式下的旧版本迁移、备份恢复、主题包合并、修改/保存与导入均不改写磁盘。"""
    workdir = _prepare_workdir(tmp_path / "install")
    external = tmp_path / "external"
    external.mkdir()
    yaml = YAML()

    old_cfg = yaml.load((ASSETS_CONFIG / "config.example.yaml").read_text(encoding="utf-8"))
    old_cfg["config_version"] = 1768403022
    old_cfg["set_win_position"] = True
    old_cfg["background_click"] = False
    old_cfg["team1_setting"] = {}
    with (workdir / "config.yaml").open("w", encoding="utf-8") as file:
        yaml.dump(old_cfg, file)
    (workdir / "config.yaml.bak").write_text("legacy backup", encoding="utf-8")

    theme_data = yaml.load((ASSETS_CONFIG / "theme_pack_list.example.yaml").read_text(encoding="utf-8"))
    theme_data["theme_pack_list"]["und"] = 0
    with (workdir / "theme_pack_list.yaml").open("w", encoding="utf-8") as file:
        yaml.dump(theme_data, file)
    weight_dir = workdir / "theme_pack_weight"
    weight_dir.mkdir()
    with (weight_dir / "theme_pack_weight_team_1.yaml").open("w", encoding="utf-8") as file:
        yaml.dump(theme_data, file)

    import_file = external / "import_weight.yaml"
    with import_file.open("w", encoding="utf-8") as file:
        yaml.dump({"preferred_thresholds": 9}, file)
    export_file = external / "exported_team.yaml"

    before = _snapshot_tree(workdir)
    result = _run_in_process(_worker_readonly_operations, str(workdir), str(import_file), str(export_file))

    assert result == {
        "migrated_input_type": "foreground",
        "migrated_win_position": "free",
        "global_has_und": False,
        "team_has_und": False,
        "mem_zoom_scale": 125,
        "import_ok": False,
        "export_ok": True,
        "writer_count": 0,
    }
    assert export_file.is_file()
    assert _snapshot_tree(workdir) == before

    # 空配置 + 备份恢复：只读 Config 实例仅在内存恢复，不写盘
    rec_dir = _prepare_workdir(tmp_path / "recovery")
    (rec_dir / "config.yaml").write_text("", encoding="utf-8")
    backup_dir = rec_dir / "config_backup"
    backup_dir.mkdir()
    backup_cfg = yaml.load((ASSETS_CONFIG / "config.example.yaml").read_text(encoding="utf-8"))
    backup_cfg["zoom_scale"] = 175
    with (backup_dir / "config_20261218_120000.yaml").open("w", encoding="utf-8") as file:
        yaml.dump(backup_cfg, file)

    rec_before = _snapshot_tree(rec_dir)
    recovered = Config(
        rec_dir / "assets" / "config" / "version.txt",
        rec_dir / "assets" / "config" / "config.example.yaml",
        rec_dir / "config.yaml",
        backup_path=str(backup_dir),
    )
    recovered.load(writable=False)
    assert recovered.zoom_scale == 175
    assert _snapshot_tree(rec_dir) == rec_before
