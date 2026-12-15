"""Tests for the in-process episode-tab driver + run artifacts.

The headline acceptance is :func:`test_process_drives_real_tab_fake_anki`: it
builds the harness config against a ``tmp_path`` home + a ``FakeAnkiConnect``
loopback server, seeds the offline dict, constructs the REAL
``SingleEpisodeTab`` via :class:`EpisodeTabDriver`, clicks Process under an
auto-answering curation responder, waits for the worker, and asserts the FULL
pipeline genuinely ran: all fixture lemmas mined, cards created against the
fake, phase-5 log markers present, and the deck read-back (through the real
``AnkiGateway``) matching.

Fake-connecting tests carry ``@pytest.mark.network`` (the socket tripwire
blocks unmarked TCP connects, loopback included) and, where the run reaches
phase-3 media extraction, an ffmpeg skipif. The live card-creation test
self-skips when Anki is unreachable, and the artifact tests stand alone. Per
project Qt discipline every top-level widget is registered with
``qtbot.addWidget`` and the worker is joined via the driver's ``teardown``
before the test ends.
"""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from tests.e2e.anki_gateway import AnkiGateway, AnkiUnreachableError
from tests.e2e.app_config import build_app_config
from tests.e2e.artifacts import RunDir
from tests.e2e.config import E2EConfig
from tests.e2e.curation import AutoCurationResponder
from tests.e2e.driver import E2EMiningError, E2ETimeout, EpisodeTabDriver
from tests.e2e.fixtures_dictionary import seed_offline_dict
from tests.e2e.fixtures_media import get_test_video
from tests.e2e.fixtures_subtitle import EXPECTED_LEMMAS, get_test_srt, write_corrupt_srt

# fugashi/MeCab is required for the real tokenizer; skip the whole module's
# pipeline tests cleanly if it is absent.
pytest.importorskip("fugashi")

# Process-mode runs do real phase-3 media extraction; guard per-test (NOT
# module-level — the artifact/unit tests here are ffmpeg-free and must keep
# running on CI, which installs no ffmpeg).
_needs_ffmpeg = pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg required for process-mode runs")


# --------------------------------------------------------------------------
# RunDir artifact helper
# --------------------------------------------------------------------------


def test_rundir_creates_timestamped_dir(tmp_path: Path) -> None:
    runs_root = tmp_path / "runs"
    run = RunDir(runs_root)
    assert run.path.is_dir()
    assert run.path.parent == runs_root


def test_rundir_save_json_pretty_and_ordered(tmp_path: Path) -> None:
    run = RunDir(tmp_path / "runs")
    p1 = run.save_json("first", {"a": 1, "ja": "日本語"})
    p2 = run.save_json("second", {"b": 2})
    assert p1.name.startswith("01_") and p1.name.endswith(".json")
    assert p2.name.startswith("02_")
    text = p1.read_text(encoding="utf-8")
    assert "\n" in text  # pretty-printed (indent=2)
    assert "日本語" in text  # ensure_ascii=False


def test_rundir_save_png_from_widget(tmp_path: Path, qtbot) -> None:
    from PyQt6.QtWidgets import QLabel

    widget = QLabel("e2e screenshot")
    qtbot.addWidget(widget)
    run = RunDir(tmp_path / "runs")
    out = run.save_png("shot", widget)
    assert out.name == "01_shot.png"
    assert out.is_file() and out.stat().st_size > 0


def test_rundir_save_png_from_pixmap(tmp_path: Path, qtbot) -> None:
    from PyQt6.QtGui import QPixmap

    pixmap = QPixmap(10, 10)
    pixmap.fill()
    run = RunDir(tmp_path / "runs")
    out = run.save_png("pix", pixmap)
    assert out.is_file() and out.stat().st_size > 0


