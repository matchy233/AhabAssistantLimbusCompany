import multiprocessing
import sys
import threading
from multiprocessing.connection import Connection
from pathlib import Path

import pytest
from ruamel.yaml import YAML

THIRD_BOUT_HALF_DONE = "third bout half done"


def _play_three_mirror_bouts(conn: Connection) -> None:
    sys.argv = ["main.py", "--script-worker"]
    from module.config import cfg

    cfg.start_sync(conn.send)
    for finished in (True, True, False):
        team = cfg.config.teams[str(cfg.teams_active_queue[0])]
        team.total_mirror_time_hard = [600.0, 600.0, 600.0]
        team.mirror_hard_count += 1
        cfg.rotate_team_queue()
        cfg.set_value("hard_mirror_chance", cfg.hard_mirror_chance - 1)
        if finished:
            cfg.flush()
    conn.send(THIRD_BOUT_HALF_DONE)
    threading.Event().wait()


def test_killing_the_script_keeps_whole_mirror_bouts_only() -> None:
    from module.config import TeamSetting, cfg
    from module.config.config import ConfigChanges

    original = cfg.config.model_copy(deep=True)
    context = multiprocessing.get_context("spawn")
    conn, script_conn = context.Pipe()
    sent_back: list[ConfigChanges] = []
    try:
        cfg.config.teams = {"1": TeamSetting(), "2": TeamSetting()}
        cfg.unsaved_set_value("teams_active_queue", [1, 2])
        cfg.normalize_and_sync_team_state()
        cfg.set_value("hard_mirror_chance", 3)
        cfg.flush()
        saved_at = Path("config.yaml").stat().st_mtime_ns

        script = context.Process(target=_play_three_mirror_bouts, args=(script_conn,), daemon=True)
        script.start()
        script_conn.close()
        cfg.start_sync(sent_back.append)
        bouts = list(iter(conn.recv, THIRD_BOUT_HALF_DONE))
        # 脚本写到一半被结束会截断 config.yaml，所以它启动和运行时都不能写。
        assert Path("config.yaml").stat().st_mtime_ns == saved_at
        for changes in bouts:
            cfg.apply_changes(changes)
        # 等过了 1 秒的保存间隔，写到一半的这一局仍然不能送出。
        assert not conn.poll(1.5)
        script.kill()
        script.join()
        with pytest.raises(EOFError):
            conn.recv()
        cfg.flush()

        # 发回去的旧值会盖掉脚本里更新的队伍顺序。
        assert sent_back == []
        saved = YAML().load(Path("config.yaml"))
        assert saved["teams_active_queue"] == [1, 2]
        assert saved["hard_mirror_chance"] == 1
        for team in ("1", "2"):
            assert saved["teams"][team]["mirror_hard_count"] == 1
            assert saved["teams"][team]["total_mirror_time_hard"] == [600.0, 600.0, 600.0]
    finally:
        cfg.stop_sync(sent_back.append)
        conn.close()
        cfg.config = original
        cfg.save(instant=True)
