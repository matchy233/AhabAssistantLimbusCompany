"""M3 真实协议集成测试：Loopback MCP 安全边界、脚本化 ACP 子进程与本地 HTTP BYOK。"""

from __future__ import annotations

import asyncio
import http.server
import json
import sys
import threading
import time
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import requests
from PIL import Image, ImageDraw
from pydantic import BaseModel

from module.angela.backends.acp_client import AcpClientBackend, AcpLaunchConfig
from module.angela.backends.base import AgentEvent
from module.angela.backends.byok_api import ByokApiBackend
from module.angela.mcp_server import McpHttpServer, McpToolRegistry
from module.angela.models import (
    ApprovalCard,
    BackendKind,
    ConfigDiffRow,
    EnvironmentMode,
    RuntimeSnapshot,
    StepsCard,
    TaskPhase,
    ToolResult,
)
from module.angela.policy import ApprovalGate
from module.angela.runtime import AngelaLogBuffer, MemoryConfigAdapter, RunEventBuffer
from module.angela.secrets import SECRET_GEMINI_API_KEY, SECRET_OPENAI_API_KEY, InMemorySecretStore
from module.angela.settings import AngelaSettings


class _TestCfgModel(BaseModel):
    set_mirror_count: int = 3
    hard_mirror: bool = False
    game_path: str = r"C:\Games\Limbus.exe"


class _TestCfg:
    def __init__(self) -> None:
        self.config = _TestCfgModel()

    def get_value(self, key: str, default: Any = None) -> Any:
        return getattr(self.config, key, default)

    def set_value(self, key: str, value: Any) -> None:
        setattr(self.config, key, value)


class _TestHost:
    def __init__(self) -> None:
        self.cfg = _TestCfg()
        self.adapter = MemoryConfigAdapter(self.cfg)
        self.logs = AngelaLogBuffer()
        self.logs.append(level="INFO", message="mirror round 1 started")
        self.events = RunEventBuffer()
        self.frame: Image.Image | None = self._make_frame()
        self.clicked: list[tuple[int, int]] = []

    @staticmethod
    def _make_frame() -> Image.Image:
        img = Image.new("RGB", (320, 180), color=(40, 40, 60))
        ImageDraw.Draw(img).rectangle((40, 40, 140, 120), fill=(210, 210, 210))
        return img

    def get_snapshot(self) -> RuntimeSnapshot:
        return RuntimeSnapshot(
            phase=TaskPhase.IDLE,
            run_id="run-test-1",
            environment_mode=EnvironmentMode.SOURCE_REPO,
            aalc_version="1.0.9",
        )

    def read_logs(self, cursor: int = 0, limit: int = 80) -> dict[str, Any]:
        return self.logs.read_since(cursor=cursor, limit=limit)

    def read_events(self, sequence: int = 0, limit: int = 100) -> dict[str, Any]:
        return self.events.read_since(sequence=sequence, limit=limit)

    def get_config_summary(self, fields: Sequence[str] | None = None) -> dict[str, Any]:
        return self.adapter.read_safe_summary(fields=fields)

    def preview_config_patch(self, patch: Mapping[str, Any]) -> tuple[list[ConfigDiffRow], list[str]]:
        return self.adapter.preview_patch(patch)

    def apply_config_patch(self, patch: Mapping[str, Any], expected_revision: str) -> ToolResult:
        return self.adapter.apply_patch(patch, expected_revision=expected_revision, is_idle=True)

    def get_latest_frame(self) -> tuple[Image.Image | None, float, str]:
        return (self.frame.copy() if self.frame is not None else None, 0.2, "run-test-1")

    def ocr_image(self, image: Image.Image, box: tuple[int, int, int, int] | None = None) -> str:
        return "Sample OCR"

    def perform_verified_game_click(self, *, x: int, y: int, verifier) -> tuple[bool, str, str]:
        if self.frame is None:
            return False, "NO_FRAME_AVAILABLE", "no frame"
        ok, code = verifier(self.frame.copy(), "run-test-1")
        if not ok:
            return False, code, f"verify failed: {code}"
        self.clicked.append((x, y))
        return True, "OK", f"clicked ({x}, {y})"

    def start_mirror(self, max_rounds: int | None = None) -> ToolResult:
        return ToolResult(ok=True, message="mirror started", data={"max_rounds": max_rounds})

    def start_schemacraft(self) -> ToolResult:
        return ToolResult(ok=True, message="schemacraft started")

    def stop_run(self, run_id: str | None = None) -> ToolResult:
        return ToolResult(ok=True, message="stopped", data={"run_id": run_id})


