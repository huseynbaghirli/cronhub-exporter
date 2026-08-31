"""Small filesystem helpers shared by the CLIs."""

from __future__ import annotations

import os
import tempfile
from pathlib import Path


def atomic_write_text(path: Path, text: str, mode: int = 0o644) -> None:
    """Writes via a temp file in the same directory + rename.

    A scrape can land in the middle of a job writing its `.prom` file, and a
    half-written exposition makes Prometheus drop the entire scrape. Rename
    is atomic within a filesystem, so a reader sees either the old file or
    the new one.
    """
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise


def remove_quietly(path: Path) -> bool:
    try:
        Path(path).unlink()
        return True
    except OSError:
        return False
