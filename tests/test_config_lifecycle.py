"""Real-process regression tests for config initialization lifecycle."""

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

REPO_ROOT = Path(__file__).resolve().parents[1]
ASSETS_CONFIG = REPO_ROOT / "assets" / "config"


def _prepare_workdir(workdir: Path) -> Path:
    shutil.copytree(ASSETS_CONFIG, workdir / "assets" / "config")
    return workdir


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
        init_config()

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

    init_config()
    return {
        "writers_after_fail": writers_after_fail,
        "zoom_scale": cfg.zoom_scale,
        "writers_after_retry": _writer_thread_count(),
        "theme_initialized": bool(theme_list.get_value("theme_pack_list")),
    }


def _worker_repeated_init(workdir: str, other_dir: str) -> dict[str, str | int | bool]:
    os.chdir(workdir)
    from module.config import cfg, init_config, theme_list

    init_config()
    cfg.set_value("zoom_scale", 125)
    init_config()

    for load in (cfg.load, theme_list.load):
        with pytest.raises(RuntimeError):
            load()

    os.chdir(other_dir)
    cfg.flush()
    return {
        "mem_zoom_scale": cfg.zoom_scale,
        "writer_count": _writer_thread_count(),
        "config_path_is_abs": cfg.config_path.is_absolute(),
        "theme_path_is_abs": Path(theme_list.theme_pack_list_path).is_absolute(),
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


def test_repeated_init_preserves_pending_edits(tmp_path: Path) -> None:
    """重复初始化保留未落盘修改并锁定绝对路径，直接再次 load() 抛 RuntimeError。"""
    _prepare_workdir(tmp_path)
    other_dir = tmp_path / "other_cwd"
    other_dir.mkdir()

    result = _run_in_process(_worker_repeated_init, str(tmp_path), str(other_dir))

    assert result == {
        "mem_zoom_scale": 125,
        "writer_count": 1,
        "config_path_is_abs": True,
        "theme_path_is_abs": True,
    }
    saved = YAML().load((tmp_path / "config.yaml").read_text(encoding="utf-8"))
    assert saved["zoom_scale"] == 125
    assert list(other_dir.iterdir()) == []
