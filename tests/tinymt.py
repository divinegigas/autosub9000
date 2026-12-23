"""Build a tiny, random-weight translation pack in the Argos .argosmodel layout.

It translates nonsense, but it is a real CTranslate2 model with a real
SentencePiece tokenizer, so tests exercise the same loading and decoding code
as a downloaded pack – without any network access."""

from __future__ import annotations

import io
import json
import zipfile
from pathlib import Path

import numpy as np

TEXT = ("hello there how are you today\nwe have to find the dragon balls before the enemy\n"
        "where is my father\nthank you very much\nlet's go everyone\n") * 20


def build_pack(out: Path, to_code: str = "es", *, top: str | None = None, extra: dict | None = None) -> Path:
    import ctranslate2
    import sentencepiece as spm
    from ctranslate2 import specs

    work = out.parent / f"tinymt-{to_code}"
    work.mkdir(parents=True, exist_ok=True)
    spm.SentencePieceTrainer.train(sentence_iterator=iter(TEXT.splitlines()),
                                   model_prefix=str(work / "sentencepiece"), vocab_size=40,
                                   character_coverage=1.0, minloglevel=2)
    sp = spm.SentencePieceProcessor(model_file=str(work / "sentencepiece.model"))
    vocab = [sp.id_to_piece(i) for i in range(sp.get_piece_size())]

    d, ff, v = 8, 16, len(vocab)
    rng = np.random.default_rng(0)
    spec = specs.TransformerSpec.from_config(1, 2)

    def fill(layer, path=""):
        for name, val in list(vars(layer).items()):
            if name.startswith("_"):
                continue
            full = f"{path}/{name}"
            if isinstance(val, list):
                for i, item in enumerate(val):
                    if hasattr(item, "variables"):
                        fill(item, f"{full}_{i}")
                continue
            if hasattr(val, "variables"):
                fill(val, full)
                continue
            if val is not None:
                continue
            if name in ("gamma",):
                arr = np.ones(d, np.float32)
            elif name in ("beta",):
                arr = np.zeros(d, np.float32)
            elif name == "weight" and ("embeddings" in full or "projection" in full):
                arr = rng.normal(0, 0.3, (v, d)).astype(np.float32)
            elif name == "weight" and "self_attention/linear_0" in full:
                arr = rng.normal(0, 0.3, (3 * d, d)).astype(np.float32)
            elif name == "weight" and "attention/linear_1" in full and "self_attention" not in full:
                arr = rng.normal(0, 0.3, (2 * d, d)).astype(np.float32)
            elif name == "weight" and "ffn/linear_0" in full:
                arr = rng.normal(0, 0.3, (ff, d)).astype(np.float32)
            elif name == "weight" and "ffn/linear_1" in full:
                arr = rng.normal(0, 0.3, (d, ff)).astype(np.float32)
            elif name == "weight":
                arr = rng.normal(0, 0.3, (d, d)).astype(np.float32)
            else:
                continue
            setattr(layer, name, arr)

    fill(spec)
    spec.register_source_vocabulary(vocab)
    spec.register_target_vocabulary(vocab)
    spec.config.unk_token = "<unk>"
    spec.config.bos_token = "<s>"
    spec.config.eos_token = "</s>"
    spec.validate()
    spec.optimize(quantization=None)
    model_dir = work / "model"
    model_dir.mkdir(exist_ok=True)
    spec.save(str(model_dir))
    ctranslate2.Translator(str(model_dir))  # make sure it loads

    meta = {"package_version": "1.0", "argos_version": "1.0", "from_code": "en", "from_name": "English",
            "to_code": to_code, "to_name": to_code, "links": []}
    meta.update(extra or {})
    top = top or f"translate-en_{to_code}-1_0"
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr(f"{top}/metadata.json", json.dumps(meta))
        z.write(work / "sentencepiece.model", f"{top}/sentencepiece.model")
        for f in model_dir.iterdir():
            z.write(f, f"{top}/model/{f.name}")
        z.writestr(f"{top}/stanza/ignored.txt", "not needed")
        z.writestr(f"{top}/README.md", "tiny test pack")
    out.write_bytes(buf.getvalue())
    return out
