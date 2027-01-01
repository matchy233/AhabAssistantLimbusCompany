"""统一的 Agent 后端协议与流式事件定义。"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol

from module.angela.models import StepItem, UiCard


@dataclass(frozen=True)
class AgentEvent:
    """后端向会话与 UI 投递的归一化事件。"""

    kind: Literal["text_delta", "thought_delta", "tool_status", "plan", "card", "turn_done", "error", "info"]
    text: str = ""
    tool_name: str = ""
    tool_status: str = ""
    steps: tuple[StepItem, ...] = ()
    card: UiCard | None = None
    stop_reason: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class PromptImage:
    """可选随消息传递的脱敏图片块。"""

    mime_type: str
    base64_data: str


class AgentBackend(Protocol):
    """ACP 与 BYOK 后端共同实现的异步会话接口。"""

    async def start(self) -> None: ...

    async def send_prompt(
        self,
        text: str,
        *,
        images: list[PromptImage] | None = None,
        on_event: Callable[[AgentEvent], None],
    ) -> str: ...

    async def cancel(self) -> None: ...

    async def close(self) -> None: ...
