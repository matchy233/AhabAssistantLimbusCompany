"""本机已安装 ACP / CLI 工具探测（只探测既有绝对路径，绝不自动 npx 下载执行）。"""

from __future__ import annotations

import os
import shutil
import sys
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class DetectedTool:
    """单项本机工具探测结果。"""

    key: str
    label: str
    available: bool
    command: str = ""
    args: tuple[str, ...] = ()
    note: str = ""


def _extra_search_dirs(env: Mapping[str, str]) -> list[Path]:
    dirs: list[Path] = []
    local_app = env.get("LOCALAPPDATA", "").strip()
    user_profile = env.get("USERPROFILE", "").strip()
    home = Path(user_profile) if user_profile else Path.home()

    if local_app:
        mise_root = Path(local_app) / "mise"
        dirs.append(mise_root / "shims")
        installs = mise_root / "installs"
        if installs.is_dir():
            for name in ("agy", "claude", "codex"):
                latest = installs / name / "latest"
                dirs.append(latest)
                dirs.append(latest / "bin")
    dirs.append(home / ".local" / "bin")
    dirs.append(home / ".npm-global")
    return [d for d in dirs if d.is_dir()]


def _find_binary(names: tuple[str, ...], *, env: Mapping[str, str]) -> str:
    path_str = env.get("PATH", "")
    extra = os.pathsep.join(str(d) for d in _extra_search_dirs(env))
    combined = f"{path_str}{os.pathsep}{extra}" if extra else path_str
    for name in names:
        found = shutil.which(name, path=combined)
        if found:
            resolved = Path(found).resolve()
            if resolved.is_file():
                return str(resolved)
    return ""


def discover_local_tools(env: Mapping[str, str] | None = None) -> dict[str, DetectedTool]:
    """探测本机已安装的 agy、Claude/Codex ACP 适配器以及 git/gh。"""
    source_env = os.environ if env is None else env
    exe = ".exe" if sys.platform == "win32" else ""
    cmd_suffix = ".cmd" if sys.platform == "win32" else ""

    agy_bin = _find_binary((f"agy{exe}", "agy"), env=source_env)
    claude_acp_bin = _find_binary(
        (f"claude-agent-acp{cmd_suffix}", f"claude-agent-acp{exe}", "claude-agent-acp"), env=source_env
    )
    codex_acp_bin = _find_binary((f"codex-acp{cmd_suffix}", f"codex-acp{exe}", "codex-acp"), env=source_env)
    claude_cli = _find_binary((f"claude{exe}", "claude"), env=source_env)
    codex_cli = _find_binary((f"codex{exe}", "codex"), env=source_env)
    git_bin = _find_binary((f"git{exe}", "git"), env=source_env)
    gh_bin = _find_binary((f"gh{exe}", "gh"), env=source_env)

    claude_note = (
        "已就绪（ACP 适配器）"
        if claude_acp_bin
        else (
            "检测到 Claude CLI，但未安装 claude-agent-acp；请在普通终端手动安装 @agentclientprotocol/claude-agent-acp。"
            if claude_cli
            else "未检测到 Claude ACP 适配器。"
        )
    )
    codex_note = (
        "已就绪（ACP 适配器）"
        if codex_acp_bin
        else (
            "检测到 Codex CLI，但未安装 codex-acp；请在普通终端手动安装 @agentclientprotocol/codex-acp。"
            if codex_cli
            else "未检测到 Codex ACP 适配器。"
        )
    )

    return {
        "agy": DetectedTool(
            key="agy",
            label="Antigravity (agy acp)",
            available=bool(agy_bin),
            command=agy_bin,
            args=("acp",),
            note="原生支持 ACP 与 HTTP MCP" if agy_bin else "未检测到 agy CLI",
        ),
        "claude": DetectedTool(
            key="claude",
            label="Claude Code (claude-agent-acp)",
            available=bool(claude_acp_bin),
            command=claude_acp_bin,
            args=(),
            note=claude_note,
        ),
        "codex": DetectedTool(
            key="codex",
            label="Codex (codex-acp)",
            available=bool(codex_acp_bin),
            command=codex_acp_bin,
            args=(),
            note=codex_note,
        ),
        "git": DetectedTool(
            key="git",
            label="Git",
            available=bool(git_bin),
            command=git_bin,
            note="可用" if git_bin else "未检测到 git",
        ),
        "gh": DetectedTool(
            key="gh",
            label="GitHub CLI (gh)",
            available=bool(gh_bin),
            command=gh_bin,
            note="可用" if gh_bin else "未检测到 gh CLI（报 bug 将使用浏览器预填链接）",
        ),
    }
