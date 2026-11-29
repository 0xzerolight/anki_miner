"""Pytest configuration and shared fixtures."""

import logging

# multiprocessing.spawn copies sys.executable on its first import, and every later
# process pool and resource tracker execs that copy. Several tests fake
# sys.executable (no_sibling_ytdlp, the shortcut and launch tests), so take the copy
# here, while it is still the real interpreter.
import multiprocessing.spawn  # noqa: F401
import os
import sys
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from unittest.mock import MagicMock

import pytest

from anki_miner.config import AnkiMinerConfig
from anki_miner.models import MediaData, TokenizedWord
from anki_miner.presenters import NullPresenter, NullProgressCallback

# Network counterpart of the home isolation above: record-and-block any real
# TCP connect a test attempts. See tests/_network_tripwire.py for the full WHY
# (unit tests with Anki open stripped the user's real note-type CSS via live
# AnkiConnect) and the record-vs-raise design rationale.
from tests import _network_tripwire as _net

# Single source of truth for the home-isolation mechanism, shared with the
# standalone (non-pytest) E2E runner which never sees this conftest. See
# tests/_home_isolation.py for the full WHY (independent per-module
# ``ANKI_MINER_HOME`` snapshots, the real-config-clobber bug it fixes).
from tests._home_isolation import (
    apply_home_patches as _apply_home_patches,
)
from tests._home_isolation import (
    restore_home_patches as _restore_home_patches,
)
from tests._home_isolation import (
    snapshot_home as _snapshot_home,
)

# The GENUINE user home, resolved at conftest import time BEFORE any test can
# set ANKI_MINER_HOME. ``_guard_real_home`` watches this exact path so the env
# patching done by ``_isolate_anki_home`` can never fool the tripwire into
# watching the throwaway tmp dir instead of the real one.
_REAL_ANKI_HOME = Path(os.path.expanduser("~")) / ".anki_miner"


@pytest.fixture(scope="session", autouse=True)
def _install_network_tripwire():
    """Wrap ``socket.connect``/``connect_ex`` for the whole session (per xdist worker).

    Installed once and removed only at session end — unpatching between tests
    would open exactly the window where a leaked worker QThread's connect slips
    through unrecorded (the same between-test hazard ``_isolate_anki_home_session``
    exists for).
    """
    _net.install()
    yield
    _net.uninstall()


@pytest.fixture(scope="session", autouse=True)
def _app_number_locale():
    """Run every test under the number locale ``app.main`` installs before its first widget.

    Without it a widget takes the runner's separators: "0,30" under a comma
    ``LC_NUMERIC``, and no thousands comma under CI's C locale. Imported here,
    not at module level, so collecting a non-GUI test pulls in no PyQt.
    """
    from anki_miner.gui.i18n import install_number_locale

    install_number_locale()
    yield


# Defined before every other function-scoped autouse fixture so it SETS UP
# first and TEARS DOWN last — its teardown-assert therefore runs after
# test-local fixtures join their workers (``w.wait(3000)``) and after
# ``_drain_qt_deletes``' post-yield ``processEvents()``, catching connects
# spawned in either window.
@pytest.fixture(autouse=True)
def _network_guard(request):
    """Fail any test whose code (incl. worker threads) attempted a real TCP connect.

    The socket wrapper (see ``tests/_network_tripwire.py``) BLOCKS the connect
    and records it; this fixture provides the failure signal by asserting the
    record list is empty at setup and teardown. The raise alone cannot fail a
    test — production code swallows it inside ``except Exception`` on worker
    QThreads (that is how live AnkiConnect writes went unnoticed and stripped
    the user's real note-type CSS).

    Setup-assert: a stray connect that landed between test windows (unjoined
    worker, drain-delivered queued slot) fails the NEXT test — loud, if
    possibly attributed to an innocent neighbour. Both asserts clear the list
    so one leak can never cascade across the worker's remaining suite.

    Tests marked ``youtube``/``e2e``/``network`` legitimately need the network:
    the wrapper is suppressed for their duration instead (the wrapper thread
    cannot see pytest markers, hence the module-global flag).
    """
    if any(request.node.get_closest_marker(m) for m in ("youtube", "e2e", "network")):
        _net.SUPPRESSED = True
        try:
            yield
        finally:
            _net.SUPPRESSED = False
        return

    stray = _net.summarize_recorded(_net.RECORDED)
    _net.RECORDED.clear()
    if stray:
        pytest.fail(f"stray network connect(s) landed between tests: {stray}", pytrace=False)
    yield
    leaked = _net.summarize_recorded(_net.RECORDED)
    _net.RECORDED.clear()
    if leaked:
        pytest.fail(leaked, pytrace=False)


@pytest.fixture(autouse=True)
def _stub_asr_engine_probes(request, monkeypatch):
    """Keep heavy ASR native imports off test worker threads.

    Constructing SettingsTab / SubtitlesSettingsPanel fires an off-thread
    availability probe (``run_off_thread`` -> ``_engine.available()`` /
    ``_engine.cuda_device_count()``) whose function-local faster_whisper /
    ctranslate2 imports can still be running when the test ends. That native
    initialization racing the ``_drain_qt_deletes`` teardown drain aborts the
    whole xdist worker (``Fatal Python error: Aborted`` — observed crashing
    test_settings_tab / test_ui_settings_panel_font_scale /
    test_audio_pack_import_flow depending on file-to-worker sharding). Same
    leaked-off-thread-probe class as ``_clear_resolver_caches`` below.

    Stub both probes with cheap constants by default. Tests that exercise
    engine-gated UI already monkeypatch ``_engine.available`` themselves (a
    per-test monkeypatch overrides this one), and ``asr``-marked tests need
    the real seam, so they are exempt.
    """
    if request.node.get_closest_marker("asr"):
        yield
        return
    from anki_miner.services.asr import _engine

    monkeypatch.setattr(_engine, "available", lambda: False)
    monkeypatch.setattr(_engine, "cuda_device_count", lambda: 0)
    # The Settings panel counts in a child process; never spawn one per test.
    monkeypatch.setattr(_engine, "cuda_device_count_isolated", lambda: 0)
    yield


