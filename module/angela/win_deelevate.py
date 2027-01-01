"""Windows 提权检测、子进程环境清洗与 Fail-Closed 非提权子进程启动器。"""

from __future__ import annotations

import os
import subprocess
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

CREATE_NO_WINDOW = 0x08000000
SECURITY_MANDATORY_MEDIUM_RID = 0x00002000

_STRIPPED_ENV_KEYS = frozenset(
    {
        "_MEIPASS",
        "_MEIPASS2",
        "PYTHONPATH",
        "PYTHONHOME",
        "ANGELA_API_KEY",
        "ANGELA_GEMINI_API_KEY",
        "OPENAI_API_KEY",
        "ANTHROPIC_API_KEY",
        "GEMINI_API_KEY",
        "GOOGLE_API_KEY",
    }
)

_PUBLISH_ENV_KEYS = frozenset(
    {
        "GH_TOKEN",
        "GITHUB_TOKEN",
        "GH_ENTERPRISE_TOKEN",
    }
)


class ElevationBlockedError(PermissionError):
    """当前进程处于管理员提权态且无法安全降权启动子进程时抛出。"""


@dataclass(frozen=True)
class TokenCheckSummary:
    """Windows 令牌降权核验结果。"""

    ok: bool
    reason: str
    is_elevated: bool | None = None
    integrity_rid: int | None = None
    session_id: int | None = None


def is_process_elevated() -> bool:
    """检测当前进程是否以管理员（Windows UAC 提权或 POSIX root）身份运行。"""
    if sys.platform == "win32":
        try:
            import ctypes

            return bool(ctypes.windll.shell32.IsUserAnAdmin())
        except Exception:
            # 无法确认时按保守原则视为提权态，触发 Fail-Closed。
            return True
    geteuid = getattr(os, "geteuid", None)
    return bool(geteuid is not None and geteuid() == 0)


def scrub_subprocess_env(
    base_env: Mapping[str, str] | None = None,
    extra_env: Mapping[str, str] | None = None,
    *,
    strip_publish_tokens: bool = False,
    isolate_git: bool = False,
) -> dict[str, str]:
    """清洗外部子进程环境变量，移除打包路径污染与敏感凭据。"""
    source = os.environ if base_env is None else base_env
    cleaned: dict[str, str] = {}
    for key, value in source.items():
        upper = key.upper()
        if upper in _STRIPPED_ENV_KEYS:
            continue
        if strip_publish_tokens and upper in _PUBLISH_ENV_KEYS:
            continue
        cleaned[key] = value

    if isolate_git:
        cleaned["GIT_TERMINAL_PROMPT"] = "0"
        cleaned["GIT_CONFIG_NOSYSTEM"] = "1"
        cleaned["GIT_CONFIG_GLOBAL"] = os.devnull

    if extra_env:
        cleaned.update({str(k): str(v) for k, v in extra_env.items()})
    return cleaned


def validate_executable_path(executable: str | Path) -> Path:
    """校验外部可执行路径为已存在的绝对路径，防止从任意 PATH 目录劫持执行。"""
    path = Path(executable)
    if not path.is_absolute():
        raise ValueError(f"外部命令必须使用绝对路径: {executable}")
    if not path.is_file():
        raise FileNotFoundError(f"未找到可执行文件: {path}")
    return path


