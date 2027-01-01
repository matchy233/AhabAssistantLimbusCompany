"""M4 值守引擎状态机回归测试：正常零唤醒、暂停免超时、终结不重启、硬杀零重启、余量续跑与熔断。"""

from __future__ import annotations

from module.angela.models import ExitReason, RuntimeSnapshot, TaskPhase
from module.angela.settings import AngelaSettings
from tasks.angela.watchdog import WatchdogState, compute_effective_stall_timeout, evaluate_watchdog_tick


def _new_state(target: str = "mirror", *, rounds: int = 3, now: float = 100.0) -> WatchdogState:
    return WatchdogState(
        active=True,
        target="schemacraft" if target == "schemacraft" else "mirror",
        initial_target_rounds=rounds,
        last_run_id="run-1",
        started_at=now,
        last_progress_at=now,
    )


def test_watchdog_normal_progress_causes_zero_intervention() -> None:
    settings = AngelaSettings(watchdog_stall_margin_sec=30)
    assert compute_effective_stall_timeout(settings, base_stall_timeout=90) == 120.0
    state = _new_state("mirror", rounds=3, now=100.0)

    # 80 秒仍在 120 秒阈值内，不唤醒。
    d1 = evaluate_watchdog_tick(
        state,
        RuntimeSnapshot(phase=TaskPhase.RUNNING, run_id="run-1", target="mirror", completed_rounds=1),
        settings=settings,
        now=180.0,
        new_progress_detected=False,
        base_stall_timeout=90.0,
    )
    assert d1.action == "noop"
    assert state.confirmed_completed_rounds == 1
    assert state.last_progress_at == 180.0


def test_watchdog_pauses_stall_clock_during_pause_or_user_wait() -> None:
    settings = AngelaSettings(watchdog_stall_margin_sec=30)
    state = _new_state("schemacraft", rounds=0, now=100.0)

    # 第 150 秒进入等待用户（如 HDR 确认或切前台），持续 200 秒也不应误判停滞。
    d_wait1 = evaluate_watchdog_tick(
        state,
        RuntimeSnapshot(
            phase=TaskPhase.RUNNING, run_id="run-1", target="schemacraft", exit_reason=ExitReason.WAITING_FOR_USER
        ),
        settings=settings,
        now=150.0,
        new_progress_detected=False,
        base_stall_timeout=90.0,
    )
    assert d_wait1.action == "noop"

    d_wait2 = evaluate_watchdog_tick(
        state,
        RuntimeSnapshot(phase=TaskPhase.PAUSED, run_id="run-1", target="schemacraft"),
        settings=settings,
        now=350.0,
        new_progress_detected=False,
        base_stall_timeout=90.0,
    )
    assert d_wait2.action == "noop"

    # 恢复运行后已扣减暂停的 200 秒，因此 360 秒仍不超时。
    d_resume = evaluate_watchdog_tick(
        state,
        RuntimeSnapshot(phase=TaskPhase.RUNNING, run_id="run-1", target="schemacraft"),
        settings=settings,
        now=360.0,
        new_progress_detected=False,
        base_stall_timeout=90.0,
    )
    assert d_resume.action == "noop"


def test_watchdog_never_restarts_on_limit_reached_user_cancel_or_forced_terminate() -> None:
    settings = AngelaSettings()

    # 图式构筑达到周上限正常结束，严禁重启。
    sc_state = _new_state("schemacraft", rounds=0, now=100.0)
    d_cap = evaluate_watchdog_tick(
        sc_state,
        RuntimeSnapshot(
            phase=TaskPhase.IDLE, run_id="run-1", target="schemacraft", exit_reason=ExitReason.LIMIT_REACHED
        ),
        settings=settings,
        now=120.0,
        new_progress_detected=False,
        base_stall_timeout=90.0,
    )
    assert d_cap.action == "stop_complete"
    assert sc_state.active is False

    # 用户主动取消，严禁重启。
    cancel_state = _new_state("mirror", rounds=3, now=100.0)
    d_cancel = evaluate_watchdog_tick(
        cancel_state,
        RuntimeSnapshot(phase=TaskPhase.IDLE, run_id="run-1", target="mirror", exit_reason=ExitReason.USER_CANCELLED),
        settings=settings,
        now=120.0,
        new_progress_detected=False,
        base_stall_timeout=90.0,
    )
    assert d_cancel.action == "stop_complete"
    assert cancel_state.active is False

    # 强制 terminate 后直接熔断，严禁自动重启。
    hard_state = _new_state("mirror", rounds=3, now=100.0)
    d_hard = evaluate_watchdog_tick(
        hard_state,
        RuntimeSnapshot(
            phase=TaskPhase.IDLE,
            run_id="run-1",
            target="mirror",
            exit_reason=ExitReason.FORCED_TERMINATED,
            forced_terminated=True,
        ),
        settings=settings,
        now=120.0,
        new_progress_detected=False,
        base_stall_timeout=90.0,
    )
    assert d_hard.action == "circuit_break"
    assert hard_state.circuit_broken is True
    assert hard_state.active is False


