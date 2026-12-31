import os
import shutil
import tempfile
from pathlib import Path

import pytest


def pytest_configure(config: pytest.Config) -> None:
    # 全局 cfg 与 main.py 一样显式加载，但放在临时目录里，测试读写不碰仓库的 ./config.yaml。
    sandbox = tempfile.TemporaryDirectory(prefix="aalc-tests-", ignore_cleanup_errors=True)
    assets = Path(__file__).resolve().parents[1] / "assets" / "config"
    shutil.copytree(assets, Path(sandbox.name) / "assets" / "config")
    os.chdir(sandbox.name)

    from module.config import cfg, init_config

    init_config(writable=True)

    def cleanup() -> None:
        try:
            # pytest 已切回启动目录，须回到临时目录写完配置，避免 atexit 写入仓库。
            os.chdir(sandbox.name)
            cfg.flush()
        finally:
            os.chdir(config.invocation_params.dir)
            sandbox.cleanup()

    config.add_cleanup(cleanup)


@pytest.fixture(scope="session")
def qapp():
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication

    return QApplication.instance() or QApplication([])
