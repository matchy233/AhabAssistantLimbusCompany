import platform
import random
from datetime import datetime
from functools import partial
from threading import Event
from time import sleep, time

import win32api
import win32con
from playsound3 import playsound
from PySide6.QtCore import QT_TRANSLATE_NOOP, QMutex, QThread

from app import mediator
from app.windows_toast import TemplateToast, send_toast
from module.automation import auto
from module.config import TeamSetting, cfg
from module.config.run_config import RunConfig
from module.decorator.decorator import begin_and_finish_time_log
from module.game_and_screen import game_process, screen
from module.game_and_screen.hdr import get_monitor_hdr_info
from module.logger import log
from module.my_error.my_error import (
    backMainWinError,
    cannotOperateGameError,
    netWorkUnstableError,
    notWaitError,
    unableToFindTeamError,
    unexpectNumError,
    userStopError,
    withOutAdminError,
    withOutGameWinError,
    withOutPicError,
)
from module.system_actions import (
    apply_power_keep_awake,
    execute_after_completion,
)
from tasks.base.back_init_menu import back_init_menu
from tasks.base.hard_mirror import HardMirrorSwitch
from tasks.base.make_enkephalin_module import (
    lunacy_to_enkephalin,
    make_enkephalin_module,
)
from tasks.base.retry_monitor import retry_monitor
from tasks.battle import battle
from tasks.daily.get_prize import get_mail_prize, get_pass_prize
from tasks.daily.luxcavation import EXP_luxcavation, thread_luxcavation
from tasks.mirror.mirror import Mirror
from tasks.teams.team_formation import select_battle_team
from utils.path_manager import path_manager
from utils.utils import calculate_the_teams, get_day_of_week


@begin_and_finish_time_log(task_name="一次经验本")
# 一次经验本的过程
def onetime_EXP_process(run: RunConfig, combat_count: int = 1):
    if run.targeted_teaming_EXP:
        team = run.get_value(f"EXP_day_{calculate_the_teams()}")
    else:
        team = run.daily_teams
    EXP_luxcavation(combat_count)
    select_battle_team(team)
    if battle.to_battle() is False:
        return False
    battle.fight(combat_count=combat_count)
    back_init_menu()
    make_enkephalin_module()


@begin_and_finish_time_log(task_name="一次纽本")
# 一次纽本的过程
def onetime_thread_process(run: RunConfig, combat_count: int = 1):
    if run.targeted_teaming_thread:
        team = run.get_value(f"thread_day_{get_day_of_week()}")
    else:
        team = run.daily_teams
    thread_luxcavation(combat_count)
    select_battle_team(team)
    if battle.to_battle() is False:
        return False
    battle.fight(combat_count=combat_count)
    back_init_menu()
    make_enkephalin_module()


@begin_and_finish_time_log(task_name="一次镜牢")
# 一次镜牢的过程
def onetime_mir_process(team_setting: TeamSetting, team_num: int, run: RunConfig, *, hard: bool):
    # 进行一次镜牢
    try:
        mirror_adventure = Mirror(team_setting, team_num, run, hard_mode=hard)
        if mirror_adventure.run():
            del mirror_adventure
            mirror_adventure = None
            back_init_menu()
            make_enkephalin_module()
            return True
        else:
            return False
    except Exception as e:
        log.exception(f"镜牢行动出错: {e}")
        return False


def to_get_reward(run: RunConfig):
    if not (run.claim_mission_rewards or run.claim_battle_pass_rewards or run.claim_mail_rewards):
        return
    back_init_menu()
    if run.claim_mission_rewards or run.claim_battle_pass_rewards:
        if not get_pass_prize(claim_missions=run.claim_mission_rewards, claim_rewards=run.claim_battle_pass_rewards):
            return
        back_init_menu()
    if run.claim_mail_rewards:
        get_mail_prize()
        back_init_menu()