@pytest.fixture(autouse=True)
def _no_logger_level_leak():
    """Fail any test that leaves the root or ``anki_miner`` logger level changed.

    ``_configure_logging`` (gui/app.py) pins the ``anki_miner`` namespace logger
    to DEBUG. A test that triggers it and forgets to restore the level pollutes
    every later test sharing the same xdist worker. Leaked DEBUG silently flips
    DEBUG-gated production paths on. (The original victim — the QMediaPlayer
    teardown drain in subtitle_player_widget.py, which raised ``TypeError``
    against a mocked player only under DEBUG — died in the mpv migration, but
    the hazard class it demonstrated is generic.) Because ``--dist loadfile``
    sharding is worker-count dependent, such a leak passes locally and fails in
    CI. This guard restores the levels unconditionally (so a leak can never
    cascade) and pins the blame to the offending test instead of a random
    downstream Qt crash three files away.
    """
    root = logging.getLogger()
    am = logging.getLogger("anki_miner")
    before = (root.level, am.level)
    try:
        yield
    finally:
        after = (root.level, am.level)
        # Restore unconditionally so a leak cannot poison the next test even if
        # this fixture's assertion is later relaxed.
        root.setLevel(before[0])
        am.setLevel(before[1])
        leaked = after != before
    # Reached only when the test itself passed -- a genuine test failure
    # propagates past the ``finally`` above, so this never masks one.
    if leaked:
        pytest.fail(
            f"test leaked logger levels (root {before[0]}->{after[0]}, "
            f"anki_miner {before[1]}->{after[1]}); restore them in a finally. "
            "Leaked DEBUG flips DEBUG-gated production paths on and crashes "
            "later tests sharing the xdist worker.",
            pytrace=False,
        )


@pytest.fixture(autouse=True)
def _forget_ct2_cuda_failure():
    """Reset the process-global "CUDA failed once" memo around every test.

    ``_engine.mark_ct2_cuda_unusable`` turns every later CUDA probe in the
    process into 0 devices. A test that drives a CUDA failure through a fake
    model would otherwise leave later tests on the same xdist worker unable to
    build on CUDA at all.
    """
    from anki_miner.services.asr import _engine

    _engine._reset_ct2_cuda_state()
    yield
    _engine._reset_ct2_cuda_state()


@pytest.fixture(autouse=True)
def _clear_resolver_caches():
    """Reset the process-global tool-resolver caches around every test.

    The alass/ffmpeg/ytdlp resolvers memoize resolution in a module-global
    ``_CACHE`` dict. A GUI test that builds a real panel/tab can leave an
    off-thread availability probe in flight (``run_off_thread``); when it lands
    it WRITES that global cache. Under ``--dist loadfile`` that write can leak
    into a later test on the same worker that asserts cache state -> a
    sharding-dependent CI-only failure. This is the same leaked-global class as
    the alass download-wiring race (its intra-test variant is fixed in that
    test's own fixture) and the ``_no_logger_level_leak`` guard above. Clearing
    before AND after pins every test's resolver-cache view to a clean slate so
    no cross-test write survives the boundary.
    """
    from anki_miner.utils import alass_resolver, ffmpeg_resolver, resolver_log, ytdlp_resolver

    _resolver_mods = (alass_resolver, ffmpeg_resolver, ytdlp_resolver)
    for _mod in _resolver_mods:
        _mod._CACHE.clear()
    # The provenance receipts are deduped by a second process-global (the last
    # logged tier/path per tool), so a leak there silences an "exactly one INFO"
    # assertion in whichever test the worker runs next.
    resolver_log._reset_for_tests()
    yield
    for _mod in _resolver_mods:
        _mod._CACHE.clear()
    resolver_log._reset_for_tests()


@pytest.fixture(autouse=True)
def _clear_tagger_provider_cache():
    """Reset ``languages.tagger_provider._TAGGERS`` around every test.

    Same leaked-global class as ``_clear_resolver_caches`` above, and the
    process-wide sibling of ``tests/unit/languages/test_tagger_provider.py``'s
    own ``_clear_tagger_cache``. The provider's cache is never evicted in
    production, so once ANY test warms ``_TAGGERS["ja"]`` every later test on
    the same ``--dist loadfile`` worker gets the cached tokenizer and never
    reaches its own monkeypatched construction — which silently defanged
    ``tests/unit/test_prewarm_worker.py::test_prewarm_swallows_tagger_failure``
    (its failing ``get_shared_tagger`` was never called). Clearing here restores
    that pre-existing coverage without touching the pre-existing test.

    Cheap: the ja branch delegates to ``services.tagger.get_shared_tagger``,
    whose own singleton keeps fugashi construction amortized across the run.
    """
    from anki_miner.languages import tagger_provider

    tagger_provider._TAGGERS.clear()
    yield
    tagger_provider._TAGGERS.clear()


