"""安吉拉单点权限门禁、配置字段白名单、一次性审批与帧绑定 ActionToken。"""

from __future__ import annotations

import secrets
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from PIL import Image

from module.angela.models import ApprovalCard, ConfigDiffRow, KeyValueItem

# 仅允许安吉拉在空闲态修改的白名单业务配置字段。
# 严禁开放 game_path、模拟器路径、电源动作、更新源、快捷键等高权限字段。
SAFE_CONFIG_FIELDS: frozenset[str] = frozenset(
    {
        "daily_task",
        "daily_EXP_chance",
        "daily_thread_chance",
        "use_continuous_combat",
        "use_continuous_combat_select",
        "get_reward",
        "claim_mission_rewards",
        "claim_battle_pass_rewards",
        "claim_mail_rewards",
        "mirror",
        "set_mirror_count",
        "hard_mirror",
        "no_weekly_bonuses",
        "floor_3_exit",
        "infinite_dungeons",
        "save_rewards",
        "hard_mirror_single_bonuses",
        "select_event_pack",
        "skip_event_pack",
        "re_claim_rewards",
        "not_skip_whitegossypium",
        "fight_to_last_man",
        "mirror_keyboard_navigation",
        "mirror_keyboard_simple_pathfinding",
        "screenshot_interval",
        "mouse_action_interval",
        "task_stall_timeout",
    }
)


def validate_config_patch_keys(patch: Mapping[str, Any]) -> list[str]:
    """返回配置 patch 中不在安全白名单里的字段名列表。"""
    return sorted(str(key) for key in patch if str(key) not in SAFE_CONFIG_FIELDS)


def compute_frame_dhash(image: Image.Image, box: tuple[int, int, int, int] | None = None) -> int:
    """计算图像或指定区域的 64 位差值哈希，用于校验点击前画面未剧烈变化。"""
    target = image
    if box is not None:
        left, top, right, bottom = box
        width, height = image.size
        clamped = (
            max(0, min(left, width - 1)),
            max(0, min(top, height - 1)),
            max(1, min(right, width)),
            max(1, min(bottom, height)),
        )
        if clamped[2] > clamped[0] and clamped[3] > clamped[1]:
            target = image.crop(clamped)
    gray = target.convert("L").resize((9, 8), Image.Resampling.BILINEAR)
    pixels = list(gray.getdata())
    bits = 0
    for row in range(8):
        row_offset = row * 9
        for col in range(8):
            bits = (bits << 1) | (1 if pixels[row_offset + col] > pixels[row_offset + col + 1] else 0)
    return bits


def compute_region_mean_diff(
    before: Image.Image,
    after: Image.Image,
    box: tuple[int, int, int, int] | None = None,
) -> float:
    """计算两帧（或目标区域）缩略后的平均像素绝对差，弥补纯 dhash 对纯色切换不敏感的问题。"""
    src_a, src_b = before, after
    if box is not None:
        left, top, right, bottom = box
        width, height = before.size
        clamped = (
            max(0, min(left, width - 1)),
            max(0, min(top, height - 1)),
            max(1, min(right, width)),
            max(1, min(bottom, height)),
        )
        if clamped[2] > clamped[0] and clamped[3] > clamped[1]:
            src_a = before.crop(clamped)
            src_b = after.crop(clamped)
    a_pixels = list(src_a.convert("RGB").resize((16, 16), Image.Resampling.BILINEAR).getdata())
    b_pixels = list(src_b.convert("RGB").resize((16, 16), Image.Resampling.BILINEAR).getdata())
    total = sum(abs(ca[0] - cb[0]) + abs(ca[1] - cb[1]) + abs(ca[2] - cb[2]) for ca, cb in zip(a_pixels, b_pixels))
    return total / (len(a_pixels) * 3)


def hamming_distance(left: int, right: int) -> int:
    """计算两个整数哈希之间的汉明距离。"""
    return (left ^ right).bit_count()


@dataclass
class PendingApproval:
    """单个待用户确认的本地受控请求。"""

    approval_id: str
    tool_name: str
    title: str
    summary: str
    risk_level: str
    details: tuple[KeyValueItem, ...]
    diff_rows: tuple[ConfigDiffRow, ...]
    expires_at: float
    event: threading.Event
    status: str = "pending"
    consumed: bool = False


