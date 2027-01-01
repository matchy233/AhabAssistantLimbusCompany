"""安吉拉核心领域模型、事件结构与可信 Generative UI 卡片定义。"""

from __future__ import annotations

from enum import Enum
from typing import Annotated, Any, Literal, NotRequired, TypedDict

from pydantic import BaseModel, ConfigDict, Field


class EnvironmentMode(str, Enum):
    """当前 AALC 运行环境分类。"""

    SOURCE_REPO = "source_repo"
    PACKAGED_ONLY = "packaged_only"


class BackendKind(str, Enum):
    """安吉拉支持的模型/代理接入类型。"""

    ACP = "acp"
    BYOK_OPENAI = "byok_openai"
    BYOK_GEMINI = "byok_gemini"


class PermissionMode(str, Enum):
    """工具调用默认授权策略。"""

    ASK = "ask"
    WATCHDOG_AUTO = "watchdog_auto"


class TaskPhase(str, Enum):
    """任务协调器统一运行状态。"""

    IDLE = "idle"
    STARTING = "starting"
    RUNNING = "running"
    PAUSED = "paused"
    STOPPING = "stopping"
    FINISHED = "finished"
    FAILED = "failed"
    CANCELLED = "cancelled"


class ExitReason(str, Enum):
    """任务或值守的结构化退出原因。"""

    COMPLETED = "completed"
    USER_CANCELLED = "user_cancelled"
    LIMIT_REACHED = "limit_reached"
    NO_ELIGIBLE_TEAM = "no_eligible_team"
    WAITING_FOR_USER = "waiting_for_user"
    PAUSED = "paused"
    RECOVERING = "recovering"
    TRANSIENT_FAILURE = "transient_failure"
    FATAL_FAILURE = "fatal_failure"
    FORCED_TERMINATED = "forced_terminated"


class ToolErrorCode(str, Enum):
    """MCP 工具与本地策略门禁的结构化错误码。"""

    TASK_BUSY = "TASK_BUSY"
    CONFIG_CONFLICT = "CONFIG_CONFLICT"
    FIELD_FORBIDDEN = "FIELD_FORBIDDEN"
    NOT_IDLE = "NOT_IDLE"
    NO_FRAME_AVAILABLE = "NO_FRAME_AVAILABLE"
    TOKEN_INVALID = "TOKEN_INVALID"
    TOKEN_EXPIRED = "TOKEN_EXPIRED"
    FRAME_CHANGED = "FRAME_CHANGED"
    APPROVAL_REQUIRED = "APPROVAL_REQUIRED"
    APPROVAL_DENIED = "APPROVAL_DENIED"
    FEATURE_DISABLED = "FEATURE_DISABLED"
    ELEVATION_BLOCKED = "ELEVATION_BLOCKED"
    UNSUPPORTED_ENVIRONMENT = "UNSUPPORTED_ENVIRONMENT"
    INVALID_ARGUMENT = "INVALID_ARGUMENT"
    INTERNAL_ERROR = "INTERNAL_ERROR"


class LogEntry(TypedDict):
    """脱敏后的内存日志条目。"""

    cursor: int
    timestamp: str
    level: str
    message: str


class RunEvent(BaseModel):
    """独立于界面日志缓冲的结构化运行事件。"""

    model_config = ConfigDict(frozen=True)

    sequence: int
    run_id: str
    monotonic_time: float
    timestamp: str
    event_type: str
    phase: TaskPhase
    target: str = ""
    progress: str = ""
    reason: ExitReason | None = None
    detail: str = ""


class RuntimeSnapshot(BaseModel):
    """AALC 当前运行状态的只读快照。"""

    model_config = ConfigDict(frozen=True)

    phase: TaskPhase = TaskPhase.IDLE
    run_id: str = ""
    owner: str = ""
    target: str = ""
    started_at: float | None = None
    completed_rounds: int = 0
    target_rounds: int = 0
    exit_reason: ExitReason | None = None
    forced_terminated: bool = False
    game_connected: bool = False
    watchdog_active: bool = False
    watchdog_target: str = ""
    environment_mode: EnvironmentMode = EnvironmentMode.PACKAGED_ONLY
    aalc_version: str = ""
    detail: str = ""


