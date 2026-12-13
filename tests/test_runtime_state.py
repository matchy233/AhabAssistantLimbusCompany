from __future__ import annotations

import sys
from pathlib import Path

import pytest

from module.config.runtime_state import RuntimeStateStore, TeamMirrorStats


def test_mirror_run_is_on_disk_after_restart(tmp_path: Path):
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


@pytest.mark.skipif(sys.platform != "win32", reason="Windows 打开的文件句柄会阻塞 os.replace")
def test_flush_recovers_a_mirror_run_recorded_while_the_file_was_busy(tmp_path: Path, caplog: pytest.LogCaptureFixture):
    path = tmp_path / "runtime_state.yaml"
    store = RuntimeStateStore(path)
    store.record_mirror_run(2, 600.0, hard=True)

    with path.open("rb"):
        store.record_mirror_run(2, 720.0, hard=True)
        assert "运行时状态保存失败" in caplog.text
        assert store.team_stats(2).mirror_hard_count == 2
        assert RuntimeStateStore(path).team_stats(2).mirror_hard_count == 1

    store.flush()
    stats = RuntimeStateStore(path).team_stats(2)
    assert stats.mirror_hard_count == 2
    assert stats.total_mirror_time_hard[0] == 660.0


def test_corrupt_file_is_set_aside_and_defaults_used(tmp_path: Path):
    path = tmp_path / "runtime_state.yaml"
    path.write_text("hard_mirror_chance: [unclosed\n", encoding="utf-8")

    store = RuntimeStateStore(path)

    assert store.get_value("hard_mirror_chance") == 0
    assert not path.exists()
    assert len(list(tmp_path.glob("runtime_state.yaml.corrupt-*"))) == 1
    store.set_value("hard_mirror_chance", 1)
    assert RuntimeStateStore(path).get_value("hard_mirror_chance") == 1


def test_migrating_exhausted_chances_creates_state_file(tmp_path: Path):
    path = tmp_path / "runtime_state.yaml"
    store = RuntimeStateStore(path)
    store.adopt_legacy({"hard_mirror_chance": 0})

    assert path.exists()
    restarted = RuntimeStateStore(path)
    restarted.adopt_legacy({"hard_mirror_chance": 3})
    assert restarted.get_value("hard_mirror_chance") == 0
