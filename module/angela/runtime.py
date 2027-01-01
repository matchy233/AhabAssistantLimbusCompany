"""安吉拉无头运行时契约、独立日志/事件环形缓冲与内存配置白名单适配器。"""

from __future__ import annotations

import hashlib
import json
import logging
import sys
import threading
import time
from collections import deque
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Protocol

from PIL import Image
from pydantic import ValidationError

from module.angela.models import (
    ConfigDiffRow,
    EnvironmentMode,
    ExitReason,
    LogEntry,
    RunEvent,
    RuntimeSnapshot,
    TaskPhase,
    ToolErrorCode,
    ToolResult,
)
from module.angela.policy import SAFE_CONFIG_FIELDS, validate_config_patch_keys
from module.angela.redaction import redact_text


def detect_environment_mode(
    *,
    frozen: bool | None = None,
    repo_root: Path | None = None,
    source_repo_path: str = "",
) -> tuple[EnvironmentMode, Path | None]:
    """探测当前运行态为源码仓库态还是仅打包态。"""
    is_frozen = bool(getattr(sys, "frozen", False)) if frozen is None else frozen

    if source_repo_path.strip():
        candidate = Path(source_repo_path.strip()).expanduser()
        if (candidate / ".git").exists() and (candidate / "pyproject.toml").is_file():
            return EnvironmentMode.SOURCE_REPO, candidate.resolve()

    if not is_frozen:
        root = Path(__file__).resolve().parents[2] if repo_root is None else Path(repo_root)
        if (root / ".git").exists() and (root / "pyproject.toml").is_file():
            return EnvironmentMode.SOURCE_REPO, root.resolve()

    return EnvironmentMode.PACKAGED_ONLY, None


class AngelaLogBuffer(logging.Handler):
    """独立于界面日志缓冲的无 Qt 环形日志收集器，支持游标分页与自动脱敏。"""

    def __init__(
        self,
        *,
        max_entries: int = 1000,
        secret_provider: Callable[[], Sequence[str]] | None = None,
    ) -> None:
        super().__init__(level=logging.INFO)
        self._max_entries = max(50, max_entries)
        self._secret_provider = secret_provider
        self._lock = threading.RLock()
        self._entries: deque[LogEntry] = deque(maxlen=self._max_entries)
        self._next_cursor = 1

    def emit(self, record: logging.LogRecord) -> None:
        try:
            raw_message = self.format(record) if self.formatter is not None else record.getMessage()
            self.append(level=record.levelname, message=raw_message)
        except Exception:
            self.handleError(record)

    def append(self, *, level: str, message: str, timestamp: str | None = None) -> int:
        """写入一条脱敏日志并返回分配的递增游标。"""
        secrets = tuple(self._secret_provider()) if self._secret_provider is not None else ()
        cleaned = redact_text(str(message), extra_secrets=secrets)
        if len(cleaned) > 1000:
            cleaned = f"{cleaned[:997]}..."
        ts = timestamp or datetime.now(timezone.utc).strftime("%H:%M:%S")
        with self._lock:
            cursor = self._next_cursor
            self._next_cursor += 1
            self._entries.append(
                LogEntry(
                    cursor=cursor,
                    timestamp=ts,
                    level=level.upper(),
                    message=cleaned,
                )
            )
            return cursor

    def read_since(self, cursor: int = 0, *, limit: int = 80) -> dict[str, Any]:
        """按游标读取增量日志；若请求游标早于环形缓冲最老条目则明确标记 gap。"""
        bounded = max(1, min(limit, 200))
        with self._lock:
            if not self._entries:
                return {
                    "entries": [],
                    "next_cursor": self._next_cursor,
                    "oldest_cursor": self._next_cursor,
                    "gap": False,
                }
            oldest = self._entries[0]["cursor"]
            gap = cursor > 0 and cursor < oldest
            if cursor <= 0:
                selected = list(self._entries)[-bounded:]
            else:
                selected = [item for item in self._entries if item["cursor"] >= cursor][:bounded]
            next_cursor = selected[-1]["cursor"] + 1 if selected else self._next_cursor
            return {
                "entries": selected,
                "next_cursor": next_cursor,
                "oldest_cursor": oldest,
                "gap": gap,
            }

    def attach(self, logger: logging.Logger | None = None) -> logging.Logger:
        """幂等地挂载到指定 logger（默认 AALC）。"""
        target = logger or logging.getLogger("AALC")
        if self not in target.handlers:
            target.addHandler(self)
        return target

    def detach(self, logger: logging.Logger | None = None) -> None:
        """从 logger 上卸载本 handler。"""
        target = logger or logging.getLogger("AALC")
        if self in target.handlers:
            target.removeHandler(self)


