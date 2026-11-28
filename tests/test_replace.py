import json
import os
import subprocess
import urllib.parse

import pytest

from autosub.core.errors import AutoSubError
from autosub.core.trash import move_to_trash
from tests.test_pipeline import _model, _ready


@pytest.fixture(autouse=True)
def home_trash(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    return tmp_path / "data" / "Trash"


def streams(path):
    out = subprocess.run(["ffprobe", "-v", "error", "-show_streams", "-of", "json", str(path)],
                         capture_output=True, text=True, check=True).stdout
    return json.loads(out)["streams"]


def test_move_to_trash(tmp_path, home_trash):
    f = tmp_path / "Show S01E01.mkv"
    f.write_text("x")
    dest = move_to_trash(f)
    assert not f.exists() and dest.read_text() == "x" and dest.parent == home_trash / "files"
    info = (home_trash / "info" / "Show S01E01.mkv.trashinfo").read_text()
    assert f"Path={urllib.parse.quote(str(f.resolve()))}" in info and "DeletionDate=" in info
    f.write_text("y")  # same name again → no clash
    assert move_to_trash(f).name == "Show S01E01.2.mkv"


needs_whisper = pytest.mark.skipif(not _ready(), reason="whisper-cli or tiny/base model not available")


def run(video, **kw):
    from autosub.core.pipeline import JobOptions, Pipeline, Reporter
    m = _model()
    return Pipeline(JobOptions(input=video, transcribe_model=m, translate_model=m, device="cpu",
                               replace_original=True, **kw), Reporter()).run()


@needs_whisper
def test_replace_keeps_name_and_library_files(speech_video, home_trash):
    nfo = speech_video.with_suffix(".nfo")
    nfo.write_text("<episodedetails/>")
    os.utime(speech_video, (1_600_000_000, 1_600_000_000))
    res = run(speech_video, translate=True, save_srt=True)
    assert res.output == speech_video and speech_video.exists()
    assert speech_video.stat().st_mtime == 1_600_000_000      # library doesn't see a "new" file
    assert nfo.read_text() == "<episodedetails/>"
    assert len(list((home_trash / "files").iterdir())) == 1   # original is in the Trash
    assert sorted(p.name for p in res.srt_files) == sorted(
        f"speech.{t.language}.srt" for t in res.tracks)
    subs = [s for s in streams(speech_video) if s["codec_type"] == "subtitle"]
    assert len(subs) == 2
    # Running again replaces our own tracks instead of piling up duplicates.
    run(speech_video, translate=True)
    assert len([s for s in streams(speech_video) if s["codec_type"] == "subtitle"]) == 2
    assert not [p for p in os.listdir(speech_video.parent) if "autosub-new" in p or "partial" in p]


@needs_whisper
def test_replace_avi_becomes_mkv(speech_video, tmp_path):
    avi = tmp_path / "Movie (1999).avi"
    subprocess.run(["ffmpeg", "-loglevel", "error", "-i", str(speech_video), "-c:v", "mpeg4",
                    "-c:a", "libmp3lame", str(avi)], check=True)
    res = run(avi)
    assert res.output == tmp_path / "Movie (1999).mkv" and res.output.exists() and not avi.exists()
    assert any("converted" in w for w in res.warnings)


@needs_whisper
def test_replace_mp4_keeps_existing_subs(speech_video, tmp_path):
    srt = tmp_path / "fr.srt"
    srt.write_text("1\n00:00:00,000 --> 00:00:01,000\nBonjour\n")
    mp4 = tmp_path / "ep.mp4"
    subprocess.run(["ffmpeg", "-loglevel", "error", "-i", str(speech_video), "-i", str(srt), "-map", "0",
                    "-map", "1", "-c", "copy", "-c:s", "mov_text", "-metadata:s:s:0", "language=fre",
                    str(mp4)], check=True)
    res = run(mp4)
    assert res.output == mp4
    langs = [s["tags"]["language"] for s in streams(mp4) if s["codec_type"] == "subtitle"]
    assert langs[0] == "fre" and len(langs) == 2


@needs_whisper
def test_failed_check_keeps_original(speech_video, monkeypatch, home_trash):
    import autosub.core.pipeline as pl

    def bad(*a, **k):
        raise AutoSubError("The new file didn't pass the safety check, so the original was kept.")
    monkeypatch.setattr(pl, "verify", bad)
    before = speech_video.read_bytes()
    res = run(speech_video)
    assert speech_video.read_bytes() == before
    assert res.output.name == "speech.subbed.mkv" and res.output.exists()
    assert not (home_trash / "files").exists() or not list((home_trash / "files").iterdir())
    assert res.warnings