def test_watchdog_tracks_remaining_mirror_rounds_and_circuit_breaks_on_repeat_error() -> None:
    settings = AngelaSettings(watchdog_cooldown_sec=10, watchdog_max_recoveries=5)
    state = _new_state("mirror", rounds=4, now=100.0)

    # 先完成 2 局，随后出现偶发失败 -> 首次恢复只重启剩余 2 局。
    d1 = evaluate_watchdog_tick(
        state,
        RuntimeSnapshot(
            phase=TaskPhase.IDLE,
            run_id="run-1",
            target="mirror",
            completed_rounds=2,
            exit_reason=ExitReason.TRANSIENT_FAILURE,
            detail="network timeout",
        ),
        settings=settings,
        now=150.0,
        new_progress_detected=False,
        base_stall_timeout=90.0,
    )
    assert d1.action == "restart_task"
    assert d1.remaining_rounds == 2
    assert state.recoveries_used == 1

    # 冷却期内不重复动作。
    d_cool = evaluate_watchdog_tick(
        state,
        RuntimeSnapshot(
            phase=TaskPhase.IDLE,
            run_id="run-2",
            target="mirror",
            completed_rounds=0,
            exit_reason=ExitReason.TRANSIENT_FAILURE,
            detail="network timeout",
        ),
        settings=settings,
        now=155.0,
        new_progress_detected=False,
        base_stall_timeout=90.0,
    )
    assert d_cool.action == "noop"

    # 冷却过后同一错误签名在无真实进展的情况下再次失败 -> 第 2 次直接熔断。
    d2 = evaluate_watchdog_tick(
        state,
        RuntimeSnapshot(
            phase=TaskPhase.IDLE,
            run_id="run-2",
            target="mirror",
            completed_rounds=0,
            exit_reason=ExitReason.TRANSIENT_FAILURE,
            detail="network timeout",
        ),
        settings=settings,
        now=165.0,
        new_progress_detected=False,
        base_stall_timeout=90.0,
    )
    assert d2.action == "circuit_break"
    assert state.circuit_broken is True
    assert state.active is False


def test_watchdog_engine_live_logs_prevent_false_stall_and_real_stall_restarts_after_stop() -> None:
    from module.angela.models import ToolResult
    from module.angela.runtime import AngelaLogBuffer, RunEventBuffer
    from tasks.angela.watchdog import WatchdogEngine

    now = [100.0]

    class _StatefulHost:
        def __init__(self) -> None:
            self.phase = TaskPhase.IDLE
            self.run_id = ""
            self.exit_reason = None
            self.completed_rounds = 0
            self.starts: list[int | None] = []
            self.stops: list[str | None] = []
            self.logs = AngelaLogBuffer()
            self.events = RunEventBuffer(clock=lambda: now[0])

        def get_snapshot(self) -> RuntimeSnapshot:
            return RuntimeSnapshot(
                phase=self.phase,
                run_id=self.run_id,
                target="mirror",
                completed_rounds=self.completed_rounds,
                exit_reason=self.exit_reason,
            )

        def read_logs(self, cursor: int = 0, limit: int = 80):
            return self.logs.read_since(cursor=cursor, limit=limit)

        def read_events(self, sequence: int = 0, limit: int = 100):
            return self.events.read_since(sequence=sequence, limit=limit)

        def get_config_summary(self, fields=None):
            return {"revision": "r1", "values": {"set_mirror_count": 3}}

        def preview_config_patch(self, patch):
            return [], []

        def apply_config_patch(self, patch, expected_revision):
            return ToolResult(ok=True)

        def get_latest_frame(self):
            return None, 0.0, self.run_id

        def ocr_image(self, image, box=None):
            return ""

        def perform_verified_game_click(self, *, x, y, verifier):
            return False, "NO_FRAME_AVAILABLE", ""

        def start_mirror(self, max_rounds=None) -> ToolResult:
            self.starts.append(max_rounds)
            self.run_id = f"run-{len(self.starts)}"
            self.phase = TaskPhase.RUNNING
            self.exit_reason = None
            self.completed_rounds = 0
            self.events.record(run_id=self.run_id, event_type="task_started", phase=TaskPhase.RUNNING)
            return ToolResult(ok=True, data={"run_id": self.run_id})

        def start_schemacraft(self) -> ToolResult:
            return ToolResult(ok=True)

        def stop_run(self, run_id=None) -> ToolResult:
            self.stops.append(run_id)
            self.phase = TaskPhase.IDLE
            self.exit_reason = ExitReason.USER_CANCELLED
            return ToolResult(ok=True)

    host = _StatefulHost()
    settings = AngelaSettings(watchdog_stall_margin_sec=30, watchdog_cooldown_sec=5, watchdog_max_recoveries=3)
    engine = WatchdogEngine(host=host, settings_provider=lambda: settings, poll_interval=60.0, clock=lambda: now[0])

    # 空闲时调用 stop(stop_active_task=True) 绝不能误停宿主任务。
    engine.stop(stop_active_task=True)
    assert host.stops == []

    res = engine.start(target="mirror", target_rounds=3)
    assert res.ok is True
    assert host.starts == [3]

    # 长局运行超过 150 秒期间持续有日志推进，不应误判停滞。
    for step_t in (160.0, 220.0, 280.0):
        now[0] = step_t
        host.logs.append(level="INFO", message=f"战斗回合推进 t={step_t}")
        assert engine.step_once().action == "noop"
    assert host.stops == []

    # 真正静默超过 120 秒 -> 先发出 stop_run，任务以 USER_CANCELLED 退出后，下一拍必须自动重启而非误终止！
    now[0] = 410.0
    d_stop = engine.step_once()
    assert d_stop.action == "restart_task"
    assert host.stops == ["run-1"]
    assert engine.status_dict()["active"] is True

    now[0] = 412.0
    d_restart = engine.step_once()
    assert d_restart.action == "restart_task"
    assert host.starts == [3, 3]
    assert engine.status_dict()["active"] is True

    engine.stop(stop_active_task=False)


