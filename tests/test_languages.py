"""From/To languages: language detection sampling, routing through the
pipeline, settings migration and the CLI. Uses a fake whisper, so it runs
without whisper.cpp or any model."""

import wave
from pathlib import Path

import pytest

from autosub import cli, config
from autosub.core import pipeline as pl
from autosub.core import textmt
from autosub.core.media import MediaInfo
from autosub.core.subtitles import Segment
from autosub.core.transcribe import LanguageGuess, WhisperResult, _cut_wav, sample_starts, vote


# ---------------------------------------------------------------- detection helpers

def test_sample_starts_avoid_the_opening():
    assert sample_starts(40) == [0.0]
    assert sample_starts(100) == [35.0]
    starts = sample_starts(22 * 60)  # a TV episode
    assert len(starts) == 3 and starts[0] > 90  # well past a theme song
    assert all(s + 30 <= 22 * 60 for s in starts)


def test_vote_prefers_majority_over_one_confident_window():
    g = vote([(300, "ja", 0.9), (600, "ja", 0.8), (900, "en", 0.99)])
    assert g.language == "ja" and not g.unanimous and 0.5 < g.confidence < 1
    assert vote([]) is None
    assert vote([(0, "es", 0.7)]).unanimous


def test_cut_wav(tmp_path):
    src = tmp_path / "a.wav"
    with wave.open(str(src), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(16000)
        w.writeframes(b"\x00\x01" * 16000 * 10)
    clip = _cut_wav(src, tmp_path / "b.wav", 4.0, 30.0)
    with wave.open(str(clip)) as r:
        assert r.getframerate() == 16000 and r.getnframes() == 16000 * 6


# ---------------------------------------------------------------- pipeline routing

class FakeTranslator:
    calls: list = []

    def __init__(self, code, threads=0):
        self.code = code

    def translate(self, lines, progress=None, cancel=None):
        FakeTranslator.calls.append((self.code, list(lines)))
        return [f"[{self.code}] {t}" for t in lines]


@pytest.fixture
def fake_world(tmp_path, monkeypatch):
    """Pipeline with fake ffmpeg/whisper. Spoken language is Japanese, but the
    first 30 s (the theme song) would be detected as English."""
    calls = {"whisper": [], "detect": 0}
    video = tmp_path / "Dragon Ball Z Kai 01.mp4"
    video.write_bytes(b"x")

    def probe(path, log=None):
        return MediaInfo(Path(path), 22 * 60.0, [{"codec_type": "video"}],
                         [{"codec_type": "audio", "codec_name": "aac", "channels": 2,
                           "tags": {"language": "jpn"}}],
                         [{"codec_type": "subtitle", "codec_name": "mov_text", "tags": {"language": "gre"}}])

    def extract_audio(info, wav, **kw):
        wav.write_bytes(b"")
        return wav

    def run_whisper(wav, opts, **kw):
        calls["whisper"].append((opts.language, opts.translate))
        lang = opts.language if opts.language != "auto" else "en"  # the theme-song trap
        if opts.translate:
            segs = [Segment(i * 10.0, i * 10.0 + 3, f"English line {i}") for i in range(200)]
        elif lang == "en":
            segs = [Segment(1.0, 2.0, "(gunshots)")]  # Japanese decoded as English: nothing useful
        else:
            segs = [Segment(i * 10.0, i * 10.0 + 3, f"{lang} line {i}") for i in range(200)]
        on = kw.get("on_segment")
        for s in segs[:2]:
            on and on(s)
        return WhisperResult(segs, lang, "CPU", False)

    def detect_language(wav, opts, duration, **kw):
        calls["detect"] += 1
        return LanguageGuess("ja", 0.9, [(330, "ja", 0.9), (660, "ja", 0.95), (990, "ja", 0.8)])

    monkeypatch.setattr(pl, "probe", probe)
    monkeypatch.setattr(pl, "extract_audio", extract_audio)
    monkeypatch.setattr(pl, "run_whisper", run_whisper)
    monkeypatch.setattr(pl, "detect_language", detect_language)
    monkeypatch.setattr(pl.models, "is_installed", lambda name: True)
    monkeypatch.setattr(pl.textmt, "is_installed", lambda code: True)
    monkeypatch.setattr(pl.textmt, "runtime_available", lambda: True)
    monkeypatch.setattr(pl.textmt, "TextTranslator", FakeTranslator)
    FakeTranslator.calls = []
    return video, calls


class Rec(pl.Reporter):
    def __init__(self):
        self.stages, self.labels, self.warnings, self.overall = [], [], [], []

    def stage(self, key, label):
        self.stages.append(key)
        self.labels.append(label)

    def warning(self, message):
        self.warnings.append(message)

    def progress(self, f, overall):
        self.overall.append(overall)


def _run(video, tmp_path, **kw):
    rec = Rec()
    opts = pl.JobOptions(input=video, output_dir=tmp_path, srt_only=True, **kw)
    return pl.Pipeline(opts, rec).run(), rec


def test_auto_detect_samples_the_middle_and_forces_the_language(fake_world, tmp_path):
    video, calls = fake_world
    res, rec = _run(video, tmp_path, source_language="auto", target_language="en")
    assert calls["detect"] == 1
    # every whisper pass gets the detected language, never "auto"
    assert calls["whisper"] == [("ja", False), ("ja", True)]
    assert [t.title for t in res.tracks] == ["English (translated)", "Japanese (original)"]
    assert rec.stages[:2] == ["extract", "detect"]


def test_forced_language_skips_detection(fake_world, tmp_path):
    video, calls = fake_world
    res, _ = _run(video, tmp_path, source_language="ja", target_language="en", keep_original=False)
    assert calls["detect"] == 0
    assert calls["whisper"] == [("ja", True)]
    assert [t.title for t in res.tracks] == ["English (translated)"]


def test_japanese_to_spanish_goes_through_english(fake_world, tmp_path):
    video, calls = fake_world
    res, rec = _run(video, tmp_path, source_language="ja", target_language="es")
    assert calls["whisper"] == [("ja", False), ("ja", True)]
    code, lines = FakeTranslator.calls[0]
    assert code == "es" and lines[0] == "English line 0"
    assert [t.title for t in res.tracks] == ["Spanish (translated)", "Japanese (original)"]
    es = res.tracks[0]
    assert es.language == "es" and es.segments[0].text == "[es] English line 0"
    assert es.segments[0].start == 0.0 and es.segments[0].end == 3.0  # timings kept
    assert "Translating to Spanish" in rec.labels
    assert rec.overall == sorted(rec.overall) and rec.overall[-1] == 1.0
    assert sorted(p.name for p in res.srt_files) == ["Dragon Ball Z Kai 01.es.srt", "Dragon Ball Z Kai 01.ja.srt"]


def test_spanish_only(fake_world, tmp_path):
    video, calls = fake_world
    res, _ = _run(video, tmp_path, source_language="ja", target_language="es", keep_original=False)
    assert calls["whisper"] == [("ja", True)]
    assert [t.language for t in res.tracks] == ["es"]


def test_english_audio_to_french_needs_no_whisper_translation(fake_world, tmp_path, monkeypatch):
    video, calls = fake_world
    res, _ = _run(video, tmp_path, source_language="en", target_language="fr", keep_original=False)
    assert calls["whisper"] == [("en", False)]
    assert [t.language for t in res.tracks] == ["fr"]


def test_same_language_means_no_translation(fake_world, tmp_path):
    video, calls = fake_world
    res, _ = _run(video, tmp_path, source_language="ja", target_language="ja")
    assert calls["whisper"] == [("ja", False)] and not FakeTranslator.calls
    assert [t.title for t in res.tracks] == ["Japanese (original)"]


def test_old_translate_flag_still_means_english(fake_world, tmp_path):
    video, calls = fake_world
    res, _ = _run(video, tmp_path, source_language="ja", translate=True)
    assert [t.title for t in res.tracks] == ["English (translated)", "Japanese (original)"]


def test_sparse_result_warns(fake_world, tmp_path, monkeypatch):
    """The Dragon Ball case: a 22-minute episode with one line gets a clear warning."""
    video, calls = fake_world
    monkeypatch.setattr(pl, "detect_language", lambda *a, **k: None)  # detection unavailable
    res, rec = _run(video, tmp_path, source_language="auto")
    assert calls["whisper"] == [("auto", False)]
    assert len(res.tracks[0].segments) == 1
    assert any("Only 1 line" in w and "spoken language" in w for w in rec.warnings)


def test_missing_pack_fails_before_any_work(fake_world, tmp_path, monkeypatch):
    video, calls = fake_world
    monkeypatch.setattr(pl.textmt, "is_installed", lambda code: False)
    with pytest.raises(pl.AutoSubError, match="Spanish translation pack"):
        _run(video, tmp_path, source_language="ja", target_language="es")
    assert calls["whisper"] == []


def test_default_and_burn_track_is_the_translation(fake_world, tmp_path, monkeypatch):
    video, calls = fake_world
    seen = {}

    def embed(info, embeds, target, **kw):
        seen["burn"] = kw.get("burn")
        seen["order"] = [e.track.language for e in embeds]
        target.write_bytes(b"")
        return target
    monkeypatch.setattr(pl, "embed", embed)
    rec = Rec()
    pl.Pipeline(pl.JobOptions(input=video, output_dir=tmp_path, source_language="ja",
                              target_language="es", burn_in=True), rec).run()
    assert seen["order"] == ["es", "ja"] and seen["burn"].track.language == "es"


# ---------------------------------------------------------------- settings + CLI

def test_settings_migrate_translate_checkbox(tmp_path):
    config.Settings.path().parent.mkdir(parents=True, exist_ok=True)
    config.Settings.path().write_text('{"translate": true, "source_language": "ja"}')
    s = config.Settings.load()
    assert s.target_language == "en" and s.translate is False
    config.Settings.path().write_text('{"translate": false}')
    assert config.Settings.load().target_language == ""


def test_cli_to_language_validation(tmp_path, capsys, monkeypatch):
    video = tmp_path / "v.mkv"
    video.write_bytes(b"x")
    assert cli.main(["--input", str(video), "--to", "xx"]) == 2
    assert "can't translate into 'xx'" in capsys.readouterr().err
    monkeypatch.setattr(textmt, "runtime_available", lambda: True)
    monkeypatch.setenv("AUTOSUB_TRANSLATION_DIR", str(tmp_path / "packs"))
    assert cli.main(["--input", str(video), "--from", "ja", "--to", "es"]) == 2
    err = capsys.readouterr().err
    assert "Spanish translation pack isn't installed" in err and "--download-translation es" in err


def test_cli_passes_from_and_to(tmp_path, monkeypatch):
    video = tmp_path / "v.mkv"
    video.write_bytes(b"x")
    seen = {}

    class P:
        def __init__(self, opts, rep, cancel):
            seen["opts"] = opts

        def run(self):
            raise pl.AutoSubError("stop")
    monkeypatch.setattr(cli, "Pipeline", P)
    cli.main(["--input", str(video), "--from", "ja", "--to", "en", "-q"])
    assert seen["opts"].source_language == "ja" and seen["opts"].target == "en"
    cli.main(["--input", str(video), "-l", "de", "--translate", "-q"])
    assert seen["opts"].source_language == "de" and seen["opts"].target == "en"


def test_cli_list_translations(capsys):
    assert cli.main(["--list-translations"]) == 0
    out = capsys.readouterr().out
    assert "Spanish" in out and "built in" in out


def test_detect_language_runs_whisper_cli_per_window(tmp_path, monkeypatch):
    """detect_language with a stand-in whisper-cli: checks the command line
    (-dl, -l auto, one 30 s clip per window) and the parsing of its output."""
    from autosub.core import binaries
    from autosub.core.transcribe import WhisperOptions, detect_language
    calls = tmp_path / "calls.txt"
    fake = tmp_path / "whisper-cli"
    fake.write_text(f"""#!/bin/sh
echo "$@" >> {calls}
n=$(wc -l < {calls})
if [ "$n" -eq 2 ]; then lang=en; else lang=ja; fi
echo "whisper_full_with_state: auto-detected language: $lang (p = 0.870000)" >&2
""")
    fake.chmod(0o755)
    monkeypatch.setattr(binaries, "find", lambda name: str(fake))
    model = tmp_path / "ggml-tiny.bin"
    model.write_bytes(b"x")
    wav = tmp_path / "a.wav"
    with wave.open(str(wav), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(16000)
        w.writeframes(b"\x00\x00" * 16000 * 300)  # 5 minutes
    g = detect_language(wav, WhisperOptions(model_path=model, device="cpu"), 300.0, work_dir=tmp_path)
    lines = calls.read_text().splitlines()
    assert len(lines) == 3 and all("-dl" in l and "-l auto" in l and "-ng" in l for l in lines)
    assert g.language == "ja" and not g.unanimous and [s[1] for s in g.samples] == ["ja", "en", "ja"]
    assert not [p for p in tmp_path.iterdir() if p.name.startswith("detect-")]  # temp clips removed
