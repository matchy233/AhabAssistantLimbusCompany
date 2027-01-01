"""镜牢与图式构筑确定性值守引擎：常态零模型消耗、协同内建重连、严格熔断与余量续跑。"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Literal

from module.angela.models import (
    CardAction,
    ExitReason,
    MetricItem,
    RuntimeSnapshot,
    StatusCard,
    TaskPhase,
    ToolErrorCode,
    ToolResult,
    UiCard,
)
from module.angela.runtime import RuntimeHost
from module.angela.settings import AngelaSettings
from tasks.base.retry import get_task_stall_timeout

WatchdogTarget = Literal["mirror", "schemacraft"]

_TERMINAL_NO_RESTART_REASONS = frozenset(
    {
        ExitReason.COMPLETED,
        ExitReason.USER_CANCELLED,
        ExitReason.LIMIT_REACHED,
        ExitReason.NO_ELIGIBLE_TEAM,
        ExitReason.FATAL_FAILURE,
    }
)

_PAUSE_TIMER_REASONS = frozenset(
    {
        ExitReason.WAITING_FOR_USER,
        ExitReason.PAUSED,
        ExitReason.RECOVERING,
    }
)


@dataclass
class WatchdogState:
    """值守会话的可观察状态。"""

    active: bool = False
    target: WatchdogTarget | None = None
    initial_target_rounds: int = 0
    confirmed_completed_rounds: int = 0
    last_observed_run_rounds: int = 0
    last_run_id: str = ""
    recoveries_used: int = 0
    ai_calls_used: int = 0
    consecutive_same_error: int = 0
    last_error_signature: str = ""
    started_at: float = 0.0
    last_progress_at: float = 0.0
    last_recovery_at: float = 0.0
    stall_paused_since: float | None = None
    pending_recovery_verify: bool = False
    pending_restart_after_stop: bool = False
    pending_restart_rounds: int | None = None
    stop_requested_at: float = 0.0
    circuit_broken: bool = False
    stop_reason: str = ""
    last_event_sequence: int = 0
    last_log_cursor: int = 0


@dataclass(frozen=True)
class WatchdogDecision:
    """单次确定性心跳检查给出的明确动作指令。"""

    action: Literal["noop", "restart_task", "stop_complete", "circuit_break", "escalate_ai"]
    reason: str
    error_signature: str = ""
    remaining_rounds: int | None = None


def compute_effective_stall_timeout(settings: AngelaSettings, *, base_stall_timeout: float | None = None) -> float:
    """计算值守停滞阈值：始终晚于内建 retry.py 超时，避免两套恢复同时动手。"""
    base = float(get_task_stall_timeout()) if base_stall_timeout is None else float(base_stall_timeout)
    return base + float(settings.watchdog_stall_margin_sec)


def evaluate_watchdog_tick(
    state: WatchdogState,
    snapshot: RuntimeSnapshot,
    *,
    settings: AngelaSettings,
    now: float,
    new_progress_detected: bool,
    liveness_detected: bool = False,
    base_stall_timeout: float | None = None,
    stop_grace_sec: float = 45.0,
) -> WatchdogDecision:
    """纯函数评估一次值守心跳，决定继续观察、正常结束、按余量重启还是触发熔断。"""
    if not state.active or state.target is None:
        return WatchdogDecision(action="noop", reason="值守未激活")

    # 1. 硬杀（QThread.terminate）后严禁自动重启，必须人工介入确认状态。
    if snapshot.forced_terminated or snapshot.exit_reason == ExitReason.FORCED_TERMINATED:
        state.active = False
        state.circuit_broken = True
        state.stop_reason = "检测到底层线程被强制终止（terminate），已停止值守并禁止自动重启，请人工检查游戏状态。"
        return WatchdogDecision(
            action="circuit_break",
            reason=state.stop_reason,
            error_signature="forced_terminated",
        )

    # 1.5 严格校验运行归属：如果当前运行中的任务既不是值守发起的 run_id、又属于外部手动入口，立即退出观察不误停他人任务。
    if (
        snapshot.phase in (TaskPhase.STARTING, TaskPhase.RUNNING, TaskPhase.PAUSED, TaskPhase.STOPPING)
        and snapshot.owner == "manual_ui"
        and state.last_run_id
        and snapshot.run_id != state.last_run_id
    ):
        state.active = False
        state.stop_reason = f"检测到用户通过主界面启动了其他任务 ({snapshot.target})，值守已自动让出控制权。"
        return WatchdogDecision(action="stop_complete", reason=state.stop_reason)

    # 2. 累加镜牢已确认完成局数，跨重启不重复刷满原局数。
    if snapshot.run_id and snapshot.run_id != state.last_run_id:
        state.last_run_id = snapshot.run_id
        state.last_observed_run_rounds = 0
    if snapshot.completed_rounds > state.last_observed_run_rounds:
        delta = snapshot.completed_rounds - state.last_observed_run_rounds
        state.confirmed_completed_rounds += delta
        state.last_observed_run_rounds = snapshot.completed_rounds
        new_progress_detected = True

    # 只有真实业务进展才会清除待验证恢复标记与连续失败计数；普通运行日志仅刷新停滞计时器。
    if new_progress_detected:
        state.last_progress_at = now
        state.stall_paused_since = None
        if state.pending_recovery_verify:
            state.pending_recovery_verify = False
            state.consecutive_same_error = 0
            state.last_error_signature = ""
    elif liveness_detected:
        state.last_progress_at = now
        state.stall_paused_since = None

    # 3. 暂停、等待用户（HDR/前台）或底层重连期间冻结停滞计时器。
    is_paused_or_waiting = snapshot.phase == TaskPhase.PAUSED or snapshot.exit_reason in _PAUSE_TIMER_REASONS
    if is_paused_or_waiting:
        if state.stall_paused_since is None:
            state.stall_paused_since = now
        return WatchdogDecision(action="noop", reason="等待用户操作或底层重连中，已暂停停滞计时。")

    if state.stall_paused_since is not None:
        paused_duration = max(0.0, now - state.stall_paused_since)
        state.last_progress_at += paused_duration
        state.stall_paused_since = None

    # 4. 运行中：区分「等待我们发起的停滞停机（有界超时熔断）」「用户手动停止中（绝不重启）」与「常规停滞检测」。
    if snapshot.phase in (TaskPhase.STARTING, TaskPhase.RUNNING, TaskPhase.STOPPING):
        if state.pending_restart_after_stop:
            if state.stop_requested_at > 0 and now - state.stop_requested_at >= stop_grace_sec:
                state.active = False
                state.pending_restart_after_stop = False
                state.circuit_broken = True
                state.stop_reason = f"停滞任务在发出协作停止后超过 {int(stop_grace_sec)} 秒仍未退出，已触发熔断停止值守并请求人工/AI 排查。"
                return WatchdogDecision(
                    action="circuit_break",
                    reason=state.stop_reason,
                    error_signature="stop_timeout",
                )
            return WatchdogDecision(action="noop", reason="已请求停止停滞任务，等待其退出后自动重启。")

        # 用户主动停止过程中处于 STOPPING 态，绝不能按停滞重新拉起。
        if snapshot.phase == TaskPhase.STOPPING:
            return WatchdogDecision(action="noop", reason="任务正在按用户请求停止中。")

        stall_limit = compute_effective_stall_timeout(settings, base_stall_timeout=base_stall_timeout)
        elapsed_idle = now - state.last_progress_at
        if elapsed_idle >= stall_limit:
            sig = f"stall:{state.target}"
            return _decide_recovery_or_break(
                state,
                settings=settings,
                now=now,
                signature=sig,
                detail=f"任务超过 {int(stall_limit)} 秒无进展",
                mark_pending_restart=True,
            )
        return WatchdogDecision(action="noop", reason="任务正常运行中")

    # 5. 若此前是我们因停滞主动发出的停止，任务刚退出到 IDLE 时立即执行真正的重启。
    if state.pending_restart_after_stop:
        state.pending_restart_after_stop = False
        remaining = state.pending_restart_rounds
        state.pending_restart_rounds = None
        if state.target == "mirror" and state.initial_target_rounds > 0:
            remaining = max(0, state.initial_target_rounds - state.confirmed_completed_rounds)
            if remaining == 0:
                state.active = False
                state.stop_reason = f"镜牢已完成目标局数（{state.confirmed_completed_rounds}/{state.initial_target_rounds}），值守完成。"
                return WatchdogDecision(action="stop_complete", reason=state.stop_reason)
        state.last_progress_at = now
        return WatchdogDecision(
            action="restart_task",
            reason="停滞任务已安全停止，正在按剩余目标重新启动。",
            error_signature=state.last_error_signature,
            remaining_rounds=remaining,
        )

    # 6. 任务已结束回到 IDLE/FINISHED/CANCELLED/FAILED：先判断是否为正常终结原因。
    exit_reason = snapshot.exit_reason
    if exit_reason in _TERMINAL_NO_RESTART_REASONS:
        state.active = False
        state.stop_reason = f"任务正常结束或已由用户停止（原因={exit_reason.value}），值守随之结束。"
        return WatchdogDecision(action="stop_complete", reason=state.stop_reason)

    # 镜牢目标局数已全部达标时正常结束，不再重启。
    if state.target == "mirror" and state.initial_target_rounds > 0:
        if state.confirmed_completed_rounds >= state.initial_target_rounds:
            state.active = False
            state.stop_reason = (
                f"镜牢已完成目标局数（{state.confirmed_completed_rounds}/{state.initial_target_rounds}），值守完成。"
            )
            return WatchdogDecision(action="stop_complete", reason=state.stop_reason)

    # 其余非正常退出（如 transient_failure 或未知中断）进入受控恢复与熔断判断。
    sig = f"{exit_reason.value if exit_reason else 'unexpected_exit'}:{(snapshot.detail or '')[:60]}"
    return _decide_recovery_or_break(
        state,
        settings=settings,
        now=now,
        signature=sig,
        detail=snapshot.detail or f"任务意外结束 ({exit_reason.value if exit_reason else 'unknown'})",
    )


def _decide_recovery_or_break(
    state: WatchdogState,
    *,
    settings: AngelaSettings,
    now: float,
    signature: str,
    detail: str,
    mark_pending_restart: bool = False,
) -> WatchdogDecision:
    if state.last_recovery_at > 0 and now - state.last_recovery_at < settings.watchdog_cooldown_sec:
        return WatchdogDecision(action="noop", reason="恢复冷却期内，暂不重复动作。")

    if signature == state.last_error_signature:
        state.consecutive_same_error += 1
    else:
        state.last_error_signature = signature
        state.consecutive_same_error = 1

    # 同签名连续失败 2 次立即熔断。
    if state.consecutive_same_error >= 2:
        state.active = False
        state.circuit_broken = True
        state.stop_reason = f"同类故障连续出现 {state.consecutive_same_error} 次（{detail}），已触发熔断停止值守。"
        return WatchdogDecision(action="circuit_break", reason=state.stop_reason, error_signature=signature)

    # 超过单次值守恢复总预算立即熔断。
    if state.recoveries_used >= settings.watchdog_max_recoveries:
        state.active = False
        state.circuit_broken = True
        state.stop_reason = f"已达最大恢复次数上限（{settings.watchdog_max_recoveries} 次），已触发熔断停止值守。"
        return WatchdogDecision(action="circuit_break", reason=state.stop_reason, error_signature=signature)

    remaining: int | None = None
    if state.target == "mirror" and state.initial_target_rounds > 0:
        remaining = max(0, state.initial_target_rounds - state.confirmed_completed_rounds)
        if remaining == 0:
            state.active = False
            state.stop_reason = "剩余镜牢局数为 0，值守完成。"
            return WatchdogDecision(action="stop_complete", reason=state.stop_reason)

    state.recoveries_used += 1
    state.last_recovery_at = now
    state.last_progress_at = now
    state.pending_recovery_verify = True
    if mark_pending_restart:
        state.pending_restart_after_stop = True
        state.pending_restart_rounds = remaining
        state.stop_requested_at = now
    return WatchdogDecision(
        action="restart_task",
        reason=f"触发第 {state.recoveries_used} 次受控恢复：{detail}",
        error_signature=signature,
        remaining_rounds=remaining,
    )


class WatchdogEngine:
    """后台确定性值守循环，与 RuntimeHost 和 AngelaSession 协同工作。"""

    def __init__(
        self,
        *,
        host: RuntimeHost,
        settings_provider: Callable[[], AngelaSettings],
        on_incident: Callable[[str, UiCard, bool], None] | None = None,
        on_state_changed: Callable[[bool, str], None] | None = None,
        poll_interval: float = 5.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._host = host
        self._settings_provider = settings_provider
        self._on_incident = on_incident
        self._on_state_changed = on_state_changed
        self._poll_interval = max(0.5, poll_interval)
        self._clock = clock

        self._lock = threading.RLock()
        self._state = WatchdogState()
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None

    def status_dict(self) -> dict[str, Any]:
        """返回当前值守状态的可序列化字典。"""
        with self._lock:
            s = self._state
            return {
                "active": s.active,
                "target": s.target or "",
                "initial_target_rounds": s.initial_target_rounds,
                "confirmed_completed_rounds": s.confirmed_completed_rounds,
                "recoveries_used": s.recoveries_used,
                "ai_calls_used": s.ai_calls_used,
                "circuit_broken": s.circuit_broken,
                "stop_reason": s.stop_reason,
                "last_error_signature": s.last_error_signature,
            }

    def build_status_card(self) -> StatusCard:
        """构造展示当前值守状态与预算的可信 StatusCard。"""
        data = self.status_dict()
        target_label = {"mirror": "镜牢", "schemacraft": "图式构筑"}.get(data["target"], "未启动")
        actions: list[CardAction] = []
        if data["active"]:
            actions.append(CardAction(action_id="stop_watchdog", label="停止值守", style="danger"))
        else:
            actions.append(CardAction(action_id="start_watchdog_mirror", label="值守镜牢", style="primary"))
            actions.append(CardAction(action_id="start_watchdog_schemacraft", label="值守图式构筑"))
        return StatusCard(
            title=f"值守状态 · {target_label}",
            phase=TaskPhase.RUNNING if data["active"] else TaskPhase.IDLE,
            summary=data["stop_reason"] or ("值守运行中（正常推进期间零模型消耗）" if data["active"] else "值守未启动"),
            metrics=[
                MetricItem(label="已确认完成局数", value=str(data["confirmed_completed_rounds"])),
                MetricItem(label="已用恢复次数", value=str(data["recoveries_used"])),
                MetricItem(label="AI 介入次数", value=str(data["ai_calls_used"])),
                MetricItem(label="熔断状态", value="已熔断" if data["circuit_broken"] else "正常"),
            ],
            actions=actions,
        )

    def start(self, *, target: WatchdogTarget, target_rounds: int | None = None) -> ToolResult:
        """启动指定目标的确定性值守并在空闲时自动拉起目标任务。"""
        with self._lock:
            if self._state.active:
                return ToolResult(
                    ok=False,
                    error_code=ToolErrorCode.TASK_BUSY,
                    message=f"当前已在值守 {self._state.target}，请先停止当前值守。",
                    recoverable=True,
                )

        snap = self._host.get_snapshot()
        resolved_rounds = int(target_rounds or 0)
        if target == "mirror" and resolved_rounds <= 0:
            cfg_sum = self._host.get_config_summary(fields=["set_mirror_count"])
            resolved_rounds = int(cfg_sum.get("values", {}).get("set_mirror_count") or 1)

        # 若当前空闲，立即单向启动被值守任务；若已在运行同目标任务则直接接管观察。
        if snap.phase == TaskPhase.IDLE:
            start_res = (
                self._host.start_mirror(max_rounds=resolved_rounds)
                if target == "mirror"
                else self._host.start_schemacraft()
            )
            if not start_res.ok:
                return start_res
            snap = self._host.get_snapshot()
        elif snap.target and snap.target != target:
            return ToolResult(
                ok=False,
                error_code=ToolErrorCode.TASK_BUSY,
                message=f"当前正在运行其他任务 ({snap.target})，无法启动 {target} 值守。",
                recoverable=True,
            )

        now = self._clock()
        events_info = self._host.read_events(sequence=0, limit=1)
        logs_info = self._host.read_logs(cursor=0, limit=1)
        with self._lock:
            self._state = WatchdogState(
                active=True,
                target=target,
                initial_target_rounds=resolved_rounds,
                last_run_id=snap.run_id,
                started_at=now,
                last_progress_at=now,
                last_event_sequence=int(events_info.get("next_sequence") or 0),
                last_log_cursor=int(logs_info.get("next_cursor") or 0),
            )
            self._stop_event.clear()
            self._thread = threading.Thread(target=self._loop, name=f"AngelaWatchdog-{target}", daemon=True)
            self._thread.start()

        if self._on_state_changed is not None:
            self._on_state_changed(True, target)

        card = self.build_status_card()
        return ToolResult(
            ok=True,
            data=self.status_dict(),
            message=f"已开启{'镜牢' if target == 'mirror' else '图式构筑'}值守。",
            cards=[card],
        )

    def stop(self, *, stop_active_task: bool = False) -> ToolResult:
        """停止值守循环，可选同步请求底层任务协作停止。"""
        with self._lock:
            was_active = self._state.active
            owned_run_id = self._state.last_run_id
            self._state.active = False
            self._state.pending_restart_after_stop = False
            self._state.stop_reason = "用户主动停止值守。"
            self._stop_event.set()
            thread = self._thread
            self._thread = None

        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=3.0)

        # 仅在值守确曾处于活跃状态时才允许连带停止其绑定的 run_id，防止空闲时误停其他任务。
        if was_active and stop_active_task:
            self._host.stop_run(run_id=owned_run_id or None)

        if was_active and self._on_state_changed is not None:
            self._on_state_changed(False, "")

        return ToolResult(
            ok=True,
            data=self.status_dict(),
            message="值守已停止。",
            cards=[self.build_status_card()],
        )

    def _loop(self) -> None:
        while not self._stop_event.is_set():
            self._stop_event.wait(self._poll_interval)
            if self._stop_event.is_set():
                break
            try:
                self.step_once()
            except Exception:
                continue

    def step_once(self) -> WatchdogDecision:
        """执行一次单步心跳评估并落实动作（供循环与测试直接调用）。"""
        snap = self._host.get_snapshot()
        settings = self._settings_provider()

        with self._lock:
            if not self._state.active:
                return WatchdogDecision(action="noop", reason="值守未激活")
            seq = self._state.last_event_sequence
            log_cursor = self._state.last_log_cursor
        events_page = self._host.read_events(sequence=seq, limit=50)
        new_events = events_page.get("events", [])
        # 严格区分「真实业务进展事件（可重置失败计数）」与「非轮询保活日志（仅刷新停滞计时器）」。
        event_progress = any(
            evt.get("event_type") in ("mirror_progress", "schemacraft_progress")
            for evt in new_events
            if isinstance(evt, dict)
        )
        logs_page = self._host.read_logs(cursor=log_cursor, limit=50)
        new_logs = logs_page.get("entries", [])
        liveness = bool(
            snap.phase == TaskPhase.RUNNING
            and any(
                entry.get("level") == "INFO"
                and not any(
                    noise in str(entry.get("message", ""))
                    for noise in ("连接超时", "等待", "重试", "正在初始化", "已启动")
                )
                for entry in new_logs
                if isinstance(entry, dict)
            )
        )

        with self._lock:
            self._state.last_event_sequence = int(events_page.get("next_sequence") or seq)
            self._state.last_log_cursor = int(logs_page.get("next_cursor") or log_cursor)
            decision = evaluate_watchdog_tick(
                self._state,
                snap,
                settings=settings,
                now=self._clock(),
                new_progress_detected=event_progress,
                liveness_detected=liveness,
            )
            target = self._state.target
            ai_allowed = self._state.ai_calls_used < settings.watchdog_max_ai_calls

        if decision.action == "restart_task" and target is not None:
            if snap.phase in (TaskPhase.RUNNING, TaskPhase.STARTING):
                self._host.stop_run(run_id=snap.run_id or None)
            else:
                res = (
                    self._host.start_mirror(max_rounds=decision.remaining_rounds)
                    if target == "mirror"
                    else self._host.start_schemacraft()
                )
                if res.ok and res.data.get("run_id"):
                    with self._lock:
                        self._state.last_run_id = str(res.data["run_id"])
                        self._state.last_observed_run_rounds = 0
            if self._on_incident is not None:
                trigger_ai = ai_allowed and snap.phase not in (TaskPhase.RUNNING, TaskPhase.STARTING)
                if trigger_ai:
                    with self._lock:
                        self._state.ai_calls_used += 1
                self._on_incident(decision.reason, self.build_status_card(), trigger_ai)
        elif decision.action in ("stop_complete", "circuit_break"):
            if self._on_state_changed is not None:
                self._on_state_changed(False, "")
            if self._on_incident is not None:
                trigger_ai = ai_allowed and decision.action == "circuit_break"
                if trigger_ai:
                    with self._lock:
                        self._state.ai_calls_used += 1
                self._on_incident(decision.reason, self.build_status_card(), trigger_ai)
            self._stop_event.set()

        return decision

    def mcp_handlers(self) -> dict[str, Callable[[dict[str, Any]], ToolResult]]:
        """返回供 McpToolRegistry 注册的值守处理器映射。"""
        return {
            "status": lambda _args: ToolResult(
                ok=True,
                data=self.status_dict(),
                message="已获取值守状态。",
                cards=[self.build_status_card()],
            ),
            "start": lambda args: self.start(
                target="schemacraft" if args.get("target") == "schemacraft" else "mirror",
                target_rounds=int(args["target_rounds"]) if args.get("target_rounds") is not None else None,
            ),
            "stop": lambda args: self.stop(stop_active_task=bool(args.get("stop_active_task", False))),
        }