@pytest.fixture(scope="session", autouse=True)
def _isolate_anki_home_session(tmp_path_factory):
    """Session-wide SAFETY FLOOR: home/CONFIG_FILE never resolve to the real
    ``~/.anki_miner`` for the ENTIRE session — crucially, also BETWEEN tests when the
    per-test fixture below has already torn down.

    THE BUG: a pytest run overwrote the user's real ``gui_config.json`` with test
    values. The data dir is ``config.paths.ANKI_MINER_HOME`` (now env-overridable), but
    dozens of modules ``from ...paths import ANKI_MINER_HOME`` at import time, snapshotting
    it into their OWN namespace. Per-test patching alone is NOT enough: a real
    ``MainWindow`` test leaks a background ``QThread``/queued callback that fires
    asynchronously AFTER the per-test isolation restored ``CONFIG_FILE`` — in that window
    the write hit the real config (observed: a full run clobbered the real file ~50% of
    the time, the other half the callback fired while per-test isolation was still up).

    This session fixture sets up before any test and tears down after all of them, so the
    redirect is in force during those between-test windows. A stray async write then lands
    in the session tmp dir instead of the user's real config. The per-test fixture stacks
    fresh per-test dirs on top of this for inter-test data isolation.

    Skipped under the ``AMH_NO_ISOLATE=1`` escape hatch (used to reproduce the original
    leak in a throwaway ``HOME``).
    """
    session_home = tmp_path_factory.mktemp("anki_home_session") / ".anki_miner"
    session_home.mkdir(parents=True, exist_ok=True)

    env_was_set = "ANKI_MINER_HOME" in os.environ
    env_prev = os.environ.get("ANKI_MINER_HOME")
    saved: list[tuple[object, str, object]] = []
    if os.environ.get("AMH_NO_ISOLATE") != "1":
        os.environ["ANKI_MINER_HOME"] = str(session_home)
        saved = _apply_home_patches(session_home)
    try:
        yield session_home
    finally:
        _restore_home_patches(saved)
        if env_was_set:
            os.environ["ANKI_MINER_HOME"] = env_prev
        else:
            os.environ.pop("ANKI_MINER_HOME", None)


@pytest.fixture(autouse=True)
def _isolate_anki_home(tmp_path_factory):
    """Per-test isolation: each test gets its OWN tmp home so config/db files one test
    writes never leak into another. Stacks on top of ``_isolate_anki_home_session``,
    which provides the real-home SAFETY floor (see its docstring for the leaked-thread
    rationale).

    Redirects ``ANKI_MINER_HOME`` env + every imported home snapshot + class-level
    ``GUIConfigManager.CONFIG_FILE`` to the per-test dir. Restores BY HAND (not via the
    shared ``monkeypatch`` fixture, whose restore order relative to ``_drain_qt_deletes``
    is indeterminate) so the restore runs AFTER ``_drain_qt_deletes``'s post-yield
    ``processEvents()``: this fixture is defined above ``_drain_qt_deletes`` so it sets
    up first and tears down last. (The session floor backstops the gap this still leaves
    between tests.)

    Skipped under ``AMH_NO_ISOLATE=1``.
    """
    # Dedicated tmp dir (NOT the per-test ``tmp_path``) so tests that ``iterdir()``
    # their own ``tmp_path`` don't see our ``.anki_miner`` dir.
    tmp_home = tmp_path_factory.mktemp("anki_home") / ".anki_miner"
    tmp_home.mkdir(parents=True, exist_ok=True)

    env_was_set = "ANKI_MINER_HOME" in os.environ
    env_prev = os.environ.get("ANKI_MINER_HOME")
    saved: list[tuple[object, str, object]] = []
    if os.environ.get("AMH_NO_ISOLATE") != "1":
        os.environ["ANKI_MINER_HOME"] = str(tmp_home)
        saved = _apply_home_patches(tmp_home)
    try:
        yield tmp_home
    finally:
        _restore_home_patches(saved)
        if env_was_set:
            os.environ["ANKI_MINER_HOME"] = env_prev
        else:
            os.environ.pop("ANKI_MINER_HOME", None)


@pytest.fixture(autouse=True)
def _guard_real_home():
    """Tripwire: fail any test that mutates the genuine ``~/.anki_miner``.

    Defense-in-depth behind ``_isolate_anki_home``: with isolation active this should
    ALWAYS pass. It exists to catch a FUTURE regression (a new module that snapshots the
    home path but isn't in ``HOME_CONSUMERS``, say) before it silently clobbers a real
    user's config again.

    It reads ``_REAL_ANKI_HOME`` — captured at conftest import time from
    ``os.path.expanduser`` independent of the env var — so the env patching in
    ``_isolate_anki_home`` cannot redirect the tripwire to the tmp home. Under the
    ``AMH_NO_ISOLATE=1`` escape hatch (where ``HOME`` is itself pointed at a throwaway
    dir to safely reproduce the leak) it instead watches that throwaway home so a caught
    writer surfaces.

    It never creates the dir: absent-before/absent-after is fine.
    """
    if os.environ.get("AMH_NO_ISOLATE") == "1":
        watched = Path(os.path.expanduser("~")) / ".anki_miner"
    else:
        watched = _REAL_ANKI_HOME

    before = _snapshot_home(watched)
    yield
    after = _snapshot_home(watched)

    if before != after:
        added = sorted(set(after) - set(before))
        removed = sorted(set(before) - set(after))
        modified = sorted(p for p in (set(before) & set(after)) if before[p] != after[p])
        parts = []
        if added:
            parts.append(f"created: {added}")
        if removed:
            parts.append(f"deleted: {removed}")
        if modified:
            parts.append(f"modified: {modified}")
        pytest.fail(
            f"Test mutated the real anki_miner home {watched}! " + "; ".join(parts) + ". "
            "A module is writing to the user's real data dir — add its home-path "
            "snapshot to HOME_CONSUMERS in tests/_home_isolation.py."
        )


