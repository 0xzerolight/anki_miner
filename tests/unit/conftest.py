"""Shared fixtures for the ``tests/unit`` suites.

``mock_services`` gives the processor suites the five services ``EpisodeProcessor``
requires, as mocks.

``patch_heavy_init`` is the single, parametrizable replacement for the 21
hand-copied ``_patch_heavy_init`` variants that used to live in
``test_app_*`` and ``test_main_window_*`` modules. It stubs out the
side-effect-heavy collaborators ``MainWindow.__init__`` reaches on startup so a
real ``MainWindow()`` can be constructed synchronously (no AnkiConnect, no disk
I/O, no auto-update / first-run modals, no background QThreads).

Members the individual files diverged on are exposed as opt-outs:

* ``stub_run_validation`` (default ``True``) — leave ``False`` when the test
  wants the real ``_run_validation`` (e.g. it installs its own recorder, or the
  wiring under test drives validation itself).
* ``stub_first_run_setup`` (default ``True``) — leave ``False`` when
  ``_maybe_offer_first_run_setup`` is the method under test (it is safe to leave
  real because its trigger is a ``QTimer.singleShot(0, ...)`` that only fires
  once an event loop spins, which synchronous unit tests never do).

File-specific extras (e.g. patching ``run_off_thread`` or a settings panel's
async re-probe) are NOT baked in here — the owning test applies them with its
own ``monkeypatch`` on top of this call.
"""

from __future__ import annotations

import signal
from unittest.mock import MagicMock

import pytest


@pytest.fixture(autouse=True)
def _restore_signal_handlers():
    """An in-process ``--api`` call keeps its SIGINT/SIGTERM handlers until the process exits
    (``cli.api.main``); the test process gets its own back after each test."""
    saved = {signum: signal.getsignal(signum) for signum in (signal.SIGINT, signal.SIGTERM)}
    yield
    for signum, handler in saved.items():
        if handler is not None:
            signal.signal(signum, handler)


@pytest.fixture(autouse=True)
def _word_is_the_first_field(request, monkeypatch):
    """Card creation reads the note type's field order once per run (``modelFieldNames``).

    Every card-creation test that feeds AnkiConnect a fixed reply list was
    written for a note type whose first field is the word, so that answer is
    stubbed here, with no request. Tests marked ``real_field_order`` (a
    sentence-first note type, or a pinned request sequence) make the request.
    """
    if "real_field_order" in request.keywords:
        return
    from anki_miner.services.anki_service import AnkiService

    monkeypatch.setattr(AnkiService, "_note_type_first_field", lambda self: self.config.anki_fields["word"])


@pytest.fixture(autouse=True)
def _anki_media_folder_unknown(monkeypatch):
    """Sending dictionary images first asks Anki where its media folder is (``getMediaDirPath``).

    Stubbed for the tests that feed AnkiConnect a fixed reply list: the folder is
    unknown, so every image is sent. ``TestDictMediaAlreadyInAnki`` restores it.
    """
    from anki_miner.services.anki_media_store import AnkiMediaStore

    monkeypatch.setattr(AnkiMediaStore, "_ask_local_media_dir", lambda self: None)


@pytest.fixture
def patch_heavy_init(monkeypatch):
    """Return ``apply(config, *, stub_run_validation=True, stub_first_run_setup=True)``.

    ``config`` becomes the value ``GUIConfigManager.load_config`` returns, so
    callers pass whatever ``AnkiMinerConfig`` the window should construct with
    (the shared ``test_config`` fixture, or a ``replace(...)``-tweaked copy).
    """

    def _apply(config, *, stub_run_validation: bool = True, stub_first_run_setup: bool = True) -> None:
        from anki_miner.gui import main_window as mw_module

        monkeypatch.setattr(mw_module.GUIConfigManager, "load_config", lambda: config)
        monkeypatch.setattr(mw_module.GUIConfigManager, "save_config", lambda cfg: None)
        monkeypatch.setattr(mw_module.ValidationService, "__init__", lambda self, *a, **kw: None)
        monkeypatch.setattr(mw_module.MainWindow, "_check_for_updates", lambda self: None)
        monkeypatch.setattr(mw_module.MainWindow, "_maybe_create_shortcut_on_first_run", lambda self: None)
        if stub_run_validation:
            monkeypatch.setattr(mw_module.MainWindow, "_run_validation", lambda self: None)
        if stub_first_run_setup:
            monkeypatch.setattr(mw_module.MainWindow, "_maybe_offer_first_run_setup", lambda self: None)

    return _apply


def _build_tabs(patch_heavy_init, test_config):
    """Return (window, tab_titles, tabs_by_title) built by the app wiring.

    Uses the production composition seam without starting boot workers or the
    Qt event loop.
    """
    patch_heavy_init(test_config)

    from anki_miner.gui.app import compose_main_window

    window = compose_main_window(test_config).window
    # Settings and Utilities are built on first open (R4-05); the suites on this
    # fixture test the built tabs' wiring. tests/unit/gui/test_lazy_main_tabs.py
    # covers the unbuilt window.
    for key in ("subtitles", "settings"):
        window.ensure_tab(key)

    tab_count = window.tabs.count()
    titles = [window.tabs.tabText(i) for i in range(tab_count)]
    tabs = {window.tabs.tabText(i): window.tabs.widget(i) for i in range(tab_count)}

    return window, titles, tabs


@pytest.fixture
def wired_window(patch_heavy_init, test_config, qtbot):
    """A fully tab-wired ``MainWindow`` built the way ``app.main`` builds it.

    Yields ``(window, tab_titles, tabs_by_title)``. Shared by the
    video/audio(book)/reading tab-order tests that assert against the real
    tab layout.
    """
    window, titles, tabs = _build_tabs(patch_heavy_init, test_config)
    qtbot.addWidget(window)
    yield window, titles, tabs
    window.deleteLater()


@pytest.fixture
def mock_services():
    """The five services ``EpisodeProcessor`` requires, as fresh ``MagicMock``s.

    Splat it into the processor: ``build_processor(config, **mock_services)``.
    ``deduplicate_by_sentence`` passes its words through, so a run with
    sentence dedup on keeps them. A test class that needs more overrides this
    fixture under the same name, takes it as its own argument, and adjusts the
    dict it returns.
    """
    word_filter = MagicMock()
    word_filter.deduplicate_by_sentence.side_effect = lambda words: words
    return {
        "subtitle_parser": MagicMock(),
        "word_filter": word_filter,
        "media_extractor": MagicMock(),
        "definition_service": MagicMock(),
        "anki_service": MagicMock(),
    }
