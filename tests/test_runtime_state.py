from __future__ import annotations

import os
import subprocess
import sys
import textwrap
from contextlib import contextmanager
from pathlib import Path

import pytest

from module.config import runtime_state
from module.config.runtime_state import RuntimeStateStore, TeamMirrorStats
from tests.conftest import REPO_ROOT


def test_mirror_run_is_on_disk_for_the_next_process(tmp_path: Path):
    path = tmp_path / "runtime_state.yaml"
    RuntimeStateStore(path).record_mirror_run(2, 600.0, hard=True)

    stats = RuntimeStateStore(path).team_stats(2)
    assert stats.mirror_hard_count == 1
    assert stats.total_mirror_time_hard == [600.0, 600.0, 600.0]
    assert stats.mirror_normal_count == 0


def test_running_averages_follow_window_sizes():
    stats = TeamMirrorStats()
    for elapsed in (100.0, 200.0, 300.0, 400.0, 500.0, 600.0):
        stats = stats.with_run(elapsed, hard=False)

    assert stats.mirror_normal_count == 6
    total, last_five, last_ten = stats.total_mirror_time_normal
    assert total == pytest.approx(350.0)
    # 最近 5 局只保存平均值，第 6 局按“旧平均 × 4 + 新值”近似
    assert last_five == pytest.approx((300.0 * 4 + 600.0) / 5)
    assert last_ten == pytest.approx(350.0)


def test_stale_instance_does_not_revert_other_writers(tmp_path: Path):
    path = tmp_path / "runtime_state.yaml"
    main_desktop = RuntimeStateStore(path)
    twin = RuntimeStateStore(path)

    main_desktop.set_value("hard_mirror_chance", 2)
    twin.record_mirror_run(1, 300.0, hard=False)
    twin.set_value("teams_active_queue", [3, 1])

    fresh = RuntimeStateStore(path)
    assert fresh.get_value("hard_mirror_chance") == 2
    assert fresh.team_stats(1).mirror_normal_count == 1
    assert main_desktop.get_value("teams_active_queue") == [3, 1]


def test_invalid_value_is_rejected_without_touching_disk(tmp_path: Path):
    path = tmp_path / "runtime_state.yaml"
    store = RuntimeStateStore(path)
    store.set_value("hard_mirror_chance", 3)
    before = path.read_bytes()

    assert store.set_value("hard_mirror_chance", "three") is False
    assert store.set_value("no_such_key", 1) is False
    assert path.read_bytes() == before
    assert store.get_value("hard_mirror_chance") == 3


def test_set_value_reports_success_and_protects_format_version(tmp_path: Path):
    store = RuntimeStateStore(tmp_path / "runtime_state.yaml")

    assert store.set_value("hard_mirror_chance", 3) is True
    assert store.set_value("state_version", 99) is False
    assert store.get_value("state_version") == 1


def test_run_is_recorded_on_stats_with_short_time_lists(tmp_path: Path):
    # 很早版本的统计里时间列表可能是空的或只有一项
    path = tmp_path / "runtime_state.yaml"
    path.write_text(
        "team_stats:\n  '1':\n    total_mirror_time_hard: []\n    total_mirror_time_normal: [500.0]\n",
        encoding="utf-8",
    )
    store = RuntimeStateStore(path)

    hard = store.record_mirror_run(1, 600.0, hard=True)
    normal = store.record_mirror_run(1, 600.0, hard=False)

    assert hard.total_mirror_time_hard == [600.0, 600.0, 600.0]
    assert normal.total_mirror_time_normal == [600.0, 600.0, 600.0]


def test_team_stats_of_a_recorded_team_are_a_copy(tmp_path: Path):
    store = RuntimeStateStore(tmp_path / "runtime_state.yaml")
    store.record_mirror_run(1, 600.0, hard=True)

    store.team_stats(1).total_mirror_time_hard[0] = 0.0

    assert store.team_stats(1).total_mirror_time_hard == [600.0, 600.0, 600.0]


