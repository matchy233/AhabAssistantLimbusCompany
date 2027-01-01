"""BYOK 直连 LLM 后端：支持 OpenAI 兼容 SSE 流式与 Gemini REST（x-goog-api-key 请求头）。"""

from __future__ import annotations

import asyncio
import json
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

import requests

from module.angela.backends.base import AgentEvent, PromptImage
from module.angela.mcp_server import McpToolRegistry
from module.angela.models import BackendKind
from module.angela.secrets import SECRET_GEMINI_API_KEY, SECRET_OPENAI_API_KEY, SecretStore
from module.angela.settings import AngelaSettings

MAX_TOOL_STEPS = 12


def load_bundled_skill_prompt(*, repo_root: Path | None = None) -> str:
    """读取随包发布的 SKILL.md 作为安吉拉默认系统提示词基础。"""
    base = Path(__file__).resolve().parents[3] if repo_root is None else repo_root
    candidates = (
        base / "assets" / "agent" / "skills" / "aalc-angela" / "SKILL.md",
        Path("assets/agent/skills/aalc-angela/SKILL.md"),
    )
    for path in candidates:
        if path.is_file():
            try:
                return path.read_text(encoding="utf-8")
            except OSError:
                continue
    return (
        "你是 AALC 内置助手「安吉拉」。优先调用 aalc_* 工具读取状态、日志与配置后再行动；"
        "遵循单任务槽与人工审批边界，不要尝试绕过安全限制。"
    )


