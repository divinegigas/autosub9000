"""Move files to the desktop Trash (freedesktop.org Trash spec, as used by
KDE Dolphin and GNOME Files), including the per-drive trash on other mounts."""

from __future__ import annotations

import os
import stat
import time
import urllib.parse
from pathlib import Path

from .errors import AutoSubError


def _home_trash() -> Path:
    base = os.environ.get("XDG_DATA_HOME") or str(Path.home() / ".local/share")
    return Path(base) / "Trash"


def _mount_point(path: Path) -> Path:
    path = path.resolve()
    dev = path.stat().st_dev
    while path.parent != path and path.parent.stat().st_dev == dev:
        path = path.parent
    return path


def _usable(d: Path) -> bool:
    try:
        (d / "files").mkdir(parents=True, exist_ok=True, mode=0o700)
        (d / "info").mkdir(parents=True, exist_ok=True, mode=0o700)
        return os.access(d / "files", os.W_OK) and os.access(d / "info", os.W_OK)
    except OSError:
        return False


def trash_dir_for(path: Path) -> tuple[Path, Path | None]:
    """Return (trash dir, topdir) for a file. topdir is None for the home trash
    (info files then store absolute paths)."""
    path = Path(path).resolve()
    home = _home_trash()
    home.mkdir(parents=True, exist_ok=True)
    if path.stat().st_dev == home.stat().st_dev:
        if _usable(home):
            return home, None
    top = _mount_point(path)
    uid = os.getuid()
    shared = top / ".Trash"
    try:
        st = shared.lstat()
        if stat.S_ISDIR(st.st_mode) and not stat.S_ISLNK(st.st_mode) and st.st_mode & stat.S_ISVTX:
            if _usable(shared / str(uid)):
                return shared / str(uid), top
    except OSError:
        pass
    own = top / f".Trash-{uid}"
    if _usable(own):
        return own, top
    raise AutoSubError("Couldn't find a Trash folder on this drive.",
                       f"AutoSub9000 can't create {own}. Turn off “Move originals to the Trash” "
                       "to delete originals instead, or check the drive's permissions.")


def move_to_trash(path: Path) -> Path:
    """Move `path` to the Trash. Returns where it went. Raises AutoSubError."""
    path = Path(path).absolute()
    trash, top = trash_dir_for(path)
    name = path.name
    stem, suffix = path.stem, path.suffix
    n = 1
    while True:
        info = trash / "info" / f"{name}.trashinfo"
        try:  # O_EXCL reserves the name atomically
            fd = os.open(info, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            break
        except FileExistsError:
            n += 1
            name = f"{stem}.{n}{suffix}"
    rel = str(path.resolve().relative_to(top)) if top else str(path.resolve())
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write("[Trash Info]\n"
                f"Path={urllib.parse.quote(rel)}\n"
                f"DeletionDate={time.strftime('%Y-%m-%dT%H:%M:%S')}\n")
    dest = trash / "files" / name
    try:
        os.rename(path, dest)
    except OSError as e:
        info.unlink(missing_ok=True)
        raise AutoSubError("Couldn't move the original to the Trash.", str(e)) from e
    return dest