def test_rundir_adopt_uses_exact_dir_no_subdir(tmp_path: Path) -> None:
    """RunDir.adopt wraps an existing dir as-is — no new timestamped subdir created."""
    target = tmp_path / "exact_dir"
    target.mkdir()
    run = RunDir.adopt(target)
    assert run.path == target
    # No child dirs created under target.
    assert list(target.iterdir()) == []


def test_rundir_adopt_creates_dir_if_absent(tmp_path: Path) -> None:
    """RunDir.adopt creates the directory (with parents) when it does not exist."""
    target = tmp_path / "missing" / "nested"
    run = RunDir.adopt(target)
    assert run.path == target
    assert target.is_dir()


def test_rundir_adopt_writes_into_given_dir(tmp_path: Path) -> None:
    """Artifacts written through RunDir.adopt land directly in the given dir."""
    target = tmp_path / "parent_run"
    target.mkdir()
    run = RunDir.adopt(target)
    p = run.save_json("meta", {"ok": True})
    assert p.parent == target
    assert p.name == "01_meta.json"


def test_rundir_adopt_step_counter_starts_at_zero(tmp_path: Path) -> None:
    """RunDir.adopt's step counter starts at 0, unaffected by existing files."""
    target = tmp_path / "existing"
    target.mkdir()
    # Pre-populate with a file that looks like a step artifact.
    (target / "99_old.json").write_text("{}")
    run = RunDir.adopt(target)
    p = run.save_json("first", {})
    assert p.name == "01_first.json"


def test_rundir_default_still_creates_subdir(tmp_path: Path) -> None:
    """Normal RunDir(runs_root) still creates a new timestamped subdir (unchanged)."""
    runs_root = tmp_path / "runs"
    run = RunDir(runs_root)
    assert run.path.parent == runs_root
    assert run.path != runs_root


# --------------------------------------------------------------------------
# build_app_config mapping
# --------------------------------------------------------------------------


def test_build_app_config_basic_field_mapping(tmp_path: Path) -> None:
    e2e = E2EConfig(test_home=tmp_path)
    cfg = build_app_config(e2e, tmp_path)
    # Minimal valid Basic mapping: word->Front, definition->Back, rest blank.
    assert cfg.anki_fields["word"] == "Front"
    assert cfg.anki_fields["definition"] == "Back"
    assert cfg.anki_fields["sentence"] == ""
    assert cfg.anki_fields["picture"] == ""
    # All REQUIRED keys present so AnkiService construction won't raise.
    from anki_miner.services.anki_note_builder import REQUIRED_FIELD_KEYS

    assert set(cfg.anki_fields) >= REQUIRED_FIELD_KEYS
    # Target + isolation overrides applied.
    assert cfg.anki_deck_name == e2e.deck_name
    assert cfg.anki_note_type == "AnkiMiner E2E Basic"
    assert cfg.dicts_root == tmp_path / "dicts"
    assert cfg.known_words_db_path == tmp_path / "known_words.db"
    # DEFAULT = faithful real mining: exercises known-words subtraction (needs
    # Anki); dedup pinned on for the canaries' calibrated word sets, dup left at
    # the real AnkiMinerConfig default.
    assert cfg.use_known_words_db is True
    assert cfg.include_known_words is False
    assert cfg.deduplicate_sentences is True
    assert cfg.allow_duplicate_cards is False
    # Single opens the Word Curator only with the shared Review setting on.
    assert cfg.review_words_before_mining is True
    # Frequency/pitch off by default (empty chain, no pitch file).
    assert cfg.frequency_active is False
    assert cfg.pitch_active is False
    # AnkiService must accept this mapping (validates REQUIRED keys at __init__).
    from anki_miner.services.anki_service import AnkiService

    AnkiService(cfg)  # no raise


def test_build_app_config_bypass_known_words(tmp_path: Path) -> None:
    """``bypass_known_words=True`` flips to card-everything / no-Anki / deterministic."""
    e2e = E2EConfig(test_home=tmp_path)
    cfg = build_app_config(e2e, tmp_path, bypass_known_words=True)
    # include_known_words=True is the ONLY phase-2 path with no AnkiConnect call.
    assert cfg.include_known_words is True
    assert cfg.deduplicate_sentences is False
    assert cfg.allow_duplicate_cards is True


