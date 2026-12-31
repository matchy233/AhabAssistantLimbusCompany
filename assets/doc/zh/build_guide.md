# 构建指南

## 配置 Python 环境

项目依赖 Python 3.13（版本固定在 `.python-version`，库依赖见 [requirements.txt](../../../requirements.txt)），打包压缩还需要 `7z` 在 `PATH` 中可用。

使用 `uv`（推荐，与 CI 一致）：

```bash
uv sync --frozen
```

或使用 `pip`：

```bash
python -m pip install --upgrade pip
pip install -r requirements.txt
pip install pyinstaller
```

## 构建发布包

在仓库根目录运行构建脚本（会依次通过 PyInstaller 构建 `main.spec` 与 `updater.spec`、复制 `assets`/`README.md`/`LICENSE`、编译 `i18n/*.qm`、注入 `version.txt` 并生成 `dist/AALC_<version>.7z`）：

```bash
uv run --frozen python scripts/build.py --version dev
```
