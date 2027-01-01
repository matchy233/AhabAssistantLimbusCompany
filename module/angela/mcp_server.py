"""安吉拉 MCP 工具注册表与加固的本机 Streamable HTTP (2025-06-18 / 2025-11-25) 服务端。"""

from __future__ import annotations

import asyncio
import base64
import hmac
import io
import json
import secrets
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from module.angela.models import (
    ApprovalCard,
    CardAction,
    EvidenceCard,
    KeyValueItem,
    MetricItem,
    PermissionMode,
    StatusCard,
    ToolErrorCode,
    ToolResult,
    UiCard,
)
from module.angela.policy import ActionTokenStore, ApprovalGate
from module.angela.redaction import mask_screenshot_uid, redact_text
from module.angela.runtime import RuntimeHost
from module.angela.settings import AngelaSettings, resolve_angela_data_dir

SUPPORTED_MCP_PROTOCOL_VERSIONS = ("2025-11-25", "2025-06-18")
DEFAULT_MCP_PROTOCOL_VERSION = "2025-11-25"
MAX_HTTP_BODY_BYTES = 2 * 1024 * 1024
MAX_HEADER_BYTES = 64 * 1024


@dataclass(frozen=True)
class ToolSpec:
    """单个 MCP 工具的元信息、参数 Schema 与处理函数。"""

    name: str
    description: str
    input_schema: dict[str, Any]
    handler: Callable[[dict[str, Any]], ToolResult]