def verify_token_summary(
    *,
    token_user_sid: str,
    expected_user_sid: str,
    token_session_id: int,
    expected_session_id: int,
    is_elevated: bool,
    integrity_rid: int,
) -> TokenCheckSummary:
    """纯函数核验候选降权令牌的用户、会话、提权状态与完整性级别。"""
    if not token_user_sid or token_user_sid != expected_user_sid:
        return TokenCheckSummary(
            ok=False,
            reason="目标令牌用户与当前桌面用户不一致",
            is_elevated=is_elevated,
            integrity_rid=integrity_rid,
            session_id=token_session_id,
        )
    if token_session_id != expected_session_id:
        return TokenCheckSummary(
            ok=False,
            reason="目标令牌会话与当前交互会话不一致",
            is_elevated=is_elevated,
            integrity_rid=integrity_rid,
            session_id=token_session_id,
        )
    if is_elevated:
        return TokenCheckSummary(
            ok=False,
            reason="目标令牌仍处于提权状态",
            is_elevated=is_elevated,
            integrity_rid=integrity_rid,
            session_id=token_session_id,
        )
    if integrity_rid > SECURITY_MANDATORY_MEDIUM_RID:
        return TokenCheckSummary(
            ok=False,
            reason=f"目标令牌完整性级别过高 (0x{integrity_rid:x})",
            is_elevated=is_elevated,
            integrity_rid=integrity_rid,
            session_id=token_session_id,
        )
    return TokenCheckSummary(
        ok=True,
        reason="ok",
        is_elevated=is_elevated,
        integrity_rid=integrity_rid,
        session_id=token_session_id,
    )


def probe_windows_deelevation_token() -> tuple[Any | None, TokenCheckSummary]:
    """尝试从当前交互桌面 Shell 借用并核验中等完整性非提权主令牌。"""
    if sys.platform != "win32":
        return None, TokenCheckSummary(ok=False, reason="仅 Windows 适用")
    try:
        import win32api
        import win32con
        import win32gui
        import win32process
        import win32security

        cur_token = win32security.OpenProcessToken(
            win32api.GetCurrentProcess(),
            win32con.TOKEN_QUERY,
        )
        try:
            cur_sid = win32security.ConvertSidToStringSid(
                win32security.GetTokenInformation(cur_token, win32security.TokenUser)[0]
            )
            cur_session = int(win32security.GetTokenInformation(cur_token, win32security.TokenSessionId))
        finally:
            win32api.CloseHandle(cur_token)

        shell_hwnd = win32gui.GetShellWindow()
        if not shell_hwnd:
            return None, TokenCheckSummary(ok=False, reason="未找到交互桌面 Shell 窗口")
        _, shell_pid = win32process.GetWindowThreadProcessId(shell_hwnd)
        if not shell_pid:
            return None, TokenCheckSummary(ok=False, reason="无法获取桌面 Shell 进程 ID")

        shell_proc = win32api.OpenProcess(win32con.PROCESS_QUERY_INFORMATION, False, shell_pid)
        try:
            shell_token = win32security.OpenProcessToken(
                shell_proc,
                win32con.TOKEN_DUPLICATE | win32con.TOKEN_QUERY,
            )
        finally:
            win32api.CloseHandle(shell_proc)

        try:
            primary_token = win32security.DuplicateTokenEx(
                shell_token,
                win32security.SecurityImpersonation,
                win32con.TOKEN_QUERY
                | win32con.TOKEN_ASSIGN_PRIMARY
                | win32con.TOKEN_DUPLICATE
                | win32con.TOKEN_ADJUST_DEFAULT
                | win32con.TOKEN_ADJUST_SESSIONID,
                win32security.TokenPrimary,
            )
        finally:
            win32api.CloseHandle(shell_token)

        try:
            tok_sid = win32security.ConvertSidToStringSid(
                win32security.GetTokenInformation(primary_token, win32security.TokenUser)[0]
            )
            tok_session = int(win32security.GetTokenInformation(primary_token, win32security.TokenSessionId))
            tok_elevated = bool(win32security.GetTokenInformation(primary_token, win32security.TokenElevation))
            integrity_sid, _ = win32security.GetTokenInformation(primary_token, win32security.TokenIntegrityLevel)
            sub_auth_count = integrity_sid.GetSubAuthorityCount()
            integrity_rid = int(integrity_sid.GetSubAuthority(sub_auth_count - 1))
        except Exception as exc:
            win32api.CloseHandle(primary_token)
            return None, TokenCheckSummary(ok=False, reason=f"核验桌面令牌信息失败: {exc}")

        summary = verify_token_summary(
            token_user_sid=tok_sid,
            expected_user_sid=cur_sid,
            token_session_id=tok_session,
            expected_session_id=cur_session,
            is_elevated=tok_elevated,
            integrity_rid=integrity_rid,
        )
        if not summary.ok:
            win32api.CloseHandle(primary_token)
            return None, summary
        return primary_token, summary
    except Exception as exc:
        return None, TokenCheckSummary(ok=False, reason=f"无法获取降权令牌: {exc}")


