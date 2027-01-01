"""M2 运行时底座与共享任务协调器回归测试。"""

from __future__ import annotations

import logging
from types import SimpleNamespace

from pydantic import BaseModel

from app.tools.angela.coordinator import TaskCoordinator
from module.angela.models import ExitReason, TaskPhase, ToolErrorCode
from module.angela.runtime import AngelaLogBuffer, MemoryConfigAdapter, RunEventBuffer


class _SampleConfigModel(BaseModel):
    set_mirror_count: int = 3
    hard_mirror: bool = False
    task_stall_timeout: int = 90
    game_path: str = r"C:\Games\LimbusCompany.exe"
    after_completion_power_action: str = "none"


class _SampleConfig:
    def __init__(self) -> None:
        self.config = _SampleConfigModel()
        self.version = "1.0.9"
        self.simulator = False
        self.set_mirror_count = 3

    def get_value(self, key: str, default=None):
        return getattr(self.config, key, default)

    def set_value(self, key: str, value) -> None:
        setattr(self.config, key, value)


def test_angela_log_buffer_redacts_and_tracks_cursor_gap() -> None:
    buf = AngelaLogBuffer(max_entries=50, secret_provider=lambda: ["secret-token-1234"])
    for idx in range(60):
        buf.append(level="INFO", message=f"line {idx} secret-token-1234")

    # 游标 1 已被环形覆盖，必须显式返回 gap=True。
    res = buf.read_since(cursor=1, limit=10)
    assert res["gap"] is True
    assert res["oldest_cursor"] == 11
    assert len(res["entries"]) == 10
    assert all("secret-token-1234" not in item["message"] for item in res["entries"])

    # 挂载真实 logging.Logger 验证写入并安全卸载。
    fake_api_key = "-".join(["sk", "proj", "1234567890abcdefghij"])
    logger = logging.getLogger("AALC.test_angela_buffer")
    logger.setLevel(logging.INFO)
    buf.attach(logger)
    try:
        logger.info(f"hello {fake_api_key}")
    finally:
        buf.detach(logger)
    tail = buf.read_since(cursor=0, limit=1)
    assert fake_api_key not in tail["entries"][0]["message"]


def test_run_event_buffer_tracks_sequence_and_gap() -> None:
    fake_api_key = "-".join(["sk", "proj", "secret1234567890abcd"])
    now = [10.0]
    buf = RunEventBuffer(max_events=50, clock=lambda: now[0])
    for idx in range(55):
        now[0] += 1.0
        buf.record(
            run_id="r1",
            event_type="tick",
            phase=TaskPhase.RUNNING,
            progress=str(idx),
            detail=rf"err {fake_api_key} C:\Users\alice\file.py",
        )

    page = buf.read_since(sequence=1, limit=5)
    assert page["gap"] is True
    assert page["oldest_sequence"] == 6
    assert len(page["events"]) == 5
    latest = buf.latest()
    assert latest is not None and latest.sequence == 55
    assert fake_api_key not in latest.detail
    assert "alice" not in latest.detail