class ApprovalGate:
    """管理一次性审批 ID 的创建、等待、决议与防重放消费。"""

    def __init__(self, *, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._lock = threading.RLock()
        self._pending: dict[str, PendingApproval] = {}

    def create(
        self,
        *,
        tool_name: str,
        title: str,
        summary: str = "",
        risk_level: str = "medium",
        details: list[KeyValueItem] | None = None,
        diff_rows: list[ConfigDiffRow] | None = None,
        ttl_seconds: float = 120.0,
    ) -> ApprovalCard:
        """签发一条新的本地可信审批请求并返回对应的前端审批卡片。"""
        approval_id = f"apr_{secrets.token_urlsafe(12)}"
        expires_at = self._clock() + max(5.0, ttl_seconds)
        record = PendingApproval(
            approval_id=approval_id,
            tool_name=tool_name,
            title=title,
            summary=summary,
            risk_level=risk_level,
            details=tuple(details or ()),
            diff_rows=tuple(diff_rows or ()),
            expires_at=expires_at,
            event=threading.Event(),
        )
        with self._lock:
            self._pending[approval_id] = record
        return ApprovalCard(
            approval_id=approval_id,
            title=title,
            tool_name=tool_name,
            summary=summary,
            risk_level="high" if risk_level == "high" else "medium",
            details=list(record.details),
            diff_rows=list(record.diff_rows),
            expires_at=expires_at,
            resolved_status="pending",
        )

    def resolve(self, approval_id: str, *, approved: bool) -> str:
        """由可信 UI 决议指定审批请求，返回最终状态。"""
        now = self._clock()
        with self._lock:
            record = self._pending.get(approval_id)
            if record is None:
                return "expired"
            if record.status != "pending":
                return record.status
            if now > record.expires_at:
                record.status = "expired"
                record.event.set()
                return "expired"
            record.status = "approved" if approved else "denied"
            record.event.set()
            return record.status

    def wait_and_consume(self, approval_id: str, *, timeout: float | None = None) -> tuple[bool, str]:
        """阻塞等待指定审批完成并一次性消费批准状态。"""
        with self._lock:
            record = self._pending.get(approval_id)
            if record is None:
                return False, "expired"
            remaining = max(0.0, record.expires_at - self._clock())
            wait_limit = remaining if timeout is None else min(timeout, remaining)

        record.event.wait(timeout=wait_limit)

        with self._lock:
            current = self._pending.get(approval_id)
            if current is None:
                return False, "expired"
            if current.status == "pending":
                current.status = "expired"
                current.event.set()
                return False, "expired"
            if current.status != "approved" or current.consumed:
                return False, current.status
            current.consumed = True
            return True, "approved"

    def cancel_all(self) -> int:
        """取消全部挂起中的审批请求，避免关闭或取消会话时死等。"""
        count = 0
        with self._lock:
            for record in self._pending.values():
                if record.status == "pending":
                    record.status = "denied"
                    record.event.set()
                    count += 1
        return count


@dataclass(frozen=True)
class ActionTokenRecord:
    """绑定截图帧的一次性游戏操作令牌。"""

    token: str
    run_id: str
    frame_hash: int
    width: int
    height: int
    issued_at: float
    expires_at: float
    frame_image: Image.Image


class ActionTokenStore:
    """签发并原子校验 60 秒帧绑定的一次性游戏恢复令牌。"""

    def __init__(
        self,
        *,
        ttl_seconds: float = 60.0,
        max_hamming_distance: int = 8,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._ttl_seconds = ttl_seconds
        self._max_hamming = max_hamming_distance
        self._clock = clock
        self._lock = threading.RLock()
        self._current: ActionTokenRecord | None = None

    def issue(self, *, run_id: str, image: Image.Image) -> str:
        """为当前帧签发新令牌，同时自动作废旧帧令牌。"""
        now = self._clock()
        token = f"act_{secrets.token_urlsafe(16)}"
        width, height = image.size
        record = ActionTokenRecord(
            token=token,
            run_id=run_id,
            frame_hash=compute_frame_dhash(image),
            width=width,
            height=height,
            issued_at=now,
            expires_at=now + self._ttl_seconds,
            frame_image=image.copy(),
        )
        with self._lock:
            self._current = record
        return token

    def invalidate(self) -> None:
        """在任务切换、窗口变更或新动作执行后立即作废当前令牌。"""
        with self._lock:
            self._current = None

    def consume(
        self,
        *,
        token: str,
        run_id: str,
        current_frame: Image.Image,
        target_box: tuple[int, int, int, int] | None = None,
    ) -> tuple[bool, str]:
        """原子校验并一次性消费令牌，验证运行 ID、有效期、分辨率及目标区域一致性。"""
        now = self._clock()
        with self._lock:
            record = self._current
            if record is None or not secrets.compare_digest(record.token, token):
                return False, "TOKEN_INVALID"
            # 无论后续比对是否成功，令牌一旦尝试消费即作废，禁止重试重放。
            self._current = None

        if now > record.expires_at:
            return False, "TOKEN_EXPIRED"
        if record.run_id != run_id:
            return False, "TOKEN_INVALID"
        if current_frame.size != (record.width, record.height):
            return False, "FRAME_CHANGED"

        if target_box is not None:
            before_hash = compute_frame_dhash(record.frame_image, target_box)
            after_hash = compute_frame_dhash(current_frame, target_box)
        else:
            before_hash = record.frame_hash
            after_hash = compute_frame_dhash(current_frame)

        if hamming_distance(before_hash, after_hash) > self._max_hamming:
            return False, "FRAME_CHANGED"
        if compute_region_mean_diff(record.frame_image, current_frame, target_box) > 14.0:
            return False, "FRAME_CHANGED"

        return True, "OK"
