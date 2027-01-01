"""安吉拉密钥隔离存储，优先使用系统凭据库，绝不写入 config.yaml 或日志。"""

from __future__ import annotations

import json
import os
import stat
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Protocol

from module.angela.settings import resolve_angela_data_dir

SECRET_OPENAI_API_KEY = "openai_api_key"
SECRET_GEMINI_API_KEY = "gemini_api_key"

_ENV_FALLBACKS: dict[str, tuple[str, ...]] = {
    SECRET_OPENAI_API_KEY: ("ANGELA_API_KEY", "OPENAI_API_KEY"),
    SECRET_GEMINI_API_KEY: ("ANGELA_GEMINI_API_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY"),
}

_CREDENTIAL_PREFIX = "AALC/Angela/"


class SecretStore(Protocol):
    """密钥读写协议，便于测试注入内存实现而不碰系统凭据库。"""

    def get(self, name: str) -> str: ...

    def set(self, name: str, value: str) -> None: ...

    def delete(self, name: str) -> None: ...

    def has(self, name: str) -> bool: ...


class InMemorySecretStore:
    """进程内临时密钥存储，用于测试或无持久化会话。"""

    def __init__(
        self,
        initial: Mapping[str, str] | None = None,
        env: Mapping[str, str] | None = None,
    ) -> None:
        self._items: dict[str, str] = {k: v for k, v in (initial or {}).items() if v}
        self._env: Mapping[str, str] = {} if env is None else env

    def get(self, name: str) -> str:
        """读取指定名称的密钥，优先返回已保存值再回退环境变量。"""
        if value := self._items.get(name, "").strip():
            return value
        return _read_env_fallback(name, self._env)

    def set(self, name: str, value: str) -> None:
        """写入或清空指定名称的密钥。"""
        cleaned = value.strip()
        if cleaned:
            self._items[name] = cleaned
        else:
            self._items.pop(name, None)

    def delete(self, name: str) -> None:
        """删除指定名称的密钥。"""
        self._items.pop(name, None)

    def has(self, name: str) -> bool:
        """检查指定密钥是否已配置。"""
        return bool(self.get(name))


def _read_env_fallback(name: str, env: Mapping[str, str]) -> str:
    for env_key in _ENV_FALLBACKS.get(name, ()):
        val = env.get(env_key, "").strip()
        if val:
            return val
    return ""


