"""Offline text translation for subtitles into languages other than English.

Whisper can only translate speech into English. For any other target language
AutoSub9000 goes speech → English (Whisper) → target language (this module).

The text model is an Argos Translate language pack: a small OpenNMT/Marian
model (about 100 MB per language) in CTranslate2 format plus a SentencePiece
tokenizer. Packs are downloaded once, on request, and then run fully offline
on the CPU. Only the "en → X" packs are used, because Whisper already does the
hard part (speech in any language → English).

Why Argos packs:
  * small and fast on a CPU (a 20-minute episode translates in seconds);
  * the runtime (ctranslate2 + sentencepiece) ships as plain Python wheels, so
    it fits inside the AppImage without PyTorch;
  * a pack per language, so people only download what they use.

Network: download() is only called when the user asks for a pack (GUI button,
CLI --download-translation, or the prompt before a job). Nothing else here goes
online.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import socket
import stat
import tempfile
import urllib.error
import urllib.request
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from .. import config
from .errors import AutoSubError, Cancelled
from .languages import name_of

PACK_HOST = "argos-net.com"


@dataclass(frozen=True)
class TranslationPack:
    code: str        # our language code (used for track tags and .srt names)
    argos_code: str  # the code the pack itself uses
    version: str
    sha256: str | None = None  # pinned checksum, when known (see packaging/pin-translation-packs.py)

    @property
    def name(self) -> str:
        return name_of(self.code)

    @property
    def filename(self) -> str:
        return f"translate-en_{self.argos_code}-{self.version.replace('.', '_')}.argosmodel"

    @property
    def url(self) -> str:
        return f"https://{PACK_HOST}/v1/{self.filename}"

    @property
    def folder(self) -> str:
        return f"en_{self.argos_code}"


# English → X packs from the official Argos Translate package index
# (github.com/argosopentech/argospm-index). The index publishes no checksums,
# so packs that aren't pinned yet are checked by structure on download and
# their SHA-256 is recorded on first install.
CATALOGUE: list[TranslationPack] = [
    TranslationPack("sq", "sq", "1.9"),
    TranslationPack("ar", "ar", "1.0"),
    TranslationPack("az", "az", "1.5"),
    TranslationPack("eu", "eu", "1.9"),
    TranslationPack("bn", "bn", "1.9"),
    TranslationPack("bg", "bg", "1.9"),
    TranslationPack("ca", "ca", "1.9"),
    TranslationPack("zh", "zh", "1.9"),
    TranslationPack("zh-Hant", "zt", "1.9"),
    TranslationPack("cs", "cs", "1.9.6"),
    TranslationPack("da", "da", "1.9"),
    TranslationPack("nl", "nl", "1.8"),
    TranslationPack("eo", "eo", "1.5"),
    TranslationPack("et", "et", "1.9"),
    TranslationPack("fi", "fi", "1.9"),
    TranslationPack("fr", "fr", "1.9"),
    TranslationPack("gl", "gl", "1.9"),
    TranslationPack("de", "de", "1.3"),
    TranslationPack("el", "el", "1.9"),
    TranslationPack("he", "he", "1.5"),
    TranslationPack("hi", "hi", "1.1"),
    TranslationPack("hu", "hu", "1.9"),
    TranslationPack("id", "id", "1.9"),
    TranslationPack("ga", "ga", "1.1"),
    TranslationPack("it", "it", "1.0"),
    TranslationPack("ja", "ja", "1.1"),
    TranslationPack("ko", "ko", "1.1"),
    TranslationPack("ky", "ky", "1.4"),
    TranslationPack("lv", "lv", "1.9"),
    TranslationPack("lt", "lt", "1.9"),
    TranslationPack("ms", "ms", "1.9"),
    TranslationPack("no", "nb", "1.9"),
    TranslationPack("fa", "fa", "1.5"),
    TranslationPack("pl", "pl", "1.9"),
    TranslationPack("pt", "pt", "1.9"),
    TranslationPack("pt-BR", "pb", "1.9"),
    TranslationPack("ro", "ro", "1.9"),
    TranslationPack("ru", "ru", "1.9"),
    TranslationPack("sk", "sk", "1.9"),
    TranslationPack("sl", "sl", "1.9"),
    TranslationPack("es", "es", "1.0"),
    TranslationPack("sw", "sw", "1.11"),
    TranslationPack("sv", "sv", "1.5"),
    TranslationPack("tl", "tl", "1.9"),
    TranslationPack("th", "th", "1.9"),
    TranslationPack("tr", "tr", "1.5"),
    TranslationPack("uk", "uk", "1.4"),
    TranslationPack("ur", "ur", "1.9"),
    TranslationPack("vi", "vi", "1.9"),
]

BY_CODE = {p.code: p for p in CATALOGUE}
ESTIMATED_MB = 120  # packs are roughly 60–150 MB; used for the disk-space check


def target_choices() -> list[tuple[str, str]]:
    """(code, name) for every language subtitles can be made in, sorted by name.
    English is always available (Whisper translates to it directly)."""
    out = [("en", "English")] + [(p.code, p.name) for p in CATALOGUE]
    return sorted(out, key=lambda x: x[1])


def is_target(code: str) -> bool:
    return code == "en" or code in BY_CODE


def get(code: str) -> TranslationPack:
    if code not in BY_CODE:
        raise AutoSubError(f"There's no offline translation into “{name_of(code)}”.",
                           "Run with --list-translations to see the languages that are available.")
    return BY_CODE[code]


def packs_dir() -> Path:
    override = os.environ.get("AUTOSUB_TRANSLATION_DIR")
    return Path(override) if override else config.data_dir() / "translation"


def pack_path(code: str) -> Path:
    return packs_dir() / get(code).folder


def is_installed(code: str) -> bool:
    try:
        p = pack_path(code)
    except AutoSubError:
        return False
    return (p / "metadata.json").is_file() and (p / "model" / "model.bin").is_file()


def installed() -> list[str]:
    return [p.code for p in CATALOGUE if is_installed(p.code)]


def runtime_available() -> bool:
    """True when the translation engine (ctranslate2 + sentencepiece) can be loaded."""
    try:
        import ctranslate2  # noqa: F401
        import sentencepiece  # noqa: F401
    except Exception:  # noqa: BLE001 – any import problem means "not available"
        return False
    return True


def delete(code: str) -> None:
    shutil.rmtree(pack_path(code), ignore_errors=True)
    part = packs_dir() / (get(code).filename + ".part")
    part.unlink(missing_ok=True)


def size_on_disk(code: str) -> int:
    p = pack_path(code)
    return sum(f.stat().st_size for f in p.rglob("*") if f.is_file()) if p.is_dir() else 0


# ---------------------------------------------------------------- install

ProgressCb = Callable[[int, int, str], None]  # (done, total, phase) phase: download|verify|unpack


def _sha256(path: Path, progress: Callable[[float], None] | None = None,
            cancel: Callable[[], bool] | None = None) -> str:
    h = hashlib.sha256()
    total = max(1, path.stat().st_size)
    done = 0
    with open(path, "rb") as f:
        while chunk := f.read(4 << 20):
            if cancel and cancel():
                raise Cancelled()
            h.update(chunk)
            done += len(chunk)
            if progress:
                progress(done / total)
    return h.hexdigest()


def _install_archive(pack: TranslationPack, archive: Path, digest: str) -> Path:
    """Check an .argosmodel archive and unpack the parts we need.

    The archive must be a zip with one top folder holding metadata.json
    (English → this language), model/ (CTranslate2) and sentencepiece.model.
    Nothing outside that folder, no absolute paths, no '..', no links."""
    try:
        z = zipfile.ZipFile(archive)
    except zipfile.BadZipFile as e:
        raise AutoSubError("That file isn't a translation pack.",
                           "Expected an Argos Translate .argosmodel file.", str(e)) from e
    with z:
        names = [i for i in z.infolist() if not i.is_dir()]
        tops = {i.filename.split("/", 1)[0] for i in names}
        if len(tops) != 1:
            raise AutoSubError("That file isn't a translation pack.", "Unexpected archive layout.")
        top = tops.pop() + "/"
        wanted = []
        for i in names:
            rel = i.filename[len(top):]
            parts = rel.split("/")
            if (not i.filename.startswith(top) or rel.startswith("/") or ".." in parts
                    or stat.S_ISLNK(i.external_attr >> 16)):
                raise AutoSubError("That translation pack looks unsafe and was not installed.",
                                   "It contains files outside its own folder.", i.filename)
            if rel == "metadata.json" or rel == "sentencepiece.model" or rel.startswith("model/") \
                    or rel in ("README.md", "LICENSE", "LICENSE.md"):
                wanted.append((i, rel))
        rels = {r for _, r in wanted}
        if "metadata.json" not in rels or "model/model.bin" not in rels:
            raise AutoSubError("That file isn't a translation pack.", "metadata.json or model/model.bin is missing.")
        if "sentencepiece.model" not in rels:
            raise AutoSubError("This translation pack uses a tokenizer AutoSub9000 doesn't support.",
                               "Only packs with a SentencePiece tokenizer can be used.")
        meta = json.loads(z.read(top + "metadata.json").decode("utf-8", "replace"))
        if meta.get("from_code") != "en" or meta.get("to_code") != pack.argos_code:
            raise AutoSubError(f"That pack isn't English → {pack.name}.",
                               f"It translates {meta.get('from_code')} → {meta.get('to_code')}.")

        root = packs_dir()
        root.mkdir(parents=True, exist_ok=True)
        tmp = Path(tempfile.mkdtemp(prefix=".unpack-", dir=root))
        try:
            for info, rel in wanted:
                dest = tmp / rel
                dest.parent.mkdir(parents=True, exist_ok=True)
                with z.open(info) as src, open(dest, "wb") as out:
                    shutil.copyfileobj(src, out, 1 << 20)
            (tmp / ".source").write_text(json.dumps({"file": pack.filename, "sha256": digest}, indent=2),
                                         encoding="utf-8")
            final = root / pack.folder
            if final.exists():
                shutil.rmtree(final)
            tmp.replace(final)
        except BaseException:
            shutil.rmtree(tmp, ignore_errors=True)
            raise
    return final


def download(code: str, progress: ProgressCb | None = None,
             cancel: Callable[[], bool] | None = None, timeout: float = 30) -> Path:
    """Download and install one English → X pack (resumable)."""
    pack = get(code)
    root = packs_dir()
    root.mkdir(parents=True, exist_ok=True)
    part = root / (pack.filename + ".part")
    have = part.stat().st_size if part.exists() else 0

    free = shutil.disk_usage(root).free
    if free < 3 * ESTIMATED_MB * 1024 * 1024:
        raise AutoSubError("Not enough disk space for this translation pack.",
                           f"It needs a few hundred MB free in {root}.")

    req = urllib.request.Request(pack.url, headers={"User-Agent": "AutoSub9000"})
    if have:
        req.add_header("Range", f"bytes={have}-")
    resp = None
    try:
        resp = urllib.request.urlopen(req, timeout=timeout)
    except urllib.error.HTTPError as e:
        if e.code != 416:  # 416 = already complete
            raise AutoSubError("The translation pack download failed.", f"Server answered HTTP {e.code}.") from e
    except (urllib.error.URLError, socket.timeout, OSError) as e:
        raise AutoSubError("Can't reach the translation pack server.",
                           "Check your internet connection and try again.", str(e)) from e

    if resp is not None:
        with resp:
            if have and resp.status != 206:
                have = 0
            length = int(resp.headers.get("Content-Length") or 0)
            total = have + length if length else ESTIMATED_MB * 1024 * 1024
            done = have
            try:
                with open(part, "ab" if have else "wb") as f:
                    while True:
                        if cancel and cancel():
                            raise Cancelled()
                        chunk = resp.read(1 << 20)
                        if not chunk:
                            break
                        f.write(chunk)
                        done += len(chunk)
                        if progress:
                            progress(done, total, "download")
            except (socket.timeout, OSError) as e:
                raise AutoSubError("The download was interrupted.",
                                   "Try again – it will resume where it stopped.", str(e)) from e
            if length and done < total:
                raise AutoSubError("The download was interrupted.",
                                   "Try again – it will resume where it stopped.")

    size = part.stat().st_size
    digest = _sha256(part, (lambda f: progress(int(f * size), size, "verify")) if progress else None, cancel)
    if pack.sha256 and digest != pack.sha256:
        part.unlink(missing_ok=True)
        raise AutoSubError("The downloaded translation pack is corrupted (checksum mismatch).",
                           "It has been deleted. Please download it again.",
                           f"expected {pack.sha256}, got {digest}")
    if progress:
        progress(0, 1, "unpack")
    try:
        dest = _install_archive(pack, part, digest)
    except AutoSubError:
        part.unlink(missing_ok=True)
        raise
    part.unlink(missing_ok=True)
    if progress:
        progress(1, 1, "unpack")
    return dest


def import_file(code: str, src: Path, progress: Callable[[float], None] | None = None) -> Path:
    """Install a .argosmodel file the user already has (offline install)."""
    pack = get(code)
    src = Path(src)
    digest = _sha256(src, progress)
    if pack.sha256 and digest != pack.sha256:
        raise AutoSubError(f"That file isn't the official English → {pack.name} pack.",
                           f"Expected {pack.filename} with a matching checksum.")
    return _install_archive(pack, src, digest)


# ---------------------------------------------------------------- translate

class TextTranslator:
    """Translates English subtitle lines into one target language, offline."""

    def __init__(self, code: str, threads: int = 0):
        if not is_installed(code):
            pack = get(code)
            raise AutoSubError(f"The English → {pack.name} translation pack isn't installed.",
                               "Download it in the Model Manager (or with --download-translation "
                               f"{code}). It's needed once; after that it works offline.")
        try:
            import ctranslate2
            import sentencepiece
        except Exception as e:  # noqa: BLE001
            raise AutoSubError("This copy of AutoSub9000 can't translate into other languages.",
                               "The translation engine (ctranslate2) is missing from this build.",
                               str(e)) from e
        d = pack_path(code)
        self.code = code
        self.meta = json.loads((d / "metadata.json").read_text(encoding="utf-8"))
        self.sp = sentencepiece.SentencePieceProcessor(model_file=str(d / "sentencepiece.model"))
        from .transcribe import default_threads
        self.tr = ctranslate2.Translator(str(d / "model"), device="cpu", compute_type="auto",
                                         inter_threads=1, intra_threads=threads or default_threads())
        prefix = self.meta.get("target_prefix") or ""
        self.target_prefix = [prefix] if prefix else None

    def translate(self, lines: list[str], *, progress: Callable[[float], None] | None = None,
                  cancel: Callable[[], bool] | None = None, batch: int = 16,
                  beam_size: int = 4) -> list[str]:
        out: list[str] = []
        for start in range(0, len(lines), batch):
            if cancel and cancel():
                raise Cancelled()
            chunk = [" ".join(t.split()) for t in lines[start:start + batch]]
            idx = [i for i, t in enumerate(chunk) if t]
            results = [""] * len(chunk)
            if idx:
                tokens = [self.sp.encode(chunk[i], out_type=str) for i in idx]
                res = self.tr.translate_batch(
                    tokens, target_prefix=[self.target_prefix] * len(tokens) if self.target_prefix else None,
                    beam_size=beam_size, num_hypotheses=1, replace_unknowns=True,
                    length_penalty=0.2, max_decoding_length=256)
                for i, r in zip(idx, res):
                    toks = r.hypotheses[0]
                    if self.target_prefix:
                        toks = toks[len(self.target_prefix):]
                    results[i] = self.sp.decode(toks).strip()
            out.extend(results)
            if progress:
                progress(min(1.0, (start + len(chunk)) / max(1, len(lines))))
        return out
