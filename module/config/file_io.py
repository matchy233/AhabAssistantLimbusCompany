import os
import stat
import threading
import time
from contextlib import suppress
from pathlib import Path

# Windows 上其他进程短暂打开目标文件时，os.replace 会抛出 PermissionError。
_REPLACE_RETRIES = 20
_REPLACE_RETRY_INTERVAL = 0.05


def atomic_write_text(path: str | os.PathLike[str], text: str, encoding: str = "utf-8") -> None:
    # 替换软链接指向的真实文件，不把软链接本身换成普通文件。
    target = Path(path).resolve()
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(f".{target.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        with open(tmp, "w", encoding=encoding) as file:
            file.write(text)
            file.flush()
            os.fsync(file.fileno())
        if os.name == "posix":
            # 新文件按 umask 创建，会把含 CDK 的 0600 配置放宽成 0644。
            with suppress(OSError):
                os.chmod(tmp, stat.S_IMODE(target.stat().st_mode))
        _replace_with_retry(tmp, target)
    finally:
        with suppress(OSError):
            tmp.unlink()


def _replace_with_retry(src: Path, dst: Path) -> None:
    for attempt in range(_REPLACE_RETRIES):
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            if attempt == _REPLACE_RETRIES - 1:
                raise
            time.sleep(_REPLACE_RETRY_INTERVAL)
