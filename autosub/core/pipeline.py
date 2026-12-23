"""The subtitle pipeline: probe → extract audio → transcribe → translate →
(review) → embed. Shared by the GUI and CLI; reports through a Reporter."""

from __future__ import annotations

import os
import shutil
import tempfile
import time
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Callable

from .. import config
from . import models, textmt
from .errors import AutoSubError
from .languages import name_of
from .media import MediaInfo, extract_audio, probe
from .mux import EmbedTrack, bundled_fonts_dir, embed, output_path_for, save_sidecar_srts
from .process import CancelToken
from .replace import replace_plan, swap_in, temp_path_for, verify
from .errors import Cancelled
from .subtitles import Segment, SubtitleTrack, clean, collapse_loops, find_loops, format_ts, write_srt
from .transcribe import WhisperOptions, detect_language, run_whisper

STAGES = {
    "extract": "Extracting audio",
    "detect": "Detecting language",
    "transcribe": "Transcribing",
    "translate": "Translating",
    "textmt": "Translating text",
    "repair": "Fixing repeated lines",
    "review": "Reviewing",
    "embed": "Embedding",
    "done": "Done",
}


@dataclass
class JobOptions:
    input: Path
    source_language: str = "auto"   # "From": spoken language, or "auto"
    # "To": language of the translated subtitles. "" = no translation (original
    # language only), "en" = Whisper's own translation, anything else = Whisper
    # to English, then an offline text translation pack (core/textmt.py).
    target_language: str = ""
    translate: bool = False  # old switch = target_language "en"; kept for compatibility
    keep_original: bool = True
    transcribe_model: str = models.DEFAULT_TRANSCRIBE
    translate_model: str = models.DEFAULT_TRANSLATE
    output_format: str = "mkv"
    output_dir: Path | None = None
    output_path: Path | None = None
    save_srt: bool = False
    burn_in: bool = False
    device: str = "auto"
    audio_track: int = 0
    srt_only: bool = False  # skip embedding (CLI --srt-only)
    replace_original: bool = False  # put the result where the original was, same name
    trash_original: bool = True     # ...and move the original to the Trash (else delete)

    @property
    def target(self) -> str:
        return self.target_language or ("en" if self.translate else "")


@dataclass
class JobResult:
    input: Path
    output: Path | None
    srt_files: list[Path]
    tracks: list[SubtitleTrack]
    device: str
    elapsed: float
    warnings: list[str] = field(default_factory=list)


class Reporter:
    """Override what you need. Called from the worker thread."""

    def stage(self, key: str, label: str) -> None: ...
    def progress(self, stage_fraction: float, overall: float) -> None: ...
    def segment(self, track_label: str, seg: Segment) -> None: ...
    def log(self, line: str) -> None: ...
    def device(self, device: str) -> None: ...
    def warning(self, message: str) -> None: ...


ReviewFn = Callable[[MediaInfo, list[SubtitleTrack]], "list[SubtitleTrack] | None"]


def translation_model_check(name: str) -> str | None:
    """Return a warning if this model is a poor choice for translation."""
    info = models.BY_NAME.get(name)
    if info and not info.can_translate:
        return (f"{name} does not translate reliably – it often just transcribes in the "
                "original language. Use large-v3 or medium for translation.")
    return None


def resolve_translate_model(requested: str) -> tuple[str, str | None]:
    """Pick the model actually used for translation and an optional warning."""
    warn = translation_model_check(requested)
    if not warn:
        return requested, None
    alt = models.best_translate_model()
    if alt:
        return alt, f"{warn} Using {alt} for translation instead."
    return requested, f"{warn} No better model is installed, so translation may fail."


