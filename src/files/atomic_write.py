"""Atomic file swaps: a reader sees the old file or the new one, never half of either.

The one place this repo calls ``os.replace``. Each write goes to a
unique ``mkstemp`` sibling of the target (two writers of one file never share a
temp), then ``os.replace`` swaps it in. When the write or the swap raises, the
temp is unlinked and the error re-raised, so the old content stays intact, no
orphan is left beside it, and each caller keeps its own failure policy. The
parent folder must already exist. :func:`rotate_if_over` uses the same swap to
keep one old copy of a file that has outgrown its limit, and :func:`keep_tail`
to cut that copy down to the limit.
"""

from __future__ import annotations

import contextlib
import os
import tempfile
from pathlib import Path

from src.safe_files.safe_paths import path_inside


def atomic_write_text(path: Path, text: str) -> None:
    """Replace ``path`` with ``text`` as UTF-8."""
    _swap_in(path, text.replace("\n", os.linesep).encode("utf-8"))


def _swap_in(path: Path, data: bytes) -> None:
    fd, temporary = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
        os.replace(temporary, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(temporary)
        raise


def rotate_if_over(path: Path, max_bytes: int) -> bool:
    """Move ``path`` to ``<name>.1`` (replacing it) when it is larger than ``max_bytes``.

    Returns whether it moved; a missing file does not. Raises ``OSError`` when the
    swap is refused, e.g. on Windows while another process holds the file open, and
    ``PathRefused`` when either name is a link leading out of the folder.
    """
    source = path_inside(path.parent, path.name)
    if not source.is_file() or source.stat().st_size <= max_bytes:
        return False
    os.replace(source, path_inside(path.parent, f"{path.name}.1"))
    return True


def keep_tail(path: Path, max_bytes: int) -> bool:
    """Cut ``path`` down to its newest whole lines within ``max_bytes``.

    A single line longer than the limit is cut mid-line. Returns whether it was
    cut; a missing file is not. Raises as :func:`rotate_if_over` does.
    """
    target = path_inside(path.parent, path.name)
    if not target.is_file() or target.stat().st_size <= max_bytes:
        return False
    with target.open("rb") as handle:
        # One byte more than the limit, to see whether the tail starts a line.
        handle.seek(-(max_bytes + 1), os.SEEK_END)
        window = handle.read()
    _swap_in(target, window.partition(b"\n")[2] or window[-max_bytes:])
    return True


__all__ = ["atomic_write_text", "keep_tail", "rotate_if_over"]
