import os
import shutil
import sys
import tempfile
from contextlib import chdir
from pathlib import Path

import pytest


def pytest_configure(config: pytest.Config) -> None:
    # 收集测试时 import module.config 就可能创建 ./config.yaml。
    sandbox = tempfile.TemporaryDirectory(prefix="aalc-tests-", ignore_cleanup_errors=True)
    assets = Path(__file__).resolve().parents[1] / "assets" / "config"
    shutil.copytree(assets, Path(sandbox.name) / "assets" / "config")
    os.chdir(sandbox.name)

    def cleanup() -> None:
        try:
            # pytest 已切回启动目录，须回到临时目录写完配置，避免 atexit 写入仓库。
            os.chdir(sandbox.name)
            cfg = getattr(sys.modules.get("module.config"), "cfg", None)
            if cfg is not None:
                cfg.flush()
        finally:
            os.chdir(config.invocation_params.dir)
            sandbox.cleanup()

    config.add_cleanup(cleanup)


@pytest.fixture
def make_config(tmp_path: Path):
    from module import CONFIG_PATH, EXAMPLE_PATH, VERSION_PATH
    from module.config.config import Config
    from utils.singletonmeta import SingletonMeta

    def start() -> Config:
        SingletonMeta._instances.pop(Config, None)
        return Config(VERSION_PATH, EXAMPLE_PATH, CONFIG_PATH)

    shutil.copytree(Path(__file__).resolve().parents[1] / "assets" / "config", tmp_path / "assets" / "config")
    previous = SingletonMeta._instances.get(Config)
    with chdir(tmp_path):
        try:
            yield start
        finally:
            SingletonMeta._instances.pop(Config, None)
            if previous is not None:
                SingletonMeta._instances[Config] = previous


@pytest.fixture(scope="session")
def qapp():
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication

    return QApplication.instance() or QApplication([])