class RunEventBuffer:
    """结构化运行事件环形缓冲，供值守状态机准确判断任务进展与退出原因。"""

    def __init__(
        self,
        *,
        max_events: int = 1000,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._max_events = max(50, max_events)
        self._clock = clock
        self._lock = threading.RLock()
        self._events: deque[RunEvent] = deque(maxlen=self._max_events)
        self._next_seq = 1

    def record(
        self,
        *,
        run_id: str,
        event_type: str,
        phase: TaskPhase,
        target: str = "",
        progress: str = "",
        reason: ExitReason | None = None,
        detail: str = "",
    ) -> RunEvent:
        """追加一条结构化运行事件并返回该事件对象。"""
        sanitized_progress = redact_text(progress)[:256]
        sanitized_detail = redact_text(detail)
        trimmed_detail = sanitized_detail[:512] if len(sanitized_detail) > 512 else sanitized_detail
        with self._lock:
            seq = self._next_seq
            self._next_seq += 1
            event = RunEvent(
                sequence=seq,
                run_id=run_id,
                monotonic_time=self._clock(),
                timestamp=datetime.now(timezone.utc).isoformat(timespec="seconds"),
                event_type=event_type,
                phase=phase,
                target=target,
                progress=sanitized_progress,
                reason=reason,
                detail=trimmed_detail,
            )
            self._events.append(event)
            return event

    def read_since(self, sequence: int = 0, *, limit: int = 100) -> dict[str, Any]:
        """按序号读取增量结构化事件。"""
        bounded = max(1, min(limit, 200))
        with self._lock:
            if not self._events:
                return {
                    "events": [],
                    "next_sequence": self._next_seq,
                    "oldest_sequence": self._next_seq,
                    "gap": False,
                }
            oldest = self._events[0].sequence
            gap = sequence > 0 and sequence < oldest
            if sequence <= 0:
                selected = list(self._events)[-bounded:]
            else:
                selected = [evt for evt in self._events if evt.sequence >= sequence][:bounded]
            next_seq = selected[-1].sequence + 1 if selected else self._next_seq
            return {
                "events": [evt.model_dump(mode="json") for evt in selected],
                "next_sequence": next_seq,
                "oldest_sequence": oldest,
                "gap": gap,
            }

    def latest(self) -> RunEvent | None:
        """返回最新一条运行事件。"""
        with self._lock:
            return self._events[-1] if self._events else None


class ConfigLike(Protocol):
    """兼容主程序 Config 单例与测试用配置对象的最小协议。"""

    config: Any

    def get_value(self, key: str, default: Any = None) -> Any: ...

    def set_value(self, key: str, value: Any) -> None: ...


class MemoryConfigAdapter:
    """围绕权威内存 ConfigModel 提供字段白名单摘要与乐观并发原子更新。"""

    def __init__(
        self,
        config_obj: ConfigLike,
        *,
        on_applied: Callable[[dict[str, Any]], None] | None = None,
    ) -> None:
        self._cfg = config_obj
        self._on_applied = on_applied
        self._lock = threading.RLock()

    def _safe_dict(self) -> dict[str, Any]:
        dumped = self._cfg.config.model_dump(mode="json")
        return {key: dumped[key] for key in sorted(SAFE_CONFIG_FIELDS) if key in dumped}

    def compute_revision(self) -> str:
        """基于当前内存模型快照计算确定性 SHA-256 修订哈希。"""
        with self._lock:
            dumped = self._cfg.config.model_dump(mode="json")
            encoded = json.dumps(dumped, ensure_ascii=False, sort_keys=True, default=str).encode("utf-8")
            return hashlib.sha256(encoded).hexdigest()[:16]

    def read_safe_summary(self, fields: Sequence[str] | None = None) -> dict[str, Any]:
        """读取白名单业务配置摘要及当前内存 revision。"""
        with self._lock:
            safe_values = self._safe_dict()
            revision = self.compute_revision()
            if fields:
                filtered = {k: safe_values[k] for k in fields if k in safe_values}
                forbidden = sorted(k for k in fields if k not in SAFE_CONFIG_FIELDS)
                return {
                    "revision": revision,
                    "values": filtered,
                    "ignored_non_allowlisted": forbidden,
                }
            return {
                "revision": revision,
                "values": safe_values,
            }

    def preview_patch(self, patch: Mapping[str, Any]) -> tuple[list[ConfigDiffRow], list[str]]:
        """计算配置变更对比行与被拒绝字段，不产生任何写入副作用。"""
        forbidden = validate_config_patch_keys(patch)
        if forbidden:
            return [], forbidden
        with self._lock:
            current = self._safe_dict()
            rows = [
                ConfigDiffRow(
                    field=str(key),
                    old_value=repr(current.get(key)),
                    new_value=repr(value),
                )
                for key, value in sorted(patch.items())
            ]
            return rows, []

    def apply_patch(
        self,
        patch: Mapping[str, Any],
        *,
        expected_revision: str,
        is_idle: bool,
    ) -> ToolResult:
        """在空闲态下校验白名单、内存 revision 与 Pydantic 约束后原子应用变更。"""
        if not is_idle:
            return ToolResult(
                ok=False,
                error_code=ToolErrorCode.NOT_IDLE,
                message="当前有任务正在运行，请在空闲状态下修改配置。",
                recoverable=True,
            )
        if not patch:
            return ToolResult(
                ok=False,
                error_code=ToolErrorCode.INVALID_ARGUMENT,
                message="未提供任何待修改字段。",
                recoverable=True,
            )
        forbidden = validate_config_patch_keys(patch)
        if forbidden:
            return ToolResult(
                ok=False,
                error_code=ToolErrorCode.FIELD_FORBIDDEN,
                message=f"以下字段不在安吉拉安全修改白名单中：{', '.join(forbidden)}",
                recoverable=False,
                data={"forbidden_fields": forbidden},
            )

        with self._lock:
            actual_revision = self.compute_revision()
            if expected_revision != actual_revision:
                return ToolResult(
                    ok=False,
                    error_code=ToolErrorCode.CONFIG_CONFLICT,
                    message=f"配置已被外部修改（期望 revision={expected_revision}，实际={actual_revision}），请重新读取后再提交。",
                    recoverable=True,
                    data={"expected_revision": expected_revision, "actual_revision": actual_revision},
                )

            # 先对完整副本执行 Pydantic 全量校验，确保多字段变更全部成功或全部拒绝。
            raw_dump = self._cfg.config.model_dump()
            candidate_dump = {**raw_dump, **dict(patch)}
            try:
                validated = type(self._cfg.config).model_validate(candidate_dump)
            except ValidationError as exc:
                return ToolResult(
                    ok=False,
                    error_code=ToolErrorCode.INVALID_ARGUMENT,
                    message=f"配置校验失败：{exc}",
                    recoverable=True,
                )

            applied_values: dict[str, Any] = {}
            diff_rows: list[ConfigDiffRow] = []
            for key in sorted(patch):
                old_val = raw_dump.get(key)
                new_val = getattr(validated, key)
                diff_rows.append(ConfigDiffRow(field=key, old_value=repr(old_val), new_value=repr(new_val)))
                applied_values[key] = new_val
                self._cfg.set_value(key, new_val)

            new_revision = self.compute_revision()

        if self._on_applied is not None:
            self._on_applied(applied_values)

        return ToolResult(
            ok=True,
            message=f"已更新 {len(applied_values)} 项配置。",
            data={
                "revision": new_revision,
                "applied": applied_values,
                "diff": [row.model_dump(mode="json") for row in diff_rows],
            },
        )


class RuntimeHost(Protocol):
    """供 MCP 服务端、会话层与值守引擎调用的统一宿主接口。"""

    def get_snapshot(self) -> RuntimeSnapshot: ...

    def read_logs(self, cursor: int = 0, limit: int = 80) -> dict[str, Any]: ...

    def read_events(self, sequence: int = 0, limit: int = 100) -> dict[str, Any]: ...

    def get_config_summary(self, fields: Sequence[str] | None = None) -> dict[str, Any]: ...

    def preview_config_patch(self, patch: Mapping[str, Any]) -> tuple[list[ConfigDiffRow], list[str]]: ...

    def apply_config_patch(self, patch: Mapping[str, Any], expected_revision: str) -> ToolResult: ...

    def get_latest_frame(self) -> tuple[Image.Image | None, float, str]: ...

    def ocr_image(self, image: Image.Image, box: tuple[int, int, int, int] | None = None) -> str: ...

    def perform_verified_game_click(
        self,
        *,
        x: int,
        y: int,
        verifier: Callable[[Image.Image, str], tuple[bool, str]],
    ) -> tuple[bool, str, str]: ...

    def start_mirror(self, max_rounds: int | None = None) -> ToolResult: ...

    def start_schemacraft(self) -> ToolResult: ...

    def stop_run(self, run_id: str | None = None) -> ToolResult: ...
