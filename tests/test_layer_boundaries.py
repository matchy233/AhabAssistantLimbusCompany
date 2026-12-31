"""Architecture boundary tests for headless vs UI layers."""

from __future__ import annotations

import ast
import os
import shutil
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
HEADLESS_DIRS = ("module", "tasks", "utils")
FORBIDDEN_ROOTS = frozenset({"PySide6", "qfluentwidgets", "qframelesswindow", "shiboken6", "app"})


def _iter_headless_python_files() -> list[Path]:
    files: list[Path] = []
    for dirname in HEADLESS_DIRS:
        root = REPO_ROOT / dirname
        if root.exists():
            files.extend(sorted(root.rglob("*.py")))
    return files


def _find_forbidden_imports(path: Path) -> list[tuple[int, str]]:
    source = path.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(path))
    violations: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                root = alias.name.split(".", 1)[0]
                if root in FORBIDDEN_ROOTS:
                    violations.append((node.lineno, alias.name))
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            root = node.module.split(".", 1)[0]
            if root in FORBIDDEN_ROOTS:
                violations.append((node.lineno, node.module))
    return violations


def test_headless_layers_do_not_import_qt_or_app() -> None:
    """module/, tasks/, and utils/ must never import PySide6, qfluentwidgets, or app."""
    all_violations: list[str] = []
    for path in _iter_headless_python_files():
        rel = path.relative_to(REPO_ROOT).as_posix()
        for lineno, target in _find_forbidden_imports(path):
            all_violations.append(f"{rel}:{lineno}: imports {target}")

    assert not all_violations, "Found forbidden Qt/app imports in headless layers:\n" + "\n".join(all_violations)


def test_headless_modules_import_without_qt_or_app_in_clean_subprocess(tmp_path: Path) -> None:
    """Importing every headless module at runtime must not pull in Qt or app."""
    shutil.copytree(REPO_ROOT / "assets" / "config", tmp_path / "assets" / "config")
    modules: list[str] = []
    for path in _iter_headless_python_files():
        rel = path.relative_to(REPO_ROOT).with_suffix("")
        parts = rel.parts[:-1] if rel.name == "__init__" else rel.parts
        if parts:
            modules.append(".".join(parts))

    probe = (
        "import importlib, json, sys\n"
        f"forbidden = {sorted(FORBIDDEN_ROOTS)!r}\n"
        f"modules = {modules!r}\n"
        "bad = []\n"
        "for mod in modules:\n"
        "    importlib.import_module(mod)\n"
        "    leaked = sorted(k for k in sys.modules if k.split('.', 1)[0] in forbidden)\n"
        "    if leaked:\n"
        "        bad.append(f'{mod}: {leaked[:5]}')\n"
        "        break\n"
        "print(json.dumps(bad))\n"
    )
    env = os.environ.copy()
    env["PYTHONPATH"] = str(REPO_ROOT)
    proc = subprocess.run(
        [sys.executable, "-c", probe], cwd=tmp_path, env=env, capture_output=True, text=True, check=False
    )
    assert proc.returncode == 0, f"Headless import probe failed:\n{proc.stdout}\n{proc.stderr}"
    assert proc.stdout.strip() == "[]", f"Runtime headless import leaked Qt/app: {proc.stdout}"


def test_app_tools_init_stays_empty() -> None:
    """app/tools/__init__.py must stay empty so helper imports do not cascade-load tool windows."""
    init_path = REPO_ROOT / "app" / "tools" / "__init__.py"
    tree = ast.parse(init_path.read_text(encoding="utf-8"), filename=str(init_path))
    stmts = [
        n
        for n in tree.body
        if not (isinstance(n, ast.Expr) and isinstance(n.value, ast.Constant) and isinstance(n.value.value, str))
    ]
    assert not stmts, "app/tools/__init__.py must not contain executable statements"


def test_app_init_does_not_import_module_config(tmp_path: Path) -> None:
    """Importing app must not trigger module.config initialization before main.py attaches logging."""
    env = os.environ.copy()
    env["PYTHONPATH"] = str(REPO_ROOT)
    probe = "import app, sys; assert 'module.config' not in sys.modules and 'module.config.config' not in sys.modules"
    proc = subprocess.run(
        [sys.executable, "-c", probe], cwd=tmp_path, env=env, capture_output=True, text=True, check=False
    )
    assert proc.returncode == 0, f"Importing app loaded module.config:\n{proc.stdout}\n{proc.stderr}"