def init_game(run: RunConfig | None = None):
    """按本轮快照启动游戏并设置窗口；结束时的清理也读同一个 run，两边用的是同一套模拟器设置。

    run 为 None 时（工具页、掉线重连等不在一轮任务里的调用）按当前设置取快照。
    """
    if run is None:
        run = RunConfig.capture(cfg)
    log.debug("初始化游戏")
    if run.simulator:
        if run.simulator_type == 0:
            mumu_instance_number = 0
            if run.simulator_port == 0 and run.mumu_instance_number == -1:
                log.info("未设置模拟器端口或实例编号，使用默认mumu模拟器")
            elif run.simulator_port != 0:
                if run.simulator_port == 16384 or (run.simulator_port - 16384) % 32 == 0:
                    mumu_instance_number = 0 if run.simulator_port == 16384 else (run.simulator_port - 16384) // 32
                    log.debug(f"使用mumu模拟器实例号为 {mumu_instance_number}")
                else:
                    log.info("设置的模拟器端口非常用默认端口，使用默认mumu模拟器")
            elif run.mumu_instance_number != -1:
                mumu_instance_number = run.mumu_instance_number
            log.debug(
                f"init_game: 模拟器类型=Mumu, 实例编号={mumu_instance_number}, "
                f"simulator_port={run.simulator_port}, mumu_instance_number={run.mumu_instance_number}"
            )
            from module.automation.input_handlers.simulator.mumu_control import (
                MumuControl,
            )

            MumuControl(instance_number=mumu_instance_number)
        else:
            from module.automation.input_handlers.simulator.simulator_control import (
                SimulatorControl,
            )

            # 启动时先清理旧连接
            SimulatorControl.clean_connect()
            SimulatorControl()
    auto.init_input()
    if run.simulator:
        if run.simulator_type == 0:
            from module.automation.input_handlers.simulator.mumu_control import (
                MumuControl,
            )

            MumuControl.connection_device.start_game()
        else:
            from module.automation.input_handlers.simulator.simulator_control import (
                SimulatorControl,
            )

            SimulatorControl.connection_device.start_game()
    else:
        game_process.start_game()
        while not screen.init_handle():
            sleep(10)
        if run.set_windows:
            screen.set_win()


def _warn_if_game_monitor_hdr_enabled(run: RunConfig) -> None:
    if run.simulator or not bool(run.get_value("experimental_hdr_warning", True)):
        return

    hwnd = screen.handle.hwnd
    if not hwnd:
        log.warning("游戏窗口句柄无效，跳过 HDR 检测")
        return

    try:
        hmonitor = win32api.MonitorFromWindow(
            hwnd,
            win32con.MONITOR_DEFAULTTONEAREST,
        )
        info = get_monitor_hdr_info(int(hmonitor))
    except Exception as exc:
        log.warning(f"检测游戏显示器 HDR 状态失败: {exc}")
        return

    if info is None or not info.hdr_enabled:
        return

    acknowledged = Event()
    log.warning("检测到游戏所在显示器已开启 HDR，可能导致图像识别问题")
    mediator.hdr_warning.emit(acknowledged)
    acknowledged.wait()


def Resonate_with_Ahab():
    random_number = random.randint(1, 4)
    playsound(f"assets/audio/This_is_all_your_fault_{random_number}.mp3", block=False)


def _get_game_rendering_scale() -> int | None:
    """读取非模拟器模式下 Limbus 的渲染比例设置。"""
    try:
        import json
        import winreg

        root = winreg.HKEY_CURRENT_USER
        sub_key = r"Software\ProjectMoon\LimbusCompany"
        value_name = "LocalSave.LocalGameOptionData_h467498167"
        with winreg.OpenKey(root, sub_key, 0, winreg.KEY_READ) as key:
            raw_data, reg_type = winreg.QueryValueEx(key, value_name)

        if reg_type != winreg.REG_BINARY:
            log.debug(f"游戏设置注册表值类型为 {reg_type}，预期为 REG_BINARY")
            return None

        json_str = raw_data.rstrip(b"\x00").decode("utf-8")
        game_config = json.loads(json_str)
        return game_config.get("_renderingScale")
    except FileNotFoundError:
        log.debug(r"游戏设置注册表路径不存在: HKEY_CURRENT_USER\Software\ProjectMoon\LimbusCompany")
    except PermissionError:
        log.debug("读取游戏设置注册表时权限不足")
    except Exception as e:
        log.debug(f"读取游戏渲染比例失败: {e}")
    return None


def _batch_combat(process_fn, times, max_times):
    """按 max_times 分批执行战斗"""
    if times <= 0:
        return
    if times > max_times:
        once = max_times
        total = times // max_times
        last = times % max_times
    else:
        once = times
        total = 0
        last = times
    for _ in range(total):
        process_fn(once)
    if last > 0:
        process_fn(last)


def _single_combat_run(run: RunConfig, exp_times, thread_times):
    for _ in range(exp_times):
        onetime_EXP_process(run)
    for _ in range(thread_times):
        onetime_thread_process(run)


def Daily_task_wrapper(run: RunConfig, get_reward=None):
    def wrapper():
        back_init_menu()
        make_enkephalin_module()
        exp_times = run.set_EXP_count
        if get_reward and get_reward == "EXP":
            exp_times -= 1
        thread_times = run.set_thread_count
        if get_reward and get_reward == "thread":
            thread_times -= 1
        if run.use_continuous_combat and run.use_continuous_combat_select > 0:
            max_times = run.use_continuous_combat_select
            _batch_combat(partial(onetime_EXP_process, run), exp_times, max_times)
            _batch_combat(partial(onetime_thread_process, run), thread_times, max_times)
        else:
            _single_combat_run(run, exp_times, thread_times)

    return wrapper