class CardAction(BaseModel):
    """可信卡片上的受控交互按钮描述。"""

    model_config = ConfigDict(frozen=True)

    action_id: str
    label: str
    style: Literal["primary", "default", "danger"] = "default"
    payload: dict[str, Any] = Field(default_factory=dict)


class MetricItem(BaseModel):
    """状态卡片中的单个统计指标。"""

    model_config = ConfigDict(frozen=True)

    label: str
    value: str


class KeyValueItem(BaseModel):
    """审批卡片中的键值对明细行。"""

    model_config = ConfigDict(frozen=True)

    key: str
    value: str


class ConfigDiffRow(BaseModel):
    """配置修改前后对比行。"""

    model_config = ConfigDict(frozen=True)

    field: str
    old_value: str
    new_value: str


class StepItem(BaseModel):
    """步骤清单卡片中的单条步骤。"""

    model_config = ConfigDict(frozen=True)

    id: str
    label: str
    status: Literal["pending", "in_progress", "done", "failed"] = "pending"
    detail: str = ""


class StatusCard(BaseModel):
    """任务运行状态与值守指标卡片。"""

    model_config = ConfigDict(frozen=True)

    schema_version: Literal[1] = 1
    kind: Literal["status"] = "status"
    title: str
    phase: TaskPhase = TaskPhase.IDLE
    summary: str = ""
    metrics: list[MetricItem] = Field(default_factory=list)
    actions: list[CardAction] = Field(default_factory=list)


class EvidenceCard(BaseModel):
    """截图、OCR 与日志摘录证据卡片。"""

    model_config = ConfigDict(frozen=True)

    schema_version: Literal[1] = 1
    kind: Literal["evidence"] = "evidence"
    title: str
    summary: str = ""
    image_path: str = ""
    image_width: int = 0
    image_height: int = 0
    uid_masked: bool = True
    ocr_text: str = ""
    log_excerpt: str = ""
    actions: list[CardAction] = Field(default_factory=list)


class ApprovalCard(BaseModel):
    """由本地可信运行时生成的单次审批卡片。"""

    model_config = ConfigDict(frozen=True)

    schema_version: Literal[1] = 1
    kind: Literal["approval"] = "approval"
    approval_id: str
    title: str
    tool_name: str
    summary: str = ""
    risk_level: Literal["medium", "high"] = "medium"
    details: list[KeyValueItem] = Field(default_factory=list)
    diff_rows: list[ConfigDiffRow] = Field(default_factory=list)
    expires_at: float = 0.0
    resolved_status: Literal["pending", "approved", "denied", "expired"] = "pending"
    actions: list[CardAction] = Field(default_factory=list)


class StepsCard(BaseModel):
    """多步计划与值守排障步骤卡片。"""

    model_config = ConfigDict(frozen=True)

    schema_version: Literal[1] = 1
    kind: Literal["steps"] = "steps"
    title: str
    steps: list[StepItem] = Field(default_factory=list)


class DraftCard(BaseModel):
    """打包态报 bug 或源码态 PR 的可编辑草稿卡片。"""

    model_config = ConfigDict(frozen=True)

    schema_version: Literal[1] = 1
    kind: Literal["draft"] = "draft"
    draft_id: str
    draft_kind: Literal["bug_report", "pull_request"]
    title: str
    body: str
    target_label: str = ""
    commit_sha: str = ""
    branch_name: str = ""
    bundle_path: str = ""
    issue_url: str = ""
    diff_summary: str = ""
    test_summary: str = ""
    privacy_notes: list[str] = Field(default_factory=list)
    enabled: bool = True
    actions: list[CardAction] = Field(default_factory=list)


UiCard = Annotated[
    StatusCard | EvidenceCard | ApprovalCard | StepsCard | DraftCard,
    Field(discriminator="kind"),
]


class ToolResult(BaseModel):
    """所有 MCP 与内置工具的统一结构化返回。"""

    model_config = ConfigDict(frozen=True)

    ok: bool
    data: dict[str, Any] = Field(default_factory=dict)
    error_code: ToolErrorCode | None = None
    message: str = ""
    recoverable: bool = False
    cards: list[UiCard] = Field(default_factory=list)


class ChatMessageRecord(TypedDict):
    """会话历史持久化记录格式。"""

    role: Literal["user", "assistant", "system"]
    text: str
    timestamp: str
    cards: NotRequired[list[dict[str, Any]]]
