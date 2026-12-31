"""定时任务启动不改主界面：在干净子进程里起离屏 MainWindow，走命令行 → 停止 → 手动开始的完整链路。

子进程让全局 cfg 落在 tmp_path，不和其他测试共用进程内单例；游戏自动化本身（script_task）换成
只记录收到的 RunConfig 的替身，HTTP 与游戏窗口操作也被拦截。
"""

import json
import os
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]

MAIN_WINDOW_TASKS = {"daily_task": True, "get_reward": False, "buy_enkephalin": True, "mirror": False}
SCHEDULE_SETTINGS = {
    "autodaily2_task": [False, True, False, False],
    # 第 5 项为关机
    "autodaily2_task_exit": [False, False, False, False, True, False, False],
}


def _wait_until(app, condition, timeout: float = 30.0) -> None:
    deadline = time.monotonic() + timeout
    while not condition():
        if time.monotonic() > deadline:
            raise TimeoutError("等待界面状态超时")
        app.processEvents()
        time.sleep(0.01)


def run_scenario() -> None:
    """在子进程中执行，结果以一行 JSON 打印到 stdout"""
    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    import requests

    def offline(*_args, **_kwargs):
        raise requests.ConnectionError("tests run offline")

    requests.Session.request = offline

    from PySide6.QtWidgets import QApplication

    app = QApplication([])

    from module.config import cfg

    for key, value in {**MAIN_WINDOW_TASKS, **SCHEDULE_SETTINGS}.items():
        cfg.set_value(key, value)
    cfg.flush()

    import app.workers.script_task as workers
    from module import system_actions
    from module.game_and_screen import screen
    from module.system_actions import get_after_completion_config

    screen.reset_win = lambda activate=True: True
    received = []
    never = threading.Event()

    def fake_script_task(run, hooks=None):
        received.append(
            {
                "source": run.source,
                "tasks": {key: run.get_value(key) for key in MAIN_WINDOW_TASKS},
                "after_completion": list(run.after_completion),
            }
        )
        if run.source.startswith("schedule:"):
            never.wait(60)  # 定时任务运行中，等用户点停止

    workers.script_task = fake_script_task

    from app.my_app import MainWindow

    window = MainWindow(["main.py"])
    left = window.farming_interface.interface_left
    # 主界面：结束后操作选“仅本次”退出游戏后睡眠
    left.after_completion_selector.apply_selection(["exit_game"], "sleep", permanent=False)
    cfg.flush()
    config_file = Path("config.yaml")
    saved_config = config_file.read_bytes()

    def script_running() -> bool:
        return left.my_script is not None and left.my_script.isRunning()

    def main_window_state() -> dict[str, object]:
        cfg.flush()
        return {
            "checked": {key: getattr(left, key).box.check_box.isChecked() for key in MAIN_WINDOW_TASKS},
            "after_completion": list(get_after_completion_config()),
            "summary": left.after_completion_selector.summary.text(),
            "config_unchanged": config_file.read_bytes() == saved_config,
        }

    states = {"before": main_window_state()}
    window.command_start(["main.py", "start", "--exit", "autodaily2"])
    _wait_until(app, lambda: len(received) == 1)
    states["scheduled_running"] = main_window_state()

    # 运行中收到不存在的定时任务：不排队，也不挂起正在运行任务的结束后操作
    window.command_start(["main.py", "start", "--exit", "autodaily99"])
    unknown_schedule = {
        "queued": len(window._pending_start_commands),
        "completion_actions_suspended": system_actions._completion_actions_suspended.is_set(),
    }

    left.link_start_button.button.click()  # 用户中途停止定时任务
    _wait_until(app, lambda: not script_running())
    states["scheduled_stopped"] = main_window_state()

    left.link_start_button.button.click()  # 随后手动开始
    _wait_until(app, lambda: len(received) == 2 and not script_running())
    states["manual_finished"] = main_window_state()

    sys.stdout.write(
        json.dumps({"received": received, "states": states, "unknown_schedule": unknown_schedule}, ensure_ascii=False)
        + "\n"
    )
    sys.stdout.flush()
    _exit_without_teardown()


def _exit_without_teardown() -> None:
    # 结果已写出。Windows 上 os._exit 仍会走 DLL 卸载，这个进程在那一步偶发 access violation
    # （0xC0000005，结果已完整输出之后），所以用 TerminateProcess 直接结束。
    if sys.platform == "win32":
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32")
        # 不声明类型时 ctypes 按 32 位 int 传句柄，64 位下伪句柄 -1 会失效，调用直接失败
        kernel32.GetCurrentProcess.restype = wintypes.HANDLE
        kernel32.TerminateProcess.argtypes = (wintypes.HANDLE, wintypes.UINT)
        kernel32.TerminateProcess.restype = wintypes.BOOL
        if kernel32.TerminateProcess(kernel32.GetCurrentProcess(), 0):
            # TerminateProcess 异步生效，原地等进程被结束，不能再走到 os._exit
            time.sleep(60)
    os._exit(0)


def test_scheduled_start_leaves_main_window_and_next_manual_start_alone(tmp_path: Path):
    shutil.copytree(REPO_ROOT / "assets" / "config", tmp_path / "assets" / "config")
    result = subprocess.run(
        [sys.executable, "-c", "import test_scheduled_start_isolation as t; t.run_scenario()"],
        cwd=tmp_path,
        env={
            **os.environ,
            "PYTHONIOENCODING": "utf-8",
            "PYTHONPATH": os.pathsep.join([str(REPO_ROOT), str(REPO_ROOT / "tests")]),
        },
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=180,
    )
    assert result.returncode == 0, result.stderr[-3000:]
    outcome = json.loads(result.stdout.strip().splitlines()[-1])

    scheduled, manual = outcome["received"]
    assert outcome["unknown_schedule"] == {"queued": 0, "completion_actions_suspended": False}
    assert scheduled == {
        "source": "schedule:autodaily2",
        "tasks": {"daily_task": False, "get_reward": True, "buy_enkephalin": False, "mirror": False},
        "after_completion": [[], "shutdown"],
    }
    assert manual == {
        "source": "manual",
        "tasks": MAIN_WINDOW_TASKS,
        "after_completion": [["exit_game"], "sleep"],
    }

    states = outcome["states"]
    before = states.pop("before")
    assert before["checked"] == MAIN_WINDOW_TASKS
    assert before["after_completion"] == [["exit_game"], "sleep"]
    assert before["config_unchanged"]
    assert states == {
        "scheduled_running": before,
        "scheduled_stopped": before,
        "manual_finished": before,
    }