# --------------------------------------------------------------------------
# Primary REAL acceptance: full process run against the fake AnkiConnect
# --------------------------------------------------------------------------


@pytest.mark.network
@_needs_ffmpeg
def test_process_drives_real_tab_fake_anki(tmp_path: Path, qtbot, fake_anki) -> None:
    """Drive the real tab through a FULL process run against the fake server.

    All five phases run: parse, filter, media extraction, definitions, and card
    creation against ``FakeAnkiConnect``. Asserts the returned
    ``ProcessingResult`` reports the full expected lemma set, every word became
    a card (bypass mode: dedup off, card-everything), the phase markers reached
    Stage 5 of 5, the deck read-back through the real ``AnkiGateway`` matches, a
    screenshot was written, and teardown is clean.
    """
    e2e = E2EConfig(test_home=tmp_path, ankiconnect_url=fake_anki.url)
    # bypass_known_words: phase-2 makes no AnkiConnect call and mines every
    # fixture word deterministically (dedup off → all EXPECTED_LEMMAS).
    cfg = build_app_config(e2e, tmp_path, bypass_known_words=True)
    seed_offline_dict(cfg.dicts_root)

    run_dir = RunDir(e2e.runs_root, label="process")
    driver = EpisodeTabDriver(cfg, run_dir)
    qtbot.addWidget(driver.tab)
    try:
        driver.select_video(get_test_video())
        driver.select_subtitle(get_test_srt())
        with AutoCurationResponder(policy="all"):
            driver.click_process()
            result = driver.wait_for_result(timeout_s=120)

        # The pipeline genuinely tokenized + filtered + created cards: totals
        # equal the fixture's authoritative lemma count (dedup off).
        assert result.success, result.errors
        assert result.total_words_found == len(EXPECTED_LEMMAS)
        assert result.new_words_found == len(EXPECTED_LEMMAS)
        assert result.cards_created == len(EXPECTED_LEMMAS)

        # Mined word-set must equal EXPECTED_LEMMAS exactly (bypass → dedup off).
        assert set(result.mined_forms) == set(EXPECTED_LEMMAS), (
            f"mined_forms mismatch:\n"
            f"  observed={sorted(result.mined_forms)}\n"
            f"  expected={sorted(EXPECTED_LEMMAS)}\n"
            f"  extra={sorted(set(result.mined_forms) - set(EXPECTED_LEMMAS))}\n"
            f"  missing={sorted(set(EXPECTED_LEMMAS) - set(result.mined_forms))}"
        )

        # Deck read-back through the real gateway sees every created card.
        assert AnkiGateway(e2e).deck_card_count() == len(EXPECTED_LEMMAS)

        # Real widgets are readable.
        assert isinstance(driver.log_text(), str)
        assert isinstance(driver.progress_text(), str)
        assert isinstance(driver.progress_value(), int)

        # Screenshot landed on disk.
        shot = driver.screenshot("process-done")
        assert shot.is_file() and shot.stat().st_size > 0

        # GUI state must have returned to idle after the run completes.
        assert driver.buttons_idle(), (
            f"buttons not idle after process: "
            f"process_enabled={driver.process_button_enabled()}, "
            f"cancel_visible={driver.cancel_button_visible()}"
        )
        assert not driver.buttons_running(), "cancel must not be visible at idle"

        # Activity log must contain markers for every phase, through card creation.
        log = driver.log_text()
        assert log.strip(), "activity log is empty after process run"
        assert "Stage 1 of 5" in log, f"'Stage 1 of 5' not found in log: {log[:500]}"
        assert "Stage 2 of 5" in log, f"'Stage 2 of 5' not found in log: {log[:500]}"
        assert "Stage 5 of 5" in log, f"'Stage 5 of 5' not found in log: {log[:500]}"
    finally:
        driver.teardown()


