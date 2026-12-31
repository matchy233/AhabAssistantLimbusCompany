# AhabAssistantLimbusCompany Agent 指南

## 必读文档（做方案或修改代码前先读）

1. `docs/dev/architecture.md` — 分层边界、跨层回调、启动顺序、翻译与打包边界。
2. `docs/dev/testing.md` — 测试保留门槛、真实依赖优先、本地检查命令与白名单约束。
3. `assets/doc/zh/ui_components.md` — UI 组件、主题 token 与样式规范。
4. 主 checkout 本地 `brain/index.md` 与 `brain/design/2026-12-03-architecture-roadmap-and-store-extraction.md` — 最终目标架构与重构路线（仅存在主 checkout，worktree 中可能不存在）。

## 目录与架构约束

- **`module/`、`tasks/` 与 `utils/` 零 Qt / 零 `app` 依赖**：不得导入 `app`、`PySide6`、`qfluentwidgets`、`qframelesswindow` 或 `shiboken6`（由 `tests/test_layer_boundaries.py` 静态与子进程校验）。
- **禁止往 `module/` 根目录继续新增散文件**：新代码归入现有子包（`module/automation/`、`module/config/`、`module/decorator/`、`module/game_and_screen/`、`module/logger/`、`module/my_error/`、`module/ocr/`、`module/resource_sync/`、`module/update/`），或按目标架构路线图逐步迁移到规划子包。
- **游戏静态数据与游戏内译名**：规划方案见主 checkout `brain/notes/theme-pack-name-sources.md`（目标是将静态数据归入 `assets/game_data/` 并使用 `LocalizedName(en, zh)` 而不放进 Qt `.ts`；当前分支主题卡包目录位于 `app/theme_pack_setting_interface.py` 与 `tests/test_theme_pack_catalog.py`）。
- **上游 PR 约束**：不往 PR 新增 `docs/dev/` 规范文档（见主 checkout `brain/notes/no-dev-docs-in-prs.md`）；上游测试门槛见 `brain/notes/upstream-test-policy.md`；提上游 PR 前 drop 掉 `develop` 上引入 `AGENTS.md` / `CLAUDE.md` 的提交（如 `git rebase --onto main develop`）。

## 本地检查

```bash
uv run --frozen python scripts/check_ruff.py
uv run --frozen pytest -ra
```