# NOTE: do NOT add a blanket autouse fixture here that restores the application
# palette after every test. It was tried while chasing what turned out to be a
# font-metric bug in test_status_badge_motion, it fixed nothing, and
# `app.setPalette(...)` delivers ApplicationPaletteChange to every live widget
# — which correlated with intermittent "wrapped C/C++ object has been deleted"
# failures in test_screen_drop_coverage on CI. Qt has no un-set for an
# application palette (see the module docstring of
# tests/unit/gui/test_theme_gallery.py), so restoring it explicitly is itself a
# hazard. Files that apply a theme app-wide own putting it back; see the
# fixtures in test_theme_alternating_rows.py, test_theme_palette_routes.py and
# test_stall_watchdog.py.


@pytest.fixture(autouse=True)
def _instant_motion(request):
    """Animations apply their end value immediately, unless a test wants time.

    Every animated property in the app is written by ``QPropertyAnimation``,
    which on ``start()`` sets the *start* value and only reaches the end value
    after its duration has elapsed. A test that reads the property on the next
    line therefore reads the old value, and one that waits reads whatever the
    scheduler happened to allow — a wall-clock dependency in several hundred
    assertions that have nothing to do with motion.

    ``motion.instant()`` is the internal zero-duration path (D38-B: it is a test
    hook, never a user setting). Marking a test ``@pytest.mark.motion`` opts back
    into real timing, which is what the soak needs to see anything move.

    Guarded on the module already being imported so non-GUI tests pay no forced
    PyQt import.
    """
    _motion = sys.modules.get("anki_miner.gui.utils.motion")
    if _motion is None or "motion" in request.keywords:
        yield
        return
    with _motion.instant():
        yield


@pytest.fixture(autouse=True)
def _restore_layout_direction():
    """Put the application back to left-to-right after a test that flipped it.

    ``install_translators`` for ar/fa/he (and any test that sets it directly)
    turns the whole QApplication right-to-left; under ``--dist loadfile`` every
    later file on that worker would inherit it and paint mirrored. Restored only
    when it changed, unlike the palette (see the note above): an unchanged
    direction sends no LayoutDirectionChange to live widgets.
    """
    yield
    if "PyQt6.QtWidgets" not in sys.modules:
        return
    from PyQt6.QtCore import Qt
    from PyQt6.QtWidgets import QApplication

    app = QApplication.instance()
    if app is not None and app.layoutDirection() != Qt.LayoutDirection.LeftToRight:
        app.setLayoutDirection(Qt.LayoutDirection.LeftToRight)


@pytest.fixture(autouse=True)
def _drain_qt_deletes():
    """Flush pending Qt deletions after each test to prevent cross-test leaks.

    A widget torn down via ``deleteLater()`` is only *scheduled* for C++ destruction:
    the actual ``~QObject`` runs when the event loop delivers a ``DeferredDelete`` event,
    which a bare ``processEvents()`` does NOT flush. Without that flush a deleteLater'd
    SettingsTab (and its still-running child ``QTimer``) survives into later tests; a
    subsequent ``processEvents()`` (here, or in a test's ``QTest.qWait``) then delivers a
    queued ``timeout`` signal to that half-freed widget's lambda -> segfault.

    ``sendPostedEvents(None, DeferredDelete)`` drains every queued deletion synchronously,
    destroying the C++ objects (and their child timers) at the test boundary. It is run
    *before* ``processEvents`` so leaked widgets are gone before any other queued event is
    delivered, and does not wall-clock-wait, so it never fires a pending singleShot.
    """
    yield
    from PyQt6.QtCore import QEvent
    from PyQt6.QtWidgets import QApplication

    app = QApplication.instance()
    if app is not None:
        app.sendPostedEvents(None, QEvent.Type.DeferredDelete.value)
        app.processEvents()
        app.sendPostedEvents(None, QEvent.Type.DeferredDelete.value)


@pytest.fixture(autouse=True)
def _release_held_modifiers():
    """Release a modifier key a test left held, so the next test starts with none.

    QTest key and mouse events that carry a modifier set the application's
    keyboard-modifier state, and nothing clears it afterwards. Selection
    commands issued without an event (``setCurrentCell`` on an ExtendedSelection
    view) read that state, so a Ctrl shortcut test left the next curator test on
    the same worker Ctrl-toggling rows into the highlight
    (tests/unit/test_modifier_isolation.py). A key release delivered through a
    window recomputes the state; the bare ``QWindow`` is never shown, so the
    event reaches no widget.

    Guarded on QtGui already being imported so non-GUI tests pay no forced
    PyQt import.
    """
    yield
    if "PyQt6.QtGui" not in sys.modules:
        return
    from PyQt6.QtCore import Qt
    from PyQt6.QtGui import QGuiApplication, QWindow
    from PyQt6.QtTest import QTest

    if QGuiApplication.instance() is None:
        return
    if QGuiApplication.keyboardModifiers() == Qt.KeyboardModifier.NoModifier:
        return
    window = QWindow()
    QTest.keyRelease(window, Qt.Key.Key_Control)
    window.destroy()