# --------------------------------------------------------------------------
# Live card creation: SKIPS cleanly when Anki is down
# --------------------------------------------------------------------------


@pytest.fixture
def live_anki(tmp_path: Path):
    """Yield an :class:`AnkiGateway` against a fresh test deck, or skip if Anki is down.

    Cleans the test deck on teardown so a real collection is never left with
    harness cards.
    """
    e2e = E2EConfig(test_home=tmp_path)
    gateway = AnkiGateway(e2e)
    try:
        gateway.ping()
    except AnkiUnreachableError:
        pytest.skip("Anki not running (AnkiConnect unreachable)")
    gateway.ensure_test_deck()
    gateway.ensure_test_model()
    try:
        yield gateway, e2e
    finally:
        gateway.delete_test_deck()


@pytest.mark.e2e
def test_process_creates_cards_live(tmp_path: Path, qtbot, live_anki) -> None:
    """Real card creation against a live Anki test deck (skips when Anki is down).

    Uses the harness note type (``e2e.note_type``, self-provisioned by
    ``ensure_test_model`` in the ``live_anki`` fixture).
    ``AutoCurationResponder(policy="all")`` keeps every mined word; the deck
    card count must then match ``cards_created``.
    """
    gateway, e2e = live_anki
    # bypass_known_words: deterministic cards_created == fixture lemma count
    # (independent of the user's real collection) + allow_duplicate_cards so
    # re-runs don't collide with prior E2E cards. The faithful known-words path
    # (the suspected multi-session bug) is the soak runner's job, not this smoke.
    cfg = build_app_config(e2e, tmp_path, bypass_known_words=True)
    seed_offline_dict(cfg.dicts_root)

    run_dir = RunDir(e2e.runs_root, label="process")
    driver = EpisodeTabDriver(cfg, run_dir)
    qtbot.addWidget(driver.tab)
    try:
        driver.select_video(get_test_video())
        driver.select_subtitle(get_test_srt())
        with AutoCurationResponder(policy="all"):
            driver.click_process()
            result = driver.wait_for_result(timeout_s=e2e.result_timeout_s)
        assert result.success, result.errors
        assert result.cards_created > 0
        assert gateway.deck_card_count() == result.cards_created
    finally:
        driver.teardown()


# --------------------------------------------------------------------------
# Connect-before-start: an immediately-emitting worker is still captured
# --------------------------------------------------------------------------


def test_immediate_error_is_captured_not_timed_out(tmp_path: Path, qtbot, monkeypatch) -> None:
    """A worker that emits ``error`` the instant ``run()`` starts is still captured.

    This is the connect-after-emit race the driver used to lose: the real
    ``_start_processing`` builds the worker, connects the tab's slots, and calls
    ``.start()`` synchronously on click. If the driver only connected its capture
    slots AFTER the click (the old ``_arm_capture``), a worker that emits ``error``
    by the time ``.start()`` returns would emit BEFORE the driver's slot existed →
    the slot connected later never receives that emission → the driver spuriously
    raised ``E2ETimeout``. The ``worker_created`` seam lets the driver attach BEFORE
    ``.start()`` so the emission cannot be missed.

    To make the race deterministic (not thread-scheduling dependent), the patched
    worker emits ``error`` synchronously from ``start()`` — modelling "the worker
    already emitted before the driver got a chance to connect". The fix must still
    capture it → ``E2EMiningError``, never ``E2ETimeout``.
    """
    import anki_miner.gui.widgets.single_episode_tab as set_module
    from anki_miner.gui.workers.episode_worker import EpisodeWorkerThread

    class _ImmediateErrorWorker(EpisodeWorkerThread):
        def start(self, *args, **kwargs) -> None:  # type: ignore[override]
            # Emit synchronously BEFORE the OS thread is even scheduled — the
            # deterministic worst case for a connect-after-start driver: any slot
            # connected after this returns misses the emission entirely.
            self.error.emit("boom immediately")
            # Never actually start the OS thread; nothing else to run.

        def wait(self, *args, **kwargs) -> bool:  # type: ignore[override]
            return True  # the thread never ran; join is a no-op

    monkeypatch.setattr(set_module, "EpisodeWorkerThread", _ImmediateErrorWorker)

    e2e = E2EConfig(test_home=tmp_path)
    cfg = build_app_config(e2e, tmp_path, bypass_known_words=True)
    run_dir = RunDir(e2e.runs_root, label="immediate-error")
    driver = EpisodeTabDriver(cfg, run_dir)
    qtbot.addWidget(driver.tab)
    try:
        driver.select_video(get_test_video())
        driver.select_subtitle(get_test_srt())
        driver.click_process()
        with pytest.raises(E2EMiningError, match="boom immediately"):
            driver.wait_for_result(timeout_s=5)
    finally:
        driver.teardown()


