"""M5 安吉拉 Fluent Qt 窗口、5 种可信卡片与服务生命周期离屏冒烟测试。"""

from __future__ import annotations

from pathlib import Path

from PIL import Image
from pydantic import BaseModel
from qfluentwidgets import Theme, setTheme

from app.tools.angela.coordinator import TaskCoordinator
from app.tools.angela.service import AngelaService
from app.tools.angela.settings_dialog import AngelaSettingsDialog
from module.angela.models import (
    CardAction,
    ConfigDiffRow,
    DraftCard,
    EvidenceCard,
    MetricItem,
    StatusCard,
    StepItem,
    StepsCard,
    TaskPhase,
)
from module.angela.secrets import InMemorySecretStore


class _SmokeCfgModel(BaseModel):
    set_mirror_count: int = 2
    hard_mirror: bool = False


class _SmokeCfg:
    def __init__(self) -> None:
        self.config = _SmokeCfgModel()
        self.version = "1.0.9"
        self.simulator = False
        self.set_mirror_count = 2

    def get_value(self, key: str, default=None):
        return getattr(self.config, key, default)

    def set_value(self, key: str, value) -> None:
        setattr(self.config, key, value)


def test_angela_window_renders_five_cards_survives_close_and_shuts_down_cleanly(qapp, tmp_path: Path) -> None:
    coord = TaskCoordinator(config_obj=_SmokeCfg())
    service = AngelaService(
        coordinator=coord,
        data_dir=tmp_path / "angela_ui",
        secret_store=InMemorySecretStore(),
        elevated_override=False,
    )
    try:
        win = service.open_window()
        assert win is not None
        assert service._window is win

        # 1. 渲染 5 种可信 Generative UI 卡片，覆盖浅色与深色主题切换。
        frame_path = tmp_path / "frame.png"
        Image.new("RGB", (320, 180), color=(32, 32, 48)).save(frame_path)

        win.timeline.add_or_update_card(
            StatusCard(
                title="值守镜牢",
                phase=TaskPhase.RUNNING,
                summary="运行中",
                metrics=[MetricItem(label="已完成", value="1/3")],
            )
        )
        win.timeline.add_or_update_card(
            EvidenceCard(
                title="缓存画面",
                summary="已遮挡 UID",
                image_path=str(frame_path),
                image_width=320,
                image_height=180,
                ocr_text="战斗报告",
                log_excerpt="line 1\nline 2",
            )
        )
        apr_card = service.session.approval_gate.create(
            tool_name="aalc_update_config",
            title="确认修改配置",
            diff_rows=[ConfigDiffRow(field="set_mirror_count", old_value="2", new_value="4")],
        )
        win.timeline.add_or_update_card(apr_card)
        apr_widget = win.timeline._approval_widgets[apr_card.approval_id]
        assert apr_widget._allow_btn.isEnabled() is True
        # 点击一次允许后按钮自动锁定防重放，审批门禁状态变为 approved。
        apr_widget._allow_btn.click()
        assert apr_widget._allow_btn.isEnabled() is False
        ok, status = service.session.approval_gate.wait_and_consume(apr_card.approval_id, timeout=0.1)
        assert ok is True and status == "approved"

        win.timeline.add_or_update_card(
            StepsCard(
                title="排障计划",
                steps=[
                    StepItem(id="1", label="读取日志", status="done"),
                    StepItem(id="2", label="分析画面", status="in_progress"),
                ],
            )
        )
        win.timeline.add_or_update_card(
            DraftCard(
                draft_id="bug_1",
                draft_kind="bug_report",
                title="[Bug] 样例",
                body="详情",
                enabled=True,
                actions=[CardAction(action_id="open_bug_report", label="一键报 bug", style="primary")],
            )
        )

        setTheme(Theme.DARK)
        qapp.processEvents()
        setTheme(Theme.LIGHT)
        qapp.processEvents()

        # 2. 构造设置弹窗冒烟（检查开关与保存无异常）。
        dlg = AngelaSettingsDialog(service=service, parent=win)
        dlg.sw_pr.setChecked(True)
        dlg._on_save()
        assert service.get_settings().enable_one_click_pr is True

        # 3. 关闭窗口后服务仍保活，不销毁后台循环。
        win.close()
        qapp.processEvents()
        assert service.runner._thread.is_alive() is True
    finally:
        service.shutdown(timeout=3.0)
        coord.shutdown()

    # 4. 服务关闭后后台事件循环线程已完全退出，无泄漏。
    assert service.runner._thread.is_alive() is False
