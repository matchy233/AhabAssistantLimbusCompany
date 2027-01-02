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


def init_config(writable: bool) -> None:
    """由应用入口调用。writable=False 的进程照常读取、迁移和恢复配置，但只改内存，不写任何用户配置文件。"""
    with _init_lock:
        if cfg.is_loaded and theme_list.is_loaded:
            if cfg.writable != writable or theme_list.writable != writable:
                raise RuntimeError(f"配置已以 writable={cfg.writable} 初始化，不能改为 writable={writable}")
            return
        cfg.load(writable)
        theme_list.load(writable)


__all__ = ["Config", "ConfigModel", "TeamSetting", "ThemePackList", "cfg", "init_config", "theme_list"]