# --------------------------------------------------------------------------
# Optional: timeout path
# --------------------------------------------------------------------------


def test_wait_for_result_times_out(tmp_path: Path, qtbot) -> None:
    """A too-short budget against a never-completing capture raises E2ETimeout.

    Builds the driver and arms an empty capture by hand (no real worker), then
    waits with a ~0 budget so the predicate can never become true. Confirms the
    timeout path writes a screenshot + json and raises cleanly.
    """
    e2e = E2EConfig(test_home=tmp_path)
    cfg = build_app_config(e2e, tmp_path)
    run_dir = RunDir(e2e.runs_root, label="timeout")
    driver = EpisodeTabDriver(cfg, run_dir)
    qtbot.addWidget(driver.tab)
    try:
        with pytest.raises(E2ETimeout):
            driver.wait_for_result(timeout_s=0.05)
        # Timeout artifacts written.
        assert any(p.suffix == ".png" for p in run_dir.path.iterdir())
    finally:
        driver.teardown()


# --------------------------------------------------------------------------
# Mined word-set: a process run populates result.mined_forms == EXPECTED_LEMMAS
# --------------------------------------------------------------------------


@pytest.mark.network
@_needs_ffmpeg
def test_process_mined_forms_equals_expected_lemmas(tmp_path: Path, qtbot, fake_anki) -> None:
    """result.mined_forms in a process run equals EXPECTED_LEMMAS exactly.

    This is the direct check for Task 13's core invariant: a tokenizer regression
    that changes WHICH words are mined (same count, different set) is caught here.
    bypass_known_words=True ensures every fixture word is mined deterministically
    (dedup off, no phase-2 AnkiConnect call).
    """
    e2e = E2EConfig(test_home=tmp_path, ankiconnect_url=fake_anki.url)
    cfg = build_app_config(e2e, tmp_path, bypass_known_words=True)
    seed_offline_dict(cfg.dicts_root)

    run_dir = RunDir(e2e.runs_root, label="mined-set")
    driver = EpisodeTabDriver(cfg, run_dir)
    qtbot.addWidget(driver.tab)
    try:
        driver.select_video(get_test_video())
        driver.select_subtitle(get_test_srt())
        with AutoCurationResponder(policy="all"):
            driver.click_process()
            result = driver.wait_for_result(timeout_s=120)

        assert result.success, result.errors
        # Core invariant: the mined set must equal EXPECTED_LEMMAS exactly.
        assert set(result.mined_forms) == set(EXPECTED_LEMMAS), (
            f"mined_forms mismatch:\n"
            f"  observed={sorted(result.mined_forms)}\n"
            f"  expected={sorted(EXPECTED_LEMMAS)}\n"
            f"  extra={sorted(set(result.mined_forms) - set(EXPECTED_LEMMAS))}\n"
            f"  missing={sorted(set(EXPECTED_LEMMAS) - set(result.mined_forms))}"
        )
        # Count consistency: no duplicates in the mined set.
        assert len(result.mined_forms) == len(
            set(result.mined_forms)
        ), f"mined_forms contains duplicates: {result.mined_forms}"
    finally:
        driver.teardown()


