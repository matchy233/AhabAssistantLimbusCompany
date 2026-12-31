"""生成翻译文件的脚本, 需要在项目根目录下运行。"""

import shutil
import subprocess
import sys
from pathlib import Path


def _find_tool(name: str) -> str:
    found = shutil.which(name)
    if found:
        return found
    suffix = ".exe" if sys.platform == "win32" else ""
    candidate = Path(sys.executable).with_name(f"{name}{suffix}")
    if candidate.exists():
        return str(candidate)
    raise FileNotFoundError(f"{name} not found")


def main() -> None:
    subprocess.run([_find_tool("pyside6-project"), "lupdate"], check=True)


if __name__ == "__main__":
    main()
