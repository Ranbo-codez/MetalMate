"""Small files that survive crashes, full disks and damage.

Writing: a file is replaced in one step, so it's always either the old version or the complete new
one. Reading JSON: a damaged file is put aside (never silently overwritten) and the last good copy
is used instead."""
from __future__ import annotations

import contextlib
import json
import os
import tempfile
import time
from pathlib import Path

try:
    import fcntl
except ImportError:  # not a Unix
    fcntl = None


def only_copy(folder: Path):
    """Claim a data folder for this process, so two copies of MetalMate never write to the same games and
    settings. Returns something to keep for as long as the app runs, or the number of the process that has
    the folder already (0 if it can't be told)."""
    try:
        f = open(folder / "in-use", "a+")
    except OSError:
        return True  # the folder can't be written to anyway
    if fcntl is None:
        return f
    try:
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        f.seek(0)
        text = f.read(20).strip()
        f.close()
        return int(text) if text.isdigit() else 0
    except OSError:  # a disk that can't lock files
        return f
    f.truncate(0)
    f.write(str(os.getpid()))
    f.flush()
    return f


def write_atomic(path: Path, data: bytes | str, mode: int = 0o600) -> None:
    """Replace `path` with `data` in one step."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data.encode("utf-8") if isinstance(data, str) else data)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


def backup_path(path: Path) -> Path:
    return path.with_name(path.stem + ".backup" + path.suffix)


def set_aside(path: Path) -> Path | None:
    """Move a damaged file out of the way, keeping it in case something can still be saved from it."""
    kept = path.with_name(f"{path.stem}.damaged-{time.strftime('%Y%m%d-%H%M%S')}{path.suffix}")
    try:
        os.replace(path, kept)
        return kept
    except OSError:
        return None


def _read(path: Path, kind: type):
    data = json.loads(path.read_text("utf-8"))
    if not isinstance(data, kind):
        raise ValueError(f"{path.name} doesn't hold a {kind.__name__}")
    return data


def load_json(path: Path, kind: type, note=None):
    """The contents of a JSON file, or None if there isn't one. If the file is damaged, its backup (made
    whenever it was read successfully) takes its place. `note(text)` is told what happened."""
    backup = backup_path(path)
    try:
        data = _read(path, kind)
    except FileNotFoundError:
        return None
    except OSError as exc:
        if note:
            note(f"can't read {path.name}: {exc}")
        return None
    except ValueError as exc:  # not JSON, not text, or not what belongs there
        kept = set_aside(path)
        try:
            data = _read(backup, kind)
            how = "used the last good copy"
        except (OSError, ValueError):
            data, how = None, "started afresh"
        if note:
            note(f"{path.name} was damaged ({exc}); {how}; the damaged file is kept as {kept.name if kept else '-'}")
        return data
    with contextlib.suppress(OSError):
        text = path.read_bytes()
        if not backup.exists() or backup.read_bytes() != text:
            write_atomic(backup, text)
    return data


def save_json(path: Path, data) -> None:
    write_atomic(path, json.dumps(data, indent=2))