def test_returned_values_are_copies(tmp_path: Path):
    store = RuntimeStateStore(tmp_path / "runtime_state.yaml")
    store.set_value("teams_active_queue", [1, 2])

    store.get_value("teams_active_queue").append(9)
    store.team_stats(1).mirror_hard_count = 99

    assert store.get_value("teams_active_queue") == [1, 2]
    assert store.team_stats(1).mirror_hard_count == 0


def test_recorded_run_stats_are_a_copy(tmp_path: Path):
    store = RuntimeStateStore(tmp_path / "runtime_state.yaml")

    stats = store.record_mirror_run(1, 600.0, hard=True)
    stats.total_mirror_time_hard[0] = 0.0

    assert store.team_stats(1).total_mirror_time_hard == [600.0, 600.0, 600.0]


def test_update_builds_on_write_that_kept_file_size_and_mtime(tmp_path: Path):
    # 时间戳精度粗的文件系统（FAT、部分网络盘）上，另一进程的写入可能不改变大小和修改时间
    path = tmp_path / "runtime_state.yaml"
    store = RuntimeStateStore(path)
    store.set_value("hard_mirror_chance", 1)
    before = os.stat(path)
    RuntimeStateStore(path).set_value("hard_mirror_chance", 2)
    os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))

    store.update(lambda state: setattr(state, "last_auto_change", 1.0))

    assert RuntimeStateStore(path).get_value("hard_mirror_chance") == 2


def test_corrupt_file_is_set_aside_and_defaults_used(tmp_path: Path):
    path = tmp_path / "runtime_state.yaml"
    path.write_text("hard_mirror_chance: [unclosed\n", encoding="utf-8")

    store = RuntimeStateStore(path)

    assert store.get_value("hard_mirror_chance") == 0
    assert not path.exists()
    assert len(list(tmp_path.glob("runtime_state.yaml.corrupt-*"))) == 1
    store.set_value("hard_mirror_chance", 1)
    assert RuntimeStateStore(path).get_value("hard_mirror_chance") == 1


WORKER = textwrap.dedent(
    """
    import sys
    from module.config.runtime_state import RuntimeStateStore

    store = RuntimeStateStore(sys.argv[1])
    for _ in range(int(sys.argv[2])):
        store.record_mirror_run(1, 60.0, hard=True)
        store.update(lambda s: setattr(s, "hard_mirror_chance", s.hard_mirror_chance + 1))
    """
)


def test_legacy_migration_keeps_state_another_process_wrote_while_waiting_for_lock(tmp_path: Path, monkeypatch):
    path = tmp_path / "runtime_state.yaml"
    migrating, other_process = RuntimeStateStore(path), RuntimeStateStore(path)
    real_file_lock = runtime_state.file_lock

    # 迁移方确认状态文件不存在后、拿到锁之前，另一进程先完成迁移并用掉一次困牢
    @contextmanager
    def other_process_writes_first(*args, **kwargs):
        monkeypatch.setattr(runtime_state, "file_lock", real_file_lock)
        other_process.adopt_legacy({"hard_mirror_chance": 2})
        other_process.set_value("hard_mirror_chance", 1)
        with real_file_lock(*args, **kwargs):
            yield

    monkeypatch.setattr(runtime_state, "file_lock", other_process_writes_first)

    migrating.adopt_legacy({"hard_mirror_chance": 2})

    assert RuntimeStateStore(path).get_value("hard_mirror_chance") == 1
    assert migrating.get_value("hard_mirror_chance") == 1


def test_concurrent_processes_do_not_lose_updates(config_sandbox: Path):
    path = config_sandbox / "runtime_state.yaml"
    rounds = 25
    env = {**os.environ, "PYTHONPATH": str(REPO_ROOT)}
    workers = [
        subprocess.Popen([sys.executable, "-c", WORKER, str(path), str(rounds)], cwd=config_sandbox, env=env)
        for _ in range(2)
    ]
    assert [worker.wait(timeout=120) for worker in workers] == [0, 0]

    store = RuntimeStateStore(path)
    assert store.team_stats(1).mirror_hard_count == 2 * rounds
    assert store.get_value("hard_mirror_chance") == 2 * rounds