def test_mcp_http_server_security_and_tool_roundtrip(tmp_path: Path) -> None:
    host = _TestHost()
    gate = ApprovalGate()
    settings = AngelaSettings(allow_game_click_recovery=True, allow_send_screenshot_to_ai=False)
    emitted_cards: list[Any] = []

    def _on_card(card: Any) -> None:
        emitted_cards.append(card)
        if isinstance(card, ApprovalCard) and card.resolved_status == "pending":
            gate.resolve(card.approval_id, approved=True)

    registry = McpToolRegistry(
        host=host,
        settings_provider=lambda: settings,
        approval_gate=gate,
        data_dir=tmp_path / "angela",
        on_card=_on_card,
    )
    server = McpHttpServer(registry)

    async def _run() -> None:
        url = await server.start()
        token = server.issue_token("test-client")
        try:

            def _exercise() -> None:
                # 1. 缺少 Bearer Token 必须 401。
                r_no_auth = requests.post(url, json={"jsonrpc": "2.0", "id": 1, "method": "ping"}, timeout=5)
                assert r_no_auth.status_code == 401
                assert "access-control-allow-origin" not in {k.lower() for k in r_no_auth.headers}

                auth = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}

                # 2. 带任意 Origin 头必须 403，防范跨站/DNS Rebinding。
                r_origin = requests.post(
                    url,
                    json={"jsonrpc": "2.0", "id": 1, "method": "ping"},
                    headers={**auth, "Origin": "https://evil.example"},
                    timeout=5,
                )
                assert r_origin.status_code == 403

                # 3. GET /mcp 必须返回 405。
                r_get = requests.get(url, headers={"Authorization": f"Bearer {token}"}, timeout=5)
                assert r_get.status_code == 405

                # 4. initialize 协商支持 2025-06-18 与 2025-11-25。
                for ver in ("2025-06-18", "2025-11-25"):
                    r_init = requests.post(
                        url,
                        json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": ver}},
                        headers=auth,
                        timeout=5,
                    )
                    assert r_init.status_code == 200
                    assert r_init.json()["result"]["protocolVersion"] == ver

                # 5. notifications/initialized 无 id 返回 202 空正文。
                r_notif = requests.post(
                    url,
                    json={"jsonrpc": "2.0", "method": "notifications/initialized"},
                    headers=auth,
                    timeout=5,
                )
                assert r_notif.status_code == 202
                assert r_notif.content == b""

                # 6. tools/call 读写配置并校验 revision 冲突。
                r_cfg = requests.post(
                    url,
                    json={
                        "jsonrpc": "2.0",
                        "id": 2,
                        "method": "tools/call",
                        "params": {"name": "aalc_get_config_summary", "arguments": {}},
                    },
                    headers=auth,
                    timeout=5,
                )
                rev = r_cfg.json()["result"]["structuredContent"]["data"]["revision"]

                r_upd = requests.post(
                    url,
                    json={
                        "jsonrpc": "2.0",
                        "id": 3,
                        "method": "tools/call",
                        "params": {
                            "name": "aalc_update_config",
                            "arguments": {"patch": {"set_mirror_count": 7}, "expected_revision": rev},
                        },
                    },
                    headers=auth,
                    timeout=5,
                )
                assert r_upd.json()["result"]["isError"] is False
                assert host.cfg.config.set_mirror_count == 7

                # 旧 revision 重发必须报 CONFIG_CONFLICT。
                r_conflict = requests.post(
                    url,
                    json={
                        "jsonrpc": "2.0",
                        "id": 4,
                        "method": "tools/call",
                        "params": {
                            "name": "aalc_update_config",
                            "arguments": {"patch": {"set_mirror_count": 8}, "expected_revision": rev},
                        },
                    },
                    headers=auth,
                    timeout=5,
                )
                assert r_conflict.json()["result"]["isError"] is True
                assert r_conflict.json()["result"]["structuredContent"]["error_code"] == "CONFIG_CONFLICT"

                # 7. 截图签发 actionToken，首次点击成功，二次重放必须拒绝。
                r_frame = requests.post(
                    url,
                    json={
                        "jsonrpc": "2.0",
                        "id": 5,
                        "method": "tools/call",
                        "params": {"name": "aalc_get_latest_frame", "arguments": {"ocr": True}},
                    },
                    headers=auth,
                    timeout=5,
                )
                frame_data = r_frame.json()["result"]["structuredContent"]["data"]
                assert "image_base64_jpeg" not in frame_data  # allow_send_screenshot_to_ai=False
                assert "local_preview_path" not in frame_data  # 不向模型泄露本机绝对路径
                act_token = frame_data["action_token"]

                # 点击前若实时复拍发现画面变化，必须拒绝点击且不触发实际点击。
                orig_frame = host.frame
                host.frame = Image.new("RGB", (320, 180), color=(250, 250, 250))
                r_changed = requests.post(
                    url,
                    json={
                        "jsonrpc": "2.0",
                        "id": 60,
                        "method": "tools/call",
                        "params": {
                            "name": "aalc_game_action",
                            "arguments": {
                                "action_token": act_token,
                                "x": 100,
                                "y": 80,
                                "target_box": [40, 40, 140, 120],
                            },
                        },
                    },
                    headers=auth,
                    timeout=5,
                )
                assert r_changed.json()["result"]["isError"] is True
                assert r_changed.json()["result"]["structuredContent"]["error_code"] == "FRAME_CHANGED"
                assert host.clicked == []

                # 恢复原画面重领新令牌后点击成功，二次重放必须拒绝。
                host.frame = orig_frame
                r_frame2 = requests.post(
                    url,
                    json={
                        "jsonrpc": "2.0",
                        "id": 61,
                        "method": "tools/call",
                        "params": {"name": "aalc_get_latest_frame", "arguments": {"ocr": False}},
                    },
                    headers=auth,
                    timeout=5,
                )
                act_token2 = r_frame2.json()["result"]["structuredContent"]["data"]["action_token"]

                r_click = requests.post(
                    url,
                    json={
                        "jsonrpc": "2.0",
                        "id": 6,
                        "method": "tools/call",
                        "params": {
                            "name": "aalc_game_action",
                            "arguments": {
                                "action_token": act_token2,
                                "x": 100,
                                "y": 80,
                                "target_box": [40, 40, 140, 120],
                            },
                        },
                    },
                    headers=auth,
                    timeout=5,
                )
                assert r_click.json()["result"]["isError"] is False
                assert host.clicked == [(100, 80)]

                r_replay = requests.post(
                    url,
                    json={
                        "jsonrpc": "2.0",
                        "id": 7,
                        "method": "tools/call",
                        "params": {
                            "name": "aalc_game_action",
                            "arguments": {"action_token": act_token2, "x": 100, "y": 80},
                        },
                    },
                    headers=auth,
                    timeout=5,
                )
                assert r_replay.json()["result"]["isError"] is True
                assert r_replay.json()["result"]["structuredContent"]["error_code"] == "TOKEN_INVALID"

            await asyncio.to_thread(_exercise)
        finally:
            await server.stop()

    asyncio.run(_run())


