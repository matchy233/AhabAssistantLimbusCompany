import threading

from module import (
    CONFIG_PATH,
    EXAMPLE_PATH,
    THEME_PACK_LIST_EXAMPLE_PATH,
    THEME_PACK_LIST_PATH,
    THEME_PACK_WEIGHT_PATH,
    VERSION_PATH,
)
from module.config.config import Config, Theme_pack_list
from module.config.config_typing import ConfigModel, TeamSetting

cfg = Config._create_uninitialized(VERSION_PATH, EXAMPLE_PATH, CONFIG_PATH)

theme_list = Theme_pack_list._create_uninitialized(
    THEME_PACK_LIST_EXAMPLE_PATH,
    THEME_PACK_LIST_PATH,
    THEME_PACK_WEIGHT_PATH,
)

_init_lock = threading.Lock()
_initialized_writable: bool | None = None


def init_config(writable: bool = True) -> None:
    """应用级统一配置初始化入口。"""
    global _initialized_writable
    writable = bool(writable)
    with _init_lock:
        if _initialized_writable is not None:
            if _initialized_writable != writable:
                raise RuntimeError(
                    f"配置已以 writable={_initialized_writable} 初始化，禁止重复初始化为 writable={writable}"
                )
            return

        prepared_cfg = cfg._prepare(writable=writable)
        prepared_theme = theme_list._prepare(writable=writable)

        cfg._persist_prepared(prepared_cfg)
        theme_list._persist_prepared(prepared_theme)

        cfg._activate_prepared(prepared_cfg)
        theme_list._activate_prepared(prepared_theme)

        _initialized_writable = writable


__all__ = [
    "Config",
    "ConfigModel",
    "TeamSetting",
    "Theme_pack_list",
    "cfg",
    "init_config",
    "theme_list",
]
