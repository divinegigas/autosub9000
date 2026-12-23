"""GUI smoke test for the From/To pickers (offscreen Qt, no models needed)."""

import os

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
try:
    import PySide6.QtWidgets  # noqa: F401
except ImportError as e:  # no Qt, or Qt's system libraries (libEGL…) missing
    pytest.skip(f"Qt not available: {e}", allow_module_level=True)


@pytest.fixture
def window(tmp_path, monkeypatch, qapp_dirs):
    from PySide6.QtWidgets import QApplication

    from autosub import config
    from autosub.gui import theme
    app = QApplication.instance() or QApplication([])
    theme.load_fonts()
    s = config.Settings()
    s.setup_done = True
    theme.apply(app, s.theme)
    from autosub.gui.main_window import MainWindow
    w = MainWindow(s)
    w.resize(1300, 950)
    w.show()
    app.processEvents()
    yield w
    w.close()


@pytest.fixture
def qapp_dirs(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.setenv("AUTOSUB_TRANSLATION_DIR", str(tmp_path / "packs"))
    from autosub.core import models
    monkeypatch.setattr(models, "is_online", lambda timeout=2.5: False)  # no network in tests


def _pick(combo, code):
    combo.setCurrentIndex(combo.findData(code))


def test_from_to_controls(window):
    w = window
    assert w.to.currentData() == ""            # default: no translation
    assert not w.tr_box.isVisibleTo(w)
    _pick(w.lang, "ja")
    _pick(w.to, "en")
    assert w.tr_box.isVisibleTo(w) and w.tr_model_row.isVisibleTo(w)
    assert not w.pack_row.isVisibleTo(w)       # English needs no pack
    assert w.s.target_language == "en" and w.s.source_language == "ja"
    assert w.keep.text() == "Keep the Japanese track too"

    _pick(w.to, "es")
    assert "download once" in w.to.currentText()
    assert w.pack_row.isVisibleTo(w) and "English → Spanish" in w.pack_note.text()
    assert "Spanish translation pack" in w.go_hint.text() or not w.queue
    opts = w._options()
    assert opts.source_language == "ja" and opts.target == "es"

    _pick(w.lang, "en")                        # English audio: no Whisper translation step
    assert not w.tr_model_row.isVisibleTo(w)

    _pick(w.lang, "es")                        # same language: nothing to translate
    assert not w.tr_box.isVisibleTo(w)
    if os.environ.get("AUTOSUB_SCREENSHOTS"):
        _pick(w.lang, "ja")
        _pick(w.to, "es")
        from PySide6.QtWidgets import QApplication
        for _ in range(5):
            QApplication.processEvents()
        w.grab().save(os.path.join(os.environ["AUTOSUB_SCREENSHOTS"], "from-to.png"))


def test_model_manager_lists_packs(window):
    from autosub.gui.model_manager import ModelManager
    dlg = ModelManager(window)
    assert "es" in dlg.pack_rows and "pt-BR" in dlg.pack_rows
    row = dlg.pack_rows["es"]
    assert row.dl.isVisibleTo(dlg) and not row.rm.isVisibleTo(dlg)
    dlg.close()