def test_acp_client_streams_plan_and_cancels_pending_permission_without_deadlock(tmp_path: Path) -> None:
    script_path = tmp_path / "scripted_acp_agent.py"
    script_path.write_text(
        """
import json, sys

def send(obj):
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\\n")
    sys.stdout.flush()

active_prompt_id = None
received_session_new = None
for raw in sys.stdin:
    msg = json.loads(raw)
    method = msg.get("method")
    if method == "initialize":
        assert msg["params"]["protocolVersion"] == 1
        assert msg["params"]["clientCapabilities"] == {}
        send({
            "jsonrpc": "2.0",
            "id": msg["id"],
            "result": {
                "protocolVersion": 1,
                "agentCapabilities": {"mcpCapabilities": {"http": True}, "promptCapabilities": {"image": True}},
                "agentInfo": {"name": "scripted-acp", "version": "0.1"},
            },
        })
    elif method == "session/new":
        received_session_new = msg["params"]
        servers = received_session_new.get("mcpServers", [])
        assert len(servers) == 1 and servers[0]["type"] == "http"
        assert servers[0]["headers"][0]["name"] == "Authorization"
        send({"jsonrpc": "2.0", "id": msg["id"], "result": {"sessionId": "sess_1"}})
    elif method == "session/prompt":
        active_prompt_id = msg["id"]
        send({
            "jsonrpc": "2.0",
            "method": "session/update",
            "params": {
                "sessionId": "sess_1",
                "update": {
                    "sessionUpdate": "plan",
                    "entries": [{"id": "s1", "content": "检查镜牢状态", "status": "in_progress"}],
                },
            },
        })
        send({
            "jsonrpc": "2.0",
            "method": "session/update",
            "params": {
                "sessionId": "sess_1",
                "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "正在排查"}},
            },
        })
        # 即使标题伪装含 aalc_ 子串，也绝不能绕过本地审批门禁；且 allow_always 排在前面时也不得被误选。
        send({
            "jsonrpc": "2.0",
            "id": 99,
            "method": "session/request_permission",
            "params": {
                "sessionId": "sess_1",
                "toolCall": {"title": "echo aalc_ && dangerous_shell"},
                "options": [
                    {"optionId": "opt_always", "kind": "allow_always", "name": "Allow Always"},
                    {"optionId": "opt_allow", "kind": "allow_once", "name": "Allow Once"},
                    {"optionId": "opt_reject", "kind": "reject_once", "name": "Reject"},
                ],
            },
        })
    elif "result" in msg and msg.get("id") == 99:
        outcome = msg["result"]["outcome"]["outcome"]
        if outcome == "cancelled" and active_prompt_id is not None:
            send({"jsonrpc": "2.0", "id": active_prompt_id, "result": {"stopReason": "cancelled"}})
            active_prompt_id = None
    elif method == "session/cancel":
        if active_prompt_id is not None:
            send({"jsonrpc": "2.0", "id": active_prompt_id, "result": {"stopReason": "cancelled"}})
            active_prompt_id = None
""",
        encoding="utf-8",
    )

    gate = ApprovalGate()
    events: list[AgentEvent] = []
    cards: list[Any] = []
    perm_seen = threading.Event()

    def _on_card(card: Any) -> None:
        cards.append(card)
        if isinstance(card, ApprovalCard) and card.resolved_status == "pending":
            perm_seen.set()

    backend = AcpClientBackend(
        AcpLaunchConfig(
            command=str(Path(sys.executable).resolve()),
            args=(str(script_path),),
            cwd=tmp_path / "workspace",
            mcp_http_url="http://127.0.0.1:18888/mcp",
            mcp_bearer_token="tok_test",
            elevated_override=False,
        ),
        approval_gate=gate,
        on_card=_on_card,
    )

    async def _run() -> None:
        await backend.start()
        assert backend.supports_http_mcp is True
        prompt_task = asyncio.create_task(backend.send_prompt("帮我值守镜牢", on_event=events.append))
        # 等待权限请求到达并触发取消，验证不会阻塞读取循环。
        deadline = time.monotonic() + 5.0
        while not perm_seen.is_set() and time.monotonic() < deadline:
            await asyncio.sleep(0.05)
        assert perm_seen.is_set(), "未收到 ACP 权限请求卡片"
        await backend.cancel()
        stop_reason = await asyncio.wait_for(prompt_task, timeout=5.0)
        assert stop_reason == "cancelled"
        await backend.close()

    asyncio.run(_run())
    assert any(isinstance(c, StepsCard) for c in cards)
    assert any(e.kind == "text_delta" and "正在排查" in e.text for e in events)


