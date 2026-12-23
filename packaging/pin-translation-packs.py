#!/usr/bin/env python3
"""Maintainer tool: download every translation pack in the catalogue and print
its SHA-256, ready to paste into autosub/core/textmt.py (the sha256= field).

Pinned packs are verified on every download; unpinned ones are checked by
structure and their hash is recorded on first install.

    python3 packaging/pin-translation-packs.py            # all packs
    python3 packaging/pin-translation-packs.py es fr ja   # some packs
"""

import hashlib
import os
import sys
import tempfile
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from autosub.core import textmt  # noqa: E402


def main(codes: list[str]) -> int:
    packs = [textmt.get(c) for c in codes] if codes else textmt.CATALOGUE
    with tempfile.TemporaryDirectory() as tmp:
        os.environ["AUTOSUB_TRANSLATION_DIR"] = str(Path(tmp) / "packs")
        for p in packs:
            dest = Path(tmp) / p.filename
            req = urllib.request.Request(p.url, headers={"User-Agent": "AutoSub9000-maintainer"})
            with urllib.request.urlopen(req, timeout=60) as r, open(dest, "wb") as f:
                while chunk := r.read(1 << 20):
                    f.write(chunk)
            digest = hashlib.sha256(dest.read_bytes()).hexdigest()
            textmt._install_archive(p, dest, digest)  # same checks as the app (layout, direction)
            print(f'    TranslationPack("{p.code}", "{p.argos_code}", "{p.version}", sha256="{digest}"),'
                  f"  # {dest.stat().st_size / 1e6:.0f} MB")
            dest.unlink()
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
