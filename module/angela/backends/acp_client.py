"""异步 ACP v1 (JSON-RPC 2.0 over stdio) 客户端，支持能力协商、非阻塞审批与安全取消。"""

from __future__ import annotations

import asyncio
import json
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from module.angela.backends.base import AgentEvent, PromptImage
from module.angela.models import ApprovalCard, KeyValueItem, StepItem, StepsCard
from module.angela.policy import ApprovalGate
from module.angela.win_deelevate import (
    CREATE_NO_WINDOW,
    ElevationBlockedError,
    check_external_execution_allowed,
    scrub_subprocess_env,
    validate_executable_path,
)


@dataclass(frozen=True)
class AcpLaunchConfig:
    """ACP 子进程启动配置。"""

    command: str
    args: tuple[str, ...] = ()
    cwd: Path = Path(".")
    mcp_http_url: str = ""
    mcp_bearer_token: str = ""
    allow_stdio_mcp_fallback: bool = False
    elevated_override: bool | None = None
    client_version: str = "1.0.0"


class AcpClientBackend:
    """实现 ACP v1 协议的异步客户端，严格遵守非提权边界与不阻塞读取循环原则。"""

    def __init__(
        self,
        config: AcpLaunchConfig,
        *,
        approval_gate: ApprovalGate,
        on_card: Callable[[ApprovalCard | StepsCard], None] | None = None,
    ) -> None:
        self._config = config
        self._approval_gate = approval_gate
        self._on_card = on_card

        self._proc: asyncio.subprocess.Process | None = None
        self._reader_task: asyncio.Task[None] | None = None
        self._stderr_task: asyncio.Task[None] | None = None
        self._write_lock = asyncio.Lock()
        self._next_id = 1
        self._pending: dict[int, asyncio.Future[dict[str, Any]]] = {}
        self._permission_tasks: dict[Any, asyncio.Task[None]] = {}
        self._permission_approval_ids: dict[Any, str] = {}

        self._session_id: str = ""
        self._agent_capabilities: dict[str, Any] = {}
        self._active_on_event: Callable[[AgentEvent], None] | None = None
        self._stderr_tail: list[str] = []

    @property
    def session_id(self) -> str:
        return self._session_id

    @property
    def supports_http_mcp(self) -> bool:
        caps = self._agent_capabilities
        mcp_caps = caps.get("mcpCapabilities") or caps.get("mcp_capabilities") or {}
        return bool(isinstance(mcp_caps, dict) and mcp_caps.get("http"))

    @property
    def supports_image_prompt(self) -> bool:
        caps = self._agent_capabilities
        prompt_caps = caps.get("promptCapabilities") or caps.get("prompt_capabilities") or {}
        return bool(isinstance(prompt_caps, dict) and prompt_caps.get("image"))

    async def start(self) -> None:
        """启动 ACP 子进程并完成 initialize 与 session/new 握手。"""
        if self._proc is not None and self._proc.returncode is None and self._session_id:
            return

        allowed, reason = check_external_execution_allowed(elevated=self._config.elevated_override)
        if not allowed:
            raise ElevationBlockedError(reason)

        executable = validate_executable_path(self._config.command)
        abs_cwd = self._config.cwd.resolve()
        abs_cwd.mkdir(parents=True, exist_ok=True)

        env = scrub_subprocess_env(strip_publish_tokens=True)
        popen_kwargs: dict[str, Any] = {
            "stdin": asyncio.subprocess.PIPE,
            "stdout": asyncio.subprocess.PIPE,
            "stderr": asyncio.subprocess.PIPE,
            "cwd": str(abs_cwd),
            "env": env,
        }
        if sys.platform == "win32":
            popen_kwargs["creationflags"] = CREATE_NO_WINDOW

        self._proc = await asyncio.create_subprocess_exec(
            str(executable),
            *self._config.args,
            **popen_kwargs,
        )
        try:
            self._reader_task = asyncio.create_task(self._reader_loop())
            self._stderr_task = asyncio.create_task(self._stderr_loop())

            # 按安全边界不向外部 ACP Agent 声明客户端 fs 或 terminal 执行能力。
            init_res = await self._send_request(
                "initialize",
                {
                    "protocolVersion": 1,
                    "clientCapabilities": {},
                    "clientInfo": {"name": "AALC Angela", "version": self._config.client_version},
                },
                timeout=25.0,
            )
            self._agent_capabilities = (
                init_res.get("agentCapabilities") if isinstance(init_res.get("agentCapabilities"), dict) else {}
            )

            mcp_servers = self._build_mcp_servers_payload()
            session_res = await self._send_request(
                "session/new",
                {
                    "cwd": str(abs_cwd),
                    "mcpServers": mcp_servers,
                },
                timeout=25.0,
            )
            self._session_id = str(session_res.get("sessionId") or "")
            if not self._session_id:
                raise RuntimeError("ACP session/new 未返回有效的 sessionId")
        except BaseException:
            await self.close()
            raise

    def _build_mcp_servers_payload(self) -> list[dict[str, Any]]:
        if not self._config.mcp_http_url or not self._config.mcp_bearer_token:
            return []
        if self.supports_http_mcp:
            return [
                {
                    "type": "http",
                    "name": "aalc",
                    "url": self._config.mcp_http_url,
                    "headers": [
                        {
                            "name": "Authorization",
                            "value": f"Bearer {self._config.mcp_bearer_token}",
                        }
                    ],
                }
            ]
        if self._config.allow_stdio_mcp_fallback and not getattr(sys, "frozen", False):
            # ACP 规范要求 stdio MCP 条目不包含 type 字段，且 env 为 name/value 数组。
            return [
                {
                    "name": "aalc",
                    "command": str(Path(sys.executable).resolve()),
                    "args": [
                        "-m",
                        "module.angela.mcp_stdio",
                        "--url",
                        self._config.mcp_http_url,
                        "--token-env",
                        "AALC_MCP_TOKEN",
                    ],
                    "env": [
                        {
                            "name": "AALC_MCP_TOKEN",
                            "value": self._config.mcp_bearer_token,
                        }
                    ],
                }
            ]
        return []

    async def send_prompt(
        self,
        text: str,
        *,
        images: list[PromptImage] | None = None,
        on_event: Callable[[AgentEvent], None],
    ) -> str:
        """发送一轮用户消息并持续回调流式更新，直至返回 stopReason。"""
        if not self._session_id:
            await self.start()
        self._active_on_event = on_event
        if self._config.mcp_http_url and not self.supports_http_mcp and not self._config.allow_stdio_mcp_fallback:
            on_event(
                AgentEvent(
                    kind="info",
                    text="提示：当前 ACP 代理未声明 HTTP MCP 能力，本次对话将无法直接调用 aalc_* 工具，建议切换 agy 或内置 BYOK。",
                )
            )

        prompt_blocks: list[dict[str, Any]] = [{"type": "text", "text": text}]
        if images and self.supports_image_prompt:
            for img in images:
                prompt_blocks.append(
                    {
                        "type": "image",
                        "mimeType": img.mime_type,
                        "data": img.base64_data,
                    }
                )
        try:
            result = await self._send_request(
                "session/prompt",
                {
                    "sessionId": self._session_id,
                    "prompt": prompt_blocks,
                },
                timeout=600.0,
            )
            stop_reason = str(result.get("stopReason") or "end_turn")
            on_event(AgentEvent(kind="turn_done", stop_reason=stop_reason))
            return stop_reason
        finally:
            self._active_on_event = None

    async def cancel(self) -> None:
        """向 ACP 代理发送 session/cancel 通知，并立即把全部待审批请求置为 cancelled。"""
        for req_id, task in list(self._permission_tasks.items()):
            approval_id = self._permission_approval_ids.pop(req_id, None)
            if approval_id:
                self._approval_gate.resolve(approval_id, approved=False)
            task.cancel()
            await self._send_raw(
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {"outcome": {"outcome": "cancelled"}},
                }
            )
        self._permission_tasks.clear()

        if self._session_id and self._proc is not None and self._proc.returncode is None:
            await self._send_raw(
                {
                    "jsonrpc": "2.0",
                    "method": "session/cancel",
                    "params": {"sessionId": self._session_id},
                }
            )

    async def close(self) -> None:
        """有界终止 ACP 子进程并清理全部挂起请求与后台任务。"""
        try:
            await self.cancel()
        except Exception:
            pass

        for fut in list(self._pending.values()):
            if not fut.done():
                fut.set_exception(RuntimeError("ACP 会话已关闭"))
        self._pending.clear()

        proc = self._proc
        self._proc = None
        self._session_id = ""
        if proc is not None and proc.returncode is None:
            try:
                proc.terminate()
                await asyncio.wait_for(proc.wait(), timeout=3.0)
            except Exception:
                try:
                    proc.kill()
                    await asyncio.wait_for(proc.wait(), timeout=2.0)
                except Exception:
                    pass

        for task in (self._reader_task, self._stderr_task):
            if task is not None and not task.done():
                task.cancel()
        self._reader_task = None
        self._stderr_task = None

    async def _send_raw(self, payload: dict[str, Any]) -> None:
        if self._proc is None or self._proc.stdin is None or self._proc.returncode is not None:
            raise RuntimeError("ACP 子进程未运行")
        encoded = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")
        async with self._write_lock:
            self._proc.stdin.write(encoded)
            await self._proc.stdin.drain()

    async def _send_request(self, method: str, params: dict[str, Any], *, timeout: float) -> dict[str, Any]:
        req_id = self._next_id
        self._next_id += 1
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[dict[str, Any]] = loop.create_future()
        self._pending[req_id] = fut
        try:
            await self._send_raw({"jsonrpc": "2.0", "id": req_id, "method": method, "params": params})
            return await asyncio.wait_for(fut, timeout=timeout)
        finally:
            self._pending.pop(req_id, None)

    async def _stderr_loop(self) -> None:
        assert self._proc is not None and self._proc.stderr is not None
        while True:
            line = await self._proc.stderr.readline()
            if not line:
                break
            text = line.decode("utf-8", errors="replace").strip()
            if text:
                self._stderr_tail.append(text)
                if len(self._stderr_tail) > 50:
                    self._stderr_tail.pop(0)

    async def _reader_loop(self) -> None:
        assert self._proc is not None and self._proc.stdout is not None
        try:
            while True:
                raw = await self._proc.stdout.readline()
                if not raw:
                    break
                line = raw.decode("utf-8", errors="replace").strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(msg, dict):
                    continue
                self._dispatch_incoming(msg)
        finally:
            err_hint = self._stderr_tail[-1] if self._stderr_tail else "ACP 进程意外退出"
            for fut in list(self._pending.values()):
                if not fut.done():
                    fut.set_exception(RuntimeError(err_hint))
            self._pending.clear()

    def _dispatch_incoming(self, msg: dict[str, Any]) -> None:
        # 1. 对我们发出的请求的响应
        if "method" not in msg and "id" in msg:
            req_id = msg.get("id")
            fut = self._pending.get(req_id) if isinstance(req_id, int) else None
            if fut is not None and not fut.done():
                if "error" in msg and msg["error"] is not None:
                    err = msg["error"]
                    err_msg = err.get("message", str(err)) if isinstance(err, dict) else str(err)
                    fut.set_exception(RuntimeError(f"ACP 错误: {err_msg}"))
                else:
                    result = msg.get("result")
                    fut.set_result(result if isinstance(result, dict) else {})
            return

        method = str(msg.get("method") or "")
        params = msg.get("params") if isinstance(msg.get("params"), dict) else {}

        # 2. 流式通知：session/update
        if method == "session/update":
            self._handle_session_update(params)
            return

        # 3. 服务端主动请求：session/request_permission，绝不能阻塞读取循环
        if method == "session/request_permission" and "id" in msg:
            req_id = msg["id"]
            task = asyncio.create_task(self._handle_permission_request(req_id, params))
            self._permission_tasks[req_id] = task
            return

        # 4. 其余未声明的客户端方法（如 fs/* / terminal/*）按能力边界明确拒绝
        if "id" in msg:
            asyncio.create_task(
                self._send_raw(
                    {
                        "jsonrpc": "2.0",
                        "id": msg["id"],
                        "error": {"code": -32601, "message": f"Client capability disabled: {method}"},
                    }
                )
            )

    def _handle_session_update(self, params: dict[str, Any]) -> None:
        callback = self._active_on_event
        if callback is None:
            return
        update = params.get("update") if isinstance(params.get("update"), dict) else params
        kind = str(update.get("sessionUpdate") or update.get("type") or "")

        if kind == "agent_message_chunk":
            content = update.get("content")
            text = content.get("text", "") if isinstance(content, dict) else str(update.get("text", ""))
            if text:
                callback(AgentEvent(kind="text_delta", text=text))
        elif kind == "agent_thought_chunk":
            content = update.get("content")
            text = content.get("text", "") if isinstance(content, dict) else str(update.get("text", ""))
            if text:
                callback(AgentEvent(kind="thought_delta", text=text))
        elif kind in ("tool_call", "tool_call_update"):
            title = str(update.get("title") or update.get("name") or "tool")
            status = str(update.get("status") or "running")
            callback(AgentEvent(kind="tool_status", tool_name=title, tool_status=status))
        elif kind == "plan":
            entries = update.get("entries")
            if isinstance(entries, list):
                steps: list[StepItem] = []
                for idx, item in enumerate(entries):
                    if not isinstance(item, dict):
                        continue
                    raw_status = str(item.get("status") or "pending").lower()
                    mapped = (
                        "done"
                        if raw_status in ("completed", "done")
                        else "in_progress"
                        if raw_status in ("in_progress", "running")
                        else "failed"
                        if raw_status in ("failed", "error")
                        else "pending"
                    )
                    steps.append(
                        StepItem(
                            id=str(item.get("id") or f"step_{idx + 1}"),
                            label=str(item.get("content") or item.get("title") or ""),
                            status=mapped,
                        )
                    )
                if steps:
                    card = StepsCard(title="安吉拉执行步骤", steps=steps)
                    if self._on_card is not None:
                        self._on_card(card)
                    callback(AgentEvent(kind="plan", steps=tuple(steps), card=card))

    async def _handle_permission_request(self, req_id: Any, params: dict[str, Any]) -> None:
        try:
            tool_call = params.get("toolCall") if isinstance(params.get("toolCall"), dict) else {}
            tool_title = str(tool_call.get("title") or tool_call.get("name") or "外部工具调用")
            options = params.get("options") if isinstance(params.get("options"), list) else []

            allow_once_id = ""
            reject_once_id = ""
            reject_fallback_id = ""
            for opt in options:
                if not isinstance(opt, dict):
                    continue
                opt_id = str(opt.get("optionId") or "")
                opt_kind = str(opt.get("kind") or "")
                # 界面仅提供「允许一次」，严格只匹配 allow_once，绝不静默映射为 allow_always。
                if not allow_once_id and opt_kind == "allow_once":
                    allow_once_id = opt_id
                if not reject_once_id and opt_kind == "reject_once":
                    reject_once_id = opt_id
                elif not reject_fallback_id and opt_kind == "reject_always":
                    reject_fallback_id = opt_id

            # 严禁根据外部代理提供的标题子串免审，所有 ACP 权限请求必须经本地可信审批卡片确认。
            card = self._approval_gate.create(
                tool_name=tool_title,
                title=f"ACP 代理权限请求：{tool_title}",
                summary="外部 ACP 代理请求执行操作，请确认是否允许本次执行。",
                risk_level="high",
                details=[
                    KeyValueItem(key="工具", value=tool_title),
                    KeyValueItem(key="单次允许选项", value="可用" if allow_once_id else "不可用（将拒绝）"),
                ],
            )
            self._permission_approval_ids[req_id] = card.approval_id
            if self._on_card is not None:
                self._on_card(card)

            approved, final_status = await asyncio.to_thread(self._approval_gate.wait_and_consume, card.approval_id)
            updated = card.model_copy(
                update={
                    "resolved_status": final_status if final_status in ("approved", "denied", "expired") else "denied"
                }
            )
            if self._on_card is not None:
                self._on_card(updated)

            reject_id = reject_once_id or reject_fallback_id
            if approved and allow_once_id:
                outcome: dict[str, Any] = {"outcome": "selected", "optionId": allow_once_id}
            elif reject_id:
                outcome = {"outcome": "selected", "optionId": reject_id}
            else:
                outcome = {"outcome": "cancelled"}

            await self._send_raw({"jsonrpc": "2.0", "id": req_id, "result": {"outcome": outcome}})
        except asyncio.CancelledError:
            raise
        finally:
            self._permission_tasks.pop(req_id, None)
            self._permission_approval_ids.pop(req_id, None)