class Pipeline:
    def __init__(self, opts: JobOptions, reporter: Reporter | None = None,
                 cancel: CancelToken | None = None, review: ReviewFn | None = None):
        self.o = opts
        self.r = reporter or Reporter()
        self.cancel = cancel or CancelToken()
        self.review = review
        self._weights: dict[str, float] = {}
        self._done: float = 0.0
        self._current: str = ""

    # ---------------------------------------------------------- progress helpers
    def _plan(self, two_passes: bool, single_pass_key: str, detect: bool = False, textmt: bool = False):
        w = {"extract": 4.0}
        if detect:
            w["detect"] = 5.0
        if textmt:
            w["textmt"] = 8.0
        if two_passes:
            w["transcribe"] = 45.0
            w["translate"] = 45.0
        else:
            w[single_pass_key] = 88.0
        if not self.o.srt_only:
            w["embed"] = 30.0 if self.o.burn_in else 4.0
        total = sum(w.values())
        self._weights = {k: v / total for k, v in w.items()}

    def _stage(self, key: str, label: str | None = None):
        if self._current in self._weights:
            self._done += self._weights[self._current]
        self._current = key
        self.r.stage(key, label or STAGES[key])
        self.r.progress(0.0, self._done)

    def _prog(self, f: float):
        w = self._weights.get(self._current, 0.0)
        self.r.progress(f, min(1.0, self._done + w * f))

    # ---------------------------------------------------------- main
    def run(self) -> JobResult:
        o = self.o
        t0 = time.monotonic()
        warnings: list[str] = []
        log = self.r.log
        log(f"=== {o.input}")
        src, target = o.source_language or "auto", o.target
        if target == src:
            target = ""

        if target and not textmt.is_target(target):
            raise AutoSubError(f"Can't translate subtitles into “{name_of(target)}”.",
                               "Pick another language under “Subtitles in”.")
        if target not in ("", "en"):
            pack = textmt.get(target)
            if not textmt.is_installed(target):
                raise AutoSubError(f"The English → {pack.name} translation pack isn't installed.",
                                   "Download it in the Model Manager (Translation packs). It's needed "
                                   "once; after that it works offline.")
            if not textmt.runtime_available():
                raise AutoSubError("This copy of AutoSub9000 can't translate into other languages.",
                                   "The translation engine (ctranslate2) is missing from this build.")

        # Whisper needs: a transcription pass unless we only want a Whisper
        # translation, and a translation pass unless the audio is English.
        need_tr = bool(target) and src != "en"
        need_tx = (not target) or o.keep_original or src == "en"
        if need_tx and not models.is_installed(o.transcribe_model):
            raise AutoSubError(f"The model “{o.transcribe_model}” isn't installed.",
                               "Download it in the Model Manager, or pick another model.")
        tr_model = o.translate_model
        if need_tr:
            tr_model, warn = resolve_translate_model(o.translate_model)
            if warn:
                warnings.append(warn)
                self.r.warning(warn)
            if not models.is_installed(tr_model):
                raise AutoSubError(f"The translation model “{tr_model}” isn't installed.",
                                   "Download it in the Model Manager, or pick another model.")

        info = probe(o.input, log=log)
        log(f"duration {info.duration:.1f}s, {len(info.audio_streams)} audio, "
            f"{len(info.subtitle_streams)} existing subtitle track(s)")
        for k, a in enumerate(info.audio_streams):
            tags = {key.lower(): v for key, v in (a.get("tags") or {}).items()}
            log(f"  audio track {k}: {a.get('codec_name')} {a.get('channels', '?')}ch "
                f"language={tags.get('language', '?')} {tags.get('title', '')}".rstrip()
                + ("   <- used" if k == min(max(o.audio_track, 0), len(info.audio_streams) - 1) else ""))

        two_passes = need_tr and need_tx
        self._plan(two_passes, "translate" if need_tr and not need_tx else "transcribe",
                   detect=src == "auto", textmt=target not in ("", "en"))

        cache = config.cache_dir()
        cache.mkdir(parents=True, exist_ok=True)
        work = Path(tempfile.mkdtemp(prefix="job-", dir=cache))
        try:
            return self._run(info, work, tr_model, warnings, t0)
        finally:
            shutil.rmtree(work, ignore_errors=True)

    def _whisper(self, wav: Path, model: str, language: str, translate: bool, label: str, work: Path):
        opts = WhisperOptions(model_path=models.path_for(model), language=language,
                              translate=translate, device=self.o.device)
        self.r.log(f"--- whisper: model={model} language={language} translate={translate}")
        res = run_whisper(wav, opts, cancel=self.cancel, progress=self._prog,
                          on_segment=lambda s: self.r.segment(label, s),
                          log=self.r.log, work_dir=work)
        self.r.device(res.device)
        self.r.log(f"--- whisper finished on {res.device}: {len(res.segments)} lines, language={res.language}")
        res.segments = self._repair_loops(wav, opts, res.segments, res.language, work)
        return res

    def _replace(self, info: MediaInfo, new: Path, final: Path, n_subs: int, burned: bool,
                 warnings: list[str]) -> Path:
        o = self.o
        try:
            self.cancel.check()
            verify(info, new, n_subs, burned, log=self.r.log)
            self.cancel.check()
            out, note = swap_in(o.input, new, final, use_trash=o.trash_original, log=self.r.log)
            self.r.log(f"replaced {o.input.name}: {note}")
            if final != o.input:
                msg = f"{o.input.name} was converted to {final.name} (that format can't hold soft subtitles)."
                warnings.append(msg)
                self.r.warning(msg)
            return out
        except Cancelled:
            new.unlink(missing_ok=True)
            raise
        except AutoSubError as e:
            keep = output_path_for(o.input, None, final.suffix.lstrip("."))
            if new.exists():
                os.replace(new, keep)
            msg = f"{e.message} New file saved as {keep.name}; the original wasn't changed."
            self.r.log(f"!! {msg} {e.details}")
            warnings.append(msg)
            self.r.warning(msg)
            return keep

    def _repair_loops(self, wav: Path, opts: WhisperOptions, segments: list[Segment],
                      language: str, work: Path) -> list[Segment]:
        """Safety net for Whisper repetition loops: re-transcribe each looping
        stretch on its own with stricter settings; if it still loops, keep only
        the first copy of the repeated line."""
        loops = find_loops(segments)
        if not loops:
            return segments
        key, label = self._current, STAGES[self._current]
        self.r.stage("repair", STAGES["repair"])
        self.r.warning(f"Whisper got stuck repeating itself in {len(loops)} place(s) – re-transcribing those parts.")
        total_end = segments[-1].end
        # Work from the end so indexes stay valid while splicing.
        for a, b in reversed(loops):
            self.cancel.check()
            start = max(segments[a - 1].end if a > 0 else 0.0, segments[a].start - 1.0, 0.0)
            end = min(segments[b + 1].start if b + 1 < len(segments) else total_end + 1.0,
                      segments[b].end + 1.0)
            self.r.log(f"--- repairing {format_ts(start)} → {format_ts(end)} ({b - a + 1} repeated lines)")
            retry = replace(opts, language=language if language not in ("", "und") else opts.language,
                            max_context=0, entropy_thold=2.8,
                            offset_ms=int(start * 1000), duration_ms=int((end - start) * 1000))
            try:
                fixed = run_whisper(wav, retry, cancel=self.cancel, log=self.r.log, work_dir=work).segments
            except Cancelled:
                raise
            except AutoSubError as e:
                self.r.log(f"!! repair pass failed: {e.message}")
                fixed = []
            fixed = [s for s in fixed if s.start < end and s.end > start]
            if fixed and not find_loops(fixed):
                self.r.log(f"    repaired: {len(fixed)} new lines")
            else:
                self.r.log("    still repeating – keeping only the first copy")
                fixed = collapse_loops(segments[a:b + 1], [(0, b - a)])
            before = [s for s in segments[:a] if s.end <= start + 0.5]
            after = [s for s in segments[b + 1:]]
            segments = before + fixed + after
        self.r.stage(key, label)
        return clean(segments)

    def _detect(self, wav: Path, info: MediaInfo, work: Path, warnings: list[str]) -> str:
        """Pick the spoken language by sampling several parts of the file."""
        o = self.o
        model = o.transcribe_model if models.is_installed(o.transcribe_model) else o.translate_model
        self._stage("detect")
        opts = WhisperOptions(model_path=models.path_for(model), device=o.device)
        try:
            guess = detect_language(wav, opts, info.duration, cancel=self.cancel, progress=self._prog,
                                    log=self.r.log, work_dir=work)
        except Cancelled:
            raise
        except AutoSubError as e:
            self.r.log(f"!! language detection failed: {e.message}")
            guess = None
        if guess is None:
            self.r.log("--- couldn't detect the language up front; whisper will guess from the start")
            return "auto"
        self.r.log(f"--- spoken language: {guess.language} ({name_of(guess.language)}), "
                   f"{guess.confidence * 100:.0f}% of the votes")
        if not guess.unanimous:
            others = sorted({name_of(lang) for _, lang, _ in guess.samples if lang != guess.language})
            msg = (f"The spoken language sounded like {name_of(guess.language)} in most places "
                   f"(also {', '.join(others)}). Using {name_of(guess.language)}; set the spoken "
                   "language if that's wrong.")
            warnings.append(msg)
            self.r.warning(msg)
        return guess.language

    def _check_sparse(self, segments: list[Segment], duration: float, what: str, warnings: list[str]):
        """Warn when a long file produced almost nothing – usually the wrong
        language, the wrong audio track, or music Whisper skipped."""
        if duration < 300 or len(segments) >= max(3, duration / 300):
            return
        n = len(segments)
        msg = (f"Only {n} line{'s' if n != 1 else ''} of {what} in {duration / 60:.0f} minutes of audio. "
               "If there's dialogue, set the spoken language instead of auto, check that the right "
               "audio track is used, or try another model.")
        warnings.append(msg)
        self.r.warning(msg)

    def _text_translate(self, english: list[Segment], target: str) -> list[Segment]:
        name = name_of(target)
        self._stage("textmt", f"Translating to {name}")
        self.r.log(f"--- text translation: English → {name} ({textmt.get(target).filename})")
        tr = textmt.TextTranslator(target)
        texts = tr.translate([s.text for s in english], progress=self._prog,
                             cancel=lambda: self.cancel.cancelled)
        out = [Segment(s.start, s.end, t) for s, t in zip(english, texts)]
        for seg in out:
            if seg.text:
                self.r.segment(name, seg)
        return [s for s in out if s.text]

    def _run(self, info: MediaInfo, work: Path, tr_model: str, warnings: list[str], t0: float) -> JobResult:
        o = self.o
        self._stage("extract")
        wav = extract_audio(info, work / "audio.wav", audio_track=o.audio_track,
                            cancel=self.cancel, progress=self._prog, log=self.r.log)
        self.cancel.check()

        lang = o.source_language or "auto"
        if lang == "auto":
            lang = self._detect(wav, info, work, warnings)
            self.cancel.check()
        target = o.target
        if target == lang:
            self.r.log(f"The audio is already in {name_of(lang)} – no translation needed.")
            target = ""

        tracks: list[SubtitleTrack] = []
        device = "CPU"
        original: SubtitleTrack | None = None

        need_tx = (not target) or o.keep_original or lang == "en"
        if need_tx:
            self._stage("transcribe")
            model = o.transcribe_model if models.is_installed(o.transcribe_model) else tr_model
            res = self._whisper(wav, model, lang, False, "original", work)
            device = res.device
            lang = res.language if lang == "auto" else lang
            original = SubtitleTrack(lang, res.segments, translated=False)
            self._check_sparse(res.segments, info.duration, f"{name_of(lang)} speech", warnings)
            self.cancel.check()
            if target == lang:  # detection happened inside whisper and matched the target
                self.r.log(f"The audio is already in {name_of(lang)} – no translation needed.")
                target = ""

        english: list[Segment] | None = None
        if target:
            if lang == "en":
                english = original.segments if original else []
                if target == "en":
                    self.r.log("The audio is already in English – no translation needed.")
            else:
                self._stage("translate")
                res = self._whisper(wav, tr_model, lang, True, "English", work)
                device = res.device
                if lang == "auto":
                    lang = res.language
                    if original is None:
                        self.r.log(f"translated from {name_of(lang)}")
                english = res.segments
                self._check_sparse(english, info.duration, "English translation", warnings)
                if target == "en":
                    tracks.append(SubtitleTrack("en", english, translated=True))
            self.cancel.check()
            if target != "en":
                if english:
                    tracks.append(SubtitleTrack(target, self._text_translate(english, target), translated=True))
                self.cancel.check()

        if original is not None and (o.keep_original or not target):
            tracks.append(original)

        tracks = [t for t in tracks if t.segments]
        if not tracks:
            raise AutoSubError("No speech was found in this file.",
                               "Check that the right audio track is used, or try a larger model.")

        if self.review:
            self._stage("review")
            reviewed = self.review(info, tracks)
            if reviewed is None:
                from .errors import Cancelled
                raise Cancelled()
            tracks = [t for t in reviewed if t.segments]
            self.cancel.check()

        out_path: Path | None = None
        srt_files: list[Path] = []
        if not o.srt_only:
            self._stage("embed")
            embeds = []
            for i, t in enumerate(tracks):
                p = work / f"track{i}.{t.language}.srt"
                write_srt(t.segments, p)
                embeds.append(EmbedTrack(t, p))
            burn = None
            if o.burn_in:
                burn = next((e for e in embeds if e.track.translated), None) or \
                    next((e for e in embeds if e.track.language == "en"), embeds[0])
            if o.replace_original:
                fmt, final = replace_plan(o.input)
                target = temp_path_for(final)
            else:
                fmt, final = o.output_format, None
                target = o.output_path or output_path_for(o.input, o.output_dir, o.output_format)
            out_path = embed(info, embeds, target, fmt=fmt, burn=burn,
                             fonts_dir=bundled_fonts_dir(), cancel=self.cancel,
                             progress=self._prog, log=self.r.log)
            if final is not None:
                out_path = self._replace(info, out_path, final, len(embeds), burn is not None, warnings)
            self.r.log(f"wrote {out_path}")

        if o.save_srt or o.srt_only:
            base = out_path or output_path_for(o.input, o.output_dir, "srt", suffix="")
            srt_files = save_sidecar_srts(tracks, base.with_suffix(".mkv") if out_path is None else base)
            for p in srt_files:
                self.r.log(f"wrote {p}")

        self._stage("done")
        self.r.progress(1.0, 1.0)
        return JobResult(o.input, out_path, srt_files, tracks, device,
                         time.monotonic() - t0, warnings)