def Buy_enkephalin(run: RunConfig):
    times = run.set_lunacy_to_enkephalin
    back_init_menu()
    lunacy_to_enkephalin(times=times)


def Mirror_task(run: RunConfig):
    # 本局打困难还是普通由 hard_mirror 决定，不读全局 cfg.hard_mirror（定时任务不继承界面上的“仅本次”勾选）
    hard_mirror = HardMirrorSwitch(run, cfg)
    hard_mirror.check_new_period()
    # 判断执行镜牢任务的次数
    mir_times = run.set_mirror_count
    if run.infinite_dungeons:
        mir_times = 9999
    if run.save_rewards and hard_mirror.hard:
        mir_times = 1
        log.info("启用了保存困牢奖励，将只执行一次困牢，并且不结算")
    finish_times = 0
    mediator.mirror_signal.emit(0, mir_times, hard_mirror.hard)
    cfg.normalize_and_sync_team_state(persist=False)
    # 队伍设置读本轮快照；队列与选中状态是运行时状态，每局都会轮转，仍读 cfg。
    # 运行中新加的队伍不在快照里，本轮跳过。
    teams = run.teams
    # 开始执行镜牢任务
    while mir_times > 0:
        hard_mirror.check_new_period()
        # 检测配置的队伍能否顺利执行
        useful = False
        hard = hard_mirror.hard
        teams_be_select = cfg.get_value("teams_be_select")
        for index in (i for i, t in enumerate(teams_be_select) if t is True):
            team_setting = teams.get(f"{index + 1}")
            if team_setting is None:
                continue
            if team_setting.fixed_team_use is False:
                useful = True
                break
            if team_setting.fixed_team_use_select == 1 and hard is False:
                useful = True
                break
            if team_setting.fixed_team_use_select == 0 and hard is True:
                useful = True
                break
        if useful is False:
            break

        if not cfg.teams_active_queue:
            break

        team_num = cfg.teams_active_queue[0]
        team_setting = teams.get(f"{team_num}")
        if team_setting is None:
            cfg.rotate_team_queue()
            continue
        # 如果该队伍固定了用途，且用途不符合当前情况，将队首队伍轮转到队尾
        if team_setting.fixed_team_use:
            if (team_setting.fixed_team_use_select == 0 and not hard) or (
                team_setting.fixed_team_use_select == 1 and hard
            ):
                cfg.rotate_team_queue()
                continue
        # 执行一次镜牢任务，根据执行结果进行处理
        mirror_result = onetime_mir_process(team_setting, team_num, run, hard=hard)
        if mirror_result:
            cfg.rotate_team_queue()
            mir_times -= 1
            hard_mirror.finish_one_run()

            # 更新进度条
            finish_times += 1
            mediator.mirror_signal.emit(finish_times, mir_times, hard_mirror.hard)
            msg = f"已完成 {finish_times} 次镜牢"
            log.info(msg)
            if finish_times == 1 and run.re_claim_rewards:  # 完成第一次镜牢后重新领取奖励
                to_get_reward(run)
            # 运行中跨入新周期才转为困难时，开始前的“只打一次”判断没有生效，这里打完这一局就停
            if run.save_rewards and hard:
                log.info("已完成一次保存奖励的困牢，不再继续镜牢任务")
                break

    mediator.mirror_bar_kill_signal.emit()
    if run.re_claim_rewards and finish_times > 1:
        to_get_reward(run)