class McpToolRegistry:
    """统一管理全部 aalc_* 工具与单点审批门禁，供 MCP 与内置 BYOK 共用。"""

    def __init__(
        self,
        *,
        host: RuntimeHost,
        settings_provider: Callable[[], AngelaSettings],
        approval_gate: ApprovalGate,
        action_tokens: ActionTokenStore | None = None,
        data_dir: Path | None = None,
        on_card: Callable[[UiCard], None] | None = None,
        watchdog_handlers: dict[str, Callable[[dict[str, Any]], ToolResult]] | None = None,
        diagnostic_handlers: dict[str, Callable[[dict[str, Any]], ToolResult]] | None = None,
    ) -> None:
        self._host = host
        self._settings_provider = settings_provider
        self._approval_gate = approval_gate
        self._action_tokens = action_tokens or ActionTokenStore()
        self._data_dir = resolve_angela_data_dir(data_dir=data_dir)
        self._on_card = on_card
        self._watchdog_handlers: dict[str, Callable[[dict[str, Any]], ToolResult]] = dict(watchdog_handlers or {})
        self._diagnostic_handlers: dict[str, Callable[[dict[str, Any]], ToolResult]] = dict(diagnostic_handlers or {})
        self._tools: dict[str, ToolSpec] = {}
        self._register_default_tools()

    def register_watchdog_handlers(self, handlers: dict[str, Callable[[dict[str, Any]], ToolResult]]) -> None:
        """注入值守引擎处理器，保持协议层与任务编排层解耦。"""
        self._watchdog_handlers.update(handlers)

    def register_diagnostic_handlers(self, handlers: dict[str, Callable[[dict[str, Any]], ToolResult]]) -> None:
        """注入诊断、一键报 bug 与一键 PR 处理器。"""
        self._diagnostic_handlers.update(handlers)

    def _emit_card(self, card: UiCard) -> None:
        if self._on_card is not None:
            self._on_card(card)

    def _require_approval(
        self,
        *,
        tool_name: str,
        title: str,
        summary: str,
        risk_level: str = "medium",
        details: list[KeyValueItem] | None = None,
        diff_rows=None,
    ) -> tuple[bool, ApprovalCard]:
        card = self._approval_gate.create(
            tool_name=tool_name,
            title=title,
            summary=summary,
            risk_level=risk_level,
            details=details,
            diff_rows=diff_rows,
        )
        self._emit_card(card)
        approved, final_status = self._approval_gate.wait_and_consume(card.approval_id)
        updated = card.model_copy(
            update={"resolved_status": final_status if final_status in ("approved", "denied", "expired") else "denied"}
        )
        self._emit_card(updated)
        return approved, updated

    def list_tool_schemas(self) -> list[dict[str, Any]]:
        """返回符合 MCP tools/list 规范的工具定义列表。"""
        return [
            {
                "name": spec.name,
                "description": spec.description,
                "inputSchema": spec.input_schema,
            }
            for spec in self._tools.values()
        ]

    def call_tool(self, name: str, arguments: dict[str, Any] | None = None) -> ToolResult:
        """按名称调用受控工具，自动广播可信卡片并返回统一 ToolResult。"""
        spec = self._tools.get(name)
        if spec is None:
            return ToolResult(
                ok=False,
                error_code=ToolErrorCode.INVALID_ARGUMENT,
                message=f"未知工具: {name}",
                recoverable=False,
            )
        try:
            result = spec.handler(dict(arguments or {}))
        except Exception as exc:
            return ToolResult(
                ok=False,
                error_code=ToolErrorCode.INTERNAL_ERROR,
                message=f"工具 {name} 执行异常: {exc}",
                recoverable=False,
            )
        for card in result.cards:
            self._emit_card(card)
        return result

    def _register_default_tools(self) -> None:
        specs = (
            ToolSpec(
                name="aalc_get_status",
                description="读取 AALC 当前运行状态、任务类型、值守状态、版本号与运行环境（源码态/打包态）。",
                input_schema={"type": "object", "properties": {}, "additionalProperties": False},
                handler=self._tool_get_status,
            ),
            ToolSpec(
                name="aalc_get_logs",
                description="按游标分页读取 AALC 脱敏后的近期运行日志。",
                input_schema={
                    "type": "object",
                    "properties": {
                        "cursor": {"type": "integer", "minimum": 0, "default": 0},
                        "limit": {"type": "integer", "minimum": 1, "maximum": 200, "default": 80},
                    },
                    "additionalProperties": False,
                },
                handler=self._tool_get_logs,
            ),
            ToolSpec(
                name="aalc_get_events",
                description="按序号读取独立结构化运行事件（含阶段、进度与退出原因）。",
                input_schema={
                    "type": "object",
                    "properties": {
                        "sequence": {"type": "integer", "minimum": 0, "default": 0},
                        "limit": {"type": "integer", "minimum": 1, "maximum": 200, "default": 100},
                    },
                    "additionalProperties": False,
                },
                handler=self._tool_get_events,
            ),
            ToolSpec(
                name="aalc_get_config_summary",
                description="读取安全白名单内的业务配置字段及当前内存 revision（不含路径或密钥）。",
                input_schema={
                    "type": "object",
                    "properties": {
                        "fields": {"type": "array", "items": {"type": "string"}},
                    },
                    "additionalProperties": False,
                },
                handler=self._tool_get_config_summary,
            ),
            ToolSpec(
                name="aalc_get_latest_frame",
                description="只读读取内存缓存的最近一帧游戏画面（零副作用），自动遮挡 UID，可选 OCR，并签发 60 秒帧绑定 actionToken。",
                input_schema={
                    "type": "object",
                    "properties": {
                        "ocr": {"type": "boolean", "default": False},
                        "ocr_box": {
                            "type": "array",
                            "items": {"type": "integer"},
                            "minItems": 4,
                            "maxItems": 4,
                        },
                    },
                    "additionalProperties": False,
                },
                handler=self._tool_get_latest_frame,
            ),
            ToolSpec(
                name="aalc_start_task",
                description="显式单向启动定向镜牢 (mirror) 或图式构筑 (schemacraft)，不触发日常/购体/关机。",
                input_schema={
                    "type": "object",
                    "properties": {
                        "target": {"type": "string", "enum": ["mirror", "schemacraft"]},
                        "max_rounds": {"type": "integer", "minimum": 1, "maximum": 999},
                    },
                    "required": ["target"],
                    "additionalProperties": False,
                },
                handler=self._tool_start_task,
            ),
            ToolSpec(
                name="aalc_stop_task",
                description="幂等请求协作停止当前托管任务。",
                input_schema={
                    "type": "object",
                    "properties": {"run_id": {"type": "string"}},
                    "additionalProperties": False,
                },
                handler=self._tool_stop_task,
            ),
            ToolSpec(
                name="aalc_update_config",
                description="仅在空闲态下按白名单与内存 expected_revision 原子更新业务配置（始终需用户审批）。",
                input_schema={
                    "type": "object",
                    "properties": {
                        "patch": {"type": "object"},
                        "expected_revision": {"type": "string"},
                        "reason": {"type": "string"},
                    },
                    "required": ["patch", "expected_revision"],
                    "additionalProperties": False,
                },
                handler=self._tool_update_config,
            ),
            ToolSpec(
                name="aalc_game_action",
                description="在开启恢复点击开关且提供有效帧绑定 actionToken 并经用户审批后，执行一次安全恢复点击。",
                input_schema={
                    "type": "object",
                    "properties": {
                        "action_token": {"type": "string"},
                        "x": {"type": "integer", "minimum": 0},
                        "y": {"type": "integer", "minimum": 0},
                        "reason": {"type": "string"},
                        "target_box": {
                            "type": "array",
                            "items": {"type": "integer"},
                            "minItems": 4,
                            "maxItems": 4,
                        },
                    },
                    "required": ["action_token", "x", "y"],
                    "additionalProperties": False,
                },
                handler=self._tool_game_action,
            ),
            ToolSpec(
                name="aalc_watchdog_status",
                description="查询镜牢/图式构筑值守器的健康状态、恢复预算、熔断标记与最近事件。",
                input_schema={"type": "object", "properties": {}, "additionalProperties": False},
                handler=self._tool_watchdog_status,
            ),
            ToolSpec(
                name="aalc_start_watchdog",
                description="启动镜牢或图式构筑确定性值守模式（正常运行时零模型消耗，异常或停滞时才介入）。",
                input_schema={
                    "type": "object",
                    "properties": {
                        "target": {"type": "string", "enum": ["mirror", "schemacraft"]},
                        "target_rounds": {"type": "integer", "minimum": 1, "maximum": 999},
                    },
                    "required": ["target"],
                    "additionalProperties": False,
                },
                handler=self._tool_start_watchdog,
            ),
            ToolSpec(
                name="aalc_stop_watchdog",
                description="停止值守模式，可选同步请求停止底层任务。",
                input_schema={
                    "type": "object",
                    "properties": {"stop_active_task": {"type": "boolean", "default": False}},
                    "additionalProperties": False,
                },
                handler=self._tool_stop_watchdog,
            ),
            ToolSpec(
                name="aalc_prepare_bug_report",
                description="导出脱敏诊断 zip 并生成匹配官方 Bug 模板的可编辑报 bug 草稿卡片。",
                input_schema={
                    "type": "object",
                    "properties": {
                        "title": {"type": "string"},
                        "description": {"type": "string"},
                        "reproduction": {"type": "string"},
                        "expected": {"type": "string"},
                    },
                    "required": ["title", "description"],
                    "additionalProperties": False,
                },
                handler=self._tool_prepare_bug_report,
            ),
            ToolSpec(
                name="aalc_create_fix_clone",
                description="（仅源码态且开启 allow_auto_fix）在用户数据目录创建与原仓库完全隔离的修复 clone 分支。",
                input_schema={
                    "type": "object",
                    "properties": {
                        "branch_slug": {"type": "string"},
                        "base_ref": {"type": "string", "default": "HEAD"},
                    },
                    "required": ["branch_slug"],
                    "additionalProperties": False,
                },
                handler=self._tool_create_fix_clone,
            ),
            ToolSpec(
                name="aalc_run_fix_checks",
                description="（仅限 fix_clones 隔离副本且开启 allow_auto_test）在隔离副本内运行 ruff 与 pytest 验证。",
                input_schema={
                    "type": "object",
                    "properties": {"clone_dir": {"type": "string"}},
                    "required": ["clone_dir"],
                    "additionalProperties": False,
                },
                handler=self._tool_run_fix_checks,
            ),
            ToolSpec(
                name="aalc_prepare_pr",
                description="（仅源码态且开启一键 PR 开关）读取 fix_clones 隔离副本的完整分支 diff、精确 commit SHA 与已核验的受控测试结果生成 PR 草稿卡片。",
                input_schema={
                    "type": "object",
                    "properties": {
                        "clone_dir": {"type": "string"},
                        "title": {"type": "string"},
                        "body": {"type": "string"},
                    },
                    "required": ["clone_dir", "title", "body"],
                    "additionalProperties": False,
                },
                handler=self._tool_prepare_pr,
            ),
        )
        for spec in specs:
            self._tools[spec.name] = spec

    def _tool_get_status(self, _args: dict[str, Any]) -> ToolResult:
        snap = self._host.get_snapshot()
        actions: list[CardAction] = []
        if snap.phase.value in ("running", "starting", "paused"):
            actions.append(
                CardAction(action_id="stop_task", label="停止当前任务", style="danger", payload={"run_id": snap.run_id})
            )
        else:
            actions.append(CardAction(action_id="start_watchdog_mirror", label="值守镜牢", style="primary"))
            actions.append(CardAction(action_id="start_watchdog_schemacraft", label="值守图式构筑"))

        card = StatusCard(
            title="AALC 运行状态",
            phase=snap.phase,
            summary=snap.detail or f"当前状态：{snap.phase.value}",
            metrics=[
                MetricItem(label="目标任务", value=snap.target or "空闲"),
                MetricItem(label="已完成局数", value=f"{snap.completed_rounds}/{snap.target_rounds or '-'}"),
                MetricItem(label="值守状态", value=snap.watchdog_target if snap.watchdog_active else "未开启"),
                MetricItem(
                    label="运行模式", value="源码态" if snap.environment_mode.value == "source_repo" else "打包态"
                ),
            ],
            actions=actions,
        )
        return ToolResult(ok=True, data=snap.model_dump(mode="json"), message=card.summary, cards=[card])

    def _tool_get_logs(self, args: dict[str, Any]) -> ToolResult:
        cursor = int(args.get("cursor", 0) or 0)
        limit = int(args.get("limit", 80) or 80)
        data = self._host.read_logs(cursor=cursor, limit=limit)
        return ToolResult(ok=True, data=data, message=f"已读取 {len(data.get('entries', []))} 条脱敏日志。")

    def _tool_get_events(self, args: dict[str, Any]) -> ToolResult:
        sequence = int(args.get("sequence", 0) or 0)
        limit = int(args.get("limit", 100) or 100)
        data = self._host.read_events(sequence=sequence, limit=limit)
        return ToolResult(ok=True, data=data, message=f"已读取 {len(data.get('events', []))} 条运行事件。")

    def _tool_get_config_summary(self, args: dict[str, Any]) -> ToolResult:
        fields = args.get("fields")
        field_list = [str(f) for f in fields] if isinstance(fields, list) else None
        data = self._host.get_config_summary(fields=field_list)
        return ToolResult(ok=True, data=data, message=f"当前内存配置 revision={data.get('revision', '')}。")

    def _tool_get_latest_frame(self, args: dict[str, Any]) -> ToolResult:
        image, age_sec, run_id = self._host.get_latest_frame()
        if image is None:
            return ToolResult(
                ok=False,
                error_code=ToolErrorCode.NO_FRAME_AVAILABLE,
                message="当前没有可用的内存缓存帧（只读模式不会主动初始化或移动游戏窗口）。请先运行任务产生画面。",
                recoverable=True,
            )

        masked = mask_screenshot_uid(image)
        frames_dir = self._data_dir / "frames"
        frames_dir.mkdir(parents=True, exist_ok=True)
        frame_path = frames_dir / f"frame_{int(time.time() * 1000)}.png"
        masked.save(frame_path, format="PNG")

        token = self._action_tokens.issue(run_id=run_id, image=image)
        ocr_text = ""
        if bool(args.get("ocr", False)):
            raw_box = args.get("ocr_box")
            box = tuple(int(v) for v in raw_box) if isinstance(raw_box, list) and len(raw_box) == 4 else None
            # 仅对已遮挡 UID 的图像执行 OCR 并脱敏，避免 UID 或路径信息泄漏给模型。
            ocr_text = redact_text(self._host.ocr_image(masked, box=box))

        settings = self._settings_provider()
        # 绝不向远程模型暴露本机绝对用户路径，完整路径仅保存在本地可信 EvidenceCard 中。
        payload: dict[str, Any] = {
            "width": masked.width,
            "height": masked.height,
            "age_seconds": round(age_sec, 2),
            "run_id": run_id,
            "uid_masked": True,
            "preview_filename": frame_path.name,
            "action_token": token,
            "ocr_text": ocr_text,
            "shared_with_ai": settings.allow_send_screenshot_to_ai,
        }
        if settings.allow_send_screenshot_to_ai:
            thumb = masked.copy()
            thumb.thumbnail((1280, 720))
            buf = io.BytesIO()
            thumb.save(buf, format="JPEG", quality=80)
            payload["image_base64_jpeg"] = base64.b64encode(buf.getvalue()).decode("ascii")

        card = EvidenceCard(
            title="最新缓存游戏画面（已遮挡 UID）",
            summary=f"{masked.width}x{masked.height}，帧龄 {age_sec:.1f}s"
            + ("，已按设置附带给模型分析" if settings.allow_send_screenshot_to_ai else "，仅本地展示未发送原图给模型"),
            image_path=str(frame_path),
            image_width=masked.width,
            image_height=masked.height,
            uid_masked=True,
            ocr_text=ocr_text,
        )
        return ToolResult(ok=True, data=payload, message=card.summary, cards=[card])

    def _tool_start_task(self, args: dict[str, Any]) -> ToolResult:
        target = str(args.get("target", "")).strip()
        if target not in ("mirror", "schemacraft"):
            return ToolResult(
                ok=False,
                error_code=ToolErrorCode.INVALID_ARGUMENT,
                message="target 仅支持 mirror 或 schemacraft。",
                recoverable=True,
            )
        max_rounds = args.get("max_rounds")
        rounds_int = int(max_rounds) if max_rounds is not None else None
        settings = self._settings_provider()
        if settings.permission_mode == PermissionMode.ASK:
            approved, _ = self._require_approval(
                tool_name="aalc_start_task",
                title=f"启动{'定向镜牢' if target == 'mirror' else '图式构筑'}",
                summary="仅执行指定任务，不会触发日常、狂气换体或关机。",
                details=[
                    KeyValueItem(key="目标任务", value=target),
                    KeyValueItem(key="目标局数", value=str(rounds_int or "按当前配置")),
                ],
            )
            if not approved:
                return ToolResult(
                    ok=False,
                    error_code=ToolErrorCode.APPROVAL_DENIED,
                    message="用户拒绝了启动任务请求。",
                    recoverable=True,
                )
        if target == "mirror":
            return self._host.start_mirror(max_rounds=rounds_int)
        return self._host.start_schemacraft()

    def _tool_stop_task(self, args: dict[str, Any]) -> ToolResult:
        run_id = str(args.get("run_id", "") or "").strip() or None
        snap = self._host.get_snapshot()
        if snap.phase.value == "idle":
            return ToolResult(ok=True, message="当前没有运行中的任务。", data={"phase": "idle"})
        if run_id is None and snap.run_id:
            run_id = snap.run_id
        settings = self._settings_provider()
        if settings.permission_mode == PermissionMode.ASK:
            approved, _ = self._require_approval(
                tool_name="aalc_stop_task",
                title="确认停止当前任务",
                summary=f"请求协作停止正在运行的任务 ({snap.target or 'unknown'})。",
                details=[
                    KeyValueItem(key="目标任务", value=snap.target or "unknown"),
                    KeyValueItem(key="run_id", value=run_id or ""),
                ],
            )
            if not approved:
                return ToolResult(
                    ok=False,
                    error_code=ToolErrorCode.APPROVAL_DENIED,
                    message="用户拒绝了停止任务请求。",
                    recoverable=True,
                )
        self._action_tokens.invalidate()
        return self._host.stop_run(run_id=run_id)

    def _tool_update_config(self, args: dict[str, Any]) -> ToolResult:
        patch = args.get("patch")
        expected_revision = str(args.get("expected_revision", "") or "").strip()
        reason = str(args.get("reason", "") or "").strip()
        if not isinstance(patch, dict) or not expected_revision:
            return ToolResult(
                ok=False,
                error_code=ToolErrorCode.INVALID_ARGUMENT,
                message="必须提供 dict 类型的 patch 与非空 expected_revision。",
                recoverable=True,
            )
        diff_rows, forbidden = self._host.preview_config_patch(patch)
        if forbidden:
            return ToolResult(
                ok=False,
                error_code=ToolErrorCode.FIELD_FORBIDDEN,
                message=f"以下字段禁止通过安吉拉修改：{', '.join(forbidden)}",
                recoverable=False,
                data={"forbidden_fields": forbidden},
            )
        approved, _ = self._require_approval(
            tool_name="aalc_update_config",
            title="确认修改 AALC 配置",
            summary=reason or "安吉拉请求修改以下白名单业务配置（仅空闲态生效）。",
            risk_level="medium",
            details=[KeyValueItem(key="期望 revision", value=expected_revision)],
            diff_rows=diff_rows,
        )
        if not approved:
            return ToolResult(
                ok=False,
                error_code=ToolErrorCode.APPROVAL_DENIED,
                message="用户取消了配置修改。",
                recoverable=True,
            )
        return self._host.apply_config_patch(patch, expected_revision)

    def _tool_game_action(self, args: dict[str, Any]) -> ToolResult:
        settings = self._settings_provider()
        if not settings.allow_game_click_recovery:
            return ToolResult(
                ok=False,
                error_code=ToolErrorCode.FEATURE_DISABLED,
                message="底层恢复点击开关（allow_game_click_recovery）当前关闭，已拒绝点击。",
                recoverable=False,
            )
        token = str(args.get("action_token", "") or "").strip()
        x = int(args.get("x", -1))
        y = int(args.get("y", -1))
        reason = str(args.get("reason", "") or "单步恢复点击")
        raw_box = args.get("target_box")
        box = tuple(int(v) for v in raw_box) if isinstance(raw_box, list) and len(raw_box) == 4 else None
        if not token or x < 0 or y < 0:
            return ToolResult(
                ok=False,
                error_code=ToolErrorCode.INVALID_ARGUMENT,
                message="必须提供有效 action_token 与非负坐标 (x, y)。",
                recoverable=True,
            )
        # 强制校验区域包含实际点击坐标 (x, y)，防止用无关静态区域绕过画面变化检测。
        if box is not None:
            left, top, right, bottom = box
            if not (left <= x <= right and top <= y <= bottom):
                return ToolResult(
                    ok=False,
                    error_code=ToolErrorCode.INVALID_ARGUMENT,
                    message="target_box 必须包含实际点击坐标 (x, y)。",
                    recoverable=True,
                )
        else:
            box = (max(0, x - 48), max(0, y - 48), x + 48, y + 48)

        approved, _ = self._require_approval(
            tool_name="aalc_game_action",
            title="确认执行游戏恢复点击",
            summary=reason,
            risk_level="high",
            details=[
                KeyValueItem(key="坐标", value=f"({x}, {y})"),
                KeyValueItem(key="令牌前缀", value=token[:12]),
            ],
        )
        if not approved:
            return ToolResult(
                ok=False,
                error_code=ToolErrorCode.APPROVAL_DENIED,
                message="用户拒绝了游戏恢复点击。",
                recoverable=True,
            )

        def _verify_fresh_frame(fresh_frame, fresh_run_id: str) -> tuple[bool, str]:
            return self._action_tokens.consume(
                token=token,
                run_id=fresh_run_id,
                current_frame=fresh_frame,
                target_box=box,
            )

        clicked, code, click_msg = self._host.perform_verified_game_click(
            x=x,
            y=y,
            verifier=_verify_fresh_frame,
        )
        if not clicked:
            err_code = ToolErrorCode(code) if code in ToolErrorCode._value2member_map_ else ToolErrorCode.INTERNAL_ERROR
            return ToolResult(
                ok=False,
                error_code=err_code,
                message=click_msg,
                recoverable=True,
            )
        return ToolResult(
            ok=True,
            message=click_msg,
            recoverable=True,
            data={"x": x, "y": y},
        )

    def _tool_watchdog_status(self, args: dict[str, Any]) -> ToolResult:
        handler = self._watchdog_handlers.get("status")
        if handler is None:
            return ToolResult(ok=True, data={"active": False}, message="值守器尚未激活。")
        return handler(args)

    def _tool_start_watchdog(self, args: dict[str, Any]) -> ToolResult:
        handler = self._watchdog_handlers.get("start")
        if handler is None:
            return ToolResult(
                ok=False,
                error_code=ToolErrorCode.UNSUPPORTED_ENVIRONMENT,
                message="当前宿主未挂载值守引擎。",
                recoverable=False,
            )
        target = str(args.get("target", "")).strip()
        settings = self._settings_provider()
        if settings.permission_mode == PermissionMode.ASK:
            approved, _ = self._require_approval(
                tool_name="aalc_start_watchdog",
                title=f"启动{'镜牢' if target == 'mirror' else '图式构筑'}值守",
                summary="正常运行时不消耗模型 token，仅在任务停滞或异常退出时触发诊断与受控恢复。",
                details=[
                    KeyValueItem(key="目标", value=target),
                    KeyValueItem(key="目标局数", value=str(args.get("target_rounds") or "按配置")),
                ],
            )
            if not approved:
                return ToolResult(
                    ok=False,
                    error_code=ToolErrorCode.APPROVAL_DENIED,
                    message="用户取消了启动值守。",
                    recoverable=True,
                )
        return handler(args)

    def _tool_stop_watchdog(self, args: dict[str, Any]) -> ToolResult:
        handler = self._watchdog_handlers.get("stop")
        if handler is None:
            return ToolResult(ok=True, data={"active": False}, message="值守器未在运行。")
        stop_active = bool(args.get("stop_active_task", False))
        settings = self._settings_provider()
        if stop_active and settings.permission_mode == PermissionMode.ASK:
            approved, _ = self._require_approval(
                tool_name="aalc_stop_watchdog",
                title="确认停止值守并停止底层任务",
                summary="将结束当前值守会话并向被值守任务发送协作停止信号。",
                details=[KeyValueItem(key="同时停止底层任务", value="是")],
            )
            if not approved:
                return ToolResult(
                    ok=False,
                    error_code=ToolErrorCode.APPROVAL_DENIED,
                    message="用户取消了停止值守及任务操作。",
                    recoverable=True,
                )
        return handler(args)

    def _tool_prepare_bug_report(self, args: dict[str, Any]) -> ToolResult:
        handler = self._diagnostic_handlers.get("prepare_bug_report")
        if handler is None:
            return ToolResult(
                ok=False,
                error_code=ToolErrorCode.UNSUPPORTED_ENVIRONMENT,
                message="当前宿主未挂载诊断报告模块。",
                recoverable=False,
            )
        return handler(args)

    def _tool_create_fix_clone(self, args: dict[str, Any]) -> ToolResult:
        handler = self._diagnostic_handlers.get("create_fix_clone")
        if handler is None:
            return ToolResult(
                ok=False,
                error_code=ToolErrorCode.UNSUPPORTED_ENVIRONMENT,
                message="当前宿主未挂载隔离修复模块。",
                recoverable=False,
            )
        return handler(args)

    def _tool_run_fix_checks(self, args: dict[str, Any]) -> ToolResult:
        handler = self._diagnostic_handlers.get("run_fix_checks")
        if handler is None:
            return ToolResult(
                ok=False,
                error_code=ToolErrorCode.UNSUPPORTED_ENVIRONMENT,
                message="当前宿主未挂载隔离测试模块。",
                recoverable=False,
            )
        return handler(args)

    def _tool_prepare_pr(self, args: dict[str, Any]) -> ToolResult:
        handler = self._diagnostic_handlers.get("prepare_pr")
        if handler is None:
            return ToolResult(
                ok=False,
                error_code=ToolErrorCode.UNSUPPORTED_ENVIRONMENT,
                message="当前宿主未挂载源码 PR 模块。",
                recoverable=False,
            )
        return handler(args)


