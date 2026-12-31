from pathlib import Path

import pytest

from module.start_command import StartRequest, parse_start_command, run_config_for_request


@pytest.mark.parametrize(
    ("argv", "expected"),
    [
        (["aalc"], StartRequest()),
        (["aalc", "start"], StartRequest(start=True)),
        (["aalc", "start", "--exit", "autodaily"], StartRequest(start=True, schedule_id="autodaily")),
        (["aalc", "start", "--exit", "autodaily4"], StartRequest(start=True, schedule_id="autodaily4")),
        # 不存在的定时任务：不启动
        (["aalc", "start", "--exit", "autodaily9"], StartRequest()),
        (["aalc", "start", "--exit", "0"], StartRequest(start=True, after_completion=([], "none"))),
        (["aalc", "start", "--exit", "3"], StartRequest(start=True, after_completion=([], "shutdown"))),
        (
            ["aalc", "start", "--exit", "8"],
            StartRequest(start=True, after_completion=(["exit_emulator", "exit_aalc"], "none")),
        ),
        # 缺少值或不是数字：退出 AALC，后面的参数照常解析
        (["aalc", "start", "--exit"], StartRequest(start=True, after_completion=(["exit_aalc"], "none"))),
        (["aalc", "start", "--exit", "soon"], StartRequest(start=True, after_completion=(["exit_aalc"], "none"))),
        # 后面紧跟另一个 --exit 时，它不能被当成上一个 --exit 的值吞掉
        (["aalc", "start", "--exit", "--exit", "3"], StartRequest(start=True, after_completion=([], "shutdown"))),
        # 越界：什么也不做
        (["aalc", "start", "--exit", "9"], StartRequest(start=True, after_completion=([], "none"))),
        (["aalc", "start", "--exit", "-1"], StartRequest(start=True, after_completion=([], "none"))),
        # start 之前的 --exit 不生效
        (["aalc", "--exit", "3", "start"], StartRequest(start=True)),
    ],
)
def test_start_command_line(argv: list[str], expected: StartRequest):
    assert parse_start_command(argv) == expected


def test_out_of_range_exit_value_is_logged_as_error(caplog: pytest.LogCaptureFixture):
    parse_start_command(["aalc", "start", "--exit", "9"])

    assert '命令行参数 --exit 后输入值"9"越界' in caplog.text


def test_scheduled_start_runs_the_schedule_and_exit_number_only_changes_this_run(config_sandbox: Path, make_config):
    cfg = make_config()
    cfg.set_value("daily_task", True)
    cfg.set_value("mirror", False)
    cfg.set_value("after_completion_actions", ["exit_game"])
    cfg.set_value("autodaily2_task", [False, False, False, True])
    cfg.set_value("autodaily2_task_exit", [False, False, False, False, True, False, False])

    scheduled = run_config_for_request(cfg, parse_start_command(["aalc", "start", "--exit", "autodaily2"]))
    numbered = run_config_for_request(cfg, parse_start_command(["aalc", "start", "--exit", "1"]))
    plain = run_config_for_request(cfg, parse_start_command(["aalc", "start"]))

    assert (scheduled.source, scheduled.daily_task, scheduled.mirror) == ("schedule:autodaily2", False, True)
    assert scheduled.after_completion == ([], "shutdown")
    assert (numbered.source, numbered.daily_task, numbered.mirror) == ("cli", True, False)
    assert numbered.after_completion == ([], "sleep")
    assert (plain.source, plain.after_completion) == ("cli", (["exit_game"], "none"))
    assert cfg.get_value("after_completion_actions") == ["exit_game"]
    assert (cfg.daily_task, cfg.mirror) == (True, False)


def test_unknown_schedule_is_logged_and_cannot_be_requested(caplog: pytest.LogCaptureFixture):
    assert not parse_start_command(["aalc", "start", "--exit", "autodaily99"]).start
    assert "找不到定时任务 autodaily99" in caplog.text
    with pytest.raises(ValueError):
        StartRequest(start=True, schedule_id="autodaily99")