def script_task(run_config: RunConfig | None = None) -> None | int:
    """执行一轮任务。本轮跑哪些任务、结束后做什么都只看 run_config，不看运行中可能被改动的全局 cfg。

    run_config 为 None 时按主界面当前设置取快照（等同手动点开始）。
    """
    run = run_config if run_config is not None else RunConfig.capture(cfg, source="manual")
    log.debug(f"本轮运行来源: {run.source}")
    start_time = time()
    # 获取（启动）游戏对游戏窗口进行设置
    init_game(run)
    _warn_if_game_monitor_hdr_enabled(run)

    if run.skip_enkephalin:
        log.info("设置了跳过合成脑啡肽，将不会自动合成\nSet to skip make enkephalin, it will not to do")
    if not run.simulator:
        if _get_game_rendering_scale() == 2:
            log.warning("当前游戏渲染比例为低, 可能会导致识别错误, 建议设置为中或更高")
        if run.set_win_size == 720:
            log.warning("当前游戏分辨率为1280*720, 可能会导致识别错误或卡死, 建议设置为更高分辨率")

    path_manager.initialize_paths()
    auto.clear_img_cache()
    log.debug(f"初始化图片路径: {path_manager.pic_path}")
    retry_monitor.start()

    if run.resonate_with_Ahab:
        Resonate_with_Ahab()

    # 如果是战斗中，先处理战斗
    get_reward = None
    if auto.click_element("battle/turn_assets.png", take_screenshot=True):
        get_reward = battle.fight()

    task_list = []
    # 执行日常刷本任务
    if run.daily_task:
        task_list.append(Daily_task_wrapper(run, get_reward=get_reward))

    # 执行奖励领取任务
    if run.get_reward:
        task_list.append(partial(to_get_reward, run))

    # 执行狂气换饼任务
    if run.buy_enkephalin:
        task_list.append(partial(Buy_enkephalin, run))

    # 执行镜牢任务
    if run.mirror:
        task_list.append(partial(Mirror_task, run))

    for task in task_list:
        task()

    if run.set_reduce_miscontact and not run.simulator:
        # 任务已结束，这里只恢复游戏窗口样式，避免把前台重新切回游戏。
        screen.reset_win(activate=False)

    log.info("脚本任务已经完成")
    QT_TRANSLATE_NOOP("WindowsToast", "AALC 运行结束")
    QT_TRANSLATE_NOOP("WindowsToast", "所有任务已完成")
    dt_start = datetime.fromtimestamp(start_time)
    dt_end = datetime.fromtimestamp(time())
    duration = dt_end - dt_start
    secends = duration.total_seconds()
    minutes, seconds = divmod(secends, 60)
    hours, minutes = divmod(minutes, 60)
    run_time = f"{int(hours):02}:{int(minutes):02}:{int(seconds):02}"
    send_toast(
        "AALC 运行结束",
        ["所有任务已完成", run_time],
        template=TemplateToast.NormalTemplate,
    )
    if run.resonate_with_Ahab:
        Resonate_with_Ahab()

    should_exit_aalc = False
    if platform.system() == "Windows":
        # 收尾动作可能主动关闭游戏或模拟器。先停止截图监控，避免设备消失
        # 被误判为断链并触发自动恢复，重新拉起刚关闭的模拟器。
        retry_monitor.stop()
        actions, power_action = run.after_completion
        try:
            should_exit_aalc = execute_after_completion(actions, power_action)
        except Exception:
            log.exception("脚本结束后的操作失败")

    if run.simulator:
        if run.simulator_type == 0:
            from module.automation.input_handlers.simulator.mumu_control import (
                MumuControl,
            )

            MumuControl.clean_connect()

    if should_exit_aalc:
        return 0


class my_script_task(QThread):
    def __init__(self, run_config: RunConfig | None = None):
        super().__init__()
        self.mutex = QMutex()
        # 本轮运行的快照；None 时在线程开始执行时按主界面当前设置取快照
        self.run_config = run_config

    def run(self):
        self.mutex.lock()

        try:
            self._run()
        except (
            ConnectionError,
            userStopError,
            unableToFindTeamError,
            unexpectNumError,
            cannotOperateGameError,
            netWorkUnstableError,
            backMainWinError,
            withOutGameWinError,
            notWaitError,
            withOutPicError,
            withOutAdminError,
        ) as e:
            self.exception = e
        except Exception as e:
            self.exception = e
            log.exception("脚本线程执行失败")
        finally:
            retry_monitor.stop()
            self.mutex.unlock()

    def terminate(self):
        retry_monitor.stop()
        super().terminate()
        # TerminateThread 不会释放被杀线程持有的 RLock,换新锁防止后续任务取锁永久阻塞
        auto.reset_safety_locks()

    """def stop(self):
        self.running=False
        self.finished_signal.emit()"""

    def _run(self):
        run = self.run_config if self.run_config is not None else RunConfig.capture(cfg, source="manual")
        keep_awake_enabled = bool(run.experimental_keep_screen_awake)
        try:
            if keep_awake_enabled:
                apply_power_keep_awake(True)
            ret = script_task(run)
            if ret == 0:
                mediator.kill_signal.emit()
        finally:
            if keep_awake_enabled:
                # 先切回 AALC 再释放线程级防息屏，避免游戏仍持有前台时继续阻止息屏。
                mediator.request_focus.emit()
                self.msleep(800)  # 覆盖 WinRT toast 异步归还焦点（延迟约 600ms），再释放防息屏
                apply_power_keep_awake(False)
            auto.clear_img_cache()
