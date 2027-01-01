"""Architecture boundary tests for headless vs UI layers."""

from __future__ import annotations

import ast
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
HEADLESS_DIRS = ("module", "tasks", "utils")
FORBIDDEN_ROOTS = frozenset({"PySide6", "qfluentwidgets", "app"})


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


def test_angela_module_does_not_import_tasks() -> None:
    """module/angela/ must stay decoupled from tasks/ orchestration layer."""
    angela_dir = REPO_ROOT / "module" / "angela"
    if not angela_dir.exists():
        return
    violations: list[str] = []
    for path in sorted(angela_dir.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        rel = path.relative_to(REPO_ROOT).as_posix()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name == "tasks" or alias.name.startswith("tasks."):
                        violations.append(f"{rel}:{node.lineno}: imports {alias.name}")
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                if node.module == "tasks" or node.module.startswith("tasks."):
                    violations.append(f"{rel}:{node.lineno}: imports {node.module}")
    assert not violations, "Found forbidden tasks imports in module/angela:\n" + "\n".join(violations)
