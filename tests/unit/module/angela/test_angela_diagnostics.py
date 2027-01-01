"""M4 脱敏诊断、一键报 bug（官方模板字段）与源码隔离 clone / 一键 PR 回归测试。"""

from __future__ import annotations

import subprocess
import urllib.parse
import zipfile
from pathlib import Path

from module.angela.backends.discovery import discover_local_tools
from module.angela.diagnostics import (
    DiagnosticsService,
    create_isolated_fix_clone,
)
from module.angela.models import ToolErrorCode
from module.angela.settings import AngelaSettings
from tests.unit.module.angela.test_angela_protocols import _TestHost


def test_bug_report_exports_redacted_zip_maps_template_fields_and_respects_toggle(tmp_path: Path) -> None:
    fake_api_key = "-".join(["sk", "proj", "secret1234567890abcd"])
    host = _TestHost()
    host.logs.append(level="ERROR", message=rf"Crash at C:\Users\bob\AALC with {fake_api_key}")

    # 开关关闭时直接拦截。
    disabled_settings = AngelaSettings(enable_one_click_bug_report=False)
    svc_off = DiagnosticsService(
        host=host,
        settings_provider=lambda: disabled_settings,
        data_dir=tmp_path / "angela_off",
        frozen_override=True,
    )
    blocked = svc_off.prepare_bug_report(title="闪退", description="测试")
    assert blocked.ok is False and blocked.error_code == ToolErrorCode.FEATURE_DISABLED

    # 开关开启时导出脱敏 zip 并映射 .github/ISSUE_TEMPLATE/bug-report.yml 字段。
    enabled_settings = AngelaSettings(enable_one_click_bug_report=True)
    svc_on = DiagnosticsService(
        host=host,
        settings_provider=lambda: enabled_settings,
        data_dir=tmp_path / "angela_on",
        frozen_override=True,
    )
    res = svc_on.prepare_bug_report(
        title="镜牢卡死",
        description=rf"路径 C:\Users\bob\AALC 触发报错 {fake_api_key}",
        reproduction="第三层商店卡住",
        expected="正常进入下一层",
    )
    assert res.ok is True
    bundle = Path(res.data["bundle_path"])
    assert bundle.is_file()

    with zipfile.ZipFile(bundle, "r") as zf:
        names = set(zf.namelist())
        assert {"summary.json", "logs_redacted.txt", "events.json", "screenshot_uid_masked.png"} <= names
        log_text = zf.read("logs_redacted.txt").decode("utf-8")
        assert fake_api_key not in log_text
        assert r"\bob" not in log_text

    parsed = urllib.parse.urlparse(res.data["issue_url"])
    qs = urllib.parse.parse_qs(parsed.query)
    assert qs["template"] == ["bug-report.yml"]
    assert qs["title"][0].startswith("[Bug]")
    assert "bug-description" in qs
    assert "reproduction" in qs
    assert "expected" in qs
    assert "aalc-version" in qs
    assert fake_api_key not in res.data["issue_url"]
    assert "bob" not in res.data["issue_url"]


