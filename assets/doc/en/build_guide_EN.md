# Build Guide

## Configuring the Python Environment

This project requires Python 3.13 (pinned in `.python-version`; see [requirements.txt](../../../requirements.txt) for dependencies) and `7z` on `PATH` for archive packaging.

Using `uv` (recommended, matches CI):

```bash
uv sync --frozen
```

Or using `pip`:

```bash
python -m pip install --upgrade pip
pip install -r requirements.txt
pip install pyinstaller
```

## Building a Release Package

Run the build script from the repository root. It builds both `main.spec` and `updater.spec` via PyInstaller, copies `assets`, `README.md`, and `LICENSE`, compiles `i18n/*.qm`, writes `version.txt`, and archives `dist/AALC_<version>.7z`:

```bash
uv run --frozen python scripts/build.py --version dev
```
