# 脱敏报 Bug 与源码隔离修复 / PR 规范

## 打包态 (`packaged_only`)：一键报 Bug

1. 收集最近脱敏日志、配置白名单摘要、结构化 `RunEvent` 与当前环境版本。
2. 调用 `aalc_prepare_bug_report` 导出本地脱敏诊断包（`.zip`，截图已自动遮挡常见 UID 区域，不自动上传图片）并生成匹配 `.github/ISSUE_TEMPLATE/bug-report.yml` 字段的草稿。
3. 将草稿展示给用户审阅和编辑；只有当 `enable_one_click_bug_report` 开关开启且用户点击确认后，才打开预填 Issue 链接或执行提交。

## 源码态 (`source_repo`)：隔离修复与一键 PR

1. 仅在用户开启 `allow_auto_fix` 且运行环境为非提权状态时允许修改源码；始终在独立的临时 `git clone --local --no-hardlinks` 副本中新建 `angela/fix-*` 分支，**严禁改动用户当前工作树**。
2. 若用户同时开启 `allow_auto_test`，在隔离副本内执行有界超时的 `scripts/check_ruff.py` 与 `pytest`。
3. 调用 `aalc_prepare_pr` 生成绑定精确 commit SHA、diff 统计、测试结果与目标分支的 PR 草稿；只有在 `enable_one_click_pr` 开关开启且用户显式确认后，才允许推送到指定 fork 并创建 PR。
