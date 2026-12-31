"""编译翻译文件的脚本, 需要在项目根目录下运行。"""

import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path


def _find_lrelease() -> str:
    found = shutil.which("pyside6-lrelease")
    if found:
        return found
    suffix = ".exe" if sys.platform == "win32" else ""
    candidate = Path(sys.executable).with_name(f"pyside6-lrelease{suffix}")
    if candidate.exists():
        return str(candidate)
    raise FileNotFoundError("pyside6-lrelease not found")


def compile_translations(
    i18n_dir: Path | str = Path("i18n"),
    output_dir: Path | str | None = None,
) -> list[Path]:
    source_dir = Path(i18n_dir)
    if not source_dir.is_dir():
        raise FileNotFoundError(f"Translation directory does not exist: {source_dir}")
    ts_files = sorted(p for p in source_dir.iterdir() if p.is_file() and p.suffix == ".ts")
    if not ts_files:
        raise ValueError(f"No .ts files found in {source_dir}")

    target_dir = Path(output_dir) if output_dir is not None else source_dir
    target_dir.mkdir(parents=True, exist_ok=True)
    lrelease = _find_lrelease()

    with tempfile.TemporaryDirectory(prefix=".lrelease-", dir=target_dir) as tmp_dir:
        tmp_root = Path(tmp_dir)
        staged: list[tuple[Path, Path]] = []
        for idx, ts_path in enumerate(ts_files):
            staged_ts = tmp_root / f"in_{idx}.ts"
            staged_qm = tmp_root / f"out_{idx}.qm"
            shutil.copy2(ts_path, staged_ts)
            proc = subprocess.run(
                [lrelease, str(staged_ts), "-qm", str(staged_qm)],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=False,
            )
            if proc.returncode != 0 or not staged_qm.is_file() or staged_qm.stat().st_size == 0:
                detail = (proc.stderr or proc.stdout).strip()
                raise RuntimeError(f"pyside6-lrelease failed for {ts_path}: {detail}")
            staged.append((staged_qm, target_dir / ts_path.with_suffix(".qm").name))

        generated: list[Path] = []
        for staged_qm, target_qm in staged:
            os.replace(staged_qm, target_qm)
            generated.append(target_qm)
        return generated


if __name__ == "__main__":
    for qm_path in compile_translations():
        print(f"Generated: {qm_path}")