def test_memory_config_adapter_enforces_allowlist_idle_and_revision() -> None:
    cfg_obj = _SampleConfig()
    applied_events: list[dict] = []
    adapter = MemoryConfigAdapter(cfg_obj, on_applied=applied_events.append)

    summary = adapter.read_safe_summary()
    assert "set_mirror_count" in summary["values"]
    assert "game_path" not in summary["values"]
    assert "after_completion_power_action" not in summary["values"]
    rev = summary["revision"]

    # 运行态禁止修改配置。
    busy_res = adapter.apply_patch({"set_mirror_count": 5}, expected_revision=rev, is_idle=False)
    assert busy_res.ok is False and busy_res.error_code == ToolErrorCode.NOT_IDLE

    # 危险字段必须被白名单拒绝。
    forbidden_res = adapter.apply_patch(
        {"set_mirror_count": 5, "game_path": r"C:\Windows\System32\calc.exe"},
        expected_revision=rev,
        is_idle=True,
    )
    assert forbidden_res.ok is False and forbidden_res.error_code == ToolErrorCode.FIELD_FORBIDDEN
    assert cfg_obj.config.set_mirror_count == 3

    # 正常更新成功并刷新 revision。
    ok_res = adapter.apply_patch({"set_mirror_count": 5, "hard_mirror": True}, expected_revision=rev, is_idle=True)
    assert ok_res.ok is True
    assert cfg_obj.config.set_mirror_count == 5
    assert cfg_obj.config.hard_mirror is True
    assert applied_events == [{"hard_mirror": True, "set_mirror_count": 5}]

    # 旧 revision 必须触发冲突拒绝。
    conflict_res = adapter.apply_patch({"set_mirror_count": 6}, expected_revision=rev, is_idle=True)
    assert conflict_res.ok is False and conflict_res.error_code == ToolErrorCode.CONFIG_CONFLICT


def test_task_coordinator_enforces_single_slot_and_drops_stale_events(qapp) -> None:
    cfg_obj = _SampleConfig()
    coord = TaskCoordinator(config_obj=cfg_obj)
    try:
        run_id, err = coord._reserve_slot_on_gui(owner="angela", target="mirror", target_rounds=3)
        assert err is None and run_id is not None
        assert coord.is_busy() is True

        # 槽位占用中禁止并发启动第二个任务。
        run_id2, err2 = coord._reserve_slot_on_gui(owner="angela", target="schemacraft")
        assert run_id2 is None
        assert err2 is not None and err2.error_code == ToolErrorCode.TASK_BUSY

        # 过期/伪造 run_id 的完成通知必须被静默丢弃。
        assert (
            coord._complete_run_on_gui(
                run_id="run_stale_999",
                phase=TaskPhase.FINISHED,
                exit_reason=ExitReason.COMPLETED,
            )
            is False
        )
        assert coord.get_snapshot().phase == TaskPhase.STARTING

        # STOPPING 状态禁止启动新任务，直到收到真实结束确认。
        coord._phase = TaskPhase.STOPPING
        _, err_stopping = coord._reserve_slot_on_gui(owner="angela", target="mirror")
        assert err_stopping is not None and err_stopping.error_code == ToolErrorCode.TASK_BUSY

        # 真实 run_id 完结后恢复 IDLE，并保留强制终止标记。
        assert (
            coord._complete_run_on_gui(
                run_id=run_id,
                phase=TaskPhase.CANCELLED,
                exit_reason=ExitReason.FORCED_TERMINATED,
                forced_terminated=True,
                detail="hard kill",
            )
            is True
        )
        snap = coord.get_snapshot()
        assert snap.phase == TaskPhase.IDLE
        assert snap.forced_terminated is True
        assert snap.exit_reason == ExitReason.FORCED_TERMINATED
    finally:
        coord.shutdown()


def test_task_coordinator_detects_preexisting_ui_task(qapp) -> None:
    fake_thread = SimpleNamespace(isRunning=lambda: True)
    fake_window = SimpleNamespace(
        farming_interface=SimpleNamespace(left=SimpleNamespace(my_script=fake_thread)),
        tools_interface=SimpleNamespace(tools={}),
    )
    coord = TaskCoordinator(main_window=fake_window, config_obj=_SampleConfig())
    try:
        snap = coord.get_snapshot()
        assert snap.phase == TaskPhase.RUNNING
        assert snap.owner == "manual_ui"
        assert snap.target == "main_script"

        # 外部任务占用时必须拒绝安吉拉抢占。
        run_id, err = coord._reserve_slot_on_gui(owner="angela", target="mirror")
        assert run_id is None and err is not None and err.error_code == ToolErrorCode.TASK_BUSY
    finally:
        coord.shutdown()
