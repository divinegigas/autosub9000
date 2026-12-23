"""Translation packs: install checks and real offline translation with a tiny
random-weight pack (no network)."""

import io
import json
import zipfile

import pytest

from autosub.core import textmt
from autosub.core.errors import AutoSubError

pytest.importorskip("ctranslate2")
pytest.importorskip("sentencepiece")

from tinymt import build_pack  # noqa: E402


@pytest.fixture(autouse=True)
def packs_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("AUTOSUB_TRANSLATION_DIR", str(tmp_path / "packs"))


@pytest.fixture(scope="module")
def spanish_pack(tmp_path_factory):
    return build_pack(tmp_path_factory.mktemp("pack") / "translate-en_es-1_0.argosmodel", "es")


def test_catalogue():
    assert textmt.is_target("en") and textmt.is_target("es") and not textmt.is_target("xx")
    p = textmt.get("pt-BR")
    assert p.argos_code == "pb" and p.name == "Portuguese (Brazil)"
    assert p.url == "https://argos-net.com/v1/translate-en_pb-1_9.argosmodel"
    assert textmt.get("cs").filename == "translate-en_cs-1_9_6.argosmodel"
    codes = [c for c, _ in textmt.target_choices()]
    assert codes.count("en") == 1 and len(codes) == len(set(codes))


def test_import_and_translate(spanish_pack):
    assert not textmt.is_installed("es")
    dest = textmt.import_file("es", spanish_pack)
    assert textmt.is_installed("es")
    assert not (dest / "stanza").exists()  # only what we need is unpacked
    assert json.loads((dest / ".source").read_text())["sha256"]
    tr = textmt.TextTranslator("es", threads=1)
    out = tr.translate(["Hello there, how are you?", "", "  We have to find\nthe dragon balls. "], batch=2)
    assert len(out) == 3 and out[0] and out[1] == "" and out[2]
    textmt.delete("es")
    assert not textmt.is_installed("es")


def test_translator_needs_the_pack():
    with pytest.raises(AutoSubError, match="isn't installed"):
        textmt.TextTranslator("fr")


def test_wrong_direction_is_rejected(tmp_path):
    p = build_pack(tmp_path / "fr.argosmodel", "fr")
    with pytest.raises(AutoSubError, match="isn't English → Spanish"):
        textmt.import_file("es", p)
    assert not textmt.is_installed("es")


def _zip(entries: dict) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        for name, data in entries.items():
            z.writestr(name, data)
    return buf.getvalue()


def test_unsafe_archives_are_rejected(tmp_path):
    meta = json.dumps({"from_code": "en", "to_code": "es"})
    bad = tmp_path / "bad.argosmodel"
    bad.write_bytes(_zip({"p/metadata.json": meta, "p/model/model.bin": "x",
                          "p/sentencepiece.model": "x", "p/../../escape.txt": "x"}))
    with pytest.raises(AutoSubError, match="unsafe"):
        textmt.import_file("es", bad)
    two_tops = tmp_path / "two.argosmodel"
    two_tops.write_bytes(_zip({"a/metadata.json": meta, "b/model/model.bin": "x"}))
    with pytest.raises(AutoSubError, match="isn't a translation pack"):
        textmt.import_file("es", two_tops)
    not_zip = tmp_path / "nz.argosmodel"
    not_zip.write_bytes(b"hello")
    with pytest.raises(AutoSubError, match="isn't a translation pack"):
        textmt.import_file("es", not_zip)
    no_sp = tmp_path / "nosp.argosmodel"
    no_sp.write_bytes(_zip({"p/metadata.json": meta, "p/model/model.bin": "x", "p/bpe.model": "x"}))
    with pytest.raises(AutoSubError, match="tokenizer"):
        textmt.import_file("es", no_sp)
    assert not (tmp_path / "escape.txt").exists() and not textmt.is_installed("es")


def test_pinned_checksum_is_enforced(spanish_pack, monkeypatch):
    pinned = textmt.TranslationPack("es", "es", "1.0", sha256="0" * 64)
    monkeypatch.setitem(textmt.BY_CODE, "es", pinned)
    with pytest.raises(AutoSubError, match="official"):
        textmt.import_file("es", spanish_pack)


def test_download_resumes_and_installs(spanish_pack, monkeypatch):
    """download() against a fake server (no network)."""
    data = spanish_pack.read_bytes()

    class Resp(io.BytesIO):
        status = 200
        headers = {"Content-Length": str(len(data))}

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    seen = []
    monkeypatch.setattr(textmt.urllib.request, "urlopen",
                        lambda req, timeout=0: (seen.append(req.full_url), Resp(data))[1])
    phases = []
    textmt.download("es", lambda d, t, ph: phases.append(ph))
    assert seen == ["https://argos-net.com/v1/translate-en_es-1_0.argosmodel"]
    assert textmt.is_installed("es") and {"download", "verify", "unpack"} <= set(phases)
    assert not list(textmt.packs_dir().glob("*.part"))
