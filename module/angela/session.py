"""安吉拉对话会话编排：管理后端切换、按需 MCP 服务、审批决议与脱敏历史。"""

from __future__ import annotations

import asyncio
import json
import sys
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from module.angela.backends.acp_client import AcpClientBackend, AcpLaunchConfig
from module.angela.backends.base import AgentBackend, AgentEvent, PromptImage
from module.angela.backends.byok_api import ByokApiBackend, load_bundled_skill_prompt
from module.angela.backends.discovery import discover_local_tools
from module.angela.mcp_server import McpHttpServer, McpToolRegistry
from module.angela.models import BackendKind, ChatMessageRecord, UiCard
from module.angela.policy import ActionTokenStore, ApprovalGate
from module.angela.redaction import redact_text
from module.angela.runtime import RuntimeHost
from module.angela.secrets import SecretStore, SystemSecretStore
from module.angela.settings import AngelaSettings, AngelaSettingsStore, resolve_angela_data_dir


class AngelaSession:
    """将 RuntimeHost、MCP 服务、ACP/BYOK 后端与审批门禁组合成统一会话对象。"""

    def __init__(
        self,
        *,
        host: RuntimeHost,
        data_dir: Path | None = None,
        secret_store: SecretStore | None = None,
        on_event: Callable[[AgentEvent], None] | None = None,
        elevated_override: bool | None = None,
    ) -> None:
        self._host = host
        self.data_dir = resolve_angela_data_dir(data_dir=data_dir)
        self.settings_store = AngelaSettingsStore(data_dir=self.data_dir)
        self._settings = self.settings_store.load()
        self.secret_store: SecretStore = secret_store or SystemSecretStore(data_dir=self.data_dir)
        self.approval_gate = ApprovalGate()
        self.action_tokens = ActionTokenStore()
        self._on_event = on_event
        self._elevated_override = elevated_override

        self.registry = McpToolRegistry(
            host=self._host,
            settings_provider=self.get_settings,
            approval_gate=self.approval_gate,
            action_tokens=self.action_tokens,
            data_dir=self.data_dir,
            on_card=self._emit_card,
        )
        self.mcp_server = McpHttpServer(self.registry)

        self._backend: AgentBackend | None = None
        self._backend_signature: tuple[Any, ...] | None = None
        self._acp_token: str = ""
        self._external_token: str = ""
        self._history_path = self.data_dir / "history.json"
        self._history: list[ChatMessageRecord] = self._load_history()
        self._turn_lock = asyncio.Lock()

    def set_event_callback(self, callback: Callable[[AgentEvent], None] | None) -> None:
        """设置前端接收流式事件的回调。"""
        self._on_event = callback

    def get_settings(self) -> AngelaSettings:
        """返回当前生效的安吉拉设置快照。"""
        return self._settings

    def update_settings(self, settings: AngelaSettings) -> None:
        """保存并应用新设置，必要时重建后端会话。"""
        self._settings = settings
        self.settings_store.save(settings)

    def _emit_event(self, event: AgentEvent) -> None:
        if self._on_event is not None:
            self._on_event(event)

    def _emit_card(self, card: UiCard) -> None:
        self._emit_event(AgentEvent(kind="card", card=card))

    def resolve_approval(self, approval_id: str, *, approved: bool) -> str:
        """将可信 UI 上的审批点击转交单点 ApprovalGate。"""
        return self.approval_gate.resolve(approval_id, approved=approved)

    def list_history(self) -> list[ChatMessageRecord]:
        """返回近期对话记录副本。"""
        return list(self._history)

    def clear_history(self) -> None:
        """清空本地会话历史与 BYOK 内存上下文。"""
        self._history.clear()
        if isinstance(self._backend, ByokApiBackend):
            self._backend.clear_history()
        self._save_history()

    def _load_history(self) -> list[ChatMessageRecord]:
        if not self._history_path.exists():
            return []
        try:
            raw = json.loads(self._history_path.read_text(encoding="utf-8"))
        except Exception:
            return []
        if not isinstance(raw, list):
            return []
        result: list[ChatMessageRecord] = []
        for item in raw[-100:]:
            if isinstance(item, dict) and item.get("role") in ("user", "assistant", "system"):
                result.append(
                    ChatMessageRecord(
                        role=item["role"],
                        text=str(item.get("text", "")),
                        timestamp=str(item.get("timestamp", "")),
                    )
                )
        return result

    def _save_history(self) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        trimmed = self._history[-100:]
        self._history_path.write_text(json.dumps(trimmed, ensure_ascii=False, indent=2), encoding="utf-8")

    def _append_history(self, role: str, text: str) -> None:
        if role not in ("user", "assistant", "system"):
            return
        self._history.append(
            ChatMessageRecord(
                role=role,  # type: ignore[arg-type]
                text=redact_text(text),
                timestamp=datetime.now(timezone.utc).isoformat(timespec="seconds"),
            )
        )
        self._save_history()

    def _resolve_acp_command(self, settings: AngelaSettings) -> tuple[str, tuple[str, ...]]:
        if settings.acp_preset == "custom":
            return settings.acp_command.strip(), tuple(settings.acp_args)
        detected = discover_local_tools()
        tool = detected.get(settings.acp_preset)
        if tool is None or not tool.available:
            note = tool.note if tool is not None else "未找到对应的 ACP 代理"
            raise RuntimeError(f"无法启动 ACP 代理 ({settings.acp_preset})：{note}")
        extra_args = tuple(settings.acp_args) if settings.acp_args else tool.args
        return tool.command, extra_args

    async def ensure_mcp_started(self, *, client_label: str = "acp") -> tuple[str, str]:
        """按需启动本机 127.0.0.1 MCP HTTP 服务并签发独立客户端令牌。"""
        url = await self.mcp_server.start()
        token = self.mcp_server.issue_token(client_label)
        return url, token

    async def enable_external_mcp_access(self) -> dict[str, Any]:
        """为用户显式开启外部 Agent 接入并返回一次性展示的连接配置与 Skill 提示词。"""
        url = await self.mcp_server.start()
        if self._external_token:
            self.mcp_server.revoke_token(self._external_token)
        self._external_token = self.mcp_server.issue_token("external_agent")
        config_snippet = {
            "mcpServers": {
                "aalc": {
                    "type": "http",
                    "url": url,
                    "headers": {"Authorization": f"Bearer {self._external_token}"},
                }
            }
        }
        return {
            "url": url,
            "token": self._external_token,
            "mcp_config_json": json.dumps(config_snippet, ensure_ascii=False, indent=2),
            "skill_prompt": load_bundled_skill_prompt(),
            "security_note": "同 Windows 用户的本地程序可访问本机 MCP 配置，请勿泄露令牌，不用时可在设置中关闭外部接入。",
        }

    async def disable_external_mcp_access(self) -> None:
        """撤销外部 Agent 令牌；若当前无 ACP 后端依赖则停止 MCP 监听。"""
        if self._external_token:
            self.mcp_server.revoke_token(self._external_token)
            self._external_token = ""
        if not isinstance(self._backend, AcpClientBackend) and self.mcp_server.is_running:
            await self.mcp_server.stop()

    async def _ensure_backend(self) -> AgentBackend:
        settings = self._settings
        sig = (
            settings.backend_kind,
            settings.acp_preset,
            settings.acp_command,
            tuple(settings.acp_args),
            settings.byok_base_url,
            settings.byok_model,
            settings.byok_gemini_model,
        )
        if self._backend is not None and self._backend_signature == sig:
            return self._backend

        if self._backend is not None:
            await self._backend.close()
            self._backend = None
            if self._acp_token:
                self.mcp_server.revoke_token(self._acp_token)
                self._acp_token = ""

        if settings.backend_kind == BackendKind.ACP:
            cmd, args = self._resolve_acp_command(settings)
            mcp_url, mcp_token = await self.ensure_mcp_started(client_label=f"acp:{settings.acp_preset}")
            workspace_dir = self.data_dir / "workspace"
            workspace_dir.mkdir(parents=True, exist_ok=True)
            acp_backend = AcpClientBackend(
                AcpLaunchConfig(
                    command=cmd,
                    args=args,
                    cwd=workspace_dir,
                    mcp_http_url=mcp_url,
                    mcp_bearer_token=mcp_token,
                    allow_stdio_mcp_fallback=not getattr(sys, "frozen", False),
                    elevated_override=self._elevated_override,
                ),
                approval_gate=self.approval_gate,
                on_card=self._emit_card,
            )
            try:
                await acp_backend.start()
            except BaseException:
                await acp_backend.close()
                self.mcp_server.revoke_token(mcp_token)
                if not self._external_token and self.mcp_server.is_running:
                    await self.mcp_server.stop()
                raise
            self._acp_token = mcp_token
            self._backend = acp_backend
        else:
            byok = ByokApiBackend(
                settings_provider=self.get_settings,
                secret_store=self.secret_store,
                tool_registry=self.registry,
            )
            await byok.start()
            self._backend = byok

        self._backend_signature = sig
        return self._backend

    async def send_user_message(self, text: str, *, images: list[PromptImage] | None = None) -> str:
        """发送用户消息并流式推送回复，串行保护防止单会话并发乱序。"""
        cleaned = text.strip()
        if not cleaned:
            return ""
        async with self._turn_lock:
            self._append_history("user", cleaned)
            chunks: list[str] = []

            def _forward(event: AgentEvent) -> None:
                if event.kind == "text_delta" and event.text:
                    chunks.append(event.text)
                self._emit_event(event)

            try:
                backend = await self._ensure_backend()
                stop_reason = await backend.send_prompt(cleaned, images=images, on_event=_forward)
                full_reply = "".join(chunks).strip()
                if full_reply:
                    self._append_history("assistant", full_reply)
                return stop_reason
            except Exception as exc:
                self._emit_event(AgentEvent(kind="error", text=redact_text(str(exc))))
                return "error"

    async def cancel_turn(self) -> None:
        """取消当前正在执行的模型回复与挂起审批。"""
        self.approval_gate.cancel_all()
        if self._backend is not None:
            await self._backend.cancel()

    async def shutdown(self) -> None:
        """干净释放审批门禁、后端子进程与本机 MCP 监听。"""
        self.approval_gate.cancel_all()
        if self._backend is not None:
            await self._backend.close()
            self._backend = None
        if self.mcp_server.is_running:
            await self.mcp_server.stop()
