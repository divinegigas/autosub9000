"""Replace-in-place: put the subtitled video where the original was, under the
same name, so media-library metadata (.nfo, artwork, Kodi/Jellyfin entries)
keeps matching.

Safety:
  * the new file is fully written and verified before the original is touched;
  * the original goes to the Trash (or is deleted only if the user chose that);
  * if anything goes wrong, the original stays and the new file is kept as
    "<name>.subbed.<ext>".
"""

from __future__ import annotations

import os
import shutil
from pathlib import Path
from typing import Callable

from .errors import AutoSubError
from .media import probe
from .trash import move_to_trash

# source extension -> (container we write, extension we keep)
_KEEP = {".mkv": "mkv", ".mp4": "mp4", ".m4v": "mp4", ".mov": "mov"}


def replace_plan(src: Path) -> tuple[str, Path]:
    """Container to write and the final path. AVI and WebM can't carry normal
    soft subtitles, so they become .mkv (same name otherwise)."""
    src = Path(src)
    ext = src.suffix.lower()
    if ext in _KEEP:
        return _KEEP[ext], src
    return "mkv", src.with_suffix(".mkv")


def temp_path_for(final: Path) -> Path:
    return final.with_name(f".{final.stem}.autosub-new{final.suffix}")


def verify(original_info, new_path: Path, n_new_subs: int, burned: bool,
           log: Callable[[str], None] | None = None) -> None:
    """Make sure the new file is complete before the original is removed."""
    new = probe(new_path, log=log)
    problems = []
    tol = max(1.5, original_info.duration * 0.005)
    if original_info.duration and abs(new.duration - original_info.duration) > tol:
        problems.append(f"duration {new.duration:.1f}s vs original {original_info.duration:.1f}s")
    want_v = 1 if burned else len(original_info.video_streams)
    if len(new.video_streams) < want_v:
        problems.append(f"{len(new.video_streams)} video stream(s), expected {want_v}")
    if len(new.audio_streams) != len(original_info.audio_streams):
        problems.append(f"{len(new.audio_streams)} audio stream(s), expected {len(original_info.audio_streams)}")
    if len(new.subtitle_streams) < n_new_subs:
        problems.append(f"only {len(new.subtitle_streams)} subtitle stream(s)")
    if problems:
        raise AutoSubError("The new file didn't pass the safety check, so the original was kept.",
                           "Details are in the log.", "; ".join(problems))


def swap_in(src: Path, new_path: Path, final: Path, *, use_trash: bool = True,
            log: Callable[[str], None] | None = None) -> tuple[Path, str]:
    """Replace `src` by `new_path` at `final`. Returns (final path, what happened)."""
    src, new_path, final = Path(src), Path(new_path), Path(final)
    if final != src and final.exists():
        raise AutoSubError(f"“{final.name}” already exists next to the original.",
                           "The original was kept and the new file saved with a .subbed name.")
    st = src.stat()
    try:
        shutil.copystat(src, new_path)  # keep date + permissions → library doesn't see a "new" file
        try:
            os.chown(new_path, st.st_uid, st.st_gid)
        except (PermissionError, OSError):
            pass
    except OSError as e:
        if log:
            log(f"note: couldn't copy timestamps/permissions: {e}")
    if use_trash:
        where = move_to_trash(src)
        note = f"original moved to the Trash ({where.parent.parent})"
    else:
        note = "original deleted"
        if final != src:
            src.unlink()
    os.replace(new_path, final)  # atomic on the same filesystem
    return final, note