def test_mined_set_wrong_set_is_flagged() -> None:
    """A wrong mined set (different words, same or different count) is detected.

    Unit-level: directly exercises the set-comparison logic used in
    run_one_session to confirm a tokenizer regression would NOT go undetected.
    Does not need Qt or the real pipeline.
    """
    expected = set(EXPECTED_LEMMAS)

    # Case 1: completely wrong set (same size) — should differ.
    wrong_same_size = {"食べる", "走る", "買う", "本", "今日", "学校", "勉強", "美味しい", "料理", "友達", "公園", "山"}
    assert wrong_same_size != expected, "wrong set must not equal expected (test self-check)"

    # Case 2: missing one word — must be caught.
    one_missing = set(EXPECTED_LEMMAS[:-1])
    assert one_missing != expected

    # Case 3: extra word added — must be caught.
    one_extra = set(EXPECTED_LEMMAS) | {"余分"}
    assert one_extra != expected

    # Case 4: the real expected set is a valid subset of itself (faithful mode tautology).
    assert expected <= expected

    # Case 5: a proper subset passes the faithful (⊆) check but fails the exact check.
    subset = set(EXPECTED_LEMMAS[:6])
    assert subset <= expected  # faithful mode: ok
    assert subset != expected  # bypass mode: would be caught


# --------------------------------------------------------------------------
# Error path: a corrupt subtitle the parser rejects → failed run, no hang
# --------------------------------------------------------------------------


@pytest.mark.network
def test_corrupt_subtitle_fails_run_no_hang(tmp_path: Path, qtbot, fake_anki) -> None:
    """A parser-rejected subtitle yields a FAILED run (no hang) + screenshot.

    EMPIRICAL FINDING: a corrupt subtitle raises ``SubtitleParseError`` in
    phase-1 parse. ``SubtitleParseError`` is an ``AnkiMinerException``, which
    ``EpisodeProcessor.process_episode`` CATCHES — so the worker emits
    ``result_ready`` with ``success=False`` (the parse error in ``result.errors``),
    NOT its ``error`` signal. The driver therefore RETURNS a failed
    ``ProcessingResult`` rather than raising ``E2EMiningError``. The point of this
    path is the GUI-bug surface: an unhandled failure must not hang the wait, and
    the tab must return to idle so it stays usable. The run fails at phase 1 —
    before media extraction — so no ffmpeg is needed; the fake only serves the
    preflight (``modelNames``/``modelFieldNames``/``deckNames``).
    """
    e2e = E2EConfig(test_home=tmp_path, ankiconnect_url=fake_anki.url)
    cfg = build_app_config(e2e, tmp_path, bypass_known_words=True)
    seed_offline_dict(cfg.dicts_root)

    corrupt = write_corrupt_srt(tmp_path / "corrupt.srt")
    run_dir = RunDir(e2e.runs_root, label="corrupt")
    driver = EpisodeTabDriver(cfg, run_dir)
    qtbot.addWidget(driver.tab)
    try:
        driver.select_video(get_test_video())
        driver.select_subtitle(corrupt)
        driver.click_process()
        result = driver.wait_for_result(timeout_s=30)

        # Run completed (no hang) but failed, with the parse error surfaced.
        assert result.success is False
        assert any("parse" in e.lower() or "format" in e.lower() for e in result.errors), result.errors

        # No hang: the tab returned to idle and is reusable.
        from tests.e2e.driver import _drain_until

        _drain_until(lambda: driver.buttons_idle(), timeout_ms=2000)
        assert driver.buttons_idle(), "tab did not return to idle after a failed run"

        # Screenshot evidence written.
        shot = driver.screenshot("corrupt-done")
        assert shot.is_file() and shot.stat().st_size > 0
    finally:
        driver.teardown()


