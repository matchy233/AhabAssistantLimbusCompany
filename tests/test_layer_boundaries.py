from __future__ import annotations

import ast
from pathlib import Path

CONFIG_DIR = Path(__file__).resolve().parents[1] / "module" / "config"
FORBIDDEN = {"PySide6", "qfluentwidgets", "app"}


def test_module_config_does_not_import_qt_or_app() -> None:
    violations: list[str] = []
    for py_file in sorted(CONFIG_DIR.glob("*.py")):
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
                names = [node.module]
            else:
                continue
            violations += [f"{py_file.name}:{node.lineno}: {name}" for name in names if name.split(".")[0] in FORBIDDEN]

    assert violations == []
