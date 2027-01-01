"""M1 核心无头模块回归测试：配置隔离、密钥、脱敏、策略门禁与提权隔离。"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest
from PIL import Image, ImageDraw
from pydantic import TypeAdapter

from module.angela.models import (
    ApprovalCard,
    DraftCard,
    StatusCard,
    TaskPhase,
    UiCard,
)
from module.angela.policy import (
    SAFE_CONFIG_FIELDS,
    ActionTokenStore,
    ApprovalGate,
    validate_config_patch_keys,
)
from module.angela.redaction import mask_screenshot_uid, redact_mapping, redact_text
from module.angela.secrets import (
    SECRET_GEMINI_API_KEY,
    SECRET_OPENAI_API_KEY,
    InMemorySecretStore,
)
from module.angela.settings import AngelaSettingsStore, resolve_angela_data_dir
from module.angela.win_deelevate import (
    SECURITY_MANDATORY_MEDIUM_RID,
    ElevationBlockedError,
    check_external_execution_allowed,
    run_unprivileged_command,
    scrub_subprocess_env,
    validate_executable_path,
    verify_token_summary,
)


def test_settings_store_persists_in_user_data_dir_without_secrets(tmp_path: Path) -> None:
    store = AngelaSettingsStore(data_dir=tmp_path / "angela_data")
    defaults = store.load()
    assert defaults.enable_one_click_bug_report is True
    assert defaults.enable_one_click_pr is False
    assert defaults.allow_auto_fix is False
    assert defaults.allow_auto_test is False
    assert defaults.allow_send_screenshot_to_ai is False
    assert defaults.allow_game_click_recovery is False
    assert defaults.enable_external_mcp is False

    updated = defaults.model_copy(
        update={
            "byok_model": "gpt-4.1",
            "enable_one_click_pr": True,
            "watchdog_stall_margin_sec": 45,
        }
    )
    saved_path = store.save(updated)
    assert saved_path == tmp_path / "angela_data" / "settings.yaml"
    reloaded = store.load()
    assert reloaded.byok_model == "gpt-4.1"
    assert reloaded.enable_one_click_pr is True
    assert reloaded.watchdog_stall_margin_sec == 45
    assert "api_key" not in saved_path.read_text(encoding="utf-8").lower()


def test_resolve_data_dir_respects_platform_and_env(tmp_path: Path) -> None:
    env = {"LOCALAPPDATA": str(tmp_path / "LocalAppData")}
    assert resolve_angela_data_dir(env=env, platform_name="win32") == tmp_path / "LocalAppData" / "AALC" / "angela"

    override_env = {"AALC_ANGELA_DATA_DIR": str(tmp_path / "custom")}
    assert resolve_angela_data_dir(env=override_env, platform_name="win32") == tmp_path / "custom"


def test_in_memory_secret_store_env_fallback_and_clear() -> None:
    env_openai = "-".join(["sk", "env", "fallback", "1234567890"])
    env_gemini = "".join(["AIza", "SyEnvKey12345678901234567890"])
    override_openai = "-".join(["sk", "override", "1234567890123456"])
    store = InMemorySecretStore(env={"OPENAI_API_KEY": env_openai, "GEMINI_API_KEY": env_gemini})
    assert store.get(SECRET_OPENAI_API_KEY) == env_openai
    assert store.get(SECRET_GEMINI_API_KEY) == env_gemini

    store.set(SECRET_OPENAI_API_KEY, override_openai)
    assert store.get(SECRET_OPENAI_API_KEY) == override_openai
    store.delete(SECRET_OPENAI_API_KEY)
    assert store.get(SECRET_OPENAI_API_KEY) == env_openai


def test_redaction_strips_keys_tokens_paths_and_lan_addresses() -> None:
    fake_openai = "-".join(["sk", "proj", "abcDEF1234567890XYZ"])
    fake_gh = "_".join(["ghp", "1234567890abcdefghij1234567890"])
    fake_google = "".join(["AIza", "SyDummyKeyValue123456789012345"])
    raw = (
        f"Bearer eyJhbGciOiJIUzI1NiJ9.abcdef123456 "
        f"{fake_openai} "
        f"{fake_gh} "
        f"{fake_google} "
        r"C:\Users\alice\Projects\AALC\logs\debugLog.log "
        r"192.168.1.42:8080 127.0.0.1:16384 "
        r"https://example.com?key=secret999"
    )
    cleaned = redact_text(raw, extra_secrets=("my-custom-secret",), username="alice")
    for leak in (
        "eyJhbGciOiJIUzI1NiJ9",
        fake_openai[:14],
        fake_gh[:14],
        fake_google[:14],
        "alice",
        "192.168.1.42",
        "16384",
        "secret999",
    ):
        assert leak not in cleaned

    mapped = redact_mapping(
        {"api_key": "top-secret", "nested": {"auth_token": "abc", "path": r"C:\Users\alice\file.txt"}}, username="alice"
    )
    assert mapped["api_key"] == "<REDACTED>"
    assert mapped["nested"]["auth_token"] == "<REDACTED>"
    assert "alice" not in mapped["nested"]["path"]


def test_mask_screenshot_uid_does_not_mutate_original() -> None:
    img = Image.new("RGB", (640, 360), color=(240, 240, 240))
    masked = mask_screenshot_uid(img)
    assert img.getpixel((10, 350)) == (240, 240, 240)
    assert masked.getpixel((10, 350)) == (16, 16, 16)
    assert masked.getpixel((600, 350)) == (16, 16, 16)
    assert masked.getpixel((320, 180)) == (240, 240, 240)


def test_config_allowlist_blocks_dangerous_fields() -> None:
    assert "mirror" in SAFE_CONFIG_FIELDS
    assert "set_mirror_count" in SAFE_CONFIG_FIELDS
    forbidden = validate_config_patch_keys(
        {
            "set_mirror_count": 3,
            "game_path": r"C:\Windows\System32\cmd.exe",
            "after_completion_power_action": "shutdown",
            "shutdown_hotkey": "ctrl+alt+del",
        }
    )
    assert forbidden == ["after_completion_power_action", "game_path", "shutdown_hotkey"]


def test_approval_gate_is_one_time_and_respects_expiry() -> None:
    now = [100.0]
    gate = ApprovalGate(clock=lambda: now[0])
    card = gate.create(tool_name="aalc_update_config", title="修改配置", ttl_seconds=10.0)
    assert gate.resolve(card.approval_id, approved=True) == "approved"

    ok, status = gate.wait_and_consume(card.approval_id, timeout=0.1)
    assert ok is True and status == "approved"
    # 防重放：同一 approval_id 第二次消费必须拒绝。
    ok_again, _ = gate.wait_and_consume(card.approval_id, timeout=0.1)
    assert ok_again is False

    expired_card = gate.create(tool_name="aalc_game_action", title="点击", ttl_seconds=5.0)
    now[0] += 10.0
    assert gate.resolve(expired_card.approval_id, approved=True) == "expired"
    ok_exp, status_exp = gate.wait_and_consume(expired_card.approval_id, timeout=0.1)
    assert ok_exp is False and status_exp == "expired"


def test_action_token_detects_replay_expiry_and_frame_change() -> None:
    now = [50.0]
    store = ActionTokenStore(ttl_seconds=60.0, clock=lambda: now[0])

    frame1 = Image.new("RGB", (200, 120), color=(30, 30, 30))
    draw1 = ImageDraw.Draw(frame1)
    draw1.rectangle((20, 20, 90, 80), fill=(220, 220, 220))

    token = store.issue(run_id="run-1", image=frame1)
    ok, code = store.consume(token=token, run_id="run-1", current_frame=frame1, target_box=(10, 10, 100, 90))
    assert ok is True and code == "OK"
    # 一次性消费后重放必须拒绝。
    ok_replay, code_replay = store.consume(token=token, run_id="run-1", current_frame=frame1)
    assert ok_replay is False and code_replay == "TOKEN_INVALID"

    # 目标区域明显变化时拒绝。
    token2 = store.issue(run_id="run-1", image=frame1)
    frame2 = Image.new("RGB", (200, 120), color=(200, 200, 200))
    draw2 = ImageDraw.Draw(frame2)
    draw2.ellipse((20, 20, 90, 80), fill=(10, 10, 10))
    ok_changed, code_changed = store.consume(
        token=token2, run_id="run-1", current_frame=frame2, target_box=(10, 10, 100, 90)
    )
    assert ok_changed is False and code_changed == "FRAME_CHANGED"

    # 超时过期时拒绝。
    token3 = store.issue(run_id="run-1", image=frame1)
    now[0] += 61.0
    ok_exp, code_exp = store.consume(token=token3, run_id="run-1", current_frame=frame1)
    assert ok_exp is False and code_exp == "TOKEN_EXPIRED"


def test_deelevation_checks_and_env_scrubbing(tmp_path: Path) -> None:
    good = verify_token_summary(
        token_user_sid="S-1-5-21-1",
        expected_user_sid="S-1-5-21-1",
        token_session_id=1,
        expected_session_id=1,
        is_elevated=False,
        integrity_rid=SECURITY_MANDATORY_MEDIUM_RID,
    )
    assert good.ok is True

    bad_elev = verify_token_summary(
        token_user_sid="S-1-5-21-1",
        expected_user_sid="S-1-5-21-1",
        token_session_id=1,
        expected_session_id=1,
        is_elevated=True,
        integrity_rid=SECURITY_MANDATORY_MEDIUM_RID,
    )
    assert bad_elev.ok is False

    bad_integrity = verify_token_summary(
        token_user_sid="S-1-5-21-1",
        expected_user_sid="S-1-5-21-1",
        token_session_id=1,
        expected_session_id=1,
        is_elevated=False,
        integrity_rid=0x00003000,
    )
    assert bad_integrity.ok is False

    allowed_elev, reason = check_external_execution_allowed(elevated=True)
    assert allowed_elev is False and "管理员" in reason or "高权限" in reason

    cleaned = scrub_subprocess_env(
        base_env={
            "PATH": "C:\\bin",
            "_MEIPASS": "C:\\temp\\meipass",
            "PYTHONPATH": "C:\\repo",
            "OPENAI_API_KEY": "-".join(["sk", "secret"]),
            "GH_TOKEN": "_".join(["ghp", "secret"]),
        },
        strip_publish_tokens=True,
        isolate_git=True,
    )
    assert "PATH" in cleaned
    assert "_MEIPASS" not in cleaned
    assert "PYTHONPATH" not in cleaned
    assert "OPENAI_API_KEY" not in cleaned
    assert "GH_TOKEN" not in cleaned
    assert cleaned["GIT_TERMINAL_PROMPT"] == "0"

    with pytest.raises(ValueError):
        validate_executable_path("npx")

    with pytest.raises(ElevationBlockedError):
        run_unprivileged_command([sys.executable, "--version"], elevated_override=True)


def test_ui_card_discriminated_union_roundtrip() -> None:
    adapter = TypeAdapter(UiCard)
    for card in (
        StatusCard(title="值守镜牢", phase=TaskPhase.RUNNING, summary="运行中"),
        ApprovalCard(approval_id="apr_1", title="审批", tool_name="aalc_update_config"),
        DraftCard(draft_id="dr_1", draft_kind="bug_report", title="[Bug] 样例", body="详情"),
    ):
        parsed = adapter.validate_python(card.model_dump(mode="json"))
        assert parsed == card
