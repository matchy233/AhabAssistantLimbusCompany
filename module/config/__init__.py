import threading

from module import (
    CONFIG_PATH,
    EXAMPLE_PATH,
    THEME_PACK_LIST_EXAMPLE_PATH,
    THEME_PACK_LIST_PATH,
    THEME_PACK_WEIGHT_PATH,
    VERSION_PATH,
)
from module.config.config import Config, ThemePackList
from module.config.config_typing import ConfigModel, TeamSetting

cfg = Config(VERSION_PATH, EXAMPLE_PATH, CONFIG_PATH)

theme_list = ThemePackList(THEME_PACK_LIST_EXAMPLE_PATH, THEME_PACK_LIST_PATH, THEME_PACK_WEIGHT_PATH)

_init_lock = threading.Lock()
_initialized = False


def init_config() -> None:
    """由应用入口调用，重复调用直接返回。"""
    global _initialized
    with _init_lock:
        if _initialized:
            return
        cfg.load()
        theme_list.load()
        _initialized = True


__all__ = ["Config", "ConfigModel", "TeamSetting", "ThemePackList", "cfg", "init_config", "theme_list"]
