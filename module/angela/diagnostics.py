"""运行态诊断包导出、一键报 Bug（匹配官方 Issue 模板）与源码态隔离修复 / 一键 PR。"""

from __future__ import annotations

import json
import platform
import secrets
import shutil
import sys
import urllib.parse
import webbrowser
import zipfile
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from module.angela.backends.discovery import discover_local_tools
from module.angela.models import (
    BackendKind,
    CardAction,
    DraftCard,
    EnvironmentMode,
    ToolErrorCode,
    ToolResult,
)
from module.angela.redaction import mask_screenshot_uid, redact_mapping, redact_text
from module.angela.runtime import RuntimeHost, detect_environment_mode
from module.angela.settings import AngelaSettings, resolve_angela_data_dir
from module.angela.win_deelevate import (
    ElevationBlockedError,
    check_external_execution_allowed,
    run_unprivileged_command,
)
from utils.repo_info import REPO_URL


@dataclass(frozen=True)
class BugReportTemplateFields:
    """精确对应 .github/ISSUE_TEMPLATE/bug-report.yml 的表单字段 ID。"""

    title: str
    bug_description: str
    reproduction: str
    expected: str
    resolution: str
    simulator_enable_action: str
    windows_version: str
    aalc_version: str
    additional_context: str


def build_prefilled_issue_url(fields: BugReportTemplateFields, *, repo_url: str = REPO_URL) -> str:
    """构造预填 .github/ISSUE_TEMPLATE/bug-report.yml 的 GitHub Issue URL（不含大段日志）。"""
    clean_base = repo_url.rstrip("/")
    title = fields.title.strip()
    if not title.startswith("[Bug]"):
        title = f"[Bug] {title}"
    query = {
        "template": "bug-report.yml",
        "title": redact_text(title)[:120],
        "bug-description": redact_text(fields.bug_description)[:1200],
        "reproduction": redact_text(fields.reproduction)[:800],
        "expected": redact_text(fields.expected)[:600],
        "resolution": redact_text(fields.resolution)[:64],
        "simulator-enable-action": fields.simulator_enable_action,
        "windows-version": redact_text(fields.windows_version)[:200],
        "aalc-version": redact_text(fields.aalc_version)[:64],
        "additional-context": redact_text(fields.additional_context)[:800],
    }
    return f"{clean_base}/issues/new?{urllib.parse.urlencode(query)}"