# Strong references to every widget handed to ``qtbot.addWidget``, released only
# in ``_pin_qtbot_widgets``' teardown. See that fixture for the WHY.
_PINNED_QT_WIDGETS: list[object] = []


def pytest_configure(config):
    """Make ``qtbot.addWidget`` hold a STRONG reference until teardown.

    ``pytest-qt`` tracks registered widgets by ``weakref``, so a screen built as
    a plain local in the test body (``tab = SettingsTab(config)``) is freed the
    moment the test function's frame dies — inside ``pytest_pyfunc_call``, still
    in the CALL phase, before any teardown hook runs. With a reference cycle
    (every real screen has some) it is freed later still, by an arbitrary
    cyclic-GC pass during some *other* test. Freeing it destroys the whole C++
    subtree, including any ``run_off_thread`` ``QThread`` parented to a panel
    inside it; if that thread is still running Qt answers with ``qFatal`` ->
    ``Fatal Python error: Aborted``, which kills the ``--dist loadfile`` xdist
    worker and, under ``--max-worker-restart=0``, the whole CI job. The crash is
    then blamed on whatever test the worker had in flight, so it lands on
    innocent files — most recently ``test_settings_tab_asr_wiring``, whose two
    Vulkan cases only ever ``pytest.skip``.

    The ``pytest_runtest_teardown`` reaper and the thread join in
    ``_pin_qtbot_widgets`` below are the designed defence, and they work, but
    only for widgets that survive to teardown. Pinning restores that
    precondition, so the reap always precedes destruction. Patching
    ``pytestqt.qtbot._add_widget`` rather than ``QtBot.addWidget`` also covers
    the ``add_widget`` pep-8 alias, which is bound at class creation.
    """
    from pytestqt import qtbot as _qtbot_mod

    _orig_add_widget = _qtbot_mod._add_widget

    def _add_widget(item, widget, **kwargs):
        _PINNED_QT_WIDGETS.append(widget)
        return _orig_add_widget(item, widget, **kwargs)

    _qtbot_mod._add_widget = _add_widget


@pytest.fixture(autouse=True)
def _pin_qtbot_widgets(request):
    """Join every thread still running inside a pinned widget, then drop the pins.

    A plain fixture finalizer, so it is ordered after the off-thread reaper (a
    ``pytest_runtest_teardown`` hookwrapper, whose pre-``yield`` body precedes
    every finalizer) and after ``qtbot``'s own close pass.

    The off-thread reaper only knows ``run_off_thread`` workers. A widget that
    starts its own worker (the setup wizard's live probes:
    ``SingleCallWorker(parent=page)``) leaves it running when the test ends on
    the line that started it. ``qtbot``'s close pass then calls ``deleteLater``
    on the tree, and the ``_drain_qt_deletes`` flush destroys it with the thread
    still running -> ``qFatal`` -> ``Fatal Python error: Aborted``, which killed
    CI on ``test_resources_page_reports_imported_but_not_active`` and its
    siblings. Joining here is late enough to catch a worker the close pass
    itself started (a queued result delivered there) and early enough to
    precede both the pin release (which can free a tree) and the drain.
    """
    yield
    if _PINNED_QT_WIDGETS:
        from PyQt6.QtCore import QThread

        from anki_miner.gui.utils.run_off_thread import join_or_retain

        laggards = []
        for widget in _PINNED_QT_WIDGETS:
            try:
                threads = widget.findChildren(QThread)
            except RuntimeError:  # already destroyed, so it owns no live thread
                continue
            laggards += [thread for thread in threads if join_or_retain(thread, 2000) is not None]
        if laggards:
            logging.getLogger("tests.conftest").warning(
                "%s left %d thread(s) running inside a qtbot widget at teardown.",
                request.node.nodeid,
                len(laggards),
            )
    _PINNED_QT_WIDGETS.clear()


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_teardown(item):
    """Reap every live ``run_off_thread`` worker at the very START of teardown.

    ``run_off_thread`` dispatches a real ``SingleCallWorker`` (``QThread``) and
    tracks it in the process-global ``_LIVE_OFF_THREAD_WORKERS`` set until its
    ``finished`` handler fires. A test that proceeds on a proxy flag rather than
    joining the worker (e.g. ``SubtitlesSettingsPanel``'s ``_state_in_flight``,
    cleared on ``result_ready`` — which fires *before* ``finished``) can return
    while that QThread is still running. When ``pytest-qt``'s ``qtbot`` finalizer
    (or the ``_drain_qt_deletes`` drain) then destroys the worker's parent
    widget, Qt aborts on the child QThread destroyed while running ->
    ``Fatal Python error: Aborted``, killing the whole ``--dist loadfile`` xdist
    worker and, under ``--max-worker-restart=0``, the CI job — with the crash
    surfacing in a later, innocent file on the same worker (observed victims:
    ``test_subtitles_settings_panel``, ``test_condense_tab``). The same unjoined
    worker also fires a late ``result_ready``/log write after per-test home
    isolation restored, mutating the real ``~/.anki_miner``.

    This MUST run before any fixture finalizer: ``qtbot`` (an explicitly
    requested fixture) is torn down before every autouse fixture, so an autouse
    teardown fixture cannot out-order it. A ``pytest_runtest_teardown``
    hookwrapper's pre-``yield`` body runs before the fixture-finalization step,
    so the reap always precedes widget destruction. Reuse the production
    close-time reaper (``join_all_off_thread_workers``); guarded on the module
    already being imported so non-GUI tests pay no forced PyQt import.
    """
    _off_thread_mod = sys.modules.get("anki_miner.gui.utils.run_off_thread")
    if _off_thread_mod is not None:
        laggards = _off_thread_mod.join_all_off_thread_workers(2000)
        if laggards:
            logging.getLogger("tests.conftest").warning(
                "%s left %d run_off_thread worker(s) running at teardown; " "await the worker (not just a proxy flag).",
                item.nodeid,
                len(laggards),
            )
    yield