def test_watchdog_stop_timeout_breaks_circuit_and_liveness_does_not_clear_error_streak() -> None:
    settings = AngelaSettings(watchdog_stall_margin_sec=30, watchdog_cooldown_sec=5, watchdog_max_recoveries=5)

    # 1. 停滞发停后任务卡死不退出，超过 45 秒宽限期必须熔断。
    stuck_state = _new_state("mirror", rounds=3, now=100.0)
    d1 = evaluate_watchdog_tick(
        stuck_state,
        RuntimeSnapshot(phase=TaskPhase.RUNNING, run_id="run-1", target="mirror"),
        settings=settings,
        now=230.0,
        new_progress_detected=False,
        base_stall_timeout=90.0,
    )
    assert d1.action == "restart_task" and stuck_state.pending_restart_after_stop is True

    d_wait = evaluate_watchdog_tick(
        stuck_state,
        RuntimeSnapshot(phase=TaskPhase.STOPPING, run_id="run-1", target="mirror"),
        settings=settings,
        now=260.0,
        new_progress_detected=False,
        base_stall_timeout=90.0,
    )
    assert d_wait.action == "noop"

    d_break = evaluate_watchdog_tick(
        stuck_state,
        RuntimeSnapshot(phase=TaskPhase.STOPPING, run_id="run-1", target="mirror"),
        settings=settings,
        now=280.0,
        new_progress_detected=False,
        base_stall_timeout=90.0,
    )
    assert d_break.action == "circuit_break"
    assert stuck_state.circuit_broken is True

    # 2. 用户主动停止期间处于 STOPPING，超过停滞阈值也绝不能重启。
    user_stopping = _new_state("mirror", rounds=3, now=100.0)
    d_user = evaluate_watchdog_tick(
        user_stopping,
        RuntimeSnapshot(phase=TaskPhase.STOPPING, run_id="run-1", target="mirror"),
        settings=settings,
        now=500.0,
        new_progress_detected=False,
        base_stall_timeout=90.0,
    )
    assert d_user.action == "noop" and user_stopping.pending_restart_after_stop is False

    # 3. 普通保活日志刷新时间但绝不清零连续同类错误计数，第二次同类错误必须熔断。
    streak = _new_state("mirror", rounds=3, now=100.0)
    streak.consecutive_same_error = 1
    streak.last_error_signature = "transient_failure:boom"
    streak.pending_recovery_verify = True
    evaluate_watchdog_tick(
        streak,
        RuntimeSnapshot(phase=TaskPhase.RUNNING, run_id="run-2", target="mirror"),
        settings=settings,
        now=130.0,
        new_progress_detected=False,
        liveness_detected=True,
        base_stall_timeout=90.0,
    )
    assert streak.consecutive_same_error == 1
    d_second = evaluate_watchdog_tick(
        streak,
        RuntimeSnapshot(
            phase=TaskPhase.IDLE,
            run_id="run-2",
            target="mirror",
            exit_reason=ExitReason.TRANSIENT_FAILURE,
            detail="boom",
        ),
        settings=settings,
        now=150.0,
        new_progress_detected=False,
        base_stall_timeout=90.0,
    )
    assert d_second.action == "circuit_break"