def handle_mcp_jsonrpc_message(
    message: Any,
    registry: McpToolRegistry,
    *,
    server_version: str = "1.0.0",
) -> tuple[dict[str, Any] | None, str]:
    """处理单条 MCP JSON-RPC 2.0 消息，返回 (响应对象或 None, 协商协议版本)。"""
    if not isinstance(message, dict) or message.get("jsonrpc") != "2.0" or "method" not in message:
        return (
            {
                "jsonrpc": "2.0",
                "id": message.get("id") if isinstance(message, dict) else None,
                "error": {"code": -32600, "message": "Invalid Request"},
            },
            DEFAULT_MCP_PROTOCOL_VERSION,
        )

    msg_id = message.get("id")
    method = str(message.get("method"))
    params = message.get("params") if isinstance(message.get("params"), dict) else {}

    # 通知无 id，按 MCP Streamable HTTP 规范返回空正文 202。
    if msg_id is None:
        return None, DEFAULT_MCP_PROTOCOL_VERSION

    if method == "initialize":
        requested = str(params.get("protocolVersion") or "")
        negotiated = requested if requested in SUPPORTED_MCP_PROTOCOL_VERSIONS else DEFAULT_MCP_PROTOCOL_VERSION
        return (
            {
                "jsonrpc": "2.0",
                "id": msg_id,
                "result": {
                    "protocolVersion": negotiated,
                    "capabilities": {"tools": {"listChanged": False}},
                    "serverInfo": {"name": "aalc-angela-mcp", "version": server_version},
                },
            },
            negotiated,
        )

    if method == "ping":
        return {"jsonrpc": "2.0", "id": msg_id, "result": {}}, DEFAULT_MCP_PROTOCOL_VERSION

    if method == "tools/list":
        return (
            {"jsonrpc": "2.0", "id": msg_id, "result": {"tools": registry.list_tool_schemas()}},
            DEFAULT_MCP_PROTOCOL_VERSION,
        )

    if method == "tools/call":
        tool_name = str(params.get("name") or "")
        arguments = params.get("arguments")
        if not tool_name or (arguments is not None and not isinstance(arguments, dict)):
            return (
                {
                    "jsonrpc": "2.0",
                    "id": msg_id,
                    "error": {"code": -32602, "message": "Invalid params for tools/call"},
                },
                DEFAULT_MCP_PROTOCOL_VERSION,
            )
        tool_result = registry.call_tool(tool_name, arguments or {})
        payload = {
            "ok": tool_result.ok,
            "error_code": tool_result.error_code.value if tool_result.error_code else None,
            "message": tool_result.message,
            "recoverable": tool_result.recoverable,
            "data": tool_result.data,
        }
        return (
            {
                "jsonrpc": "2.0",
                "id": msg_id,
                "result": {
                    "content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False)}],
                    "structuredContent": payload,
                    "isError": not tool_result.ok,
                },
            },
            DEFAULT_MCP_PROTOCOL_VERSION,
        )

    return (
        {
            "jsonrpc": "2.0",
            "id": msg_id,
            "error": {"code": -32601, "message": f"Method not found: {method}"},
        },
        DEFAULT_MCP_PROTOCOL_VERSION,
    )