@pytest.fixture(autouse=True)
def _reset_theme_state():
    """Reset the ``Theme`` class-level singleton to defaults around every test.

    ``Theme`` keeps all state on the class. Tests that call
    ``Theme.initialize(shipped_dir=<tmp>)`` with custom themes lacking the
    built-in ``dark``/``light`` keys never restore it, so the polluted
    ``_themes``/``_shipped_dir_override`` leak into later tests on the same
    xdist ``--dist loadfile`` worker. The victim
    (``test_theme_alternating_rows``) then reads a ``_themes`` without ``dark``:
    ``get_colors("dark")`` falls back to the first theme (#000000) and
    ``get_stylesheet("dark")`` leaves ``${color-*}`` unresolved -> assertion
    fails. The flake only surfaces when scheduling happens to place a polluter
    file first.

    Reset at setup so each test starts pristine regardless of predecessors;
    ``Theme`` then lazily rediscovers the real shipped themes on next use.
    Guarded on the module already being imported so non-GUI tests do not pay a
    forced PyQt import. Defaults mirror the class declarations in
    ``theme.py``; ``_qss_template`` is an immutable shipped resource, left
    cached.
    """
    mod = sys.modules.get("anki_miner.gui.resources.styles.theme")
    if mod is not None:
        theme_cls = mod.Theme
        theme_cls._instance = None
        theme_cls._current_mode = "light"
        theme_cls._favorites = ("light", "dark")
        theme_cls._themes = {}
        theme_cls._user_dir = None
        theme_cls._shipped_dir_override = None
        theme_cls._state_listener = None
        theme_cls._compiled_qss = {}
        theme_cls._font_scale = 1.0
    # theme_gallery's pixmap cache is the structurally identical sibling of
    # ``_compiled_qss`` above, and just as capable of bleeding across tests on
    # the same xdist --dist loadfile worker: a test that initializes a fake
    # theme under a key another test file also uses (e.g. "light") can read
    # back a stale pixmap rendered under the first test's theme data. Imported
    # lazily -- a module-level import here would pull PyQt6 into every non-GUI
    # test's collection, the same reason the Theme reset above is guarded on
    # the module already being imported rather than importing it directly.
    preview_mod = sys.modules.get("anki_miner.gui.widgets.enhanced.theme_preview")
    if preview_mod is not None:
        preview_mod.clear_thumbnail_cache()
    # The third leak on the same worker, and the one the two resets above miss:
    # ``Theme.apply_to_app`` installs the compiled sheet on the QApplication,
    # which outlives every reset here. Its ``*[japanese="..."]`` and ``QWidget``
    # rules then rewrite the font of any widget a later test builds -- a widget
    # asserting ``Sans Serif`` reads ``Noto Sans CJK JP`` instead, and only when
    # scheduling happens to place a theme-applying file first. Same guarded
    # lookup as above: QtWidgets is read from sys.modules so a non-GUI test pays
    # no PyQt import.
    qt_widgets = sys.modules.get("PyQt6.QtWidgets")
    if qt_widgets is not None:
        app = qt_widgets.QApplication.instance()
        if app is not None and app.styleSheet():
            app.setStyleSheet("")
    yield


@pytest.fixture(autouse=True)
def _reset_video_preview_state():
    """Drop video_preview's once-per-process env decision between tests.

    It bleeds on an xdist worker: a test that sets ANKI_MINER_NO_VIDEO_PREVIEW
    would otherwise decide the answer for every test after it. Same
    guarded-lookup shape as the Theme reset above, for the same import-cost
    reason.
    """
    module = sys.modules.get("anki_miner.gui.utils.video_preview")
    if module is not None:
        module._reset_for_tests()
    yield
    module = sys.modules.get("anki_miner.gui.utils.video_preview")
    if module is not None:
        module._reset_for_tests()


@pytest.fixture(autouse=True)
def _no_real_ytdlp_autoupdate(monkeypatch):
    """Stop real-MainWindow tests spawning the live yt-dlp self-update thread.

    MainWindow.__init__ schedules a ``singleShot(0)`` that builds a real
    YtdlpUpdateWorker QThread running a blocking ``yt-dlp --version`` subprocess.
    The autouse ``_drain_qt_deletes`` flush fires that queued lambda, then a later
    flush destroys the still-running parented QThread mid-subprocess -> SIGABRT.
    No-op the trigger so no unit test ever spawns it. The worker's own tests drive
    it directly (stub updater + worker.wait()) and are unaffected.
    """
    from anki_miner.gui.main_window import MainWindow

    monkeypatch.setattr(MainWindow, "_maybe_start_ytdlp_update", lambda self: None, raising=False)


