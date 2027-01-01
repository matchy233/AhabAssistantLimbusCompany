"""安吉拉独立用户配置与数据目录管理，彻底隔离主程序 config.yaml 与代码仓库。"""

from __future__ import annotations

import os
import sys
import tempfile
from collections.abc import Mapping
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator
from ruamel.yaml import YAML

from module.angela.models import BackendKind, PermissionMode

AcpPreset = Literal["agy", "claude", "codex", "custom"]


def resolve_angela_data_dir(
    data_dir: Path | None = None,
    env: Mapping[str, str] | None = None,
    *,
    platform_name: str | None = None,
) -> Path:
    """解析安吉拉用户数据目录路径，避免写入仓库目录或被更新器覆盖。"""
    if data_dir is not None:
        return Path(data_dir)

    source_env = os.environ if env is None else env
    override = source_env.get("AALC_ANGELA_DATA_DIR", "").strip()
    if override:
        return Path(override)

    plat = sys.platform if platform_name is None else platform_name
    if plat == "win32":
        local_app_data = source_env.get("LOCALAPPDATA", "").strip()
        if local_app_data:
            return Path(local_app_data) / "AALC" / "angela"
        return Path.home() / "AppData" / "Local" / "AALC" / "angela"
    if plat == "darwin":
        return Path.home() / "Library" / "Application Support" / "AALC" / "angela"
    xdg = source_env.get("XDG_CONFIG_HOME", "").strip()
    if xdg:
        return Path(xdg) / "aalc" / "angela"
    return Path.home() / ".config" / "aalc" / "angela"


class AngelaSettings(BaseModel):
    """安吉拉持久化非敏感偏好与功能开关（绝不包含 API Key）。"""

    model_config = ConfigDict(validate_assignment=True, extra="ignore")

    backend_kind: BackendKind = BackendKind.ACP
    acp_preset: AcpPreset = "agy"
    acp_command: str = ""
    acp_args: list[str] = Field(default_factory=list)

    byok_base_url: str = "https://api.openai.com/v1"
    byok_model: str = "gpt-4.1-mini"
    byok_gemini_base_url: str = "https://generativelanguage.googleapis.com"
    byok_gemini_model: str = "gemini-2.5-flash"

    permission_mode: PermissionMode = PermissionMode.ASK
    allow_send_screenshot_to_ai: bool = False
    allow_game_click_recovery: bool = False
    enable_external_mcp: bool = False

    enable_one_click_bug_report: bool = True
    enable_one_click_pr: bool = False
    allow_auto_fix: bool = False
    allow_auto_test: bool = False

    source_repo_path: str = ""
    pr_remote_name: str = "origin"
    pr_base_branch: str = "main"

    watchdog_stall_margin_sec: int = 30
    watchdog_max_recoveries: int = 5
    watchdog_max_ai_calls: int = 10
    watchdog_cooldown_sec: int = 15

    @field_validator("watchdog_stall_margin_sec")
    @classmethod
    def _validate_stall_margin(cls, value: int) -> int:
        return max(10, min(value, 600))

    @field_validator("watchdog_max_recoveries")
    @classmethod
    def _validate_max_recoveries(cls, value: int) -> int:
        return max(0, min(value, 20))

    @field_validator("watchdog_max_ai_calls")
    @classmethod
    def _validate_max_ai_calls(cls, value: int) -> int:
        return max(1, min(value, 50))

    @field_validator("watchdog_cooldown_sec")
    @classmethod
    def _validate_cooldown(cls, value: int) -> int:
        return max(5, min(value, 300))


class AngelaSettingsStore:
    """负责在用户数据目录原子读写 AngelaSettings。"""

    def __init__(self, data_dir: Path | None = None, env: Mapping[str, str] | None = None) -> None:
        self.data_dir = resolve_angela_data_dir(data_dir=data_dir, env=env)
        self.settings_path = self.data_dir / "settings.yaml"
        self._yaml = YAML()
        self._yaml.default_flow_style = False

    def load(self) -> AngelaSettings:
        """读取本地设置，不存在或损坏时回退安全默认值。"""
        if not self.settings_path.exists():
            return AngelaSettings()
        try:
            raw = self._yaml.load(self.settings_path.read_text(encoding="utf-8"))
        except Exception:
            return AngelaSettings()
        if not isinstance(raw, dict):
            return AngelaSettings()
        return AngelaSettings.model_validate(raw)

    def save(self, settings: AngelaSettings) -> Path:
        """将设置原子写入用户数据目录。"""
        self.data_dir.mkdir(parents=True, exist_ok=True)
        payload = settings.model_dump(mode="json")
        fd, temp_name = tempfile.mkstemp(prefix="settings_", suffix=".tmp", dir=str(self.data_dir))
        temp_path = Path(temp_name)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                self._yaml.dump(payload, handle)
            os.replace(temp_path, self.settings_path)
        except Exception:
            temp_path.unlink(missing_ok=True)
            raise
        return self.settings_path