class McpHttpServer:
    """严格绑定 127.0.0.1 的轻量 asyncio Streamable HTTP MCP 服务端。"""

    def __init__(self, registry: McpToolRegistry, *, server_version: str = "1.0.0") -> None:
        self._registry = registry
        self._server_version = server_version
        self._server: asyncio.AbstractServer | None = None
        self._port: int = 0
        self._tokens: dict[str, str] = {}
        self._concurrency = asyncio.Semaphore(16)

    @property
    def is_running(self) -> bool:
        return self._server is not None and self._port > 0

    @property
    def endpoint_url(self) -> str:
        return f"http://127.0.0.1:{self._port}/mcp" if self._port else ""

    def issue_token(self, client_label: str) -> str:
        """为指定客户端签发独立的 256-bit Bearer Token。"""
        token = secrets.token_urlsafe(32)
        self._tokens[token] = client_label
        return token

    def revoke_token(self, token: str) -> None:
        """立即撤销指定客户端的 Bearer Token。"""
        self._tokens.pop(token, None)

    def revoke_all_tokens(self) -> None:
        """撤销所有已签发客户端令牌。"""
        self._tokens.clear()

    def _is_token_valid(self, presented: str) -> bool:
        if not presented:
            return False
        return any(hmac.compare_digest(presented, candidate) for candidate in list(self._tokens))

    async def start(self) -> str:
        """在 127.0.0.1 随机空闲端口启动 MCP HTTP 服务并返回端点 URL。"""
        if self._server is not None:
            return self.endpoint_url
        self._server = await asyncio.start_server(self._handle_connection, host="127.0.0.1", port=0)
        sockets = self._server.sockets
        if not sockets:
            await self.stop()
            raise RuntimeError("无法绑定 127.0.0.1 本地监听端口")
        self._port = int(sockets[0].getsockname()[1])
        return self.endpoint_url

    async def stop(self) -> None:
        """关闭监听套接字并清空全部临时令牌。"""
        server = self._server
        self._server = None
        self._port = 0
        self._tokens.clear()
        if server is not None:
            server.close()
            await server.wait_closed()

    def _allowed_hosts(self) -> set[str]:
        return {f"127.0.0.1:{self._port}", f"localhost:{self._port}"}

    async def _send_response(
        self,
        writer: asyncio.StreamWriter,
        status: int,
        reason: str,
        body: bytes = b"",
        *,
        content_type: str = "application/json; charset=utf-8",
        protocol_version: str = DEFAULT_MCP_PROTOCOL_VERSION,
    ) -> None:
        # 严禁返回任何 CORS 响应头，防止浏览器跨域探测本地服务。
        headers = [
            f"HTTP/1.1 {status} {reason}",
            f"Content-Length: {len(body)}",
            "Connection: close",
            f"MCP-Protocol-Version: {protocol_version}",
        ]
        if body:
            headers.append(f"Content-Type: {content_type}")
        raw = ("\r\n".join(headers) + "\r\n\r\n").encode("ascii") + body
        writer.write(raw)
        await writer.drain()

    async def _handle_connection(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        # 并发满载时快速拒绝，避免慢连接在信号量前无限堆积耗尽句柄。
        if self._concurrency.locked():
            try:
                await self._send_response(writer, 503, "Service Unavailable", b'{"error":"server_busy"}')
            except Exception:
                pass
            finally:
                writer.close()
                try:
                    await writer.wait_closed()
                except Exception:
                    pass
            return

        async with self._concurrency:
            try:
                await self._process_single_request(reader, writer)
            except asyncio.TimeoutError:
                await self._send_response(writer, 408, "Request Timeout")
            except Exception:
                try:
                    await self._send_response(writer, 500, "Internal Server Error")
                except Exception:
                    pass
            finally:
                writer.close()
                try:
                    await writer.wait_closed()
                except Exception:
                    pass

    async def _process_single_request(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        raw_head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=15.0)
        if len(raw_head) > MAX_HEADER_BYTES:
            await self._send_response(writer, 431, "Request Header Fields Too Large")
            return

        head_text = raw_head.decode("iso-8859-1", errors="replace")
        lines = head_text.split("\r\n")
        request_parts = lines[0].split(" ")
        if len(request_parts) < 2:
            await self._send_response(writer, 400, "Bad Request")
            return
        method, path = request_parts[0].upper(), request_parts[1]

        headers: dict[str, str] = {}
        for line in lines[1:]:
            if ":" in line:
                k, v = line.split(":", 1)
                headers[k.strip().lower()] = v.strip()

        # 1. 严格校验 Host 与 Origin，防御 DNS Rebinding 与跨站请求伪造。
        host_header = headers.get("host", "")
        if host_header not in self._allowed_hosts():
            await self._send_response(writer, 403, "Forbidden", b'{"error":"invalid_host"}')
            return
        if "origin" in headers:
            await self._send_response(writer, 403, "Forbidden", b'{"error":"origin_forbidden"}')
            return

        # 2. 严格校验 Authorization: Bearer <token>，禁止 URL query 传凭据。
        auth_header = headers.get("authorization", "")
        if not auth_header.startswith("Bearer ") or not self._is_token_valid(auth_header[7:].strip()):
            await self._send_response(writer, 401, "Unauthorized", b'{"error":"unauthorized"}')
            return

        clean_path = path.split("?", 1)[0]
        if clean_path != "/mcp":
            await self._send_response(writer, 404, "Not Found", b'{"error":"not_found"}')
            return

        if method == "GET":
            await self._send_response(writer, 405, "Method Not Allowed", b'{"error":"method_not_allowed"}')
            return
        if method != "POST":
            await self._send_response(writer, 405, "Method Not Allowed")
            return

        try:
            content_length = int(headers.get("content-length", "0"))
        except ValueError:
            await self._send_response(writer, 400, "Bad Request", b'{"error":"invalid_content_length"}')
            return
        if content_length < 0 or content_length > MAX_HTTP_BODY_BYTES:
            await self._send_response(writer, 413, "Payload Too Large", b'{"error":"payload_too_large"}')
            return

        body_bytes = await asyncio.wait_for(reader.readexactly(content_length), timeout=15.0) if content_length else b""
        try:
            payload = json.loads(body_bytes.decode("utf-8"))
        except Exception:
            err = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}}
            await self._send_response(writer, 400, "Bad Request", json.dumps(err).encode("utf-8"))
            return

        # 工具调用可能等待人工审批，放在线程池中执行以避免阻塞事件循环。
        response_obj, negotiated_version = await asyncio.to_thread(
            handle_mcp_jsonrpc_message,
            payload,
            self._registry,
            server_version=self._server_version,
        )
        if response_obj is None:
            await self._send_response(writer, 202, "Accepted", b"", protocol_version=negotiated_version)
            return

        resp_bytes = json.dumps(response_obj, ensure_ascii=False).encode("utf-8")
        await self._send_response(writer, 200, "OK", resp_bytes, protocol_version=negotiated_version)