class SystemSecretStore:
    """基于系统凭据库（Windows win32cred / macOS Keychain）的密钥存储。"""

    def __init__(
        self,
        data_dir: Path | None = None,
        env: Mapping[str, str] | None = None,
        *,
        platform_name: str | None = None,
    ) -> None:
        self._env = os.environ if env is None else env
        self._platform = sys.platform if platform_name is None else platform_name
        self._fallback_file = (
            resolve_angela_data_dir(data_dir=data_dir, env=self._env, platform_name=self._platform) / ".secrets.json"
        )

    def _target_name(self, name: str) -> str:
        return f"{_CREDENTIAL_PREFIX}{name}"

    def get(self, name: str) -> str:
        """读取密钥，优先读取凭据库，未配置时回退环境变量。"""
        stored = self._read_backend(name)
        if stored:
            return stored
        return _read_env_fallback(name, self._env)

    def set(self, name: str, value: str) -> None:
        """保存密钥至系统凭据库；传入空串时删除既有密钥。"""
        cleaned = value.strip()
        if not cleaned:
            self.delete(name)
            return
        self._write_backend(name, cleaned)

    def delete(self, name: str) -> None:
        """从系统凭据库删除指定密钥。"""
        self._delete_backend(name)

    def has(self, name: str) -> bool:
        """返回指定密钥当前是否可用。"""
        return bool(self.get(name))

    def _read_backend(self, name: str) -> str:
        if self._platform == "win32":
            return self._read_win32cred(name)
        if self._platform == "darwin":
            return self._read_macos_keychain(name)
        return self._read_posix_file(name)

    def _write_backend(self, name: str, value: str) -> None:
        if self._platform == "win32":
            self._write_win32cred(name, value)
            return
        if self._platform == "darwin":
            self._write_macos_keychain(name, value)
            return
        self._write_posix_file(name, value)

    def _delete_backend(self, name: str) -> None:
        if self._platform == "win32":
            self._delete_win32cred(name)
            return
        if self._platform == "darwin":
            self._delete_macos_keychain(name)
            return
        self._delete_posix_file(name)

    def _read_win32cred(self, name: str) -> str:
        try:
            import win32cred

            cred = win32cred.CredRead(self._target_name(name), win32cred.CRED_TYPE_GENERIC, 0)
            blob = cred.get("CredentialBlob")
            if isinstance(blob, bytes):
                return blob.decode("utf-16-le", errors="ignore").strip()
            return str(blob or "").strip()
        except Exception:
            return ""

    def _write_win32cred(self, name: str, value: str) -> None:
        import win32cred

        credential = {
            "Type": win32cred.CRED_TYPE_GENERIC,
            "TargetName": self._target_name(name),
            "UserName": "aalc-angela",
            "CredentialBlob": value,
            "Persist": win32cred.CRED_PERSIST_LOCAL_MACHINE,
            "Comment": "AALC Angela BYOK credential",
        }
        win32cred.CredWrite(credential, 0)

    def _delete_win32cred(self, name: str) -> None:
        try:
            import win32cred

            win32cred.CredDelete(self._target_name(name), win32cred.CRED_TYPE_GENERIC, 0)
        except Exception:
            return

    def _read_macos_keychain(self, name: str) -> str:
        try:
            import Security

            query = {
                Security.kSecClass: Security.kSecClassGenericPassword,
                Security.kSecAttrService: _CREDENTIAL_PREFIX,
                Security.kSecAttrAccount: name,
                Security.kSecReturnData: True,
                Security.kSecMatchLimit: Security.kSecMatchLimitOne,
            }
            status, data = Security.SecItemCopyMatching(query, None)
            if status == 0 and data is not None:
                return bytes(data).decode("utf-8", errors="ignore").strip()
        except Exception:
            return ""
        return ""

    def _write_macos_keychain(self, name: str, value: str) -> None:
        import Security

        self._delete_macos_keychain(name)
        item = {
            Security.kSecClass: Security.kSecClassGenericPassword,
            Security.kSecAttrService: _CREDENTIAL_PREFIX,
            Security.kSecAttrAccount: name,
            Security.kSecValueData: value.encode("utf-8"),
        }
        Security.SecItemAdd(item, None)

    def _delete_macos_keychain(self, name: str) -> None:
        try:
            import Security

            query = {
                Security.kSecClass: Security.kSecClassGenericPassword,
                Security.kSecAttrService: _CREDENTIAL_PREFIX,
                Security.kSecAttrAccount: name,
            }
            Security.SecItemDelete(query)
        except Exception:
            return

    def _read_posix_file(self, name: str) -> str:
        if not self._fallback_file.exists():
            return ""
        try:
            data = json.loads(self._fallback_file.read_text(encoding="utf-8"))
        except Exception:
            return ""
        return str(data.get(name, "")).strip() if isinstance(data, dict) else ""

    def _write_posix_file(self, name: str, value: str) -> None:
        self._fallback_file.parent.mkdir(parents=True, exist_ok=True)
        existing: dict[str, str] = {}
        if self._fallback_file.exists():
            try:
                loaded = json.loads(self._fallback_file.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    existing = {str(k): str(v) for k, v in loaded.items()}
            except Exception:
                existing = {}
        existing[name] = value
        self._fallback_file.write_text(json.dumps(existing, ensure_ascii=False), encoding="utf-8")
        try:
            os.chmod(self._fallback_file, stat.S_IRUSR | stat.S_IWUSR)
        except OSError:
            pass

    def _delete_posix_file(self, name: str) -> None:
        if not self._fallback_file.exists():
            return
        try:
            loaded = json.loads(self._fallback_file.read_text(encoding="utf-8"))
        except Exception:
            return
        if isinstance(loaded, dict) and name in loaded:
            loaded.pop(name, None)
            self._fallback_file.write_text(json.dumps(loaded, ensure_ascii=False), encoding="utf-8")