def check_external_execution_allowed(*, elevated: bool | None = None) -> tuple[bool, str]:
    """检查当前进程是否可以安全启动外部非提权子进程（ACP / git / pytest）。"""
    is_admin = is_process_elevated() if elevated is None else elevated
    if not is_admin:
        return True, "当前为普通用户权限，可直接启动外部非提权子进程。"

    # Windows 管理员令牌缺乏直接安全降权并继承 stdio 管道的能力（CreateProcessWithTokenW 不支持句柄继承），
    # 严禁以管理员权限拉起 ACP / git / pytest 子进程；此时严格 Fail-Closed 并引导使用 BYOK 或外部普通权限 Agent 接入 MCP。
    if sys.platform == "win32":
        token, summary = probe_windows_deelevation_token()
        detail = summary.reason
        if token is not None:
            try:
                import win32api

                win32api.CloseHandle(token)
            except Exception:
                pass
            detail = "Windows 管理员进程无法通过受限令牌安全继承 stdio 管道"
        return (
            False,
            f"当前 AALC 以管理员权限运行（{detail}），已禁止直接拉起外部子进程；请改用内置 BYOK API，或在外部普通权限终端通过 MCP 接入。",
        )
    return False, "当前进程以高权限运行，已禁止启动外部子进程。"


def build_popen_kwargs(
    *,
    cwd: Path | str | None = None,
    env: Mapping[str, str] | None = None,
    strip_publish_tokens: bool = False,
    isolate_git: bool = False,
) -> dict[str, Any]:
    """构造带不弹窗标志与清洗后环境的 subprocess 参数字典。"""
    kwargs: dict[str, Any] = {
        "env": scrub_subprocess_env(
            extra_env=env,
            strip_publish_tokens=strip_publish_tokens,
            isolate_git=isolate_git,
        ),
    }
    if cwd is not None:
        kwargs["cwd"] = str(cwd)
    if sys.platform == "win32":
        kwargs["creationflags"] = CREATE_NO_WINDOW
    return kwargs


def run_unprivileged_command(
    command: Sequence[str],
    *,
    cwd: Path | str | None = None,
    env: Mapping[str, str] | None = None,
    timeout: float = 60.0,
    strip_publish_tokens: bool = False,
    isolate_git: bool = False,
    elevated_override: bool | None = None,
) -> subprocess.CompletedProcess[str]:
    """在非提权边界内执行已校验绝对路径的外部命令，高权限无法降权时 Fail-Closed。"""
    if not command:
        raise ValueError("命令不能为空")
    executable = validate_executable_path(command[0])
    is_admin = is_process_elevated() if elevated_override is None else elevated_override
    if is_admin:
        # 管理员态下默认拒绝通过普通 subprocess 继承高权限令牌，杜绝隐式提权。
        raise ElevationBlockedError(
            "当前进程处于管理员提权态，已阻止直接执行外部命令（Fail-Closed）。请在普通权限环境运行或改用 BYOK 诊断。"
        )
    kwargs = build_popen_kwargs(
        cwd=cwd,
        env=env,
        strip_publish_tokens=strip_publish_tokens,
        isolate_git=isolate_git,
    )
    return subprocess.run(
        [str(executable), *command[1:]],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        check=False,
        **kwargs,
    )