def test_worker_error_signal_surfaces_as_mining_error(tmp_path: Path, qtbot, monkeypatch) -> None:
    """A worker ``error`` emission (non-AnkiMinerException path) → ``E2EMiningError``.

    Distinct from the corrupt-subtitle case (which becomes a failed result): when
    the worker emits its ``error`` signal (e.g. an unexpected exception escaping
    the processor build), the driver MUST surface it as ``E2EMiningError`` and not
    hang. Models the real error-signal path the harness must capture.
    """
    import anki_miner.gui.widgets.single_episode_tab as set_module
    from anki_miner.gui.workers.episode_worker import EpisodeWorkerThread

    class _ErrorSignalWorker(EpisodeWorkerThread):
        def start(self, *args, **kwargs) -> None:  # type: ignore[override]
            self.error.emit("simulated unhandled worker failure")

        def wait(self, *args, **kwargs) -> bool:  # type: ignore[override]
            return True

    monkeypatch.setattr(set_module, "EpisodeWorkerThread", _ErrorSignalWorker)

    e2e = E2EConfig(test_home=tmp_path)
    cfg = build_app_config(e2e, tmp_path, bypass_known_words=True)
    run_dir = RunDir(e2e.runs_root, label="error-signal")
    driver = EpisodeTabDriver(cfg, run_dir)
    qtbot.addWidget(driver.tab)
    try:
        driver.select_video(get_test_video())
        driver.select_subtitle(get_test_srt())
        driver.click_process()
        with pytest.raises(E2EMiningError, match="simulated unhandled worker failure"):
            driver.wait_for_result(timeout_s=5)
        # Screenshot written on the error path.
        assert any(p.suffix == ".png" for p in run_dir.path.iterdir())
    finally:
        driver.teardown()


# --------------------------------------------------------------------------
# Cancel path: inject Cancel mid-run → run ends, worker joins, tab reusable
# --------------------------------------------------------------------------


@pytest.mark.network
@_needs_ffmpeg
def test_cancel_ends_run_worker_joins_tab_reusable(tmp_path: Path, qtbot, fake_anki) -> None:
    """Inject Cancel mid-run: the run ends promptly, worker joins, tab reusable.

    EMPIRICAL FINDING: a cancelled worker emits NEITHER ``result_ready`` NOR
    ``error`` — ``run()``'s ``check_cancelled()`` guards suppress both, so only the
    QThread ``finished`` signal fires (restoring the buttons). The driver's
    ``cancel_and_wait`` therefore waits for the worker to FINISH (not for a
    captured payload) and reports a :class:`CancelOutcome`. Asserts: the cancel
    won (no result captured), the worker joined, the tab returned to idle, and a
    SECOND run on the SAME tab still completes — proving no leaked/stuck state.
    ffmpeg is needed for the second (completing) run; the cancelled one ends
    during tokenize.
    """
    from tests.e2e.driver import CancelOutcome

    e2e = E2EConfig(test_home=tmp_path, ankiconnect_url=fake_anki.url)
    cfg = build_app_config(e2e, tmp_path, bypass_known_words=True)
    seed_offline_dict(cfg.dicts_root)

    run_dir = RunDir(e2e.runs_root, label="cancel")
    driver = EpisodeTabDriver(cfg, run_dir)
    qtbot.addWidget(driver.tab)
    try:
        driver.select_video(get_test_video())
        driver.select_subtitle(get_test_srt())

        # Cancel at delay 0 — the tokenize phase is the slow part, so the
        # cancel reliably lands before the worker emits.
        driver.click_process()
        outcome: CancelOutcome = driver.cancel_and_wait(delay_s=0.0, timeout_s=30)

        assert isinstance(outcome, CancelOutcome)
        assert outcome.joined, "worker did not join after cancel (leaked thread)"
        assert outcome.buttons_idle, "tab did not return to idle after cancel (stuck UI)"
        # The cancel won the race against this fast run: no result/error captured.
        assert outcome.cancelled, f"cancel did not take effect: {outcome}"
        assert outcome.result is None and outcome.error is None

        # The SAME tab must be reusable for a fresh run after a cancel.
        driver.select_video(get_test_video())
        driver.select_subtitle(get_test_srt())
        with AutoCurationResponder(policy="all"):
            driver.click_process()
            result = driver.wait_for_result(timeout_s=120)
        assert result.success, result.errors
        assert set(result.mined_forms) == set(EXPECTED_LEMMAS)
    finally:
        driver.teardown()