def test_isolated_clone_preserves_dirty_user_repo_and_pr_binds_exact_sha(tmp_path: Path) -> None:
    git_bin = discover_local_tools()["git"].command
    assert git_bin, "需要本机 git 运行隔离副本测试"

    # 创建真实本地 git 仓库并制造未提交修改与未跟踪文件。
    user_repo = tmp_path / "user_repo"
    user_repo.mkdir()
    subprocess.run([git_bin, "init", "-b", "main"], cwd=user_repo, check=True, capture_output=True)
    subprocess.run([git_bin, "config", "user.name", "Test User"], cwd=user_repo, check=True)
    subprocess.run([git_bin, "config", "user.email", "test@example.com"], cwd=user_repo, check=True)
    (user_repo / "pyproject.toml").write_text('[project]\nname = "demo"\n', encoding="utf-8")
    (user_repo / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
    subprocess.run([git_bin, "add", "."], cwd=user_repo, check=True)
    subprocess.run([git_bin, "commit", "-m", "init"], cwd=user_repo, check=True, capture_output=True)

    # 在用户工作树制造未提交脏改动。
    (user_repo / "app.py").write_text("VALUE = 999  # user dirty edit\n", encoding="utf-8")
    (user_repo / "config.yaml").write_text("secret: local\n", encoding="utf-8")

    # 在用户仓库配置一个 fork origin，验证隔离副本继承 fork URL 而不是指向原仓本地路径。
    subprocess.run(
        [git_bin, "remote", "add", "origin", "https://github.com/example-user/AhabAssistantLimbusCompany.git"],
        cwd=user_repo,
        check=True,
    )

    # 1. 创建隔离 clone 副本，验证原仓库未提交修改与分支完全不受影响，且副本 origin 不指向本地目录。
    clone_dir, branch_name = create_isolated_fix_clone(
        user_repo,
        branch_slug="mirror-fix",
        data_dir=tmp_path / "angela_data",
        elevated_override=False,
    )
    assert branch_name.startswith("angela/fix-")
    assert (user_repo / "app.py").read_text(encoding="utf-8") == "VALUE = 999  # user dirty edit\n"
    assert (user_repo / "config.yaml").exists()
    assert not (clone_dir / "config.yaml").exists()
    assert (clone_dir / "app.py").read_text(encoding="utf-8") == "VALUE = 1\n"
    clone_origin = subprocess.run(
        [git_bin, "remote", "get-url", "origin"], cwd=clone_dir, check=True, capture_output=True, text=True
    ).stdout.strip()
    assert clone_origin == "https://github.com/example-user/AhabAssistantLimbusCompany.git"

    # 在隔离副本内连续提交两个修复 commit，验证 diff 覆盖整条分支而不只 HEAD~1..HEAD。
    subprocess.run([git_bin, "config", "user.name", "Angela"], cwd=clone_dir, check=True)
    subprocess.run([git_bin, "config", "user.email", "angela@example.com"], cwd=clone_dir, check=True)
    (clone_dir / "first_file.py").write_text("A = 1\n", encoding="utf-8")
    subprocess.run([git_bin, "add", "first_file.py"], cwd=clone_dir, check=True)
    subprocess.run([git_bin, "commit", "-m", "fix: commit 1"], cwd=clone_dir, check=True, capture_output=True)
    (clone_dir / "app.py").write_text("VALUE = 2\n", encoding="utf-8")
    subprocess.run([git_bin, "add", "app.py"], cwd=clone_dir, check=True)
    subprocess.run([git_bin, "commit", "-m", "fix: commit 2"], cwd=clone_dir, check=True, capture_output=True)

    host = _TestHost()

    # 2. 打包态下禁止 PR。
    pkg_svc = DiagnosticsService(
        host=host,
        settings_provider=lambda: AngelaSettings(enable_one_click_pr=True),
        data_dir=tmp_path / "angela_data",
        frozen_override=True,
        elevated_override=False,
    )
    pkg_res = pkg_svc.prepare_pr(clone_dir=clone_dir, title="fix", body="body")
    assert pkg_res.ok is False and pkg_res.error_code == ToolErrorCode.UNSUPPORTED_ENVIRONMENT

    # 3. 源码态但开关关闭时禁止 PR。
    off_svc = DiagnosticsService(
        host=host,
        settings_provider=lambda: AngelaSettings(enable_one_click_pr=False, source_repo_path=str(user_repo)),
        data_dir=tmp_path / "angela_data",
        frozen_override=False,
        elevated_override=False,
    )
    off_res = off_svc.prepare_pr(clone_dir=clone_dir, title="fix", body="body")
    assert off_res.ok is False and off_res.error_code == ToolErrorCode.FEATURE_DISABLED

    # 4. 源码态且开启一键 PR：必须拒绝用户原仓库目录（不在 fix_clones 内）。
    on_svc = DiagnosticsService(
        host=host,
        settings_provider=lambda: AngelaSettings(
            enable_one_click_pr=True,
            source_repo_path=str(user_repo),
            pr_remote_name="origin",
        ),
        data_dir=tmp_path / "angela_data",
        frozen_override=False,
        elevated_override=False,
    )
    outside_res = on_svc.prepare_pr(clone_dir=user_repo, title="fix", body="body")
    assert outside_res.ok is False and outside_res.error_code == ToolErrorCode.FIELD_FORBIDDEN

    draft_res = on_svc.prepare_pr(clone_dir=clone_dir, title="fix(mirror): sample", body="detail")
    assert draft_res.ok is True
    assert "first_file.py" in draft_res.data["diff_summary"]
    assert "app.py" in draft_res.data["diff_summary"]
    draft_id = draft_res.data["draft_id"]
    bound_sha = draft_res.data["commit_sha"]

    # 审批后追加一个新 commit，验证提交时因 SHA 不一致而被拦截。
    (clone_dir / "app.py").write_text("VALUE = 3\n", encoding="utf-8")
    subprocess.run([git_bin, "add", "app.py"], cwd=clone_dir, check=True)
    subprocess.run([git_bin, "commit", "-m", "sneaky change"], cwd=clone_dir, check=True, capture_output=True)
    drift_res = on_svc.submit_pr(draft_id, expected_commit_sha=bound_sha)
    assert drift_res.ok is False and drift_res.error_code == ToolErrorCode.CONFIG_CONFLICT

    # 5. BYOK 后端禁止调用隔离修复与本地测试。
    from module.angela.models import BackendKind

    byok_svc = DiagnosticsService(
        host=host,
        settings_provider=lambda: AngelaSettings(
            backend_kind=BackendKind.BYOK_OPENAI,
            allow_auto_fix=True,
            allow_auto_test=True,
            source_repo_path=str(user_repo),
        ),
        data_dir=tmp_path / "angela_data",
        frozen_override=False,
        elevated_override=False,
    )
    assert byok_svc.create_fix_clone(branch_slug="byok-test").error_code == ToolErrorCode.UNSUPPORTED_ENVIRONMENT
    assert byok_svc.run_fix_checks(clone_dir=clone_dir).error_code == ToolErrorCode.UNSUPPORTED_ENVIRONMENT

    # 6. 即使 fetch URL 指向 fork，独立 pushurl 指向 upstream 也必须被 prepare_pr 拦截。
    subprocess.run(
        [git_bin, "remote", "set-url", "--push", "origin", "https://github.com/KIYI671/AhabAssistantLimbusCompany.git"],
        cwd=clone_dir,
        check=True,
    )
    pushurl_blocked = on_svc.prepare_pr(clone_dir=clone_dir, title="fix", body="detail")
    assert pushurl_blocked.ok is False and pushurl_blocked.error_code == ToolErrorCode.FIELD_FORBIDDEN