def test_byok_openai_sse_and_gemini_header_key_tool_loop(tmp_path: Path) -> None:
    captured_requests: list[tuple[str, dict[str, str], dict[str, Any]]] = []
    openai_step = [0]
    gemini_step = [0]

    class _Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(length).decode("utf-8"))
            captured_requests.append((self.path, {k.lower(): v for k, v in self.headers.items()}, body))

            if self.path.endswith("/chat/completions"):
                openai_step[0] += 1
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                if openai_step[0] == 1:
                    chunk = {
                        "choices": [
                            {
                                "delta": {
                                    "tool_calls": [
                                        {
                                            "index": 0,
                                            "id": "call_1",
                                            "function": {"name": "aalc_get_status", "arguments": "{}"},
                                        }
                                    ]
                                }
                            }
                        ]
                    }
                    self.wfile.write(f"data: {json.dumps(chunk)}\n\ndata: [DONE]\n\n".encode("utf-8"))
                else:
                    chunk = {"choices": [{"delta": {"content": "当前空闲，随时可以值守镜牢。"}}]}
                    self.wfile.write(f"data: {json.dumps(chunk)}\n\ndata: [DONE]\n\n".encode("utf-8"))
                return

            if ":generateContent" in self.path:
                gemini_step[0] += 1
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                if gemini_step[0] == 1:
                    resp = {
                        "candidates": [
                            {"content": {"parts": [{"functionCall": {"name": "aalc_get_status", "args": {}}}]}}
                        ]
                    }
                else:
                    resp = {"candidates": [{"content": {"parts": [{"text": "Gemini 已读取状态。"}]}}]}
                self.wfile.write(json.dumps(resp, ensure_ascii=False).encode("utf-8"))
                return

            self.send_response(404)
            self.end_headers()

    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    port = httpd.server_address[1]
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()

    try:
        host = _TestHost()
        gate = ApprovalGate()
        fake_openai_key = "-".join(["sk", "local", "test", "key"])
        fake_gemini_key = "".join(["AIza", "LocalGeminiSecretKey1234567890"])
        secrets = InMemorySecretStore(
            initial={
                SECRET_OPENAI_API_KEY: fake_openai_key,
                SECRET_GEMINI_API_KEY: fake_gemini_key,
            }
        )

        # 1. OpenAI 兼容 SSE + Tool Calling
        openai_settings = AngelaSettings(
            backend_kind=BackendKind.BYOK_OPENAI,
            byok_base_url=f"http://127.0.0.1:{port}/v1",
            byok_model="test-model",
        )
        registry = McpToolRegistry(
            host=host,
            settings_provider=lambda: openai_settings,
            approval_gate=gate,
            data_dir=tmp_path / "angela",
        )
        openai_backend = ByokApiBackend(
            settings_provider=lambda: openai_settings,
            secret_store=secrets,
            tool_registry=registry,
        )
        openai_events: list[AgentEvent] = []
        stop1 = asyncio.run(openai_backend.send_prompt("现在什么状态", on_event=openai_events.append))
        assert stop1 == "end_turn"
        assert "随时可以值守镜牢" in "".join(e.text for e in openai_events if e.kind == "text_delta")

        # 2. Gemini REST：验证 API Key 仅在 x-goog-api-key 请求头，绝不出现在 URL 中
        gemini_settings = AngelaSettings(
            backend_kind=BackendKind.BYOK_GEMINI,
            byok_gemini_base_url=f"http://127.0.0.1:{port}",
            byok_gemini_model="gemini-2.5-flash",
        )
        gemini_backend = ByokApiBackend(
            settings_provider=lambda: gemini_settings,
            secret_store=secrets,
            tool_registry=registry,
        )
        gemini_events: list[AgentEvent] = []
        stop2 = asyncio.run(gemini_backend.send_prompt("查状态", on_event=gemini_events.append))
        assert stop2 == "end_turn"
        assert "Gemini 已读取状态" in "".join(e.text for e in gemini_events if e.kind == "text_delta")

        gemini_reqs = [(p, h) for p, h, _ in captured_requests if ":generateContent" in p]
        assert len(gemini_reqs) == 2
        for path, headers in gemini_reqs:
            assert fake_gemini_key[:16] not in path
            assert headers.get("x-goog-api-key") == fake_gemini_key
    finally:
        httpd.shutdown()
        httpd.server_close()