@pytest.fixture(autouse=True)
def _no_real_resource_autoupdate(monkeypatch):
    """Keep real-MainWindow tests from starting the weekly dictionary update.

    Prewarm's finish calls it; a real run reads the test home's chains and may
    reach the network, which the socket tripwire fails. Its own tests capture
    the real method at import (test_main_window_resource_updates._REAL_AUTO).
    """
    from anki_miner.gui.main_window import MainWindow

    monkeypatch.setattr(MainWindow, "_maybe_auto_update_resources", lambda self: None, raising=False)


@pytest.fixture(autouse=True)
def _instant_queue_retry_backoff(monkeypatch):
    """Collapse the D30-B retry backoff to zero for every test.

    Production waits eight seconds between automatic attempts, counted down one
    second at a time on the cancel event. A suite that paid that wait would add
    sixteen seconds per retrying item and would be measuring ``Event.wait``
    rather than the worker.

    Patched as the module constant that ``__init__`` reads, so a test that wants
    a real countdown assigns ``worker._retry_delay_s`` after construction and is
    unaffected by this fixture.
    """
    from anki_miner.gui.workers import _queue_worker_base

    monkeypatch.setattr(_queue_worker_base, "RETRY_DELAY_S", 0.0)


@pytest.fixture
def temp_dir(tmp_path):
    """Provide a temporary directory for test files."""
    return tmp_path


@pytest.fixture
def test_config(temp_dir):
    """Provide a test configuration with temporary paths."""
    return AnkiMinerConfig(
        anki_deck_name="test_deck",
        anki_note_type="test_note_type",
        anki_fields={
            "word": "word",
            "sentence": "sentence",
            "definition": "definition",
            "picture": "picture",
            "audio": "audio",
            "expression_furigana": "expression_furigana",
            "expression_reading": "",
            "sentence_furigana": "sentence_furigana",
            "sentence_reading": "",
            "pitch_position": "PitchPosition",
            "pitch_category": "PitchCategory",
            "frequency": "Frequency",
            "source": "",
        },
        media_temp_folder=temp_dir / "temp_media",
        jmdict_path=temp_dir / "JMdict_e",
        subtitle_offset=0.0,
        max_parallel_workers=2,  # Reduced for tests
        stats_db_path=temp_dir / "stats.db",
        # Keep tests off the real ~/.anki_miner: these paths otherwise default
        # under ANKI_MINER_HOME, so point dicts/known-words at tmp too.
        dicts_root=temp_dir / "dicts",
        known_words_db_path=temp_dir / "known_words.db",
        # Every tool on the Utilities tab, as the suite was written against (D18 hides two for new installs).
        hidden_utilities=(),
        # Curated card order, as the suite was written against (on by default since 2026-10).
        strict_card_order=False,
        # Plain sentences, as the suite was written against (bold on by default since 2026-10).
        bold_target_in_sentence=False,
        # No subtitle cleanup, as the suite was written against (on by default since 2026-10).
        use_subtitle_regex_filter=False,
        subtitle_regex_filter="",
        # The 2026-10-15 batch's fresh-install switches, off as the suite was written against.
        # A test of the new behaviour turns its switch on with dataclasses.replace.
        normalize_audio_loudness=False,
        crop_manga_to_text=False,
        pick_best_sentence=False,
        skip_opening_ending=False,
    )


_REQUIRED_SERVICES = (
    "subtitle_parser",
    "word_filter",
    "media_extractor",
    "definition_service",
    "anki_service",
)


def build_processor(config, *, presenter=None, **services):
    """Construct a real ``EpisodeProcessor`` over MagicMock services (ARC-036).

    The single canonical processor factory for the orchestration tests: the
    five required services default to fresh ``MagicMock``s so a test names only
    what it cares about, while any service — required or optional
    (``expression_audio_fetcher``, ``sentence_audio_fetcher``,
    ``youtube_fetcher``, ``dictionary_registry``, ``frequency_service``,
    ``word_list_service``, ``stats_service``, …) — can be overridden by
    keyword. Splat a class's shared ``mock_services`` dict in to reuse its
    pre-wired mocks::

        build_processor(config, **mock_services)

    ``presenter`` defaults to a real ``NullPresenter``; pass a ``MagicMock`` to
    assert on ``show_info`` / ``show_warning``.
    """
    from anki_miner.orchestration.episode_processor import EpisodeProcessor

    for name in _REQUIRED_SERVICES:
        services.setdefault(name, MagicMock(name=name))
    return EpisodeProcessor(
        config=config,
        presenter=presenter if presenter is not None else NullPresenter(),
        **services,
    )


@pytest.fixture
def facade_processor(test_config):
    """Real EpisodeProcessor over MagicMock services.

    For GUI-level tests that exercise the processor's dictionary-resource
    facade (``offline_lookup_fn`` / ``release_dictionary_resources``) against
    a mock definition service without standing up real services (T-60). Thin
    wrapper over :func:`build_processor` (ARC-036).
    """
    return build_processor(test_config)


@pytest.fixture
def null_presenter():
    """Provide a null presenter for testing (no output)."""
    return NullPresenter()


@pytest.fixture
def null_progress():
    """Provide a null progress callback for testing."""
    return NullProgressCallback()