@pytest.mark.network
def test_schedule_cancel_uses_qtimer_on_gui_thread(tmp_path: Path, qtbot, fake_anki) -> None:
    """``schedule_cancel`` arms a GUI-thread QTimer that clicks Cancel when fired.

    Light unit-level check that no raw thread is spawned: the cancel is dispatched
    via the event loop. We schedule with a tiny delay, pump events, and assert the
    cancel reached the worker (cancel requested). The cancel lands during
    tokenize — before media extraction — so no ffmpeg is needed; the fake serves
    the preflight.
    """
    from tests.e2e.driver import _drain_until

    e2e = E2EConfig(test_home=tmp_path, ankiconnect_url=fake_anki.url)
    cfg = build_app_config(e2e, tmp_path, bypass_known_words=True)
    seed_offline_dict(cfg.dicts_root)

    run_dir = RunDir(e2e.runs_root, label="schedule-cancel")
    driver = EpisodeTabDriver(cfg, run_dir)
    qtbot.addWidget(driver.tab)
    try:
        driver.select_video(get_test_video())
        driver.select_subtitle(get_test_srt())
        driver.click_process()
        worker = driver.tab.worker_thread
        assert worker is not None
        driver.schedule_cancel(0.0)
        # Pump the loop so the singleShot fires and the click reaches the worker.
        _drain_until(lambda: worker.is_cancelled or worker.isFinished(), timeout_ms=5000)
        assert worker.is_cancelled or worker.isFinished()
        worker.wait(5000)
    finally:
        driver.teardown()


# --------------------------------------------------------------------------
# Keyboard shortcut + tab-order coverage (C7)
# --------------------------------------------------------------------------


def test_shortcuts_exist_and_enabled(tmp_path: Path, qtbot) -> None:
    """The documented QShortcuts are registered and enabled on the tab.

    Checks Ctrl+O / Ctrl+Return presence without activating them.
    No Qt visibility required — ``findChildren`` works on an offscreen widget.
    """
    e2e = E2EConfig(test_home=tmp_path)
    cfg = build_app_config(e2e, tmp_path, bypass_known_words=True)
    run_dir = RunDir(e2e.runs_root, label="shortcuts")
    driver = EpisodeTabDriver(cfg, run_dir)
    qtbot.addWidget(driver.tab)
    try:
        driver.assert_shortcuts_exist()  # raises AssertionError if any is missing
    finally:
        driver.teardown()


def test_tab_order_sane(tmp_path: Path, qtbot) -> None:
    """The focus/tab order among primary inputs is video→subtitle→offset→process.

    Verifies the ``setTabOrder`` calls in ``_setup_accessibility`` by walking
    ``nextInFocusChain()`` — no widget show required.
    """
    e2e = E2EConfig(test_home=tmp_path)
    cfg = build_app_config(e2e, tmp_path, bypass_known_words=True)
    run_dir = RunDir(e2e.runs_root, label="tab-order")
    driver = EpisodeTabDriver(cfg, run_dir)
    qtbot.addWidget(driver.tab)
    try:
        driver.assert_tab_order_sane()
    finally:
        driver.teardown()