def export_diagnostic_bundle(
    *,
    host: RuntimeHost,
    data_dir: Path | None = None,
    include_cached_frame: bool = True,
) -> Path:
    """导出脱敏诊断 zip 到用户数据目录（日志、事件、白名单配置与 UID 打码截图）。"""
    base_dir = resolve_angela_data_dir(data_dir=data_dir) / "diagnostics"
    base_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    zip_path = base_dir / f"angela_diag_{stamp}_{secrets.token_hex(3)}.zip"

    snap = host.get_snapshot()
    logs_data = host.read_logs(cursor=0, limit=200)
    events_data = host.read_events(sequence=0, limit=200)
    cfg_summary = redact_mapping(host.get_config_summary())

    summary_payload = {
        "generated_at_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "aalc_version": snap.aalc_version,
        "environment_mode": snap.environment_mode.value,
        "os": platform.platform(),
        "python": platform.python_version(),
        "snapshot": redact_mapping(snap.model_dump(mode="json")),
        "config_summary": cfg_summary,
    }
    log_lines = [
        f"[{item['timestamp']}] [{item['level']}] {redact_text(item['message'])}"
        for item in logs_data.get("entries", [])
    ]

    with zipfile.ZipFile(zip_path, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("summary.json", json.dumps(summary_payload, ensure_ascii=False, indent=2))
        zf.writestr("logs_redacted.txt", "\n".join(log_lines))
        zf.writestr("events.json", json.dumps(events_data, ensure_ascii=False, indent=2))

        if include_cached_frame:
            frame, _, _ = host.get_latest_frame()
            if frame is not None:
                masked = mask_screenshot_uid(frame)
                import io

                buf = io.BytesIO()
                masked.save(buf, format="PNG")
                zf.writestr("screenshot_uid_masked.png", buf.getvalue())

    return zip_path


def _is_forbidden_upstream_url(url: str) -> bool:
    normalized = url.strip().lower()
    return "kiyi671/ahabassistantlimbuscompany" in normalized


def _is_local_filesystem_remote(url: str) -> bool:
    cleaned = url.strip()
    if not cleaned:
        return True
    if cleaned.startswith(("http://", "https://", "git@", "ssh://")):
        return False
    return True


def create_isolated_fix_clone(
    source_repo: Path,
    *,
    branch_slug: str,
    base_ref: str = "HEAD",
    pr_remote_name: str = "origin",
    data_dir: Path | None = None,
    elevated_override: bool | None = None,
) -> tuple[Path, str]:
    """在用户数据目录创建与原仓库完全隔离的临时 git clone（--no-hardlinks），并剥离指向原仓本地路径的 origin。"""
    allowed, reason = check_external_execution_allowed(elevated=elevated_override)
    if not allowed:
        raise ElevationBlockedError(reason)

    tools = discover_local_tools()
    git_tool = tools["git"]
    if not git_tool.available:
        raise RuntimeError("本机未检测到 git，无法创建隔离修复副本。")

    resolved_src = source_repo.resolve()
    if not (resolved_src / ".git").exists():
        raise RuntimeError(f"路径不是有效 Git 仓库: {resolved_src}")

    clones_root = resolve_angela_data_dir(data_dir=data_dir) / "fix_clones"
    clones_root.mkdir(parents=True, exist_ok=True)
    safe_slug = "".join(ch if ch.isalnum() or ch in ("-", "_") else "-" for ch in branch_slug).strip("-") or "issue"
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    clone_dir = clones_root / f"{safe_slug}_{stamp}_{secrets.token_hex(3)}"
    branch_name = f"angela/fix-{safe_slug[:32]}"

    # --local --no-hardlinks 创建独立对象与独立 .git 目录，彻底不污染原工作树与 .git/config。
    res_clone = run_unprivileged_command(
        [git_tool.command, "clone", "--local", "--no-hardlinks", str(resolved_src), str(clone_dir)],
        timeout=120.0,
        strip_publish_tokens=True,
        isolate_git=True,
        elevated_override=elevated_override,
    )
    if res_clone.returncode != 0:
        shutil.rmtree(clone_dir, ignore_errors=True)
        raise RuntimeError(f"创建隔离副本失败: {res_clone.stderr.strip()}")

    # 读取原仓库真实的 push URL（防御独立 pushurl 覆盖 fetch URL），避免隔离副本 origin 指向本地路径。
    remote_name = pr_remote_name.strip() or "origin"
    src_remote_url = ""
    try:
        src_remote_url = _git_output(
            resolved_src,
            ["remote", "get-url", "--push", remote_name],
            elevated_override=elevated_override,
        )
    except Exception:
        src_remote_url = ""

    run_unprivileged_command(
        [git_tool.command, "remote", "remove", "origin"],
        cwd=clone_dir,
        timeout=30.0,
        strip_publish_tokens=True,
        isolate_git=True,
        elevated_override=elevated_override,
    )
    if (
        src_remote_url
        and not _is_local_filesystem_remote(src_remote_url)
        and not _is_forbidden_upstream_url(src_remote_url)
    ):
        run_unprivileged_command(
            [git_tool.command, "remote", "add", remote_name, src_remote_url],
            cwd=clone_dir,
            timeout=30.0,
            strip_publish_tokens=True,
            isolate_git=True,
            elevated_override=elevated_override,
        )

    res_branch = run_unprivileged_command(
        [git_tool.command, "checkout", "-b", branch_name, base_ref],
        cwd=clone_dir,
        timeout=30.0,
        strip_publish_tokens=True,
        isolate_git=True,
        elevated_override=elevated_override,
    )
    if res_branch.returncode != 0:
        shutil.rmtree(clone_dir, ignore_errors=True)
        raise RuntimeError(f"在隔离副本创建修复分支失败: {res_branch.stderr.strip()}")

    return clone_dir, branch_name


def run_isolated_checks(
    clone_dir: Path,
    *,
    settings: AngelaSettings,
    python_executable: str | None = None,
    elevated_override: bool | None = None,
) -> tuple[bool, str]:
    """在隔离副本内按开关运行有界超时的 ruff 与 pytest 验证，绝不注入发布凭据。"""
    if not settings.allow_auto_test:
        return True, "未开启 allow_auto_test，已跳过自动测试，仅保留本地 diff 供人工审阅。"

    allowed, reason = check_external_execution_allowed(elevated=elevated_override)
    if not allowed:
        return False, reason

    py_bin = python_executable or str(Path(sys.executable).resolve())
    outputs: list[str] = []

    ruff_script = clone_dir / "scripts" / "check_ruff.py"
    if ruff_script.is_file():
        res_ruff = run_unprivileged_command(
            [py_bin, str(ruff_script)],
            cwd=clone_dir,
            timeout=60.0,
            strip_publish_tokens=True,
            isolate_git=True,
            elevated_override=elevated_override,
        )
        outputs.append(f"[ruff exit={res_ruff.returncode}] {(res_ruff.stdout + res_ruff.stderr).strip()[:400]}")
        if res_ruff.returncode != 0:
            return False, "\n".join(outputs)

    res_pytest = run_unprivileged_command(
        [py_bin, "-m", "pytest", "-q"],
        cwd=clone_dir,
        env={"QT_QPA_PLATFORM": "offscreen"},
        timeout=180.0,
        strip_publish_tokens=True,
        isolate_git=True,
        elevated_override=elevated_override,
    )
    outputs.append(f"[pytest exit={res_pytest.returncode}] {(res_pytest.stdout + res_pytest.stderr).strip()[-500:]}")
    return res_pytest.returncode == 0, "\n".join(outputs)


def _git_output(
    clone_dir: Path,
    args: list[str],
    *,
    elevated_override: bool | None = None,
) -> str:
    git_tool = discover_local_tools()["git"]
    if not git_tool.available:
        raise RuntimeError("未检测到 git")
    proc = run_unprivileged_command(
        [git_tool.command, *args],
        cwd=clone_dir,
        timeout=30.0,
        strip_publish_tokens=True,
        isolate_git=True,
        elevated_override=elevated_override,
    )
    if proc.returncode != 0:
        raise RuntimeError(proc.stderr.strip() or f"git {' '.join(args)} 失败")
    return proc.stdout.strip()


@dataclass(frozen=True)
class _PrApprovalBinding:
    """不可变记录 PR 审批瞬间绑定的隔离目录、提交 SHA、分支、远端名与真实 URL。"""

    clone_dir: Path
    commit_sha: str
    branch_name: str
    remote_name: str
    remote_url: str
    base_branch: str


class DiagnosticsService:
    """统一封装打包态一键报 bug 与源码态隔离修复 / 一键 PR 流程。"""

    def __init__(
        self,
        *,
        host: RuntimeHost,
        settings_provider: Callable[[], AngelaSettings],
        data_dir: Path | None = None,
        repo_url: str = REPO_URL,
        frozen_override: bool | None = None,
        elevated_override: bool | None = None,
    ) -> None:
        self._host = host
        self._settings_provider = settings_provider
        self._data_dir = resolve_angela_data_dir(data_dir=data_dir)
        self._repo_url = repo_url
        self._frozen_override = frozen_override
        self._elevated_override = elevated_override
        self._drafts: dict[str, DraftCard] = {}
        self._pr_bindings: dict[str, _PrApprovalBinding] = {}
        self._clone_bases: dict[Path, str] = {}
        self._verified_check_results: dict[tuple[Path, str], str] = {}

    def _clones_root(self) -> Path:
        return (self._data_dir / "fix_clones").resolve()

    def _ensure_in_fix_clones(self, path: str | Path) -> Path | None:
        resolved = Path(path).resolve()
        root = self._clones_root()
        if resolved == root or not resolved.is_relative_to(root):
            return None
        return resolved

    def create_fix_clone(self, *, branch_slug: str, base_ref: str = "HEAD") -> ToolResult:
        """在源码态且开启 allow_auto_fix 时创建隔离修复副本，记录基线 SHA。"""
        settings = self._settings_provider()
        env_mode, repo_root = detect_environment_mode(
            frozen=self._frozen_override,
            source_repo_path=settings.source_repo_path,
        )
        if env_mode != EnvironmentMode.SOURCE_REPO or repo_root is None:
            return ToolResult(
                ok=False,
                error_code=ToolErrorCode.UNSUPPORTED_ENVIRONMENT,
                message="当前为打包态或未找到有效源码仓库，无法创建隔离修复副本。",
                recoverable=False,
            )
        if settings.backend_kind != BackendKind.ACP:
            return ToolResult(
                ok=False,
                error_code=ToolErrorCode.UNSUPPORTED_ENVIRONMENT,
                message="隔离源码修复仅支持 ACP 编程代理后端；BYOK 模式仅提供诊断与补丁建议。",
                recoverable=False,
            )
        if not settings.allow_auto_fix:
            return ToolResult(
                ok=False,
                error_code=ToolErrorCode.FEATURE_DISABLED,
                message="「启用源码态隔离自动修复」开关当前关闭，已拒绝创建修复副本。",
                recoverable=False,
            )
        try:
            clone_dir, branch_name = create_isolated_fix_clone(
                repo_root,
                branch_slug=branch_slug,
                base_ref=base_ref,
                pr_remote_name=settings.pr_remote_name,
                data_dir=self._data_dir,
                elevated_override=self._elevated_override,
            )
            base_sha = _git_output(clone_dir, ["rev-parse", "HEAD"], elevated_override=self._elevated_override)
            self._clone_bases[clone_dir.resolve()] = base_sha
        except ElevationBlockedError as exc:
            return ToolResult(ok=False, error_code=ToolErrorCode.ELEVATION_BLOCKED, message=str(exc))
        except Exception as exc:
            return ToolResult(ok=False, error_code=ToolErrorCode.INTERNAL_ERROR, message=str(exc), recoverable=True)
        return ToolResult(
            ok=True,
            data={"clone_dir": str(clone_dir), "branch_name": branch_name, "base_sha": base_sha},
            message=f"已在隔离目录创建修复分支 {branch_name}。",
        )

    def run_fix_checks(self, *, clone_dir: str | Path) -> ToolResult:
        """在允许的隔离修复副本内运行 ruff 与 pytest（仅限 ACP 后端且受 allow_auto_test 控制）。"""
        settings = self._settings_provider()
        if settings.backend_kind != BackendKind.ACP:
            return ToolResult(
                ok=False,
                error_code=ToolErrorCode.UNSUPPORTED_ENVIRONMENT,
                message="隔离本地测试仅支持 ACP 编程代理后端；BYOK 模式已禁用本地命令执行。",
                recoverable=False,
            )
        target_clone = self._ensure_in_fix_clones(clone_dir)
        if target_clone is None or not (target_clone / ".git").exists():
            return ToolResult(
                ok=False,
                error_code=ToolErrorCode.FIELD_FORBIDDEN,
                message="仅允许在安吉拉托管的 fix_clones 隔离副本中运行自动测试。",
                recoverable=False,
            )
        ok, output = run_isolated_checks(
            target_clone,
            settings=settings,
            elevated_override=self._elevated_override,
        )
        redacted_out = redact_text(output)
        if settings.allow_auto_test:
            try:
                head_sha = _git_output(target_clone, ["rev-parse", "HEAD"], elevated_override=self._elevated_override)
                status_tag = "通过" if ok else "失败"
                self._verified_check_results[(target_clone, head_sha)] = (
                    f"受控检查（SHA {head_sha[:10]}）：{status_tag}\n{redacted_out}"
                )
            except Exception:
                pass
        return ToolResult(
            ok=ok,
            error_code=None if ok else ToolErrorCode.INTERNAL_ERROR,
            data={"clone_dir": str(target_clone), "output": redacted_out},
            message=redacted_out,
            recoverable=True,
        )

    def get_draft(self, draft_id: str) -> DraftCard | None:
        """按 draft_id 取回已登记的草稿卡片。"""
        return self._drafts.get(draft_id)

    def prepare_bug_report(
        self,
        *,
        title: str,
        description: str,
        reproduction: str = "",
        expected: str = "",
    ) -> ToolResult:
        """导出脱敏诊断 zip 并生成可编辑的一键报 bug 草稿卡片。"""
        settings = self._settings_provider()
        if not settings.enable_one_click_bug_report:
            return ToolResult(
                ok=False,
                error_code=ToolErrorCode.FEATURE_DISABLED,
                message="「一键报 bug」开关当前已关闭，可在安吉拉设置中开启。",
                recoverable=False,
            )

        bundle_path = export_diagnostic_bundle(host=self._host, data_dir=self._data_dir)
        snap = self._host.get_snapshot()
        frame, _, _ = self._host.get_latest_frame()
        res_text = f"{frame.width}x{frame.height}" if frame is not None else "未知"

        fields = BugReportTemplateFields(
            title=title,
            bug_description=description,
            reproduction=reproduction or "由安吉拉在值守/排障期间自动捕获，详见本地脱敏诊断包。",
            expected=expected or "任务正常推进或给出明确可恢复提示。",
            resolution=res_text,
            simulator_enable_action="否/No",
            windows_version=platform.platform(),
            aalc_version=snap.aalc_version or "unknown",
            additional_context=f"环境模式：{snap.environment_mode.value}；本地诊断包已导出，请手动将 zip 附件拖入 Issue 日志栏。",
        )
        issue_url = build_prefilled_issue_url(fields, repo_url=self._repo_url)
        draft_id = f"bug_{secrets.token_hex(6)}"
        body_preview = (
            f"### 问题描述\n{redact_text(fields.bug_description)}\n\n"
            f"### 复现步骤\n{redact_text(fields.reproduction)}\n\n"
            f"### 预期行为\n{redact_text(fields.expected)}\n\n"
            f"### 环境信息\n- AALC 版本：{fields.aalc_version}\n- 系统：{fields.windows_version}\n- 分辨率：{fields.resolution}"
        )
        card = DraftCard(
            draft_id=draft_id,
            draft_kind="bug_report",
            title=redact_text(fields.title if fields.title.startswith("[Bug]") else f"[Bug] {fields.title}"),
            body=body_preview,
            target_label="GitHub Issue（官方 Bug 模板）",
            bundle_path=str(bundle_path),
            issue_url=issue_url,
            privacy_notes=[
                "已自动脱敏 API Key、令牌、用户名路径与内网地址。",
                "截图已自动遮挡常见 UID 区域，且仅保存在本地诊断 zip，不会自动上传外网。",
                "点击「一键报 bug」仅会打开预填网页（或按设置调用 gh），最终提交前仍由你确认。",
            ],
            enabled=settings.enable_one_click_bug_report,
            actions=[
                CardAction(
                    action_id="open_bug_report",
                    label="一键报 bug（打开预填 Issue）",
                    style="primary",
                    payload={"draft_id": draft_id},
                ),
                CardAction(
                    action_id="open_bundle_dir", label="打开诊断包目录", payload={"path": str(bundle_path.parent)}
                ),
            ],
        )
        self._drafts[draft_id] = card
        return ToolResult(
            ok=True,
            data={"draft_id": draft_id, "bundle_path": str(bundle_path), "issue_url": issue_url},
            message="已导出脱敏诊断包并生成 Bug 报告草稿，确认后可一键打开预填 Issue。",
            cards=[card],
        )

    def submit_bug_report(
        self, draft_id: str, *, edited_title: str | None = None, edited_body: str | None = None
    ) -> ToolResult:
        """在确认开关仍开启的前提下，打开预填 GitHub Issue 页面。"""
        settings = self._settings_provider()
        if not settings.enable_one_click_bug_report:
            return ToolResult(
                ok=False,
                error_code=ToolErrorCode.FEATURE_DISABLED,
                message="「一键报 bug」开关已关闭，操作已取消。",
                recoverable=False,
            )
        draft = self._drafts.get(draft_id)
        if draft is None or draft.draft_kind != "bug_report":
            return ToolResult(
                ok=False,
                error_code=ToolErrorCode.INVALID_ARGUMENT,
                message="未找到对应的 Bug 草稿。",
                recoverable=False,
            )
        url = draft.issue_url
        if edited_title is not None or edited_body is not None:
            fields = BugReportTemplateFields(
                title=edited_title or draft.title,
                bug_description=edited_body or draft.body,
                reproduction="见上方问题描述与诊断包",
                expected="任务正常执行",
                resolution="见诊断包",
                simulator_enable_action="否/No",
                windows_version=platform.platform(),
                aalc_version=self._host.get_snapshot().aalc_version or "unknown",
                additional_context="请将本地诊断 zip 拖入 Issue 日志栏。",
            )
            url = build_prefilled_issue_url(fields, repo_url=self._repo_url)
        webbrowser.open(url)
        return ToolResult(ok=True, data={"issue_url": url}, message="已在浏览器打开预填的 GitHub Issue 页面。")

    def prepare_pr(
        self,
        *,
        clone_dir: str | Path,
        title: str,
        body: str,
        test_summary: str = "",
    ) -> ToolResult:
        """仅在源码态且开启一键 PR 开关时，绑定精确 commit SHA 与 diff 生成 PR 草稿卡片。"""
        settings = self._settings_provider()
        env_mode, _ = detect_environment_mode(
            frozen=self._frozen_override,
            source_repo_path=settings.source_repo_path,
        )
        if env_mode != EnvironmentMode.SOURCE_REPO:
            return ToolResult(
                ok=False,
                error_code=ToolErrorCode.UNSUPPORTED_ENVIRONMENT,
                message="当前为打包版运行态且未配置本地源码仓库，不支持 PR 流程，请改用「一键报 bug」。",
                recoverable=False,
            )
        if not settings.enable_one_click_pr:
            return ToolResult(
                ok=False,
                error_code=ToolErrorCode.FEATURE_DISABLED,
                message="「一键 PR」开关当前已关闭，可在安吉拉设置中显式开启。",
                recoverable=False,
            )

        target_clone = self._ensure_in_fix_clones(clone_dir)
        if target_clone is None or not (target_clone / ".git").exists():
            return ToolResult(
                ok=False,
                error_code=ToolErrorCode.FIELD_FORBIDDEN,
                message="安全限制：一键 PR 仅接受位于安吉拉 fix_clones 隔离目录内的有效修复副本，禁止直接指向用户工作树。",
                recoverable=False,
            )

        remote_name = settings.pr_remote_name.strip() or "origin"
        base_branch = settings.pr_base_branch.strip() or "main"
        if remote_name.lower() == "upstream":
            return ToolResult(
                ok=False,
                error_code=ToolErrorCode.FIELD_FORBIDDEN,
                message="安全限制禁止一键 PR 直接推送到 upstream 远端，请在设置中指定自己的 fork 远端。",
                recoverable=False,
            )

        try:
            commit_sha = _git_output(target_clone, ["rev-parse", "HEAD"], elevated_override=self._elevated_override)
            branch_name = _git_output(
                target_clone,
                ["rev-parse", "--abbrev-ref", "HEAD"],
                elevated_override=self._elevated_override,
            )
            base_ref = self._clone_bases.get(target_clone)
            if not base_ref:
                try:
                    base_ref = _git_output(
                        target_clone,
                        ["merge-base", base_branch, "HEAD"],
                        elevated_override=self._elevated_override,
                    )
                except Exception:
                    base_ref = "HEAD~1"
            # 展示整条待发布分支相对基线的完整 diff 统计，而不仅是最后一个提交。
            diff_stat = _git_output(
                target_clone,
                ["diff", "--stat", f"{base_ref}..HEAD"],
                elevated_override=self._elevated_override,
            )
            try:
                remote_url = _git_output(
                    target_clone,
                    ["remote", "get-url", "--push", remote_name],
                    elevated_override=self._elevated_override,
                )
            except Exception:
                remote_url = ""
        except Exception as exc:
            return ToolResult(
                ok=False,
                error_code=ToolErrorCode.INTERNAL_ERROR,
                message=f"读取隔离仓库提交信息失败（请确认修复分支已有新提交）: {exc}",
                recoverable=True,
            )

        if remote_url and (_is_forbidden_upstream_url(remote_url) or _is_local_filesystem_remote(remote_url)):
            return ToolResult(
                ok=False,
                error_code=ToolErrorCode.FIELD_FORBIDDEN,
                message=f"远端 {remote_name} 指向禁止的上游仓库或本地路径，已阻止生成 PR 草稿。",
                recoverable=False,
            )

        draft_id = f"pr_{secrets.token_hex(6)}"
        binding = _PrApprovalBinding(
            clone_dir=target_clone,
            commit_sha=commit_sha,
            branch_name=branch_name,
            remote_name=remote_name,
            remote_url=remote_url,
            base_branch=base_branch,
        )
        # 仅展示本地受控检查针对该精确 commit_sha 记录的真实结果，绝不信任模型传入的 test_summary。
        verified_test_summary = self._verified_check_results.get(
            (target_clone, commit_sha),
            f"尚未对当前提交 {commit_sha[:10]} 运行受控自动检查",
        )
        card = DraftCard(
            draft_id=draft_id,
            draft_kind="pull_request",
            title=redact_text(title),
            body=redact_text(body),
            target_label=f"{remote_name} ({redact_text(remote_url or '未配置远端')}) -> {base_branch}",
            commit_sha=commit_sha,
            branch_name=branch_name,
            bundle_path=str(target_clone),
            diff_summary=redact_text(diff_stat),
            test_summary=verified_test_summary,
            privacy_notes=[
                f"已不可变绑定精确提交 SHA：{commit_sha[:12]} 与远端 {remote_name}（审批后任何漂移都会拒绝推送）。",
                "展示内容为整条分支相对基线的完整 diff，推送采用精确 SHA refspec。",
            ],
            enabled=settings.enable_one_click_pr,
            actions=[
                CardAction(
                    action_id="submit_pr",
                    label="一键 PR（推送并创建草稿）",
                    style="primary",
                    payload={"draft_id": draft_id, "commit_sha": commit_sha},
                ),
            ],
        )
        self._drafts[draft_id] = card
        self._pr_bindings[draft_id] = binding
        return ToolResult(
            ok=True,
            data={
                "draft_id": draft_id,
                "commit_sha": commit_sha,
                "branch_name": branch_name,
                "remote_name": remote_name,
                "diff_summary": diff_stat,
            },
            message=f"已生成绑定 SHA {commit_sha[:10]} 的 PR 草稿，等待用户确认。",
            cards=[card],
        )

    def submit_pr(
        self,
        draft_id: str,
        *,
        expected_commit_sha: str,
        edited_title: str | None = None,
        edited_body: str | None = None,
    ) -> ToolResult:
        """二次校验开关、隔离目录、非提权边界、远端 URL 与精确 commit SHA 后使用精确 SHA 推送。"""
        settings = self._settings_provider()
        if not settings.enable_one_click_pr:
            return ToolResult(
                ok=False,
                error_code=ToolErrorCode.FEATURE_DISABLED,
                message="「一键 PR」开关已关闭，发布已中止。",
                recoverable=False,
            )
        draft = self._drafts.get(draft_id)
        binding = self._pr_bindings.get(draft_id)
        if draft is None or binding is None or draft.draft_kind != "pull_request":
            return ToolResult(
                ok=False,
                error_code=ToolErrorCode.INVALID_ARGUMENT,
                message="未找到对应的 PR 草稿或审批绑定信息。",
                recoverable=False,
            )
        allowed, reason = check_external_execution_allowed(elevated=self._elevated_override)
        if not allowed:
            return ToolResult(
                ok=False,
                error_code=ToolErrorCode.ELEVATION_BLOCKED,
                message=reason,
                recoverable=False,
            )

        clone_dir = self._ensure_in_fix_clones(binding.clone_dir)
        if clone_dir is None:
            return ToolResult(
                ok=False,
                error_code=ToolErrorCode.FIELD_FORBIDDEN,
                message="目标目录不在受控 fix_clones 隔离目录内，已拒绝推送。",
                recoverable=False,
            )

        current_sha = _git_output(clone_dir, ["rev-parse", "HEAD"], elevated_override=self._elevated_override)
        if current_sha != expected_commit_sha or current_sha != binding.commit_sha:
            return ToolResult(
                ok=False,
                error_code=ToolErrorCode.CONFIG_CONFLICT,
                message=f"审批后提交发生变化（期望 {expected_commit_sha[:10]}，当前 {current_sha[:10]}），已中止发布，请重新核对草稿。",
                recoverable=True,
            )

        if binding.remote_name.lower() == "upstream" or _is_forbidden_upstream_url(binding.remote_url):
            return ToolResult(
                ok=False,
                error_code=ToolErrorCode.FIELD_FORBIDDEN,
                message="安全限制禁止一键 PR 推送到上游仓库。",
                recoverable=False,
            )
        if _is_local_filesystem_remote(binding.remote_url):
            return ToolResult(
                ok=False,
                error_code=ToolErrorCode.FIELD_FORBIDDEN,
                message="隔离副本未配置有效的远程 GitHub fork URL，拒绝向本地路径推送。",
                recoverable=False,
            )

        # 复核实际 push URL（含独立 pushurl）未在审批后被篡改。
        live_remote_url = _git_output(
            clone_dir,
            ["remote", "get-url", "--push", binding.remote_name],
            elevated_override=self._elevated_override,
        )
        if live_remote_url != binding.remote_url:
            return ToolResult(
                ok=False,
                error_code=ToolErrorCode.CONFIG_CONFLICT,
                message="审批后远端仓库 URL 发生变更，已中止推送。",
                recoverable=True,
            )

        tools = discover_local_tools()
        git_tool = tools["git"]
        if not git_tool.available:
            return ToolResult(ok=False, error_code=ToolErrorCode.UNSUPPORTED_ENVIRONMENT, message="未检测到 git。")

        # 严格使用精确 SHA refspec 推送，杜绝可变分支名在推送瞬间指向未审提交。
        push_proc = run_unprivileged_command(
            [
                git_tool.command,
                "push",
                "-u",
                binding.remote_name,
                f"{binding.commit_sha}:refs/heads/{binding.branch_name}",
            ],
            cwd=clone_dir,
            timeout=60.0,
            elevated_override=self._elevated_override,
        )
        if push_proc.returncode != 0:
            return ToolResult(
                ok=False,
                error_code=ToolErrorCode.INTERNAL_ERROR,
                message=f"推送分支失败: {redact_text(push_proc.stderr.strip())}",
                recoverable=True,
            )

        final_title = redact_text(edited_title or draft.title)
        final_body = redact_text(edited_body or draft.body)
        gh_tool = tools["gh"]
        if gh_tool.available:
            pr_proc = run_unprivileged_command(
                [
                    gh_tool.command,
                    "pr",
                    "create",
                    "--title",
                    final_title,
                    "--body",
                    final_body,
                    "--base",
                    binding.base_branch,
                    "--head",
                    binding.branch_name,
                ],
                cwd=clone_dir,
                timeout=60.0,
                elevated_override=self._elevated_override,
            )
            if pr_proc.returncode == 0:
                return ToolResult(
                    ok=True,
                    data={"pr_url": pr_proc.stdout.strip(), "commit_sha": current_sha},
                    message=f"PR 已创建：{pr_proc.stdout.strip()}",
                )
            return ToolResult(
                ok=False,
                error_code=ToolErrorCode.INTERNAL_ERROR,
                message=f"分支已推送，但 gh 创建 PR 失败：{redact_text(pr_proc.stderr.strip())}",
                recoverable=True,
            )

        return ToolResult(
            ok=True,
            data={"branch_name": binding.branch_name, "commit_sha": current_sha},
            message=f"精确提交 {current_sha[:10]} 已推送到 {binding.remote_name}/{binding.branch_name}，本机未安装 gh CLI，请在 GitHub 网页完成创建 PR。",
        )

    def mcp_handlers(self) -> dict[str, Callable[[dict[str, Any]], ToolResult]]:
        """返回供 McpToolRegistry 注册的诊断与发布处理器映射。"""
        return {
            "prepare_bug_report": lambda args: self.prepare_bug_report(
                title=str(args.get("title") or "安吉拉自动诊断报告"),
                description=str(args.get("description") or ""),
                reproduction=str(args.get("reproduction") or ""),
                expected=str(args.get("expected") or ""),
            ),
            "create_fix_clone": lambda args: self.create_fix_clone(
                branch_slug=str(args.get("branch_slug") or "issue"),
                base_ref=str(args.get("base_ref") or "HEAD"),
            ),
            "run_fix_checks": lambda args: self.run_fix_checks(
                clone_dir=str(args.get("clone_dir") or ""),
            ),
            "prepare_pr": lambda args: self.prepare_pr(
                clone_dir=str(args.get("clone_dir") or ""),
                title=str(args.get("title") or ""),
                body=str(args.get("body") or ""),
            ),
        }