@pytest.fixture
def make_tokenized_word():
    """Factory fixture for creating TokenizedWord instances with sensible defaults."""

    def _make(
        surface="食べる",
        lemma="食べる",
        reading="タベル",
        sentence="日本語を食べる。",
        start_time=1.0,
        end_time=3.0,
        duration=2.0,
        video_file=None,
        expression_furigana="",
        expression_reading="",
        sentence_furigana="",
        sentence_reading="",
        frequency_rank=None,
        pos=None,
    ):
        return TokenizedWord(
            surface=surface,
            lemma=lemma,
            reading=reading,
            sentence=sentence,
            start_time=start_time,
            end_time=end_time,
            duration=duration,
            video_file=video_file,
            expression_furigana=expression_furigana,
            expression_reading=expression_reading,
            sentence_furigana=sentence_furigana,
            sentence_reading=sentence_reading,
            frequency_rank=frequency_rank,
            pos=pos,
        )

    return _make


@pytest.fixture
def make_tokenized_words(make_tokenized_word):
    """Factory for a list of distinct TokenizedWords.

    Surface/sentence are derived from each word's lemma so the list holds
    genuinely distinct rows; ``frequency_rank`` climbs with the index (first
    row unranked). Reproduces the ``_make_words`` helper that was copy-pasted
    across the curation-dialog test modules.
    """

    def _make(count=3, lemmas=("食べる", "走る", "泳ぐ", "読む", "書く")):
        words = []
        for i in range(count):
            lemma = lemmas[i % len(lemmas)]
            words.append(
                make_tokenized_word(
                    surface=f"{lemma}た",
                    lemma=lemma,
                    reading="タベル",
                    sentence=f"{lemma}のテスト",
                    start_time=float(i),
                    end_time=float(i + 2),
                    duration=2.0,
                    frequency_rank=i * 100 if i > 0 else None,
                )
            )
        return words

    return _make


@pytest.fixture
def make_media_data(tmp_path):
    """Factory fixture for creating MediaData instances with optional real files."""

    def _make(
        screenshot=True,
        audio=True,
        create_files=False,
        prefix="word_1000",
    ):
        ss_path = tmp_path / f"{prefix}.jpg" if screenshot else None
        au_path = tmp_path / f"{prefix}.mp3" if audio else None
        ss_name = f"{prefix}.jpg" if screenshot else None
        au_name = f"{prefix}.mp3" if audio else None

        if create_files:
            if ss_path:
                ss_path.write_bytes(b"\xff\xd8fake-jpeg")
            if au_path:
                au_path.write_bytes(b"\xff\xfbfake-mp3")

        return MediaData(
            screenshot_path=ss_path,
            audio_path=au_path,
            screenshot_filename=ss_name,
            audio_filename=au_name,
        )

    return _make


class RecordingProgress:
    """A real ProgressCallback implementation that records all calls for assertion."""

    def __init__(self):
        self.stages = []
        self.starts = []
        self.progresses = []
        self.completes = 0
        self.errors = []

    def on_stage(self, index: int, total: int, name: str) -> None:
        self.stages.append((index, total, name))

    def on_start(self, total: int, description: str) -> None:
        self.starts.append((total, description))

    def on_progress(self, current: int, item_description: str) -> None:
        self.progresses.append((current, item_description))

    def on_complete(self) -> None:
        self.completes += 1

    def on_error(self, item_description: str, error_message: str) -> None:
        self.errors.append((item_description, error_message))


@pytest.fixture
def recording_progress():
    """Provide a progress callback that records all calls for assertion."""
    return RecordingProgress()


@pytest.fixture
def sample_subtitle_content():
    """Provide sample subtitle content for testing."""
    return """[Script Info]
Title: Test Subtitle

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
Dialogue: 0,0:00:01.00,0:00:03.00,Default,,0,0,0,,これは日本語のテストです。
Dialogue: 0,0:00:04.00,0:00:06.00,Default,,0,0,0,,私は学生です。
Dialogue: 0,0:00:07.00,0:00:09.00,Default,,0,0,0,,今日は良い天気ですね。
"""


@pytest.fixture
def sample_subtitle_file(temp_dir, sample_subtitle_content):
    """Create a sample subtitle file for testing."""
    subtitle_file = temp_dir / "test.ass"
    subtitle_file.write_text(sample_subtitle_content, encoding="utf-8")
    return subtitle_file


@pytest.fixture
def no_sibling_ytdlp(tmp_path, monkeypatch):
    """Neutralize the resolver's interpreter-sibling yt-dlp tier.

    ``yt-dlp`` is a hard runtime dependency, so ``pip install -e .`` drops its
    console script right next to ``sys.executable`` — ``.venv/bin/yt-dlp`` exists
    on every developer machine and in CI. ``ytdlp_resolver`` has a tier for exactly
    that (it is how ``pipx`` installs are found), which means any test asserting the
    bare-literal fallback silently starts asserting an absolute venv path instead.

    Patching ``shutil.which`` is not enough — this tier never consults PATH. Request
    this fixture in any test that expects ``resolve_ytdlp`` to fall through to
    ``"yt-dlp"``, and in any test pinning the fail-closed raise.

    Deliberately NOT autouse: ``sys.executable`` is load-bearing elsewhere
    (``shortcut_service``, the ASR engine), so this stays opt-in.
    """
    from anki_miner.utils import ytdlp_resolver

    empty_bin = tmp_path / "no-ytdlp-here"
    empty_bin.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(ytdlp_resolver.sys, "executable", str(empty_bin / "python"))
    ytdlp_resolver._clear_cache()
    yield empty_bin
    ytdlp_resolver._clear_cache()
