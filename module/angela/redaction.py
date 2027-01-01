"""日志、配置摘要与游戏截图的纯函数脱敏管线。"""

from __future__ import annotations

import getpass
import re
from collections.abc import Mapping, Sequence
from typing import Any

from PIL import Image, ImageDraw

_SENSITIVE_KEY_TOKENS = (
    "key",
    "token",
    "secret",
    "password",
    "passwd",
    "auth",
    "cookie",
    "credential",
)

_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    # OpenAI / Anthropic / GitHub / Google API 密钥与 Bearer 令牌
    (re.compile(r"\bsk-(?:proj-|ant-[A-Za-z0-9_-]+-)?[A-Za-z0-9_-]{16,}\b"), "<REDACTED_API_KEY>"),
    (re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}\b"), "<REDACTED_GH_TOKEN>"),
    (re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b"), "<REDACTED_GH_TOKEN>"),
    (re.compile(r"\bAIza[0-9A-Za-z_-]{20,}\b"), "<REDACTED_GOOGLE_KEY>"),
    (re.compile(r"(?i)(Bearer\s+)[A-Za-z0-9._~+/=-]{8,}"), r"\1<REDACTED_TOKEN>"),
    (
        re.compile(r"(?i)((?:x-goog-api-key|x-api-key|authorization)\s*[:=]\s*)([^\s,;\"']+)"),
        r"\1<REDACTED_SECRET>",
    ),
    (re.compile(r"(?i)([?&](?:key|api_key|token|access_token)=)([^&\s]+)"), r"\1<REDACTED_SECRET>"),
    # 本机绝对路径中的用户名
    (re.compile(r"([A-Za-z]:\\Users\\)([^\\/:*?\"<>|\s]+)"), r"\1<USER>"),
    (re.compile(r"([A-Za-z]:/Users/)([^/:*?\"<>|\s]+)"), r"\1<USER>"),
    (re.compile(r"(/(?:Users|home)/)([^/\s]+)"), r"\1<USER>"),
    # 内网 IP 与常见模拟器本地端点
    (
        re.compile(
            r"\b(?:10\.\d{1,3}\.\d{1,3}\.\d{1,3}|192\.168\.\d{1,3}\.\d{1,3}|172\.(?:1[6-9]|2\d|3[0-1])\.\d{1,3}\.\d{1,3})(?::\d{1,5})?\b"
        ),
        "<LAN_ADDR>",
    ),
    (re.compile(r"\b127\.0\.0\.1:(?:16384|16416|16448|5555|7555)\b"), "<EMULATOR_ENDPOINT>"),
)


def redact_text(
    text: str,
    *,
    extra_secrets: Sequence[str] = (),
    username: str | None = None,
) -> str:
    """对文本中的密钥、令牌、本机用户名路径与内网地址执行脱敏。"""
    if not text:
        return text

    result = text
    for secret in extra_secrets:
        cleaned = secret.strip()
        if len(cleaned) >= 4:
            result = result.replace(cleaned, "<REDACTED_SECRET>")

    for pattern, replacement in _PATTERNS:
        result = pattern.sub(replacement, result)

    target_user = username
    if target_user is None:
        try:
            target_user = getpass.getuser()
        except Exception:
            target_user = ""
    if target_user and len(target_user) >= 3:
        # 仅替换出现在路径分隔符旁边的用户名，避免误伤普通英文单词。
        escaped = re.escape(target_user)
        result = re.sub(rf"([\\/]){escaped}(?=[\\/]|$)", r"\1<USER>", result, flags=re.IGNORECASE)

    return result


def _is_sensitive_key(key: str) -> bool:
    lowered = key.lower()
    return any(token in lowered for token in _SENSITIVE_KEY_TOKENS)


def redact_mapping(
    data: Mapping[str, Any],
    *,
    extra_secrets: Sequence[str] = (),
    username: str | None = None,
) -> dict[str, Any]:
    """递归脱敏字典中的敏感键名与字符串值。"""
    sanitized: dict[str, Any] = {}
    for raw_key, value in data.items():
        key = str(raw_key)
        if _is_sensitive_key(key):
            sanitized[key] = "<REDACTED>"
        elif isinstance(value, Mapping):
            sanitized[key] = redact_mapping(value, extra_secrets=extra_secrets, username=username)
        elif isinstance(value, list):
            sanitized[key] = [
                redact_mapping(item, extra_secrets=extra_secrets, username=username)
                if isinstance(item, Mapping)
                else redact_text(item, extra_secrets=extra_secrets, username=username)
                if isinstance(item, str)
                else item
                for item in value
            ]
        elif isinstance(value, str):
            sanitized[key] = redact_text(value, extra_secrets=extra_secrets, username=username)
        else:
            sanitized[key] = value
    return sanitized


def mask_screenshot_uid(image: Image.Image) -> Image.Image:
    """返回一份新截图并在边狱巴士常见 UID 显示区域叠加黑色遮罩。"""
    masked = image.convert("RGB").copy()
    width, height = masked.size
    if width <= 0 or height <= 0:
        return masked

    draw = ImageDraw.Draw(masked)
    # 主界面与名片左下角/左上角常含玩家 UID 与等级条，用相对比例覆盖不同分辨率。
    boxes = (
        (0, int(height * 0.93), int(width * 0.24), height),
        (int(width * 0.78), int(height * 0.93), width, height),
    )
    for box in boxes:
        draw.rectangle(box, fill=(16, 16, 16))
    return masked