class ByokApiBackend:
    """使用 requests 直接对接 OpenAI 兼容或 Gemini API，并在进程内复用 McpToolRegistry。"""

    def __init__(
        self,
        *,
        settings_provider: Callable[[], AngelaSettings],
        secret_store: SecretStore,
        tool_registry: McpToolRegistry,
        system_prompt: str | None = None,
        request_timeout: float = 90.0,
    ) -> None:
        self._settings_provider = settings_provider
        self._secret_store = secret_store
        self._tools = tool_registry
        self._system_prompt = system_prompt or load_bundled_skill_prompt()
        self._timeout = request_timeout
        self._cancel_event = threading.Event()
        self._history: list[dict[str, Any]] = []

    async def start(self) -> None:
        """校验当前 BYOK 模式是否已配置凭据与模型。"""
        settings = self._settings_provider()
        if settings.backend_kind == BackendKind.BYOK_GEMINI:
            if not self._secret_store.get(SECRET_GEMINI_API_KEY):
                raise RuntimeError("未配置 Gemini API Key，请在设置中填写或设置 GEMINI_API_KEY。")
        elif settings.backend_kind == BackendKind.BYOK_OPENAI:
            if not settings.byok_base_url.strip():
                raise RuntimeError("未配置 OpenAI 兼容接口 Base URL。")

    async def send_prompt(
        self,
        text: str,
        *,
        images: list[PromptImage] | None = None,
        on_event: Callable[[AgentEvent], None],
    ) -> str:
        """执行一轮带多步工具调用的 BYOK 对话。"""
        self._cancel_event.clear()
        settings = self._settings_provider()
        if settings.backend_kind == BackendKind.BYOK_GEMINI:
            stop_reason = await asyncio.to_thread(self._run_gemini_turn, settings, text, images or [], on_event)
        else:
            stop_reason = await asyncio.to_thread(self._run_openai_turn, settings, text, images or [], on_event)
        on_event(AgentEvent(kind="turn_done", stop_reason=stop_reason))
        return stop_reason

    async def cancel(self) -> None:
        """触发协作取消标记，中断后续流式读取与工具循环。"""
        self._cancel_event.set()

    async def close(self) -> None:
        """清理对话状态并设置取消标记。"""
        self._cancel_event.set()

    def clear_history(self) -> None:
        """清空多轮上下文历史。"""
        self._history.clear()

    def _openai_tool_defs(self) -> list[dict[str, Any]]:
        return [
            {
                "type": "function",
                "function": {
                    "name": item["name"],
                    "description": item["description"],
                    "parameters": item["inputSchema"],
                },
            }
            for item in self._tools.list_tool_schemas()
        ]

    def _run_openai_turn(
        self,
        settings: AngelaSettings,
        text: str,
        images: list[PromptImage],
        on_event: Callable[[AgentEvent], None],
    ) -> str:
        api_key = self._secret_store.get(SECRET_OPENAI_API_KEY)
        base_url = settings.byok_base_url.rstrip("/")
        url = f"{base_url}/chat/completions"

        headers = {"Content-Type": "application/json", "Accept": "text/event-stream, application/json"}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"

        if images and settings.allow_send_screenshot_to_ai:
            content: Any = [{"type": "text", "text": text}]
            for img in images:
                content.append(
                    {"type": "image_url", "image_url": {"url": f"data:{img.mime_type};base64,{img.base64_data}"}}
                )
        else:
            content = text

        if not self._history:
            self._history.append({"role": "system", "content": self._system_prompt})
        self._history.append({"role": "user", "content": content})

        tools_payload = self._openai_tool_defs()

        for _step in range(MAX_TOOL_STEPS):
            if self._cancel_event.is_set():
                return "cancelled"
            body = {
                "model": settings.byok_model,
                "messages": self._history,
                "tools": tools_payload,
                "stream": True,
            }
            resp = requests.post(url, json=body, headers=headers, stream=True, timeout=self._timeout)
            try:
                if resp.status_code >= 400:
                    raise RuntimeError(f"BYOK API 返回错误 HTTP {resp.status_code}: {resp.text[:300]}")
                content_type = (resp.headers.get("Content-Type") or "").lower()
                if "text/event-stream" in content_type:
                    assistant_text, tool_calls = self._consume_openai_sse(resp, on_event)
                else:
                    assistant_text, tool_calls = self._consume_openai_json(resp.json(), on_event)
            finally:
                resp.close()

            if self._cancel_event.is_set():
                return "cancelled"

            assistant_msg: dict[str, Any] = {"role": "assistant", "content": assistant_text or ""}
            if tool_calls:
                assistant_msg["tool_calls"] = tool_calls
            self._history.append(assistant_msg)

            if not tool_calls:
                return "end_turn"

            for call in tool_calls:
                if self._cancel_event.is_set():
                    return "cancelled"
                fn = call.get("function") or {}
                tool_name = str(fn.get("name") or "")
                raw_args = str(fn.get("arguments") or "{}")
                try:
                    parsed_args = json.loads(raw_args) if raw_args.strip() else {}
                except json.JSONDecodeError:
                    parsed_args = {}
                on_event(AgentEvent(kind="tool_status", tool_name=tool_name, tool_status="running"))
                result = self._tools.call_tool(tool_name, parsed_args if isinstance(parsed_args, dict) else {})
                on_event(
                    AgentEvent(
                        kind="tool_status",
                        tool_name=tool_name,
                        tool_status="completed" if result.ok else "failed",
                    )
                )
                self._history.append(
                    {
                        "role": "tool",
                        "tool_call_id": str(call.get("id") or f"call_{tool_name}"),
                        "content": json.dumps(
                            {
                                "ok": result.ok,
                                "error_code": result.error_code.value if result.error_code else None,
                                "message": result.message,
                                "data": result.data,
                            },
                            ensure_ascii=False,
                        ),
                    }
                )
        return "max_steps"

    def _consume_openai_sse(
        self,
        resp: requests.Response,
        on_event: Callable[[AgentEvent], None],
    ) -> tuple[str, list[dict[str, Any]]]:
        chunks: list[str] = []
        acc_calls: dict[int, dict[str, Any]] = {}
        for raw_line in resp.iter_lines(decode_unicode=True):
            if self._cancel_event.is_set():
                break
            if not raw_line:
                continue
            line = raw_line.strip()
            if not line.startswith("data:"):
                continue
            data_str = line[5:].strip()
            if data_str == "[DONE]":
                break
            try:
                event = json.loads(data_str)
            except json.JSONDecodeError:
                continue
            choices = event.get("choices") or []
            if not choices:
                continue
            delta = choices[0].get("delta") or {}
            piece = delta.get("content")
            if isinstance(piece, str) and piece:
                chunks.append(piece)
                on_event(AgentEvent(kind="text_delta", text=piece))
            for tc in delta.get("tool_calls") or []:
                idx = int(tc.get("index", 0))
                entry = acc_calls.setdefault(
                    idx,
                    {"id": "", "type": "function", "function": {"name": "", "arguments": ""}},
                )
                if tc.get("id"):
                    entry["id"] = str(tc["id"])
                fn = tc.get("function") or {}
                if fn.get("name"):
                    entry["function"]["name"] += str(fn["name"])
                if fn.get("arguments"):
                    entry["function"]["arguments"] += str(fn["arguments"])
        ordered = [acc_calls[idx] for idx in sorted(acc_calls)]
        return "".join(chunks), ordered

    @staticmethod
    def _consume_openai_json(
        payload: dict[str, Any],
        on_event: Callable[[AgentEvent], None],
    ) -> tuple[str, list[dict[str, Any]]]:
        choices = payload.get("choices") or []
        if not choices:
            return "", []
        msg = choices[0].get("message") or {}
        text = str(msg.get("content") or "")
        if text:
            on_event(AgentEvent(kind="text_delta", text=text))
        raw_calls = msg.get("tool_calls") or []
        return text, raw_calls if isinstance(raw_calls, list) else []

    def _run_gemini_turn(
        self,
        settings: AngelaSettings,
        text: str,
        images: list[PromptImage],
        on_event: Callable[[AgentEvent], None],
    ) -> str:
        api_key = self._secret_store.get(SECRET_GEMINI_API_KEY)
        if not api_key:
            raise RuntimeError("未配置 Gemini API Key。")
        base = settings.byok_gemini_base_url.rstrip("/")
        # 严格把 Gemini API Key 放在 x-goog-api-key 请求头，绝不放进 URL 防止进异常日志。
        url = f"{base}/v1beta/models/{settings.byok_gemini_model}:generateContent"
        headers = {
            "Content-Type": "application/json",
            "x-goog-api-key": api_key,
        }

        user_parts: list[dict[str, Any]] = [{"text": text}]
        if images and settings.allow_send_screenshot_to_ai:
            for img in images:
                user_parts.append({"inlineData": {"mimeType": img.mime_type, "data": img.base64_data}})
        self._history.append({"role": "user", "parts": user_parts})

        declarations = [
            {
                "name": item["name"],
                "description": item["description"],
                "parameters": _sanitize_gemini_schema(item["inputSchema"]),
            }
            for item in self._tools.list_tool_schemas()
        ]

        for _step in range(MAX_TOOL_STEPS):
            if self._cancel_event.is_set():
                return "cancelled"
            body = {
                "systemInstruction": {"parts": [{"text": self._system_prompt}]},
                "contents": [m for m in self._history if m.get("role") in ("user", "model")],
                "tools": [{"functionDeclarations": declarations}],
            }
            resp = requests.post(url, json=body, headers=headers, timeout=self._timeout)
            try:
                if resp.status_code >= 400:
                    raise RuntimeError(f"Gemini API 返回错误 HTTP {resp.status_code}: {resp.text[:300]}")
                data = resp.json()
            finally:
                resp.close()

            candidates = data.get("candidates") or []
            if not candidates:
                return "end_turn"
            content = candidates[0].get("content") or {}
            parts = content.get("parts") or []
            self._history.append({"role": "model", "parts": parts})

            function_calls: list[dict[str, Any]] = []
            for part in parts:
                if isinstance(part, dict) and part.get("text"):
                    on_event(AgentEvent(kind="text_delta", text=str(part["text"])))
                if isinstance(part, dict) and isinstance(part.get("functionCall"), dict):
                    function_calls.append(part["functionCall"])

            if not function_calls:
                return "end_turn"

            response_parts: list[dict[str, Any]] = []
            for call in function_calls:
                if self._cancel_event.is_set():
                    return "cancelled"
                tool_name = str(call.get("name") or "")
                tool_args = call.get("args") if isinstance(call.get("args"), dict) else {}
                on_event(AgentEvent(kind="tool_status", tool_name=tool_name, tool_status="running"))
                result = self._tools.call_tool(tool_name, tool_args)
                on_event(
                    AgentEvent(
                        kind="tool_status",
                        tool_name=tool_name,
                        tool_status="completed" if result.ok else "failed",
                    )
                )
                response_parts.append(
                    {
                        "functionResponse": {
                            "name": tool_name,
                            "response": {
                                "ok": result.ok,
                                "error_code": result.error_code.value if result.error_code else None,
                                "message": result.message,
                                "data": result.data,
                            },
                        }
                    }
                )
            self._history.append({"role": "user", "parts": response_parts})
        return "max_steps"


def _sanitize_gemini_schema(schema: dict[str, Any]) -> dict[str, Any]:
    """裁剪 Gemini FunctionDeclaration 不支持的 JSON Schema 字段（如 additionalProperties/default）。"""
    cleaned: dict[str, Any] = {}
    for key, value in schema.items():
        if key in ("additionalProperties", "default", "minItems", "maxItems", "minimum", "maximum"):
            continue
        if key == "properties" and isinstance(value, dict):
            cleaned[key] = {k: _sanitize_gemini_schema(v) if isinstance(v, dict) else v for k, v in value.items()}
        elif isinstance(value, dict):
            cleaned[key] = _sanitize_gemini_schema(value)
        else:
            cleaned[key] = value
    return cleaned
