"""Main GUI application entry point.

Hidden ``ANKI_MINER_SMOKE`` modes:

* ``youtube``, ``asr``, ``whispercpp``, ``videoocr`` and ``ja``/``ko``/``zh``
  validate frozen dependencies before Qt starts.
* ``asr-absent`` asserts the opposite of ``asr``: the bare bundle reports every
  ASR pack package absent.
* ``dictimport`` imports a generated Yomitan zip with a worker pool: the pool
  re-runs this executable, and each child must become a worker, not an app.
* ``installer`` runs full GUI composition while suppressing optional startup
  work, validates installed-runtime invariants, and writes an atomic result
  marker before exiting.
"""

import atexit
import contextlib
import faulthandler
import importlib.util
import locale
import logging
import os
import platform
import signal
import sys
import threading
import time
import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from functools import wraps
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any, Protocol, cast, runtime_checkable

from PyQt6.QtCore import (
    PYQT_VERSION_STR,
    QT_VERSION_STR,
    QCoreApplication,
    QEvent,
    QLockFile,
    QObject,
    QProcess,
    Qt,
    QThread,
    QTimer,
    pyqtBoundSignal,
)
from PyQt6.QtGui import QAction, QIcon
from PyQt6.QtWidgets import QApplication, QMessageBox, QWidget

from anki_miner import __version__
from anki_miner.config import AnkiMinerConfig, create_default_config
from anki_miner.config import paths as config_paths
from anki_miner.config.paths import ANKI_MINER_HOME
from anki_miner.gui import launch as gui_launch
from anki_miner.gui import restart
from anki_miner.gui.controllers import recovery_controller
from anki_miner.gui.controllers.mining_marker import MiningMarker, mining_task_ids
from anki_miner.gui.controllers.recovery_controller import RecoveryController
from anki_miner.gui.i18n import install_number_locale, install_translators
from anki_miner.gui.launch import _LOG_DATE_FORMAT, _LOG_FORMAT
from anki_miner.gui.launch import get_effective_log_path as _get_effective_log_path
from anki_miner.gui.launch import scrub_pyinstaller_env as _scrub_pyinstaller_env
from anki_miner.gui.main_window import MainWindow, open_log_folder
from anki_miner.gui.presenters import GUIPresenter, GUIProgressCallback
from anki_miner.gui.qt_log_bridge import install_qt_message_handler
from anki_miner.gui.resources import get_resource_dir
from anki_miner.gui.resources.styles.theme import Theme, _clamp_font_scale
from anki_miner.gui.utils.config_manager import GUIConfigManager
from anki_miner.gui.utils.focus_ring import install_keyboard_focus_ring, suspended_keyboard_focus_ring
from anki_miner.gui.utils.fonts import initialize_application_fonts
from anki_miner.gui.utils.profile_store import ProfileStore
from anki_miner.gui.utils.run_off_thread import join_all_off_thread_workers, run_off_thread, still_running
from anki_miner.gui.utils.service_factory import create_youtube_fetcher
from anki_miner.gui.utils.stall_watchdog import (
    cancel_stack_dump,
    dump_stacks_later,
    get_global_stall_count,
    install_stall_watchdog,
)
from anki_miner.gui.widgets.analytics_tab import AnalyticsTab
from anki_miner.gui.widgets.audiobook_tab import AudiobookTab
from anki_miner.gui.widgets.backfill_tab import CardBackfillTab
from anki_miner.gui.widgets.base import ScreenIssue
from anki_miner.gui.widgets.booksync_tab import BookSyncTab
from anki_miner.gui.widgets.condense_tab import CondenseTab
from anki_miner.gui.widgets.deck_filter_tab import DeckFilterTab
from anki_miner.gui.widgets.download_tab import DownloadTab
from anki_miner.gui.widgets.mokuro_tab import MokuroTab
from anki_miner.gui.widgets.readability_tab import ReadabilityTab
from anki_miner.gui.widgets.reading_tab import ReadingTab
from anki_miner.gui.widgets.settings_tab import SettingsTab, make_resource_bundle_actions
from anki_miner.gui.widgets.subtitle_creation_tab import SubtitleCreationTab
from anki_miner.gui.widgets.subtitle_retime_tab import SubtitleRetimeTab
from anki_miner.gui.widgets.subtitles_tab import SubtitlesTab
from anki_miner.gui.widgets.tracks_tab import TracksTab
from anki_miner.gui.widgets.video_ocr_tab import VideoOcrTab
from anki_miner.gui.widgets.video_tab import VideoTab
from anki_miner.gui.widgets.volume_tab import VolumeTab
from anki_miner.gui.widgets.youtube_tab import YouTubeTab
from anki_miner.languages import AVAILABLE_LANGUAGES
from anki_miner.languages.registry import config_language, get_profile
from anki_miner.services.asr.asr_pack_installer import asr_pack_root, ensure_asr_pack_on_syspath
from anki_miner.services.db_backup import (
    PENDING_RESTORE_NAME,
    apply_pending_restore,
    backup_sources,
    backups_root,
    run_daily_backup,
)
from anki_miner.services.language_pack_installer import ensure_language_packs_on_syspath, language_pack_root
from anki_miner.services.startup_store_recovery import run_startup_store_recovery
from anki_miner.services.stats_service import StatsService
from anki_miner.services.validation_service import ValidationService
from anki_miner.utils import alass_resolver, mokuro_resolver
from anki_miner.utils.atomic_io import atomic_write_path
from anki_miner.utils.file_utils import ensure_directory
from anki_miner.utils.i18n import tr_format
from anki_miner.utils.log_hooks import install_process_log_hooks
from anki_miner.utils.logging_ext import capped, log_summary, suppressed

logger = logging.getLogger(__name__)

# Hidden by design: ``anki_miner`` is always DEBUG, so a UI toggle could only
# enable noisy third-party DEBUG and would require config/UI/i18n churn. This
# follows the existing ANKI_MINER_HOME / KEEP_TEMP / SMOKE env-only convention.
_LOG_LEVEL_ENV = "ANKI_MINER_LOG_LEVEL"


@dataclass(frozen=True)
class ComposedApp:
    """Main-window composition needed by the application lifecycle."""

    window: MainWindow
    stats_service: StatsService
    analytics_tab: AnalyticsTab


def available_impersonate_targets(stdout: str) -> list[str]:
    """Usable target rows from yt-dlp's ``--list-impersonate-targets`` output.

    The output is a ``[info]`` banner, a ``Client  OS  Source`` header, a rule of
    dashes, then one row per target — every row ending in ``(unavailable)`` when
    curl_cffi is absent::

        [info] Available impersonate targets
        Client    OS   Source
        ------------------------------------
        Chrome    -    curl_cffi (unavailable)

    Module-level and free of subprocess plumbing so the filter itself is
    testable. It has to be: the original inline version dropped lines on
    ``"unavailable" not in line.lower()``, and "unavailable" is not a substring
    of "Available" — the banner always survived, ``available`` was never empty,
    and the assertion it feeds could not fail. A zipapp asset would have shipped
    with a green smoke.
    """
    rows: list[str] = []
    for line in stdout.splitlines():
        if line.startswith("["):
            continue  # [info] / [debug] banner
        fields = line.split()
        if len(fields) < 3:
            continue  # blank line or the dashed rule
        if fields[0] == "Client":
            continue  # column header
        if "(unavailable)" in line:
            continue
        rows.append(line)
    return rows


def _run_bundled_smoke() -> int:
    """Env-var-gated smoke path for PyInstaller bundle validation.

    Triggered by ANKI_MINER_SMOKE=youtube. The app ships no yt-dlp: it arrives as
    an in-app download into ``ANKI_MINER_HOME/bin/`` with a SHA-256 receipt beside
    it (``services/ytdlp_updater.py``), and ``scripts/bundle_smoke.sh`` seeds
    exactly that slot before running this. No network, no YoutubeDL, no bot
    challenge. Not a CLI surface — the flag is hidden, env-var-only, and exits
    before any Qt init.

    The assertion goes THROUGH the resolver, because the managed slot is what
    production uses and it outranks PATH: a machine with its own yt-dlp installed
    cannot mask the seeded copy, so this is safe on a developer box too. It also
    proves the receipt the updater wrote is one the resolver accepts, which a
    literal-path check could not.
    """
    try:
        import subprocess
        from types import SimpleNamespace

        from anki_miner.utils.bundled_binary import frozen_state
        from anki_miner.utils.ytdlp_resolver import (
            resolve_ytdlp,
            ytdlp_binary_name,
            ytdlp_download_dir,
        )

        # Kept from the old body: without it the leg passes from a source
        # checkout, where the resolver would find a perfectly good yt-dlp and
        # prove nothing about the artifact.
        frozen, _meipass = frozen_state()
        if not frozen:
            raise RuntimeError("not running from a PyInstaller bundle")

        # Unit tests inject a fake truststore; only the real bundle proves its
        # macOS and Linux backends load. Injection fails open, and without it
        # the update check and the yt-dlp install fail certificate verification.
        from anki_miner.gui import launch

        if not launch.TRUSTSTORE_INJECTED:
            raise RuntimeError("System trust store was not injected")

        managed = ytdlp_download_dir() / ytdlp_binary_name()
        # No config is loaded this early; the only field the resolver reads is the
        # override, which a fresh smoke home never has.
        resolved = Path(resolve_ytdlp(SimpleNamespace(ytdlp_location=None)))
        if resolved != managed:
            raise RuntimeError(
                f"resolver returned {resolved}, not the app-managed {managed}. "
                "scripts/bundle_smoke.sh must seed the binary AND its .verified receipt."
            )
        ytdlp = resolved

        version_proc = subprocess.run(
            [str(ytdlp), "--version"],
            capture_output=True,
            text=True,
            timeout=120,
        )
        if version_proc.returncode != 0:
            raise RuntimeError(f"app-managed yt-dlp --version exited {version_proc.returncode}: {version_proc.stderr}")
        lines = (version_proc.stdout or "").strip().splitlines()
        ytdlp_version = lines[0].strip() if lines else ""
        if not ytdlp_version:
            raise RuntimeError("app-managed yt-dlp --version printed nothing")

        # Impersonation is why the standalone build is installed rather than the 3 MB
        # zipapp: yt-dlp's own release builds embed curl_cffi, and YouTube
        # increasingly gates on it. Every target line ends in "(unavailable)" when
        # curl_cffi is absent, so an available target proves it came through.
        targets_proc = subprocess.run(
            [str(ytdlp), "--list-impersonate-targets"],
            capture_output=True,
            text=True,
            timeout=120,
        )
        if targets_proc.returncode != 0:
            raise RuntimeError(
                f"app-managed yt-dlp --list-impersonate-targets exited {targets_proc.returncode}: {targets_proc.stderr}"
            )
        available = available_impersonate_targets(targets_proc.stdout or "")
        if not available:
            raise RuntimeError(
                "app-managed yt-dlp reports no available impersonate targets — curl_cffi is "
                "missing, which means the seed installed a zipapp asset instead of a standalone build"
            )

        # Prove the Pillow JPEG codec survived bundling — reading-tab cards encode
        # manga pages/covers to JPEG (services/reading/images.py). A bare import is
        # not enough: Pillow lazy-loads codecs, so a real encode+decode round-trip
        # is the only way to catch a missing JPEG plugin in the frozen bundle.
        import io

        from PIL import Image

        _jpeg_buf = io.BytesIO()
        Image.new("RGB", (8, 8)).save(_jpeg_buf, "JPEG")
        Image.open(io.BytesIO(_jpeg_buf.getvalue())).convert("RGB").load()
    except Exception as exc:  # noqa: BLE001 — bucket C: pre-Qt smoke reports terminal failure to stderr.
        print(f"BUNDLED_SMOKE_FAIL: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    print(f"BUNDLED_SMOKE_PASS: app-managed yt-dlp {ytdlp_version}")
    return 0


def _run_asr_bundled_smoke() -> int:
    """Env-var-gated smoke path for PyInstaller ASR bundle validation.

    Triggered by ANKI_MINER_SMOKE=asr. Verifies faster-whisper and ctranslate2
    import from the seeded ASR pack (``$ANKI_MINER_HOME/asr_pack``, put on
    sys.path by ensure_asr_pack_on_syspath at the top of main) by calling
    available() and importing WhisperModel. No model download — HF_HUB_OFFLINE
    is honoured by the caller. Not a CLI surface — the flag is hidden,
    env-var-only, and exits before any Qt init.
    """
    from anki_miner.services.asr import _engine

    try:
        if not _engine.available():
            raise RuntimeError("faster-whisper or ctranslate2 not importable from bundle (available() returned False)")
        # Importing the class exercises ctranslate2 native lib resolution.
        _engine.get_whisper_model_cls()
    except Exception as exc:  # noqa: BLE001 — bucket C: pre-Qt smoke reports terminal failure to stderr.
        print(f"BUNDLED_SMOKE_FAIL: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    print("BUNDLED_SMOKE_PASS: asr faster_whisper+ctranslate2 resolved")
    return 0


def _run_asr_pack_absent_bundled_smoke() -> int:
    """Env-var-gated smoke: the BARE bundle must report the ASR engine absent.

    Triggered by ANKI_MINER_SMOKE=asr-absent, in an isolated home with no pack.
    The engine ships as the ASR pack (services/asr/asr_pack.py) and the spec
    excludes every one of its packages — plus hf_xet, excluded but never
    shipped — at Analysis time; this asserts that exclusion held for each of
    them (find_spec None) AND that _engine.available(), the probe the app
    trusts, agrees. It is the guard against the PYZ-halves failure documented
    in release.yml's .deb step: a package stripped after the build leaves its
    pure-Python half in the PYZ, find_spec lies, and the Download button can
    never work. Not a CLI surface — hidden, env-var-only, exits before any Qt
    init.
    """
    from anki_miner.services.asr import _engine
    from anki_miner.services.asr.asr_pack import PACK

    names = [comp.import_name for comp in PACK.components] + ["hf_xet"]
    present = [name for name in names if importlib.util.find_spec(name) is not None]
    if present:
        print(
            f"BUNDLED_SMOKE_FAIL: ASR pack packages importable from the bare bundle: {' '.join(present)}",
            file=sys.stderr,
        )
        return 1
    if _engine.available():
        print("BUNDLED_SMOKE_FAIL: _engine.available() is True in the bare bundle", file=sys.stderr)
        return 1
    print("BUNDLED_SMOKE_PASS: asr pack packages absent from the bare bundle")
    return 0


def _run_dictimport_bundled_smoke() -> int:
    """ANKI_MINER_SMOKE=dictimport: a Yomitan import renders its banks in worker processes in the frozen app.

    The pool spawns this executable again, so the proof is that each child
    becomes a worker (PyInstaller's freeze_support at the top of gui/launch.py)
    rather than a second app. Builds a four-bank zip in a temporary folder and
    imports it there with two workers. Hidden, env-var-only, exits before Qt.
    """
    import json
    import tempfile
    import zipfile
    from pathlib import Path

    from anki_miner.services.dictionary.importers.yomitan_importer import import_yomitan_zip

    banks, rows_per_bank = 4, 50
    with tempfile.TemporaryDirectory(prefix="anki-miner-dictimport-smoke-") as tmp:
        root = Path(tmp)
        zip_path = root / "smoke.zip"
        with zipfile.ZipFile(zip_path, "w") as zf:
            zf.writestr("index.json", json.dumps({"title": "Smoke", "revision": "1", "format": 3}))
            for bank in range(1, banks + 1):
                rows = [[f"語{bank}-{i}", "ご", "", "", 0, [f"sense {i}"], i, ""] for i in range(rows_per_bank)]
                zf.writestr(f"term_bank_{bank}.json", json.dumps(rows, ensure_ascii=False))
        try:
            result = import_yomitan_zip(zip_path, root / "dicts", workers=2)
        except Exception as exc:  # noqa: BLE001 — bucket C: pre-Qt smoke reports terminal failure to stderr.
            print(f"BUNDLED_SMOKE_FAIL: dictimport {type(exc).__name__}: {exc}", file=sys.stderr)
            return 1
    if result.entry_count != banks * rows_per_bank:
        print(
            f"BUNDLED_SMOKE_FAIL: dictimport stored {result.entry_count} of {banks * rows_per_bank} rows",
            file=sys.stderr,
        )
        return 1
    print(f"BUNDLED_SMOKE_PASS: dictimport rendered {banks} term banks in 2 worker processes")
    return 0


#: The line the videoocr smoke renders and must read back exactly.
_VIDEO_OCR_SMOKE_TEXT = "こんにちは"


def _run_video_ocr_bundled_smoke() -> int:
    """ANKI_MINER_SMOKE=videoocr: the seeded onnxruntime pack and OCR models read real text in the frozen app.

    bundle_smoke.sh copies the seed into $ANKI_MINER_HOME/{onnx_pack,ocr_models}, the
    default config's paths. A line rendered with the bundled Japanese font goes through
    the whole read path (detect, recognise, cleanup) and must come back exactly, so no
    copyrighted crop is committed. Exits before Qt init.
    """
    from anki_miner.services.ocr import MOKURO_DRIVER

    # The managed mokuro Python runs these two from disk for Manga OCR in recogniser
    # languages, so the spec ships them as data files; only a frozen build can lose them.
    if not (MOKURO_DRIVER.is_file() and MOKURO_DRIVER.with_name("paddle_rec.py").is_file()):
        print("BUNDLED_SMOKE_FAIL: mokuro driver files missing", file=sys.stderr)
        return 1
    try:
        import numpy as np
        from PIL import Image, ImageDraw, ImageFont

        from anki_miner.services.video_ocr.scanner import read_region_text

        font = ImageFont.truetype(str(get_resource_dir() / "fonts" / "NotoSansJP-Regular.otf"), 40)
        image = Image.new("RGB", (640, 120), (90, 90, 90))
        ImageDraw.Draw(image).text(
            (40, 30), _VIDEO_OCR_SMOKE_TEXT, font=font, fill=(255, 255, 255), stroke_width=3, stroke_fill=(0, 0, 0)
        )
        text = read_region_text(AnkiMinerConfig(), np.ascontiguousarray(np.asarray(image)[:, :, ::-1]))
    except Exception as exc:  # noqa: BLE001 — bucket C: pre-Qt smoke reports terminal failure to stderr.
        print(f"BUNDLED_SMOKE_FAIL: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    if text != _VIDEO_OCR_SMOKE_TEXT:
        print(f"BUNDLED_SMOKE_FAIL: videoocr read {text!r}, expected {_VIDEO_OCR_SMOKE_TEXT!r}", file=sys.stderr)
        return 1
    print("BUNDLED_SMOKE_PASS: videoocr read a rendered line through the onnxruntime pack and meikiocr models")
    return 0


#: One line per mining language for the bundled language smoke. Short, real
#: sentences: the point is that the tokenizer's packaged data files survived
#: PyInstaller, which only a real segmentation proves. Frozen legacy: this
#: dict never grows past ja/ko/zh (test_ko_smoke_leg.py pins membership) — new
#: languages ship their line on the profile (``LanguageProfile.smoke_sentence``)
#: and the lookup below falls back to it.
_LANGUAGE_SMOKE_LINES: dict[str, str] = {
    "ja": "今日は良い天気ですね。",
    "zh": "我今天早上吃了三个苹果。",
    "ko": "학생이 밥을 먹었어요.",
}

#: Capabilities whose reading is read out of an installed DICTIONARY rather than derived by the
#: engine: ru/uk's stressed headword (S24) and Hebrew's vocalised headword (F.2). The bundled smoke
#: seeds engine packs and never a dictionary, so for these an empty reading is correct and the
#: reading check below would fail every release. Not a language-code branch: a profile declares
#: which kind of reading it has.
_DICTIONARY_ATTESTED_READING = frozenset({"stress_marks", "vocalised_reading"})


def _run_language_bundled_smoke(code: str) -> int:
    """Env-var-gated smoke path for a mining language's frozen tokenizer stack.

    Triggered by ANKI_MINER_SMOKE=ja|ko|zh. Builds the profile, prewarms its
    tokenizer, and parses one line — frozen data-file collection failures
    (jieba's dict.txt, pypinyin's phrase data, unidic, the kiwi model) manifest
    only in a bundle, and only a real parse walks them. Not a CLI surface: the
    flag is hidden, env-var-only, and exits before any Qt init.
    """
    from anki_miner.config import AnkiMinerConfig
    from anki_miner.languages.registry import get_profile
    from anki_miner.languages.switching import switch_language
    from anki_miner.languages.tagger_provider import get_tagger
    from anki_miner.models.reading import ReadingUnit

    try:
        profile = get_profile(code)
        line = _LANGUAGE_SMOKE_LINES.get(code) or profile.smoke_sentence
        if not line:
            raise RuntimeError(f"no bundled smoke line for language {code!r}")
        config = AnkiMinerConfig() if code == "ja" else switch_language(AnkiMinerConfig(), code)
        get_tagger(code)
        parser = profile.create_parser(config)
        words, _index, _counts = parser.parse_text_units(
            [ReadingUnit(text=line, index=0, location_label="smoke")], False
        )
        if not words:
            raise RuntimeError(f"{code}: tokenizer produced no words for the smoke line")
        # A DICTIONARY-attested reading legitimately comes back empty here: the smoke home installs
        # the language's engine pack but never a dictionary. Every other reading is engine-derived,
        # so an empty one there means the reading seam is wired but dead — which is what this check
        # is for.
        if (
            profile.reading is not None
            and not (profile.capabilities & _DICTIONARY_ATTESTED_READING)
            and not any(w.expression_reading for w in words)
        ):
            raise RuntimeError(f"{code}: reading support produced no reading")
        # Exercises the lookup strategy's data too (OpenCC's dictionaries for zh).
        profile.lookup.candidates(words[0].mined_form, words[0].orth_base, None)
        print(f"BUNDLED_SMOKE_PASS: language {code} tokenized {len(words)} words")
    except Exception as exc:  # noqa: BLE001 — bucket C: pre-Qt smoke reports terminal failure to stderr.
        # The chained cause is the whole diagnosis here: the failure surfaces as
        # get_tagger's flat "No tokenizer registered", raised FROM the
        # ModuleNotFoundError that names the module the bundle is missing. CI
        # only ever sees this line, so it carries both.
        detail = f"{type(exc).__name__}: {exc}"
        if exc.__cause__ is not None:
            detail += f" (cause: {type(exc.__cause__).__name__}: {exc.__cause__})"
        print(f"BUNDLED_SMOKE_FAIL: {detail}", file=sys.stderr)
        return 1
    return 0


def _run_whispercpp_bundled_smoke() -> int:
    """Env-var-gated smoke path for PyInstaller whisper.cpp (Vulkan) validation.

    Triggered by ANKI_MINER_SMOKE=whispercpp. It exercises the REAL runtime import
    chain the Vulkan engine takes: ``import pywhispercpp.model`` (via
    get_whisper_cpp_model_cls), which transitively imports pywhispercpp.constants
    (-> platformdirs) and pywhispercpp.utils (-> requests, tqdm) at module load.
    A missing transitive runtime dep (e.g. platformdirs absent from the bundle
    env) raises here, so this catches what the ctypes-only Vulkan probe and the
    filesystem ggml-vulkan find cannot.

    When ANKI_MINER_SMOKE_GGML_MODEL points at an existing ggml acoustic file this
    ALSO registers the ggml DL backends (ensure_ggml_backends_loaded — the DEFECT-1
    fix) and constructs a pywhispercpp Model + runs a minimal decode over a short
    silent buffer. The Model is built with GPU DISABLED (context_params
    use_gpu=False) so it never enumerates Vulkan devices — on the ICD-less CI
    runner enumeration C-aborts. With GPU off the decode runs on the libggml-cpu
    backend, which is exactly what catches DEFECT 1 (no ggml_backend_load_all ->
    SIGABRT on first Model) and DEFECT 2 (libggml-cpu not bundled -> no CPU
    backend). With no model path the decode is skipped (import/loadability only)
    so CI stays green when the release job ships no ggml model.

    Not a CLI surface — the flag is hidden, env-var-only, and exits before any
    Qt init.
    """
    from anki_miner.services.asr import _engine

    model_path = os.environ.get("ANKI_MINER_SMOKE_GGML_MODEL")
    will_decode = bool(model_path and os.path.isfile(model_path))
    try:
        if not _engine.whisper_cpp_available():
            raise RuntimeError(
                "pywhispercpp + ggml-vulkan not available from bundle (whisper_cpp_available() returned False)"
            )
        # DEFECT-1 fix: register the ggml DL backends (cpu + vulkan) BEFORE importing
        # pywhispercpp, so its extension binds THIS (populated) libggml instance rather
        # than loading a second copy via its RUNPATH (else whisper reads an empty
        # registry and GGML_ASSERT(device) aborts on Model()). Only needed when we go
        # on to construct a Model.
        if will_decode:
            _engine.ensure_ggml_backends_loaded()
        # The real runtime import path: pulls pywhispercpp.model and its
        # platformdirs/requests/tqdm transitive imports.
        model_cls = _engine.get_whisper_cpp_model_cls()
    except Exception as exc:  # noqa: BLE001 — bucket C: pre-Qt smoke reports terminal failure to stderr.
        print(f"BUNDLED_SMOKE_FAIL: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1

    if not will_decode:
        # No acoustic model available: import/loadability only, as before.
        print("BUNDLED_SMOKE_PASS: whispercpp pywhispercpp.model import resolved (decode skipped — no ggml model)")
        return 0

    assert model_path is not None  # narrowed by will_decode (env set + file exists)
    try:
        import numpy as np  # noqa: PLC0415  (numpy ships in the [asr] frozen env)

        # GPU DISABLED: use_gpu=False keeps the Model on the CPU backend and skips
        # Vulkan device enumeration, which C-aborts on the ICD-less CI runner. This
        # forces the exact libggml-cpu path DEFECT 2 must bundle; the construct is
        # the call that SIGABRTs today when DEFECT 1 regresses.
        model = model_cls(model_path, context_params={"use_gpu": False})
        # 1 s of silence @ 16 kHz float32 mono; language ja + no_context mirror the
        # real cpp decode params. No VAD (no silero file needed in the smoke).
        audio = np.zeros(16000, dtype=np.float32)
        model.transcribe(audio, language="ja", no_context=True)
    except Exception as exc:  # noqa: BLE001 — bucket C: pre-Qt smoke reports terminal failure to stderr.
        print(f"BUNDLED_SMOKE_FAIL: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    print("BUNDLED_SMOKE_PASS: whispercpp pywhispercpp.model construct+decode resolved (CPU backend)")
    return 0


class _OwnerOnlyRotatingFileHandler(RotatingFileHandler):
    def _open(self):
        Path(self.baseFilename).touch(mode=0o600, exist_ok=True)
        if os.name == "posix":
            os.chmod(self.baseFilename, 0o600)
        return super()._open()


#: Native-crash sink. Separate from ``anki_miner.log`` on purpose — see
#: :func:`_enable_faulthandler`. Collected into the diagnostics bundle.
CRASH_LOG_NAME = "anki_miner.crash"

#: Kept for the life of the process: faulthandler holds the raw fd, so letting
#: the stream be garbage-collected would leave it writing into a closed
#: descriptor (or, worse, whichever file later claims that number).
_crash_stream: Any = None


def crash_stream() -> Any:
    """Return the open native-crash stream, or None if it could not be opened."""
    return _crash_stream


def _enable_faulthandler(crash_path: Path) -> None:
    """Route native crashes (SIGSEGV/SIGABRT/SIGBUS/SIGILL/SIGFPE) to a file.

    Python's own traceback machinery never runs for these: the process is simply
    gone, which is exactly how a GL-driver abort inside ``QOpenGLWidget``
    presented in the field — eight identical deaths and not one line in the log
    explaining any of them.

    A DEDICATED file, never the rotating log stream: ``RotatingFileHandler``
    closes and reopens its file on rollover while ``faulthandler`` keeps the raw
    fd, so after the first rollover the handler would write into whatever now
    owns that descriptor.

    Any previous contents are folded into the normal log first (see
    :func:`_fold_previous_crash`), so a user who sends only ``anki_miner.log``
    still ships the native stack.

    On POSIX the same stream is armed for ``SIGUSR1``: ``kill -USR1 <pid>``
    dumps every thread's stack into ``anki_miner.crash`` without touching the
    process otherwise. That is the only way to see what a wedged app is doing
    when the GUI thread is blocked and the stall watchdog's own report has
    already scrolled past — the user runs one command and sends the file.
    ``chain=False``: nothing else wants SIGUSR1 here, and chaining Python's
    default (terminate) would kill the app the dump was requested to diagnose.
    """
    global _crash_stream
    if _crash_stream is not None:
        return
    try:
        crash_path.parent.mkdir(parents=True, exist_ok=True)
        _fold_previous_crash(crash_path)
        # noqa SIM115: deliberately never closed. faulthandler holds the raw fd
        # for the life of the process — a context manager would close it and
        # leave the handler writing into a recycled descriptor.
        _crash_stream = open(crash_path, "a", buffering=1, encoding="utf-8", errors="replace")  # noqa: SIM115
        faulthandler.enable(file=_crash_stream, all_threads=True)
        _register_stack_dump_signal(_crash_stream)
    except Exception:  # noqa: BLE001 — bucket A: boot continues without native-crash capture.
        _crash_stream = None
        # WARNING, not DEBUG: without this sink a later native crash leaves no
        # trace at all, and the DEBUG line was invisible at the root's default
        # level — the loss was silent exactly when it mattered.
        logger.warning("Could not enable faulthandler; native crashes will not be captured", exc_info=True)


def _register_stack_dump_signal(stream: Any) -> None:
    """Arm ``SIGUSR1`` for an on-demand all-thread stack dump, where supported.

    Absent on Windows (no ``SIGUSR1``, no ``faulthandler.register``), which is
    why this is a probe rather than a call: a missing signal must not cost the
    native-crash sink that was just opened successfully.
    """
    register = getattr(faulthandler, "register", None)
    sigusr1 = getattr(signal, "SIGUSR1", None)
    if register is None or sigusr1 is None:
        return
    with suppressed(logger, "SIGUSR1 stack dump registration"):
        register(sigusr1, file=stream, all_threads=True, chain=False)


def _fold_previous_crash(crash_path: Path) -> None:
    """Log a previous session's native stack, then rotate the crash file.

    The crash file is written by a process that is already dying, so nothing
    reports it at the time. Folding it into ``anki_miner.log`` at the next start
    is what puts it in front of whoever reads the log — and in the diagnostics
    bundle, which is usually all a maintainer gets.
    """
    try:
        previous = crash_path.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return
    if not previous:
        return
    logger.error("Previous session ended in a native crash:\n%s", previous)
    # The stack is already logged above; a failed rotate only risks re-reporting
    # it next launch, never losing it. (bucket A)
    with contextlib.suppress(OSError):
        crash_path.replace(crash_path.with_suffix(crash_path.suffix + ".1"))


def _configure_logging(log_path: Path) -> None:
    """Attach (or re-point) a RotatingFileHandler on the root logger.

    Called from main() so all modules that already call
    ``logging.getLogger(__name__)`` have their records captured to disk.
    The 16 MiB active file plus five backups uses at most ~96 MiB. Sixteen MiB
    keeps one full high-coverage batch readable in the active file or active +
    ``.1``; a 2 MB ring could overwrite the session boundary several times in
    one run. The per-record prefix — module, source line, thread name and
    milliseconds — identifies the exact logging statement, the thread that ran
    it and its order within a second, at about 20% extra line length.

    Idempotent: a handler attached by a previous call is removed and replaced,
    so calling this twice — bootstrap default-path → config-path re-point (F3),
    or a second ``main()``/in-process re-launch (test/E2E harness) — never stacks
    handlers writing each record N times (F5).
    """
    log_path = Path(log_path)  # tolerate a str caller; .parent below needs a Path
    root = logging.getLogger()
    old_sinks = [existing for existing in root.handlers if getattr(existing, "_anki_miner_sink", False)]
    handler: _OwnerOnlyRotatingFileHandler | None = None
    try:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        handler = _OwnerOnlyRotatingFileHandler(
            log_path,
            maxBytes=16 * 1024 * 1024,
            backupCount=5,
            encoding="utf-8",
            delay=False,
        )
        handler.setLevel(logging.DEBUG)
        handler._anki_miner_sink = True  # type: ignore[attr-defined]  # sentinel for idempotent replacement
        handler.setFormatter(logging.Formatter(_LOG_FORMAT, datefmt=_LOG_DATE_FORMAT))
        root.addHandler(handler)
    except Exception:  # noqa: BLE001 — bucket A: boot continues on the retained log sink.
        if handler is not None:
            handler.close()
        logger.warning("Failed to configure log at %s; keeping existing log sink", log_path, exc_info=True)
        return

    # Root defaults to WARNING so third-party libs (yt-dlp, fugashi, …) only
    # write WARNING+; the hidden env override exists for developer diagnostics.
    # The project namespace remains pinned to full DEBUG coverage either way.
    # A record must clear both its logger's effective level AND the handler's
    # level — setting the handler to DEBUG here means the handler itself never
    # silences anything; filtering happens at the logger level.
    requested_level = os.environ.get(_LOG_LEVEL_ENV, "").strip().upper()
    root.setLevel(logging.getLevelNamesMapping().get(requested_level, logging.WARNING))
    logging.getLogger("anki_miner").setLevel(logging.DEBUG)
    for existing in old_sinks:
        root.removeHandler(existing)
        try:
            existing.close()
        except Exception:  # noqa: BLE001 — bucket A: stale sink cleanup failed and is reported.
            logger.warning("Failed to close replaced log sink", exc_info=True)


def get_effective_log_path() -> Path:
    """Return the active sink path, including any retained early fallback."""
    return _get_effective_log_path(ANKI_MINER_HOME / "anki_miner.log")


#: Set by :func:`_log_session_boundary` and repeated on the ``Session end``
#: record, so one grep pairs a start with its end even in a log that several
#: runs of the app have appended to.
SESSION_ID: str = ""

#: Monotonic stamp the session's uptime is measured from. Set at import so a
#: crash before the boundary still reports a plausible number.
_SESSION_STARTED: float = time.monotonic()

_SESSION_ENDED = False


def _log_session_end(exit_code: int | None = None, *, reason: str) -> None:
    """Write the one ``Session end`` receipt for this process.

    Registered with ``atexit`` and also called explicitly once ``app.exec()``
    returns; the first call wins, so a clean quit reports ``exec-returned`` with
    the real exit code rather than the later, blinder ``atexit`` one.

    The absence of this record is itself the diagnosis: two ``Session start``
    lines with nothing between them mean the process was killed, the machine
    went down, or a native crash took it — none of which run Python again.

    ``threads`` is the census a long-lived session is judged on. A daemon thread
    is marked with ``*``; a run of these records across a ten-hour session is
    what shows a worker class that never joins.
    """
    global _SESSION_ENDED
    if _SESSION_ENDED:
        return
    _SESSION_ENDED = True
    with suppressed(logger, "session end record"):
        threads = capped(f"{thread.name}{'*' if thread.daemon else ''}" for thread in threading.enumerate())
        log_summary(
            logger,
            "Session end",
            session_id=SESSION_ID,
            reason=reason,
            exit_code=exit_code,
            uptime_s=round(time.monotonic() - _SESSION_STARTED, 1),
            stalls=get_global_stall_count(),
            threads=threads,
        )


def _chain_counts(chain: object) -> str:
    """Render ``<enabled>/<total>`` for one resource chain."""
    entries = list(chain) if isinstance(chain, (list, tuple)) else []
    return f"{sum(1 for entry in entries if getattr(entry, 'enabled', False))}/{len(entries)}"


def _log_effective_config(config: Any) -> None:
    """Record the settings that decide what a run produces.

    Not the whole config: this is the subset every support thread turns on.
    ``note_type`` plus the mapped ``fields`` separate the Backfill-shaped
    reports ("nothing was written") from real failures in one line, and the
    four chain counts answer "is any dictionary, frequency, pitch or audio
    source even enabled" before a single lookup line is read.

    Only MAPPED field keys are listed — an empty field name is how a feature is
    switched off in this app, so listing the unmapped ones would make every
    install look identically configured.
    """
    with suppressed(logger, "effective config record"):
        from anki_miner.services._ankiconnect import redact_ankiconnect_url

        fields = capped(sorted(key for key, name in dict(config.anki_fields).items() if name))
        log_summary(
            logger,
            "Config effective",
            language=config.language,
            ui_language=config.ui_language,
            deck=config.anki_deck_name,
            note_type=config.anki_note_type,
            fields=fields,
            dicts=_chain_counts(config.dictionary_chain),
            freqs=_chain_counts(config.frequency_chain),
            pitch=_chain_counts(config.pitch_chain),
            audio=_chain_counts(config.expression_audio_chain),
            dicts_root=config.dicts_root,
            ankiconnect=redact_ankiconnect_url(config.ankiconnect_url),
            theme=config.theme,
            zoom=config.ui_zoom,
            asr=f"{config.asr_model}/{config.asr_device}",
            log=config.log_path,
        )


def _log_home_fallback() -> None:
    """Warn when config, logs and caches were relocated out of the real home.

    A failing ``Path.home()`` silently moves the whole application directory
    into the system temp dir, which a reboot clears. The install then looks
    empty — no dictionaries, no known words, no settings — with nothing in the
    log to say why, which is the single most confusing state this app has.
    Either bootstrap may have resolved the home first, so both record a reason.
    """
    reason = config_paths.HOME_FALLBACK_REASON or getattr(gui_launch, "HOME_FALLBACK_REASON", None)
    if not reason:
        return
    logger.warning(
        "Home directory unavailable (%s); home and log relocated to %s",
        reason,
        ANKI_MINER_HOME,
    )


def _log_session_boundary() -> None:
    """Write one searchable boundary after final log-sink selection."""
    global SESSION_ID, _SESSION_STARTED
    sinks = [handler for handler in logging.getLogger().handlers if getattr(handler, "_anki_miner_sink", False)]
    if sinks:
        logging.getLogger("anki_miner").setLevel(logging.DEBUG)
        for handler in sinks:
            handler.setLevel(logging.DEBUG)

    failed_fields: list[str] = []

    def _probe(field: str, value: Callable[[], object], default: object = "") -> object:
        try:
            return value()
        except Exception:  # noqa: BLE001 — bucket A: aggregated into one WARNING after the loop.
            # Header metadata is diagnostic-only and must never block the
            # session boundary or application boot, so a failed probe is
            # recorded by field name rather than raised or logged per probe.
            failed_fields.append(field)
            return default

    def _system_locale() -> str:
        language, encoding = locale.getlocale()
        return ".".join(part for part in (language, encoding) if part) or os.environ.get("LANG", "")

    active_sink = sinks[-1] if sinks else None
    session_id = _probe("session_id", lambda: uuid.uuid4().hex[:8])
    version = _probe("version", lambda: __version__)
    platform_name = _probe("platform", platform.platform)
    frozen = _probe("frozen", lambda: bool(getattr(sys, "frozen", False)), False)
    pid = _probe("pid", os.getpid, 0)
    python_version = _probe("python", platform.python_version)
    qt_version = _probe("qt", lambda: QT_VERSION_STR)
    pyqt_version = _probe("pyqt", lambda: PYQT_VERSION_STR)
    executable = _probe("exe", lambda: sys.executable)
    home = _probe("home", lambda: ANKI_MINER_HOME)
    log_path = _probe("log", get_effective_log_path)
    locale_name = _probe("locale", _system_locale, os.environ.get("LANG", ""))
    argv_count = _probe("argv_n", lambda: len(sys.argv), 0)
    max_bytes = _probe("maxbytes", lambda: getattr(active_sink, "maxBytes", 0), 0)
    backups = _probe("backups", lambda: getattr(active_sink, "backupCount", 0), 0)
    logger.info(
        "Session start session_id=%s version=%s platform=%s frozen=%s pid=%s "
        "python=%s qt=%s pyqt=%s exe=%s home=%s log=%s locale=%s argv_n=%s maxbytes=%s backups=%s",
        session_id,
        version,
        platform_name,
        frozen,
        pid,
        python_version,
        qt_version,
        pyqt_version,
        executable,
        home,
        log_path,
        locale_name,
        argv_count,
        max_bytes,
        backups,
    )
    SESSION_ID = str(session_id)
    _SESSION_STARTED = time.monotonic()
    if failed_fields:
        logger.warning("Session header degraded: fields=%s", ",".join(failed_fields))
    _log_home_fallback()


# Whether THIS process's _apply_ui_zoom is the one that put QT_SCALE_FACTOR
# into os.environ, as opposed to inheriting a user's own external override.
# _relaunch_if_requested reads this: QProcess.startDetached hands the child our
# whole os.environ verbatim, so an app-set value would otherwise freeze every
# restarted child at the zoom THIS process booted with — the child's own
# _apply_ui_zoom sees the var already present and returns early, never reading
# the freshly-saved ui_zoom the user just picked. A genuine user override has
# no such source to re-derive from, so it must still be inherited.
_qt_scale_factor_set_by_app = False


def _apply_ui_zoom(config: AnkiMinerConfig | None) -> None:
    """Inject the whole-UI zoom factor as ``QT_SCALE_FACTOR``.

    Qt reads ``QT_SCALE_FACTOR`` only once, when the first ``QApplication`` is
    constructed, which is why this must run before that and why the setting is
    restart-to-apply. An explicit user-set env override wins (we never clobber
    it), and the no-op 1.0 case is left unset so the env stays clean.
    """
    global _qt_scale_factor_set_by_app
    if config is None:
        # Config failed to load at startup — leave the env untouched so Qt uses
        # its default 1.0 scale rather than crashing the whole app over zoom.
        return
    if "QT_SCALE_FACTOR" in os.environ:
        return
    if config.ui_zoom != 1.0:
        os.environ["QT_SCALE_FACTOR"] = repr(float(config.ui_zoom))
        _qt_scale_factor_set_by_app = True


def _dev_text_scale() -> float:
    """Read the dev-only text-scale override from ``ANKI_MINER_TEXT_SCALE``.

    Zoom is the only user-facing interface-size control (the removed
    ``ui_font_scale`` config field had no setting left to drive it from). This
    env var is what is left for tooling that still needs to stress text at a
    scale independent of Zoom — the UI atlas hostile cell renders at 1.5x text
    (``scripts/ui_atlas/isolation.py``). Absent or malformed values fall back
    to 1.0; the result is clamped the same way ``Theme.set_font_scale`` clamps.
    """
    raw = os.environ.get("ANKI_MINER_TEXT_SCALE")
    if raw is None:
        return 1.0
    try:
        value = float(raw)
    except ValueError:
        return 1.0
    return _clamp_font_scale(value)


def _configure_qt_application_policy() -> None:
    """Set the Qt-wide policies that only take effect before ``QApplication``.

    ``AA_UseStyleSheetPropagationInWidgetStyles`` is the load-bearing one.
    Measured in Qt 6.11: *any* non-empty application stylesheet freezes palette
    propagation completely — even a rule that matches nothing at all. A
    ``QApplication.setPalette()`` afterwards reaches no already-polished widget,
    so everything ``Theme.build_palette()`` assembles stays inert until the next
    full repolish. This attribute is the only thing that unfreezes it.

    It is verified pixel-identical on the real composed window across all 29
    shipped themes, so it changes nothing on screen today. What it buys is the
    precondition for a palette-only theme apply (decision D39-C): without it,
    dropping the stylesheet re-install would simply stop themes working.
    """
    QApplication.setHighDpiScaleFactorRoundingPolicy(Qt.HighDpiScaleFactorRoundingPolicy.PassThrough)
    QApplication.setAttribute(Qt.ApplicationAttribute.AA_UseStyleSheetPropagationInWidgetStyles, True)


def _ensure_default_dicts_root(config: AnkiMinerConfig | None) -> None:
    """Create the default ``dicts_root`` so a clean install starts valid.

    Nothing else creates ``~/.anki_miner/dicts`` before the first dictionary
    import, so on a clean install the Settings → Dictionaries storage-folder
    selector renders a red "Folder not found" border until then (Issue #100).

    Deliberately limited to the DEFAULT location: a user-relocated
    ``dicts_root`` (e.g. an external drive) that is missing/unmounted must
    stay visibly invalid — eagerly creating it here would plant a phantom
    local directory at the mount point and mask the misconfiguration.
    Creation failure only warns; it must never block boot.
    """
    if config is None:
        return
    if config.dicts_root != ANKI_MINER_HOME / "dicts":
        return
    try:
        ensure_directory(config.dicts_root)
    except OSError:
        logger.warning("Could not create default dicts_root at %s", config.dicts_root, exc_info=True)


def _acquire_instance_lock(
    lock_path: Path,
    on_conflict: Callable[[], bool],
) -> tuple[QLockFile | None, bool]:
    """Try to take the single-instance lock; ask ``on_conflict`` on failure.

    Two concurrent app processes share ``known_words.db``/``stats.db`` (both
    default rollback-journal sqlite), so a second instance risks
    "database is locked" errors and lost writes — the reporter's log shows a
    double launch (Issue #100). The guard WARNS, never hard-blocks:
    ``on_conflict()`` (production: a QMessageBox) returns True to proceed
    anyway, so a stale-detection false positive can never lock users out.

    Returns ``(lock_or_None, proceed)``. The caller must keep the returned
    lock referenced for the process lifetime; it is released on exit.
    """
    lock = QLockFile(str(lock_path))
    # A crashed instance leaves a lock QLockFile auto-reclaims once its PID is
    # gone (built-in stale detection); 0 ms try = never block startup.
    if lock.tryLock(0):
        # instance.lock is free, but a window started past this same warning
        # never took it: its marker is the only sign it is still open. Give the
        # lock back either way, so continuing does not run store repair or the
        # recovery offer beside that window.
        if not _live_window_marker(lock_path.parent):
            return lock, True
        lock.unlock()
    return None, on_conflict()


#: Every window holds a lock file of its own under this prefix for its
#: lifetime — including one started past the "already running" warning, which
#: holds no instance.lock. ``--api mine`` runs beside a live one while its window
#: is idle; every other command-line and API run refuses (cli/entry.py acquire_run_lock).
WINDOW_MARKER_PREFIX = "instance.window-"


def _hold_window_marker(home: Path) -> QLockFile | None:
    """This window's own lock file, so other Anki Miner processes can see it.

    Taken once, at boot, under a name holding this process's PID. A file
    already there was left by an earlier process that had this PID; QLockFile
    takes that PID for alive (it is this process) until the file passes its
    stale time, so the leftover is removed and the marker taken again.
    """
    path = home / f"{WINDOW_MARKER_PREFIX}{os.getpid()}.lock"
    marker = QLockFile(str(path))
    if marker.tryLock(0):
        return marker
    if marker.error() == QLockFile.LockError.LockFailedError:
        logger.warning("Window marker %s was left by an earlier process with this PID; replacing it", path)
        if marker.removeStaleLockFile() and marker.tryLock(0):
            return marker
    logger.warning(
        "Window marker %s not taken (%s): other Anki Miner processes cannot see this window", path, marker.error()
    )
    return None


def _release_window_marker(app: QApplication) -> None:
    """Remove this window's marker file once the event loop has returned.

    QLockFile removes its file only when unlocked or destroyed, and a wrapper
    still referenced from the QApplication at interpreter exit is never
    destroyed, so without this every session left its marker behind.
    """
    marker = getattr(app, "_window_marker", None)
    if marker is not None:
        marker.unlock()


def _live_window_marker(home: Path) -> bool:
    """Whether another Anki Miner window holds its marker under ``home``.

    A window started past the "already running" warning holds no
    instance.lock, only its marker, so instance.lock alone can be free while a
    window is open. A dead process's marker is removed on the way, the same
    probe cli/entry.py's busy check uses.
    """
    own = f"{WINDOW_MARKER_PREFIX}{os.getpid()}.lock"
    for path in sorted(home.glob(f"{WINDOW_MARKER_PREFIX}*.lock")):
        if path.name == own:
            continue
        probe = QLockFile(str(path))
        if probe.tryLock(0):
            probe.unlock()  # a dead process's marker: tryLock reclaimed it, unlock removes it
            continue
        return True
    return False


def _relaunch_if_requested(app: QApplication) -> None:
    """Start the replacement process, if a restart was asked for (D39b-A).

    Called only after ``app.exec()`` has returned, so the parent has already
    completed its ordinary shutdown: settings flushed, workers cancelled and
    joined, dictionaries released, config saved. The single-instance lock is
    held for the process lifetime, so it is released here — before the child is
    spawned — and the child therefore never meets a second-instance prompt and
    never shares a live sqlite handle with us.

    Failure is silent-but-logged on purpose: the user asked to restart, the app
    is already closing, and there is no window left to report into.

    For an in-place Windows update the program is the installer (gui/restart.py
    request_restart).
    """
    if not restart.restart_requested():
        return
    # Read the command BEFORE consuming the intent: clearing also drops the
    # override, and the Windows update would then relaunch the old app
    # instead of running its installer.
    command = restart.relaunch_command()
    restart.clear_restart_request()
    if command is None:
        logger.warning("Restart was requested but the executable could not be resolved")
        return
    program, arguments = command
    lock = getattr(app, "_instance_lock", None)
    if lock is not None:
        lock.unlock()
    # The child counts a live window marker as a running instance, so ours goes
    # too, or the restarted app warns about its own parent.
    _release_window_marker(app)
    if _qt_scale_factor_set_by_app:
        # QProcess.startDetached inherits this process's environment verbatim,
        # so a value THIS process's own _apply_ui_zoom wrote must not ride
        # along — it would freeze the child at the zoom we booted with instead
        # of the freshly-saved one it re-derives on its own. A genuine user
        # override never reaches this branch (the flag is only set when
        # _apply_ui_zoom itself wrote the var) and is inherited untouched.
        os.environ.pop("QT_SCALE_FACTOR", None)
    if getattr(sys, "frozen", False):
        # Our environment still carries the bootloader's _PYI_* markers, while
        # _scrub_pyinstaller_env has removed the bundle library path. Without
        # this flag the child takes itself for a worker of this process, skips
        # its library-path setup, and bundled libs such as libxcb-cursor stop
        # resolving (the same failure launch._reexec_via_launcher guards).
        os.environ["PYINSTALLER_RESET_ENVIRONMENT"] = "1"
    if not QProcess.startDetached(str(program), list(arguments)):
        logger.warning("Restart was requested but launching %s failed", program)


def _confirm_second_instance(parent: QWidget | None = None) -> bool:
    """Production ``on_conflict``: warn and let the user decide."""
    box = QMessageBox(parent)
    box.setIcon(QMessageBox.Icon.Warning)
    box.setWindowTitle(QCoreApplication.translate("App", "Anki Miner Is Already Running"))
    box.setText(
        QCoreApplication.translate(
            "App",
            "Another copy of Anki Miner appears to be running. Running two copies at once "
            "can corrupt the known-words and statistics databases.\n\n"
            "Continue anyway?",
        )
    )
    box.setStandardButtons(QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Close)
    if (yes_btn := box.button(QMessageBox.StandardButton.Yes)) is not None:
        yes_btn.setText(QCoreApplication.translate("App", "Continue anyway"))
    if (close_btn := box.button(QMessageBox.StandardButton.Close)) is not None:
        close_btn.setText(QCoreApplication.translate("App", "Quit"))
    box.setDefaultButton(QMessageBox.StandardButton.Close)
    return box.exec() == QMessageBox.StandardButton.Yes


def _run_store_recovery_if_locked(
    config: AnkiMinerConfig,
    instance_lock: QLockFile | None,
    *,
    allow_collection: bool,
) -> None:
    """Run destructive startup repair only while this process owns the lock.

    It also holds the run lock through the repair, and skips when a
    command-line or API run holds it. It also takes the day's backup (WP-13)
    and trims the saved-transcript cache (R16) under the same locks.
    """
    if instance_lock is None:
        logger.warning("Skipping startup store recovery because the instance lock is not held")
        return
    # Beside a window a command-line or API run holds only instance.run.lock
    # (cli/entry.py acquire_run_lock). Holding it here, not probing it, keeps
    # the repair off a working run's stores and refuses a run that starts mid-repair.
    from anki_miner.cli.entry import RUN_LOCK_NAME  # function-local: cli.entry reaches back into this module

    run_lock = QLockFile(str(ANKI_MINER_HOME / RUN_LOCK_NAME))
    if not run_lock.tryLock(0):
        logger.warning("Skipping startup store recovery because a command-line or API run is working")
        return
    try:
        try:
            run_startup_store_recovery(
                config,
                allow_collection=allow_collection,
            )
        except Exception:  # noqa: BLE001 — bucket A: recovery is skipped and startup continues.
            logger.exception("Startup store recovery failed; continuing startup")
        # WP-13: once a day, under the same two locks, so no run writes a
        # database while it is being copied.
        try:
            run_daily_backup(
                backup_sources(
                    config,
                    config_file=GUIConfigManager.CONFIG_FILE,
                    profiles_dir=ProfileStore.profiles_dir(),
                ),
                backups_root(GUIConfigManager.CONFIG_FILE),
            )
        except Exception:  # noqa: BLE001 — bucket A: no backup today; startup continues.
            logger.exception("Daily backup failed; continuing startup")
        # R16: saved transcripts stay under 2 GB, oldest first. Never raises
        # by contract; the guard keeps an unexpected fault off the boot path.
        from anki_miner.services.asr.transcript_cache import prune_transcript_cache

        try:
            prune_transcript_cache()
        except Exception:  # noqa: BLE001 — bucket A: an unpruned cache only costs disk space.
            logger.exception("Transcript cache prune failed; continuing startup")
    finally:
        run_lock.unlock()


def _apply_pending_backup_restore(home: Path) -> None:
    """Put back the backup the user scheduled in Settings → General (WP-13).

    Runs before the config load, because the restore replaces gui_config.json
    and the databases. It needs the store repair's exclusivity: another window
    or a command-line run would hold these files open, so it takes
    instance.lock and the run lock without waiting and postpones (the request
    stays on disk) when either is held. Both locks are released before boot
    takes instance.lock for real.
    """
    root = backups_root(GUIConfigManager.CONFIG_FILE)
    if not (root / PENDING_RESTORE_NAME).exists():
        return
    from anki_miner.cli.entry import RUN_LOCK_NAME  # function-local: cli.entry reaches back into this module

    instance = QLockFile(str(home / "instance.lock"))
    if not instance.tryLock(0):
        logger.warning("Backup restore postponed: another Anki Miner window is running")
        return
    try:
        if _live_window_marker(home):
            logger.warning("Backup restore postponed: another Anki Miner window is running")
            return
        run_lock = QLockFile(str(home / RUN_LOCK_NAME))
        if not run_lock.tryLock(0):
            logger.warning("Backup restore postponed: a command-line or API run is working")
            return
        try:
            apply_pending_restore(root)
        finally:
            run_lock.unlock()
    finally:
        instance.unlock()


@runtime_checkable
class _HasUpdateConfig(Protocol):
    """Structural type for tab widgets that accept config updates."""

    def update_config(self, config: AnkiMinerConfig) -> None: ...


def _wire_presenter(window: "MainWindow", presenter: "GUIPresenter") -> None:
    """Connect one presenter's five output signals to the window handlers."""
    presenter.info_signal.connect(window._on_info_message)
    presenter.success_signal.connect(window._on_success_message)
    presenter.warning_signal.connect(window._on_warning_message)
    presenter.error_signal.connect(window._on_error_message)
    presenter.processing_result_signal.connect(window._on_processing_result)
    presenter.run_details_signal.connect(window._on_run_details)


def register_mining_tab(
    window: "MainWindow",
    tab: "_HasUpdateConfig",
    presenter: "GUIPresenter",
    label: str,
    *,
    extra_presenters: Sequence["GUIPresenter"] = (),
) -> None:
    """Register a mining tab and wire its presenter(s) to the main window.

    One call replaces the hand-repeated boilerplate that used to appear at
    separate sites in ``main()``:

    1. ``window.tabs.addTab(tab, label)``
    2. Five presenter-signal → ``window._on_*`` handler connections, for
       ``presenter`` and every entry in ``extra_presenters``.
    3. ``window.config_refreshed`` → ``tab.update_config`` (non-settings refreshes,
       e.g. JMdict migration finishing in the background).

    ``extra_presenters`` exists for container tabs whose children each own a
    presenter (``VideoTab``): the container is added once, but every child
    presenter still needs the window connections.

    The ``settings_tab.config_changed`` → ``tab.update_config`` connection is NOT
    wired here because ``SettingsTab`` does not yet exist when mining tabs are
    registered.  That connection is handled at ``SettingsTab`` construction time
    in ``main()`` — it iterates over ``window.tabs`` (excluding the Settings tab
    itself) to avoid repeating every tab name.

    Args:
        window: The :class:`MainWindow` instance.
        tab: The tab widget to add; must expose ``update_config``.
        presenter: The :class:`GUIPresenter` for this tab.
        label: The text label for the tab.
        extra_presenters: Additional child presenters to wire (container tabs).
    """
    assert isinstance(tab, QWidget), "tab must be a QWidget"

    window.tabs.addTab(tab, label)

    for p in (presenter, *extra_presenters):
        _wire_presenter(window, p)

    window.config_refreshed.connect(tab.update_config)


def _connect_settings_validation(window: MainWindow, settings_tab: SettingsTab) -> None:
    """Connect the Settings tab's validation requests to the window (T-53).

    ``SettingsTab.validation_requested`` is emitted by the Anki panel's Refresh,
    which also reloads the deck and note-type lists through
    ``AnkiProbeController.refresh_name_lists`` (C03). It was declared and
    forwarded but never connected, so the button did nothing and the connection
    badge stuck at "Checking connection...". Wiring it to ``_run_validation``
    runs a validation pass; the result flows back through
    ``_on_validation_result``, which now updates the badge.

    Extracted from ``main()`` so the connection is unit-testable without
    standing up the whole app. The composed window routes by endpoint from the
    start and wires only the Refresh when Settings is built (R4-05); see
    ``_route_validation_by_endpoint`` and ``_connect_settings_refresh``.
    """
    _route_validation_by_endpoint(window, settings_tab.anki_panel.get_ankiconnect_url)
    _connect_settings_refresh(window, settings_tab)


def _route_validation_by_endpoint(window: MainWindow, current_endpoint: Callable[[], str]) -> None:
    """Deliver only validation answers for the endpoint Settings currently names.

    A sweep started for one AnkiConnect URL can answer after the URL changed (a
    Refresh on an edited, unsaved URL; a profile switch); its answer is about
    an endpoint nobody is looking at any more and is dropped. The badges and
    health rows went to "checking" when that sweep started, so a dropped answer
    is followed by a sweep of the current endpoint, as silent as the dropped one.
    """
    dropped_silent: bool | None = None

    def drop_answer() -> None:
        nonlocal dropped_silent
        dropped_silent = window._validation_silent
        window._validation_silent = False

    def forward_validation_result(endpoint: str, result: Any) -> None:
        nonlocal dropped_silent
        if endpoint != current_endpoint():
            drop_answer()
            return
        dropped_silent = None
        window._on_validation_finished(result)

    def forward_validation_error(endpoint: str, error_message: str) -> None:
        nonlocal dropped_silent
        if endpoint != current_endpoint():
            drop_answer()
            return
        dropped_silent = None
        window._on_validation_error(error_message)

    def check_current_endpoint() -> None:
        nonlocal dropped_silent
        if dropped_silent is None or window.is_shutting_down():
            return
        if still_running(window.background_tasks.validation_worker):
            return  # a queued Refresh got there first; its own answer settles this
        window._validation_silent = dropped_silent
        dropped_silent = None
        service = ValidationService(replace(window.get_config(), ankiconnect_url=current_endpoint()))
        _run_validation_with(window, service)

    window.background_tasks.validation_result.disconnect(window._on_validation_finished)
    window.background_tasks.validation_error.disconnect(window._on_validation_error)
    window.background_tasks.validation_result_for_endpoint.connect(forward_validation_result)
    window.background_tasks.validation_error_for_endpoint.connect(forward_validation_error)
    # Queued, so a Refresh waiting for the same worker to finish starts first.
    window.background_tasks.validation_ended.connect(check_current_endpoint, Qt.ConnectionType.QueuedConnection)


def _run_validation_with(window: MainWindow, service: ValidationService) -> None:
    """Run one sweep with ``service`` in place of the window's config-bound one."""
    committed_service = window.validation_service
    window.validation_service = service
    try:
        window._run_validation()
    finally:
        window.validation_service = committed_service


def _connect_settings_refresh(window: MainWindow, settings_tab: SettingsTab) -> None:
    """The Anki panel's Refresh runs a validation sweep against the URL it shows."""

    queued_service: ValidationService | None = None
    queued_worker: Any | None = None

    def start_queued_validation() -> None:
        nonlocal queued_service, queued_worker
        service = queued_service
        queued_service = None
        queued_worker = None
        if service is not None:
            _run_validation_with(window, service)

    def run_live_validation() -> None:
        nonlocal queued_service, queued_worker
        probe_config = replace(
            window.get_config(),
            ankiconnect_url=settings_tab.anki_panel.get_ankiconnect_url(),
        )
        service = ValidationService(probe_config)
        worker = window.background_tasks.validation_worker
        if worker is not None:
            queued_service = service
            if worker is not queued_worker:
                queued_worker = worker
                worker.finished.connect(start_queued_validation)
            if still_running(worker):
                return
            start_queued_validation()
            return
        _run_validation_with(window, service)

    settings_tab.validation_requested.connect(run_live_validation)


def _connect_anki_reachable(
    window: MainWindow,
    settings_tab: SettingsTab | None = None,
    subtitles_tab: SubtitlesTab | None = None,
    reading_tab: ReadingTab | None = None,
) -> None:
    """Re-drive the deck / note-type fetches once a sweep has reached Anki.

    Five screens fetch a list from AnkiConnect when they are first shown. Start
    Anki Miner before Anki and all five fail, and their ``showEvent`` has
    already fired — so System Health's "Re-check now" repainted the health rows
    while "Could not load decks" stayed on screen, with Deck Filter, Card
    Backfill, Volume and Reading → Anki Deck offering no refresh button at all.

    Every slot no-ops when its list is already loaded, so this costs nothing on
    a healthy session. Extracted from ``main()`` so the connections are
    unit-testable without standing up the whole app. Each tab is wired when it
    exists: Settings and Utilities are built on first open (R4-05), and a tab
    built later fetches its lists when it is first shown.
    """
    if settings_tab is not None:
        window.anki_reachable.connect(settings_tab.ensure_anki_name_lists)
    if subtitles_tab is not None:
        window.anki_reachable.connect(subtitles_tab.deck_filter_tab.ensure_decks)
        window.anki_reachable.connect(subtitles_tab.backfill_tab.ensure_decks)
        window.anki_reachable.connect(subtitles_tab.volume_tab.ensure_decks)
    if reading_tab is not None:
        window.anki_reachable.connect(reading_tab.deck_tab.ensure_decks)


def _start_stats_load(window: QWidget, stats_service: StatsService, analytics_tab: AnalyticsTab) -> None:
    """Initialize stats off-thread and refresh Analytics when ready."""
    generation = int(analytics_tab.property("_stats_load_generation") or 0) + 1
    analytics_tab.setProperty("_stats_load_generation", generation)

    def is_current_load() -> bool:
        return bool(analytics_tab.property("_stats_load_generation") == generation)

    def window_is_visible() -> bool:
        try:
            return window.isVisible()
        except RuntimeError:
            return False

    def retry() -> None:
        _start_stats_load(window, stats_service, analytics_tab)

    def show_unavailable(details: str = "") -> None:
        if not window_is_visible():
            return
        analytics_tab.show_screen_issue(
            ScreenIssue(
                summary=analytics_tab.tr("Analytics could not be refreshed."),
                details=details,
                action_id="analytics.retry",
                action_text=analytics_tab.tr("Retry"),
            ),
            action=retry,
        )

    def on_done(result: object) -> None:
        if not is_current_load():
            return
        if result is not True:
            logger.warning("Stats database initialization failed")
            show_unavailable()
            return
        # closeEvent's worker sweep runs on this same GUI thread and hides the
        # window first; a refresh delivered after it would spawn a fresh
        # Analytics worker nothing joins (QThread destroyed-while-running
        # abort). Visibility is therefore the closing gate.
        if not window_is_visible():
            return
        analytics_tab.clear_screen_issue()
        analytics_tab.refresh_data(force=True)

    def on_error(error_message: str) -> None:
        if not is_current_load():
            return
        logger.warning("Stats database initialization failed: %s", error_message)
        show_unavailable(error_message)

    run_off_thread(window, stats_service.load, on_done, on_error)


# --- Resource download-button wiring (ARC-010) --------------------------------
#
# The five in-app resource downloads (ASR model, alass, CUDA pack, VAD pack,
# Vulkan model) share one connect skeleton: on the request signal, build an
# ``_on_finished`` that sets the panel status line then runs a per-tool tail,
# and hand the worker off to ``background_tasks.start_*``. Only the tail (which
# panel notify + any post-success extra) and the ``start`` call differ per tool,
# so those two closures are the sole per-tool table entries; ``_connect_download``
# owns everything shared. The named ``_connect_*_download`` builders survive as
# the unit-test seam (``test_app_*_download_wiring``) and the main() loop entries.

# request arg: model name for ASR/Vulkan, the reinstall flag for mokuro, None
# for the 0-arg pack buttons.
_DownloadStart = Callable[[object, Callable[[str], None], Callable[[bool, str], None]], None]
_DownloadTail = Callable[[object, bool, str], None]


def _connect_download(
    requested: pyqtBoundSignal,
    *,
    set_status: Callable[[str], None],
    start: _DownloadStart,
    on_finished_tail: _DownloadTail,
) -> None:
    """Wire one resource download button (see the ARC-010 note above).

    ``requested`` may be 0-arg (pack buttons) or 1-arg (ASR/Vulkan model name,
    mokuro's reinstall flag); the argument, when present, flows into both ``start`` and
    ``on_finished_tail``. ``set_status`` receives every status line and the
    final message; ``on_finished_tail`` runs after it on completion.
    """

    def _on_requested(*args: object) -> None:
        request_arg = args[0] if args else None

        def _on_finished(ok: bool, message: str) -> None:
            set_status(message)
            on_finished_tail(request_arg, ok, message)

        start(request_arg, set_status, _on_finished)

    requested.connect(_on_requested)


def _connect_asr_download(window: MainWindow, settings_tab: SettingsTab) -> None:
    """Wire the Subtitles panel's "Download model" button to the ASR download worker.

    Status flows back to the panel's status label; on finish the panel's
    downloaded-state label is refreshed (clearing the in-flight guard) so it
    reflects the new on-disk state.
    """

    def _tail(request_arg: object, ok: bool, message: str) -> None:
        settings_tab.subtitles_panel.notify_asr_download_finished(
            str(request_arg), window.get_config().asr_models_root, ok=ok
        )

    def _start(request_arg: object, on_status: Callable[[str], None], on_finished: Callable[[bool, str], None]) -> None:
        window.background_tasks.start_asr_model_download(
            str(request_arg), window.get_config().asr_models_root, on_status, on_finished
        )

    _connect_download(
        settings_tab.asr_download_requested,
        set_status=settings_tab.set_asr_model_status,
        start=_start,
        on_finished_tail=_tail,
    )


def _connect_alass_download(window: MainWindow, settings_tab: SettingsTab) -> None:
    """Wire the Subtitles panel's "Download alass" button to the install worker.

    Status flows back to the panel; on a successful install the resolver's
    cached PATH-miss is dropped and config is re-propagated via
    ``config_refreshed`` so the (non-Settings) Retime tab re-runs its
    availability guard and enables. Without that, the download→retime happy
    path stays disabled until a Settings save or app restart.
    """

    def _tail(request_arg: object, ok: bool, message: str) -> None:
        settings_tab.subtitles_panel.notify_alass_download_finished(ok=ok)
        if ok:
            alass_resolver._clear_cache()
            window.config_refreshed.emit(window.get_config())

    def _start(request_arg: object, on_status: Callable[[str], None], on_finished: Callable[[bool, str], None]) -> None:
        window.background_tasks.start_alass_download(window.get_config().bin_root, on_status, on_finished)

    _connect_download(
        settings_tab.alass_download_requested,
        set_status=settings_tab.set_alass_status,
        start=_start,
        on_finished_tail=_tail,
    )


def _connect_mokuro_install(window: MainWindow, subtitles_tab: SubtitlesTab) -> None:
    """Wire the Manga OCR tab's "Install mokuro" button to the install worker.

    Unlike ``_connect_alass_download`` this does NOT re-emit ``config_refreshed``:
    an install changes no config value and ``MokuroTab.update_config`` masks a
    same-config refresh, so the Manga OCR tab is told directly.
    """

    def _tail(request_arg: object, ok: bool, message: str) -> None:
        if ok:
            # Cleared BEFORE the notify, which (on success) dispatches an
            # off-thread re-probe that calls the resolver: a cached
            # pre-install miss read by that probe would settle on "Not
            # installed" right after a successful install.
            mokuro_resolver._clear_cache()
        subtitles_tab.mokuro_tab.notify_install_finished(ok)

    def _start(request_arg: object, on_status: Callable[[str], None], on_finished: Callable[[bool, str], None]) -> None:
        from anki_miner.services.ocr.recognizers import RECOGNIZERS

        config = window.get_config()
        # The tab emits reinstall: True only from Change… on a ready Manga OCR.
        recognizer = RECOGNIZERS.get(get_profile(config_language(config)).ocr_recognizer)
        window.background_tasks.start_mokuro_install(
            config.bin_root,
            config.uv_root,
            config.video_ocr_models_root,
            recognizer,
            bool(request_arg),
            on_status,
            on_finished,
        )

    _connect_download(
        subtitles_tab.mokuro_tab.mokuro_install_requested,
        set_status=subtitles_tab.mokuro_tab.set_mokuro_status,
        start=_start,
        on_finished_tail=_tail,
    )


def _connect_video_ocr_install(
    window: MainWindow, subtitles_tab: SubtitlesTab, settings_lookup: Callable[[], SettingsTab | None]
) -> None:
    """Wire Video OCR's setup card to its install worker.

    The task may have installed the onnxruntime pack, which Settings' silence-removal
    row also reads, even when it then failed on the models, so that row is refreshed.
    Not while that row's own download runs (the task is refused then): a refresh
    then would clear its in-flight guard. ``settings_lookup`` answers the built
    Settings tab, or ``None``: a Settings built later reads the pack from disk.
    """

    def _tail(request_arg: object, ok: bool, message: str) -> None:
        subtitles_tab.video_ocr_tab.notify_install_finished(ok)
        settings_tab = settings_lookup()
        if settings_tab is not None and not still_running(window.background_tasks.onnx_pack_download_worker):
            settings_tab.subtitles_panel.notify_vad_pack_download_finished(window.get_config().onnx_pack_root)

    def _start(request_arg: object, on_status: Callable[[str], None], on_finished: Callable[[bool, str], None]) -> None:
        from anki_miner.services.video_ocr import runtime

        config = window.get_config()
        specs = runtime.required_models(get_profile(config_language(config)))
        window.background_tasks.start_video_ocr_install(
            config.onnx_pack_root, config.video_ocr_models_root, specs, on_status, on_finished
        )

    _connect_download(
        subtitles_tab.video_ocr_tab.video_ocr_install_requested,
        set_status=subtitles_tab.video_ocr_tab.set_install_status,
        start=_start,
        on_finished_tail=_tail,
    )


def _connect_ytdlp_download(window: MainWindow, *tabs: DownloadTab | YouTubeTab) -> None:
    """Wire the screens that need yt-dlp (Utilities -> Download, Video -> YouTube) to the one updater.

    Same call as the Settings button (force=True bypasses the 24h throttle, which
    is what makes a FIRST install work from a click). No new worker: the
    controller refuses a concurrent run by itself, and the running worker's result
    reaches every listener, so a click during the startup auto-update still
    resolves the banner. Each screen is wired when its tab exists; one built
    later probes yt-dlp from disk.
    """
    for tab in tabs:
        tab.ytdlp_download_requested.connect(
            lambda: window.background_tasks.start_ytdlp_update(window.get_config(), force=True)
        )
        window.background_tasks.ytdlp_update_result.connect(tab.notify_ytdlp_update_result)


def _connect_cuda_pack_download(window: MainWindow, settings_tab: SettingsTab) -> None:
    """Wire the Subtitles panel's "Download GPU acceleration" button to the worker.

    Status flows back to the panel; on finish the panel's in-flight guard is
    cleared and its installed-state label refreshed via
    ``notify_cuda_pack_download_finished``.
    """

    def _tail(request_arg: object, ok: bool, message: str) -> None:
        settings_tab.subtitles_panel.notify_cuda_pack_download_finished(window.get_config().cuda_libs_root, ok=ok)

    def _start(request_arg: object, on_status: Callable[[str], None], on_finished: Callable[[bool, str], None]) -> None:
        window.background_tasks.start_cuda_pack_download(window.get_config().cuda_libs_root, on_status, on_finished)

    _connect_download(
        settings_tab.cuda_pack_download_requested,
        set_status=settings_tab.set_cuda_pack_status,
        start=_start,
        on_finished_tail=_tail,
    )


def _connect_language_pack_download(window: MainWindow, settings_tab: SettingsTab) -> None:
    """Wire the Mining Language panel's "Download and switch" to the pack download.

    Not routed through ``_connect_download``: every callback has to be bound to
    the language the request carries, and that code is only known per emission,
    whereas ``set_status`` is bound once at connect time.

    The pack root is derived, not configured: it is a managed directory under the
    app home like ``cuda_libs_root``, but the tokenizer has to find it without a
    config in scope, so ``language_pack_installer`` owns the one definition and
    both sides call it.
    """

    def _on_requested(code: str) -> None:
        def _on_status(text: str) -> None:
            settings_tab.set_language_pack_status(code, text)

        def _on_finished(ok: bool, message: str) -> None:
            _on_status(message)
            # Order is load-bearing: the panel's refresh and its combo
            # repopulation both answer from find_spec, so the pack has to be
            # importable BEFORE they run — otherwise the user downloads a pack
            # and still cannot pick the language it unlocks.
            ensure_language_packs_on_syspath()
            settings_tab.notify_language_pack_download_finished(code)

        window.background_tasks.start_language_pack_download(code, language_pack_root(code), _on_status, _on_finished)

    settings_tab.language_pack_download_requested.connect(_on_requested)


def _connect_vad_pack_download(window: MainWindow, settings_tab: SettingsTab) -> None:
    """Wire the Subtitles panel's "Download silence removal" button to the worker.

    Status flows back to the panel; on finish the panel's in-flight guard is
    cleared and its installed-state label refreshed via
    ``notify_vad_pack_download_finished``.
    """

    def _tail(request_arg: object, ok: bool, message: str) -> None:
        settings_tab.subtitles_panel.notify_vad_pack_download_finished(window.get_config().onnx_pack_root, ok=ok)

    def _start(request_arg: object, on_status: Callable[[str], None], on_finished: Callable[[bool, str], None]) -> None:
        window.background_tasks.start_vad_pack_download(window.get_config().onnx_pack_root, on_status, on_finished)

    _connect_download(
        settings_tab.vad_pack_download_requested,
        set_status=settings_tab.set_vad_pack_status,
        start=_start,
        on_finished_tail=_tail,
    )


def _connect_asr_pack_download(window: MainWindow, settings_tab: SettingsTab) -> None:
    """Wire the Subtitles panel's "Download transcription engine" button to the worker.

    Status flows back to the panel. On finish, order is load-bearing: the pack
    root has to be on ``sys.path`` BEFORE the panel re-probes, because the probe
    answers from find_spec (same rule as _connect_language_pack_download) —
    otherwise the user downloads the engine and the row still says it is
    missing. A successful install then re-propagates config so Utilities ->
    Generate re-runs its own engine probe and enables (the alass precedent).
    """

    def _tail(request_arg: object, ok: bool, message: str) -> None:
        ensure_asr_pack_on_syspath()
        settings_tab.notify_asr_pack_download_finished(ok)
        if ok:
            window.config_refreshed.emit(window.get_config())

    def _start(request_arg: object, on_status: Callable[[str], None], on_finished: Callable[[bool, str], None]) -> None:
        window.background_tasks.start_asr_pack_download(asr_pack_root(), on_status, on_finished)

    _connect_download(
        settings_tab.asr_pack_download_requested,
        set_status=settings_tab.set_asr_pack_status,
        start=_start,
        on_finished_tail=_tail,
    )


def _connect_vulkan_download(window: MainWindow, settings_tab: SettingsTab) -> None:
    """Wire the Subtitles panel's "Download Vulkan model" button to the worker.

    One action fetches BOTH the ggml acoustic model and the Silero VAD. Status
    flows back to the panel; on finish the panel's in-flight guard is cleared and
    its installed-state label refreshed via ``notify_vulkan_download_finished``,
    which is passed the verbatim ``(ok, message)`` (not a root path).
    """

    def _tail(request_arg: object, ok: bool, message: str) -> None:
        settings_tab.subtitles_panel.notify_vulkan_download_finished(ok, message)

    def _start(request_arg: object, on_status: Callable[[str], None], on_finished: Callable[[bool, str], None]) -> None:
        window.background_tasks.start_vulkan_download(
            str(request_arg), window.get_config().asr_models_root, on_status, on_finished
        )

    _connect_download(
        settings_tab.vulkan_model_download_requested,
        set_status=settings_tab.set_vulkan_status,
        start=_start,
        on_finished_tail=_tail,
    )


def _warn_if_active_language_unavailable(window: MainWindow) -> None:
    """Boot-time signal for a config language whose engine stack is missing.

    ``config.language`` can name zh/ko while the install lacks that language's
    pack — a bundle upgrade that stripped the engines (Task 6) is one way there
    — and without this the gap would surface only mid-run. Screen-issue banner,
    never modal (D24): the action runs ``MainWindow._open_mining_language_settings``
    so it lands on the selector itself, not just on its page.
    """
    code = config_language(window.config)
    if code == "ja":
        return
    probe = get_profile(code).unavailable_reason
    reason = probe() if probe is not None else None
    if not reason:
        return
    window.show_screen_issue(
        ScreenIssue(
            summary=reason,
            action_id="language.open-settings",
            action_text=QCoreApplication.translate("App", "Open Settings"),
        ),
        action=window._open_mining_language_settings,
    )


_in_excepthook = False


def _active_window_name() -> str:
    """Class name of the window that had focus when an exception escaped.

    A bare "Unhandled exception" says nothing about which screen the user was
    on; the window class narrows a report to one tab or dialog immediately.
    Best-effort: this runs inside the crash net itself, so a Qt object already
    torn down must not turn a logged failure into an unlogged one.
    """
    try:
        # QApplication.instance() is typed as returning QCoreApplication, which
        # has no activeWindow; the running instance is always the QApplication
        # constructed in main().
        instance = QApplication.instance()
        active = instance.activeWindow() if isinstance(instance, QApplication) else None
    except Exception:  # noqa: BLE001 — bucket A: window identity is diagnostic only.
        return "unknown"
    return type(active).__name__ if active is not None else "none"


def _install_excepthook(app: QApplication, *, fail_fast: bool = False) -> None:
    """Route unhandled GUI-thread exceptions to the log + a dialog instead of abort().

    Since PyQt 5.5 an exception that escapes a Qt slot calls ``qFatal``/``abort``
    (the "Aborted (core dumped)" the trailing-space batch bug produced). Installing
    our own ``sys.excepthook`` intercepts it, logs to ``anki_miner.log``, shows a
    dialog, and keeps the event loop alive. This trades a hard crash for
    log-and-continue — the widget tree may be in an inconsistent state afterward,
    an acceptable tradeoff for a desktop GUI that would otherwise vanish silently.

    The CRITICAL log is unconditional; the dialog is guarded three ways because an
    unreliable safety net is worse than none:

    * reentrancy — ``QMessageBox.exec`` spins a nested event loop; an exception it
      dispatches would re-enter the hook and stack dialogs forever;
    * thread affinity — a ``QMessageBox`` built off the GUI thread is undefined
      behavior; worker ``QThread.run`` bodies already wrap themselves, so any
      exception reaching here off-thread is logged only;
    * live app — after ``QApplication`` teardown, constructing a dialog faults.

    This hook REPLACES the early-startup hook ``gui.launch`` installed and does
    not chain it: it writes its own CRITICAL record with the same information
    plus the active window, so chaining would put every unhandled exception in
    the log twice.
    """

    def _hook(exc_type, exc_value, exc_tb):
        global _in_excepthook
        if issubclass(exc_type, (KeyboardInterrupt, SystemExit)):
            sys.__excepthook__(exc_type, exc_value, exc_tb)
            return
        logger.critical(
            "Unhandled exception: %s: %s (window=%s)",
            exc_type.__name__,
            exc_value,
            _active_window_name(),
            exc_info=(exc_type, exc_value, exc_tb),
        )
        if fail_fast:
            app.exit(1)
            return
        instance = QApplication.instance()
        if _in_excepthook or instance is None or QThread.currentThread() != instance.thread():
            return
        _in_excepthook = True
        try:
            log_path = get_effective_log_path()
            box = QMessageBox(app.activeWindow())
            box.setIcon(QMessageBox.Icon.Critical)
            box.setWindowTitle(QCoreApplication.translate("app", "Anki Miner — Unexpected Error"))
            box.setTextFormat(Qt.TextFormat.PlainText)
            box.setText(QCoreApplication.translate("app", "Anki Miner hit an unexpected error."))
            # A8-34/A8-35: the exception type and text are raw diagnostics, so
            # they belong behind Details, never in the primary sentence.
            box.setDetailedText(
                tr_format(
                    QCoreApplication.translate(
                        "app",
                        "%1: %2\n\nVersion: %3\nPlatform: %4\nLog file: %5",
                    ),
                    exc_type.__name__,
                    exc_value,
                    __version__,
                    platform.platform(),
                    log_path,
                )
            )
            open_button = box.addButton(
                QCoreApplication.translate("MainWindow", "Open Log Folder"),
                QMessageBox.ButtonRole.ActionRole,
            )
            box.addButton(QMessageBox.StandardButton.Ok)
            box.exec()
            if box.clickedButton() is open_button:
                open_log_folder(log_path)
        except Exception:  # noqa: BLE001 — bucket A: best-effort error dialog failed and is reported.
            logger.exception("Failed to display error dialog for unhandled exception")
        finally:
            _in_excepthook = False

    sys.excepthook = _hook


def _rollback_workers_on_startup_fault(fn: Callable[[], None]) -> Callable[[], None]:
    """Cancel and join constructor-started workers before startup unwinds."""

    @wraps(fn)
    def wrapped() -> None:
        try:
            fn()
        except Exception:  # noqa: BLE001 — bucket C: cleanup runs before unchanged startup failure escapes.
            laggards = join_all_off_thread_workers()
            for worker in laggards:
                try:
                    if still_running(worker):
                        worker.wait()
                except RuntimeError:  # bucket C: worker wrapper was already deleted during fault cleanup.
                    pass
            if os.environ.get("ANKI_MINER_SMOKE") == "installer":
                logger.critical("Installer smoke failed during startup", exc_info=True)
                raise SystemExit(1) from None
            raise

    return wrapped


def _bind_stats_language(window: MainWindow, stats_service: StatsService) -> None:
    """Keep the stats partition in step with the active mining language.

    The service is constructed once and never rebuilt, but the language switch
    is restart-free -- so the language is re-stamped on every config refresh
    rather than captured at construction.
    """

    def _apply(config: AnkiMinerConfig) -> None:
        stats_service.language = config.language

    window.config_refreshed.connect(_apply)


def _built_settings_tab(window: MainWindow) -> SettingsTab | None:
    """The Settings tab once it is built, else ``None`` (R4-05)."""
    index = window._settings_tab_index()
    tab = window.tabs.widget(index) if index >= 0 else None
    return tab if isinstance(tab, SettingsTab) else None


def _settings_endpoint(window: MainWindow) -> str:
    """The AnkiConnect URL Settings names: its Anki panel's, or before it is built, the
    live config's, which is what that panel loads and shows until it is edited."""
    settings_tab = _built_settings_tab(window)
    if settings_tab is not None:
        return settings_tab.anki_panel.get_ankiconnect_url()
    return window.get_config().ankiconnect_url.strip()


def _ensured_settings_tab(window: MainWindow) -> SettingsTab:
    """The Settings tab, built now if it is not yet (R4-05)."""
    return cast(SettingsTab, window.ensure_tab("settings"))


def _build_settings_tab(
    window: MainWindow, *, suppress_optional_startup: bool, resource_actions: tuple[QAction, QAction]
) -> SettingsTab:
    """Build Settings and wire it to the window, the first time it is needed (R4-05).

    Built from the live config, which is what every ``config_refreshed`` before
    now would have left an eager tab holding. Its availability probes and chain
    scans read the disk when it is built and first shown, as they did at start.
    What only the window knows (the connection badge, the yt-dlp line, a JMdict
    migration still running) is handed over before it is returned.
    """
    from anki_miner.gui.controllers import language_switch

    settings_tab = SettingsTab(
        window.get_config(),
        commit_config=window.update_config,
        # A settings import for another mining language owes what every other
        # language change runs: busy refusals, the queue rule, then the hooks.
        commit_language_import=lambda cfg: language_switch.apply_imported_language(window, cfg),
        suppress_optional_startup=suppress_optional_startup,
        resource_actions=resource_actions,
    )
    # Takes the JMdict lease too when the startup migration is still running.
    window.background_tasks.set_dictionary_mutation_panel(settings_tab.dictionary_panel)
    settings_tab.set_dictionary_mutation_preflight(window.prepare_dictionary_mutation)
    # MainWindow stamps + saves the config, then config_refreshed fans the
    # POST-SAVE committed object out to every tab. This prevents a scan worker's
    # stale pre-save config snapshot from regaining authority after save.
    settings_tab.config_changed.connect(lambda cfg: window.update_config(cfg))
    # Make the Anki panel's Refresh live: it emits SettingsTab.validation_requested,
    # which was previously connected to nothing (T-53). Routing it to
    # _run_validation also drives the Anki connection badge via
    # _on_validation_result.
    _connect_settings_refresh(window, settings_tab)
    # yt-dlp manual update: the YouTube panel's "Update yt-dlp now" button →
    # forced background update. Results flow back to MainWindow (status bar /
    # error dialog) and to the panel's status line.
    settings_tab.ytdlp_update_requested.connect(
        lambda: window.background_tasks.start_ytdlp_update(window.get_config(), force=True)
    )
    window.background_tasks.ytdlp_update_result.connect(settings_tab.set_ytdlp_status_from_result)

    # Resource download buttons (ASR model, alass, CUDA pack, VAD pack, ASR
    # engine pack, Vulkan model, language packs): each button hands off to a
    # background worker and refreshes its panel on finish. The six
    # Subtitles-panel ones share the connect skeleton in _connect_download; the
    # per-tool builders carry the differences. The language packs sit on Mining
    # Language, beside the selector they unlock, and wire per language code.
    # mokuro's own install button lives on the Manga OCR tab, not Settings, so
    # it is wired with Utilities (_connect_mokuro_install).
    for _connect in (
        _connect_asr_download,
        _connect_alass_download,
        _connect_cuda_pack_download,
        _connect_vad_pack_download,
        _connect_asr_pack_download,
        _connect_vulkan_download,
        _connect_language_pack_download,
    ):
        _connect(window, settings_tab)
    # Wire indexed-resource mutation hooks so replacing or deleting a store
    # releases cached readers across every tab first.
    settings_tab.dictionary_panel.set_release_callback(window.release_dictionary_resources)
    settings_tab.frequency_panel.set_release_callback(window.release_dictionary_resources)
    settings_tab.audio_panel.set_release_callback(window.release_dictionary_resources)
    settings_tab.pitch_panel.set_release_callback(window.release_dictionary_resources)
    # Favorites-list edits in the UI panel must repopulate the top-right combo
    # immediately; the panel doesn't know about the header so the wiring lives
    # here. Active-theme changes from the panel must update the selected entry
    # in the combo without re-emitting `theme_changed` (the theme is already
    # applied — re-emitting would loop back through `_on_theme_changed`).
    settings_tab.ui_panel.favorites_changed.connect(window.header.refresh_favorites)
    settings_tab.ui_panel.state_changed.connect(lambda *_: window.header.update_theme_selector())
    # C09: an empty resource page asks for its own family's recommended download.
    settings_tab.resource_family_download_requested.connect(window.download_resource_family)
    # Dictionaries → Update Now runs the same check-and-install as Tools → Update Dictionaries Now.
    settings_tab.resource_update_requested.connect(window.update_resources_now)
    # The selector only ever PROPOSES a switch: the window runs the guard, shows
    # any refusal itself and re-points the combo on every terminal path.
    settings_tab.mining_language_requested.connect(window.request_mining_language)
    # Non-Settings config refreshes (e.g. JMdict migration finishing in the
    # background) must propagate to SettingsTab so its panels don't go stale.
    window.config_refreshed.connect(settings_tab.update_config)
    _connect_anki_reachable(window, settings_tab)
    # Last: what the window pushed into Settings before it existed.
    window.replay_settings_status(settings_tab)
    return settings_tab


def _connect_run_options(window: MainWindow, root: QWidget) -> None:
    """Persist the inline run options of every screen under ``root``.

    Inline run options (the curation checkbox, Card Backfill's field groups,
    the Condense / Download / Manga OCR options) persist by folding themselves
    into the config and emitting run_options_changed; route it through
    window.update_config so the value lands in gui_config.json and survives
    restart. Discovered rather than listed: these screens sit up to three
    levels deep inside container tabs, and a hand-kept list would silently stop
    persisting a sub-tab that moved (the reasoning behind
    MainWindow.iter_queue_screens). SettingsTab emits config_changed, not this
    signal, so it is wired by its builder and cannot be connected twice.
    """
    for run_options_screen in root.findChildren(QWidget):
        run_options_changed = getattr(run_options_screen, "run_options_changed", None)
        if run_options_changed is not None:
            run_options_changed.connect(window.update_config)


# The twelve Utilities screens by class. The mining marker is made at start,
# before Utilities is built, from the same screen types it always read.
_UTILITY_SCREEN_TYPES: tuple[type[QWidget], ...] = (
    SubtitleCreationTab,
    SubtitleRetimeTab,
    CondenseTab,
    CardBackfillTab,
    DeckFilterTab,
    DownloadTab,
    MokuroTab,
    BookSyncTab,
    ReadabilityTab,
    TracksTab,
    VideoOcrTab,
    VolumeTab,
)


def _build_utilities_tab(window: MainWindow, *, suppress_optional_startup: bool) -> SubtitlesTab:
    """Build the Utilities tab and wire it to the window, the first time it is needed (R4-05).

    Built from the live config, which is what every ``config_refreshed`` before
    now would have left an eager tab holding; its availability probes read the
    disk as they always did at start.
    """
    # Nests Generate, Retime, Condense, Card Backfill and the rest as inner tabs.
    # Non-mining (no presenter), but it DOES need config updates so an ASR model
    # switch in Settings reaches the model-downloaded guard and the worker;
    # SubtitlesTab.update_config fans out to every tool.
    subtitles_tab = SubtitlesTab(window.get_config(), suppress_optional_startup=suppress_optional_startup)
    window.config_refreshed.connect(subtitles_tab.update_config)
    # mokuro install lives on the Manga OCR tab itself (see _connect_mokuro_install).
    _connect_mokuro_install(window, subtitles_tab)
    # So does the Video OCR engine download, on its own setup card.
    _connect_video_ocr_install(window, subtitles_tab, lambda: _built_settings_tab(window))
    # Utilities -> Download offers the same yt-dlp repair as Video -> YouTube.
    _connect_ytdlp_download(window, subtitles_tab.download_tab)
    # A validation sweep that reached Anki re-drives Deck Filter's, Card
    # Backfill's and Volume's deck fetches that failed while Anki was closed.
    _connect_anki_reachable(window, subtitles_tab=subtitles_tab)
    # Task-registry publication (W5): see compose_main_window.
    for screen in (
        subtitles_tab.generate_tab,
        subtitles_tab.retime_tab,
        subtitles_tab.condense_tab,
        subtitles_tab.backfill_tab,
        subtitles_tab.deck_filter_tab,
        subtitles_tab.download_tab,
        subtitles_tab.mokuro_tab,
        subtitles_tab.booksync_tab,
        subtitles_tab.readability_tab,
        subtitles_tab.tracks_tab,
        subtitles_tab.video_ocr_tab,
        subtitles_tab.volume_tab,
    ):
        screen.bind_task_registry(window.task_registry)
    _connect_run_options(window, subtitles_tab)
    return subtitles_tab


def compose_main_window(
    config: AnkiMinerConfig,
    *,
    suppress_optional_startup: bool = False,
) -> ComposedApp:
    """Build the main window and its production tab/service graph."""
    # Create main window
    window = MainWindow(config)

    # Initialize stats service for analytics. ``.load()`` opens the SQLite
    # file; defer to after window.show() so the empty shell paints first
    # and the user sees feedback while disk I/O finishes.
    stats_service = StatsService(window.get_config().stats_db_path, language=window.get_config().language)
    _bind_stats_language(window, stats_service)

    # Create per-child presenters and progress callbacks to avoid cross-tab signal
    # pollution (Single/Batch wire presenter signals into their own log widgets).
    # register_mining_tab() handles: addTab + six presenter-signal connections per
    # presenter + window.config_refreshed → tab.update_config; the container fans
    # config out to its children. The YouTube child keeps the lazy-processor
    # startup optimization (processor=None inside VideoTab) so the dictionary
    # chain — which opens every installed dict's sqlite — does not block the
    # initial window paint.
    episode_presenter = GUIPresenter(window)
    episode_progress = GUIProgressCallback(window)
    batch_presenter = GUIPresenter(window)
    batch_progress = GUIProgressCallback(window)
    youtube_presenter = GUIPresenter(window)
    youtube_fetcher = create_youtube_fetcher(window.get_config())
    deck_builder_presenter = GUIPresenter(window)
    deck_builder_progress = GUIProgressCallback(window)
    video_tab = VideoTab(
        window.get_config(),
        episode_presenter=episode_presenter,
        episode_progress=episode_progress,
        batch_presenter=batch_presenter,
        batch_progress=batch_progress,
        youtube_presenter=youtube_presenter,
        youtube_fetcher=youtube_fetcher,
        deck_builder_presenter=deck_builder_presenter,
        deck_builder_progress=deck_builder_progress,
        stats_service=stats_service,
    )
    register_mining_tab(
        window,
        video_tab,
        episode_presenter,
        QCoreApplication.translate("MainWindow", "Video"),
        extra_presenters=(batch_presenter, youtube_presenter, deck_builder_presenter),
    )

    # Audiobook tab (Issue #71). Same lazy-processor pattern as YouTube:
    # processor=None defers the dictionary-chain build to the first Mine
    # click; stats_service is threaded through so sessions land in analytics.
    audiobook_presenter = GUIPresenter(window)
    audiobook_tab = AudiobookTab(
        config=window.get_config(),
        processor=None,
        presenter=audiobook_presenter,
        stats_service=stats_service,
    )
    register_mining_tab(
        window, audiobook_tab, audiobook_presenter, QCoreApplication.translate("MainWindow", "Audiobooks")
    )

    # The two list queues publish their runs to the window's task registry, so
    # each one's current-job strip has a snapshot to render and the status bar
    # can name a queue run the user has navigated away from. Worker lifetime is
    # unaffected: it stays with the tab. Every other screen that runs work is
    # bound in one place further down, once its tab exists.
    video_tab.youtube_tab.bind_task_registry(window.task_registry)
    audiobook_tab.bind_task_registry(window.task_registry)

    # Reading tab: a container nesting the Manga and Novels sub-tabs. Each child
    # owns its own worker/processor lifecycle and defers its dictionary-chain
    # build to the first Mine click (no prebuilt processor is shared across the
    # two concurrently-runnable sub-tabs, so the container takes no processor).
    # ONE presenter is shared by both children — safe because the reading
    # sub-tabs never wire presenter signals into their log widgets (presenter
    # output goes to the window status bar / dialogs only). stats_service is
    # threaded through so sessions land in analytics; like Audiobook, the
    # children build their own progress callback per run, so no
    # GUIProgressCallback is wired here.
    reading_presenter = GUIPresenter(window)
    reading_tab = ReadingTab(
        config=window.get_config(),
        presenter=reading_presenter,
        stats_service=stats_service,
    )
    register_mining_tab(window, reading_tab, reading_presenter, QCoreApplication.translate("MainWindow", "Reading"))

    # Analytics tab (non-mining: no presenter, no update_config wiring)
    analytics_tab = AnalyticsTab(
        stats_service,
        content_style=get_profile(config_language(window.get_config())).content_style,
        # AI-16 and the Known Words card read the live config: the AnkiConnect
        # URL, mining language and known-words path change without a restart.
        config_provider=window.get_config,
    )
    window.tabs.addTab(analytics_tab, QCoreApplication.translate("MainWindow", "Analytics"))

    # Utilities is built the first time it is needed, not here (R4-05): it cost
    # ~0.4 s of every start, and most sessions never open it. Its title and
    # index are registered now, so the tab row is what it always was.
    window.add_lazy_tab(
        "subtitles",
        QCoreApplication.translate("MainWindow", "Utilities"),
        lambda: _build_utilities_tab(window, suppress_optional_startup=suppress_optional_startup),
    )

    # Validation answers are kept to the endpoint Settings names: the built Anki
    # panel's URL, or before Settings is built the URL that panel would show.
    _route_validation_by_endpoint(window, lambda: _settings_endpoint(window))
    # Video -> YouTube (and Utilities -> Download, wired when it is built) offer
    # the same repair when yt-dlp is missing; both route to the updater the
    # Settings button uses.
    _connect_ytdlp_download(window, video_tab.youtube_tab)
    # D14: the resource bundle's Export / Import live in the Tools menu. Made
    # here so the menu is complete at start; Settings runs them, and is built
    # by the click when it does not exist yet.
    export_resources, import_resources = make_resource_bundle_actions(window)
    window.install_resource_bundle_actions(export_resources, import_resources)
    export_resources.triggered.connect(lambda: _ensured_settings_tab(window).export_resources())
    import_resources.triggered.connect(lambda: _ensured_settings_tab(window).import_resources())
    # Settings is built the first time it is needed, not here (R4-05): ~0.6 s
    # of every start. Its title and index are registered now.
    window.add_lazy_tab(
        "settings",
        QCoreApplication.translate("MainWindow", "Settings"),
        lambda: _build_settings_tab(
            window,
            suppress_optional_startup=suppress_optional_startup,
            resource_actions=(export_resources, import_resources),
        ),
    )

    # A validation sweep that reached Anki re-drives the deck / note-type
    # fetches that failed while Anki was closed (Settings' and Utilities' are
    # wired when each is built).
    _connect_anki_reachable(window, reading_tab=reading_tab)

    # --- task-registry publication (W5) -----------------------------------
    # Until now only the two list queues published, so only they had the
    # ticking wait clock and the "Finishing <phase>" explanation behind Cancel,
    # and only their pinned bars showed a stage. Every remaining screen that
    # runs work is bound here, in one place, once its tab exists (Utilities'
    # twelve by its builder). Binding is inert on a screen that declares no
    # TASK_ID, and it never touches worker ownership -- that stays on the
    # screen that started the run.
    published = (
        video_tab.single_tab,
        video_tab.batch_tab,
        video_tab.deck_builder_tab,
        reading_tab.manga_tab,
        reading_tab.novels_tab,
        reading_tab.subtitles_tab,
        reading_tab.text_tab,
        reading_tab.deck_tab,
    )
    for screen in published:
        screen.bind_task_registry(window.task_registry)
    # The same registry tells other processes when this window mines: --api mine
    # refuses while a mining screen's run (and so its Word Curator) is live.
    window.mining_marker = MiningMarker(
        window.task_registry,
        ANKI_MINER_HOME,
        mining_task_ids(
            (type(video_tab.youtube_tab), type(audiobook_tab), *(type(screen) for screen in published))
            + _UTILITY_SCREEN_TYPES
        ),
        parent=window,
    )
    # --- end task-registry publication ------------------------------------

    # Inline run options persist through window.update_config (see
    # _connect_run_options); a tab built later wires its own screens.
    _connect_run_options(window, window)

    # Reopen where the last session ended (D7). Also AFTER every addTab: the
    # saved route is addressed by stable key, so the tab it names has to be
    # registered before it can be resolved. Still before show(), so the window
    # is never painted at one size and then jumped to another.
    window.restore_session_state()

    return ComposedApp(window=window, stats_service=stats_service, analytics_tab=analytics_tab)


def offer_recovery(window: MainWindow) -> bool:
    """Ask once whether to pick up what the last session left (D16-C).

    Called after translators are installed and every tab is registered: the
    question is translated, and "Restore" has to have somewhere to put the rows.
    Restore refills the queues and leaves the partial downloads on disk for the
    next transfer to continue — that transfer still has to prove to itself that
    the artifact is unchanged, and silently starts over if it cannot. Discard
    removes both, under the runtime-state roots only.

    Returns:
        True when the user chose Restore.
    """
    inventory = recovery_controller.take_inventory()
    if not inventory:
        return False
    if not RecoveryController(window).offer(inventory):
        recovery_controller.discard_all()
        return False
    window.restore_queue_snapshots()
    return True


def _offer_recovery_if_locked(window: MainWindow, instance_lock: QLockFile | None) -> bool:
    """Offer the last session's leftovers only while this process owns the lock.

    Discard deletes every partial under the resume root and every queue
    snapshot. A window started past the "already running" warning would offer
    (and could delete) the running instance's LIVE transfer and queues, so this
    is gated exactly like _run_store_recovery_if_locked.

    Returns:
        True when the user chose Restore.
    """
    if instance_lock is None:
        logger.info("Skipping the recovery offer because the instance lock is not held")
        return False
    return offer_recovery(window)


class _DeferredDeleteWatcher(QObject):
    """A global event filter that counts ``DeferredDelete`` deliveries.

    Installed on the application itself (not any one widget), so it sees
    every ``DeferredDelete`` sent to every object in the app during a
    ``sendPostedEvents`` pass -- Qt delivers app-installed filters every event
    for every object, ahead of the object's own handler. Never blocks
    delivery (always returns ``False``).
    """

    def __init__(self) -> None:
        super().__init__()
        self.count = 0

    def eventFilter(self, obj: QObject | None, event: QEvent | None) -> bool:  # noqa: N802 - Qt override
        if event is not None and event.type() == QEvent.Type.DeferredDelete:
            self.count += 1
        return False


def _drain_deferred_deletes(app: QApplication, *, max_passes: int = 8) -> None:
    """Flush pending ``DeferredDelete`` events over ``max_passes`` fixed passes.

    Deleting a widget can post fresh ``DeferredDelete`` events for its own
    children, so a single ``sendPostedEvents`` pass does not always catch the
    tail -- see the installer-smoke exit path this backs.

    ``max_passes`` is an unfalsifiable guess by construction (there is no Qt
    API to ask "is the deferred-delete queue empty"), so an early return the
    moment a pass delivers nothing looks like the obvious tightening -- it was
    tried here and is WRONG: on the installer-smoke failure path (``fail()``
    calls ``app.exit()`` on the very first tick, before ``window.close()``
    ever runs) an early return reliably reintroduces the SIGSEGV this whole
    drain exists to prevent, reproduced across six consecutive runs. Loop the
    full fixed count unconditionally, as before; ``_DeferredDeleteWatcher``
    only makes the cap's outcome observable -- a DEBUG log if deletes were
    still landing on the very last pass -- it does not shorten the loop.

    ``app.processEvents()`` is likewise load-bearing here, not a redundant
    belt-and-suspenders call: dropping it (even with the full fixed-pass count
    kept) reproduces the same SIGSEGV, six-for-six. ``sendPostedEvents(None,
    DeferredDelete)`` alone is not sufficient on this path.
    """
    watcher = _DeferredDeleteWatcher()
    app.installEventFilter(watcher)
    try:
        for _ in range(max_passes):
            watcher.count = 0
            app.sendPostedEvents(None, QEvent.Type.DeferredDelete.value)
            app.processEvents()
        if watcher.count:
            logger.debug(
                "Deferred-delete drain hit its %d-pass cap with %d delete(s) still pending at exit",
                max_passes,
                watcher.count,
            )
    finally:
        app.removeEventFilter(watcher)


def _destroy_window_before_exit(app: QApplication, window: MainWindow) -> None:
    """Destroy the widget tree deterministically before interpreter exit.

    A merely *closed* MainWindow keeps its whole widget tree alive until
    PyQt/sip's interpreter-exit wrapper cleanup walks the C++/Python object
    map and deletes the Python-owned QObjects itself. That walk is not safe
    against the cascades those deletions trigger (deleting the window deletes
    every child, each removal mutating the map mid-iteration), and whether it
    crashes is allocation-layout luck: the failure-path comment in
    ``_schedule_installer_smoke`` already records that an unrelated no-op
    addition anywhere in the import graph can surface it (SIGSEGV in
    ``cleanup_qobject``; reconfirmed with gdb + ``MALLOC_PERTURB_`` when the
    Deck Filter tab tipped it over on the success path too). Deleting the
    window while the event loop machinery still works, then draining the
    deferred-delete cascade, leaves the exit-time walk nothing to cascade.
    """
    window.deleteLater()
    _drain_deferred_deletes(app)


def _schedule_installer_smoke(app: QApplication, window: MainWindow) -> None:
    """Run installed-artifact assertions over two event-loop ticks."""

    def fail(stage: str) -> None:
        logger.critical(
            "Installer smoke failed during %s",
            stage,
            exc_info=True,  # noqa: LOG014 - fail() is called only while handling an active exception.
        )
        # Close the window here too, exactly as the success path does before
        # finish(). Without it the whole MainWindow widget tree is still ALIVE at
        # interpreter exit, and PyQt/sip's exit-time cleanup walks it and
        # segfaults — the process dies with SIGSEGV (139) instead of the exit 1
        # the Windows installer smoke asserts, and the CRITICAL log above is the
        # last thing anyone sees. _drain_deferred_deletes below does not cover
        # this: the fault is a live window, not a pending delete, so the drain
        # completes with an empty queue and the crash still happens.
        #
        # Latent and allocation-sensitive: it reproduces only once the process
        # crosses some threshold, so an unrelated module-level addition anywhere
        # in the import graph can surface it (bisected to a no-op dataclass, 4/4).
        try:
            window.close()
        except Exception:  # noqa: BLE001 — bucket C: close is best-effort on an already-failing smoke path.
            logger.debug("installer smoke: window.close() on the failure path raised", exc_info=True)
        app.exit(1)

    def finish() -> None:
        try:
            required_files = (
                ANKI_MINER_HOME / "gui_config.json",
                ANKI_MINER_HOME / "anki_miner.log",
            )
            missing = [str(path) for path in required_files if not path.is_file()]
            dicts_root = ANKI_MINER_HOME / "dicts"
            if not dicts_root.is_dir():
                missing.append(str(dicts_root))
            if missing:
                raise RuntimeError(f"installed smoke outputs missing: {', '.join(missing)}")

            result_value = os.environ.get("ANKI_MINER_SMOKE_RESULT")
            if not result_value:
                raise RuntimeError("ANKI_MINER_SMOKE_RESULT is required")
            result_path = Path(result_value)
            result_path.parent.mkdir(parents=True, exist_ok=True)
            with atomic_write_path(result_path) as staged:
                staged.write_bytes(f"ANKI_MINER_INSTALLER_READY {__version__}\n".encode())
        except Exception:  # noqa: BLE001 — bucket A: terminal smoke failure is reported by fail().
            fail("post-close checks")
            return
        app.exit(0)

    def validate_and_close() -> None:
        try:
            platform_name = app.platformName()
            frozen_windows = bool(getattr(sys, "frozen", False) and sys.platform == "win32")
            expected_platform = "windows" if frozen_windows else os.environ.get("QT_QPA_PLATFORM", platform_name)
            if platform_name != expected_platform:
                raise RuntimeError(f"Qt platform mismatch: expected {expected_platform!r}, got {platform_name!r}")

            expected_titles = [
                QCoreApplication.translate("MainWindow", "Video"),
                QCoreApplication.translate("MainWindow", "Audiobooks"),
                QCoreApplication.translate("MainWindow", "Reading"),
                QCoreApplication.translate("MainWindow", "Analytics"),
                QCoreApplication.translate("MainWindow", "Utilities"),
                QCoreApplication.translate("MainWindow", "Settings"),
            ]
            actual_titles = [window.tabs.tabText(index) for index in range(window.tabs.count())]
            if actual_titles != expected_titles:
                raise RuntimeError(f"main tab mismatch: expected {expected_titles!r}, got {actual_titles!r}")
            # Built on first open everywhere else (R4-05). This is the only frozen
            # run that composes the GUI, so it builds them, or a data file, hidden
            # import or Qt plugin only they use would ship broken unnoticed.
            for key, expected_class in (("subtitles", SubtitlesTab), ("settings", SettingsTab)):
                built = window.ensure_tab(key)
                if not isinstance(built, expected_class):
                    raise RuntimeError(f"main tab {key!r} built as {type(built).__name__}")

            expected_version = os.environ.get("ANKI_MINER_SMOKE_EXPECTED_VERSION")
            if expected_version and __version__ != expected_version:
                raise RuntimeError(f"version mismatch: expected {expected_version!r}, got {__version__!r}")

            from anki_miner.services.tagger import get_shared_tagger

            source = "日本語"
            reconstructed = "".join(str(token.surface) for token in get_shared_tagger()(source))
            if reconstructed != source:
                raise RuntimeError(f"tagger surface mismatch: expected {source!r}, got {reconstructed!r}")

            if frozen_windows:
                from anki_miner.gui import launch

                if not launch.TRUSTSTORE_INJECTED:
                    raise RuntimeError("System trust store was not injected")

            if not window.close():
                raise RuntimeError("main window refused installer-smoke close")
            QTimer.singleShot(0, finish)
        except Exception:  # noqa: BLE001 — bucket A: terminal smoke failure is reported by fail().
            fail("GUI checks")

    QTimer.singleShot(0, validate_and_close)


@_rollback_workers_on_startup_fault
def main():
    """Launch the Anki Miner GUI application.

    This is the one place that decides what happens in what order at startup.
    Several independent features each contribute a small hook here rather than a
    boot state machine of their own, and the sequence below is the composition
    of all of them. ``tests/unit/test_boot_order.py`` pins it.

    1. Pre-Qt: scrub the bootloader env, attach the log sink, apply a scheduled
       backup restore (WP-13), decode the config, and seed the three settings
       Qt only reads once — dialog mode, default ``dicts_root``, and
       ``QT_SCALE_FACTOR`` (whole-UI zoom is therefore restart-to-apply by
       nature).
    2. ``QApplication``, then the crash net, then ``initialize_application_fonts``
       — before the first widget, so every widget is measured against the face it
       will be drawn with (D44-B).
    3. Translators, also before the first widget: widgets capture their ``tr()``
       strings at construction and language is restart-to-apply. The theme is
       seeded next; a broken local theme must not block an unstyled GUI.
    4. The single-instance lock, and the destructive store repair that is only
       safe while we hold it. It is taken *after* the application and the
       translators because its conflict prompt is a translated modal — the one
       place the ideal "lock first" order is not available — and *before* any
       window is composed, which is what the guard is actually for.
    5. ``compose_main_window``: build the seven tabs, bind them to the task
       registry, then restore the saved geometry and route (D7). Restoration is
       last inside that call because the route is addressed by stable key, and
       still ahead of ``show()`` so the window is never painted at one size and
       then jumped to another. W1-T7's queue/download **Restore or Discard**
       offer belongs at the end of this step, for the same two reasons.
    6. ``commit_boot``: reconcile settings profiles, stamp the version, then
       either offer first-run setup or release the optional startup work behind
       it (D26). Boot used to start the JMdict migration and let the wizard
       cancel it two lines later. Every optional job — validation, the update
       checks, the migration, the stale-dictionary scan and the prewarm — is
       started from that one gate, never from here, or the wizard could not be
       made to precede it.
    7. ``show()``, then the two things that need a painted window: the stall
       watchdog and the stats load.
    8. ``app.exec()``. Its result is captured rather than passed straight to
       ``sys.exit`` so a requested restart (D39b) can release the instance lock
       and start the replacement only after the loop has returned and this
       process is finished with its stores.
    """
    _scrub_pyinstaller_env()

    # A downloaded language pack has to be on sys.path before anything can
    # find_spec() its packages - the smoke dispatch immediately below, config
    # load, Settings construction (the Mining Language panel probes on build)
    # and the prewarm all do. Idempotent and never raises (services.
    # language_pack_installer), so this can run unconditionally, this early,
    # with nothing else set up yet.
    ensure_language_packs_on_syspath()

    # Same rule for the ASR engine pack, and the same position: _engine.available()
    # is a find_spec probe run by the asr smoke dispatch below, by Settings
    # construction (the Transcription & Alignment panel probes on build) and by
    # Utilities -> Generate. Idempotent, never raises.
    ensure_asr_pack_on_syspath()

    installer_smoke = os.environ.get("ANKI_MINER_SMOKE") == "installer"

    # Env-var-gated smoke path (PyInstaller bundled-binary validation).
    # Runs before Qt init so headless CI can verify yt-dlp extractor
    # bundling without spinning up a display.
    if os.environ.get("ANKI_MINER_SMOKE") == "youtube":
        sys.exit(_run_bundled_smoke())

    if os.environ.get("ANKI_MINER_SMOKE") == "asr":
        sys.exit(_run_asr_bundled_smoke())

    if os.environ.get("ANKI_MINER_SMOKE") == "asr-absent":
        sys.exit(_run_asr_pack_absent_bundled_smoke())

    if os.environ.get("ANKI_MINER_SMOKE") == "dictimport":
        sys.exit(_run_dictimport_bundled_smoke())

    if os.environ.get("ANKI_MINER_SMOKE") == "whispercpp":
        sys.exit(_run_whispercpp_bundled_smoke())

    if os.environ.get("ANKI_MINER_SMOKE") == "videoocr":
        sys.exit(_run_video_ocr_bundled_smoke())

    smoke_language = os.environ.get("ANKI_MINER_SMOKE")
    if smoke_language in AVAILABLE_LANGUAGES:
        sys.exit(_run_language_bundled_smoke(smoke_language))

    # Env-var-gated ASR Vulkan device probe. The parent process
    # (_engine.vulkan_device_count) spawns a frozen bundle with this flag set so
    # the cold ctypes call into ggml-vulkan runs in a throwaway child — a broken
    # Vulkan driver can C-abort uncatchably, and isolating it here means the abort
    # kills only this child. Must run before any Qt init. Hidden, env-var-only.
    if os.environ.get("ANKI_MINER_ASR_VULKAN_PROBE"):
        from anki_miner.services.asr import _vulkan_probe

        raise SystemExit(_vulkan_probe.main())

    # Its CUDA twin. Settings -> Subtitles counts CUDA devices through
    # _engine.cuda_device_count_isolated, which spawns a frozen bundle with this
    # flag: ctranslate2 keeps the GIL through CUDA driver init, so counting in the
    # GUI process stalled the window while it was being built (perf). Must run
    # before any Qt init, or the child would start a second window instead of
    # answering. Hidden, env-var-only; bundle_smoke.sh's cuda-probe leg proves it.
    if os.environ.get("ANKI_MINER_ASR_CUDA_PROBE"):
        from anki_miner.services.asr import _cuda_probe

        raise SystemExit(_cuda_probe.main())

    # Env-var-gated libmpv bundle probe (bundle_smoke.sh). Loads the bundled
    # libmpv through mpv_loader's resolution order and constructs a display-free
    # core (vo=null/ao=null) — proves the shared library + its dependency
    # closure actually dlopen inside the frozen bundle. Must run before Qt init.
    if os.environ.get("ANKI_MINER_MPV_PROBE"):
        from anki_miner.utils import mpv_loader

        raise SystemExit(mpv_loader.mpv_probe_main())

    # Attach the rotating file handler to the DEFAULT path before loading config
    # so config-load diagnostics — including the OVH-001 .bak-recovery warnings
    # emitted inside load_config — are captured: those warnings fire as soon as a
    # handler exists, so attaching here (before the load) is what makes them land
    # in the file rather than going nowhere (F3).
    # GUIConfigManager has no Qt dependency, so it can run before QApplication.
    _default_log_path = ANKI_MINER_HOME / "anki_miner.log"
    # Named here rather than in _configure_logging: tests call that helper
    # directly and would rename pytest's own main thread.
    threading.main_thread().name = "main"
    try:
        _configure_logging(_default_log_path)
    except Exception:  # noqa: BLE001 — bucket A: boot continues with stderr logging.
        logger.exception("Failed to configure startup log; continuing with stderr logging")
    _enable_faulthandler(ANKI_MINER_HOME / CRASH_LOG_NAME)
    # WP-13: a restore the user scheduled goes back before the config or any
    # database is read; it replaces gui_config.json too.
    try:
        _apply_pending_backup_restore(ANKI_MINER_HOME)
    except Exception:  # noqa: BLE001 — bucket A: boot continues on the current data.
        logger.exception("Could not apply the scheduled backup restore; continuing startup")
    try:
        _early_config, _allow_store_collection = GUIConfigManager.load_config_with_provenance()
        _log_path = _early_config.log_path
    except Exception:  # noqa: BLE001 — bucket A: config falls back to defaults outside installer smoke.
        # Never leave _early_config unbound (would NameError at the zoom call
        # and every later read) — fall back to defaults so startup can proceed.
        if installer_smoke:
            raise
        logger.exception("Failed to load config at startup; using default config")
        _early_config = create_default_config()
        _allow_store_collection = False
        _log_path = _default_log_path
    # Honour a user-customised log_path by re-pointing the handler (idempotent,
    # so no duplicate sink). No-op in the common case where it equals the default.
    if _log_path != _default_log_path:
        try:
            _configure_logging(_log_path)
        except Exception:  # noqa: BLE001 — bucket A: boot retains the startup log sink.
            logger.exception("Failed to configure custom log path; keeping startup logger")

    _log_session_boundary()
    _log_effective_config(_early_config)

    # Everything the interpreter reports out of band — a thread that died on an
    # exception, an unraisable __del__ failure, warnings.warn — plus Qt's own
    # message stream. Installed here, after the final sink is chosen so the
    # records land in the real log, and BEFORE QApplication: platform-plugin,
    # OpenGL and GL-context failures are emitted during its construction, and
    # they are the whole reason a "black window" report carries no evidence.
    install_process_log_hooks()
    install_qt_message_handler()
    # A hard kill, an OS shutdown or a native crash leaves no end record, so two
    # adjacent "Session start" lines with nothing between them are themselves
    # the diagnosis. Registered before the event loop so even a boot-time
    # SystemExit still writes one.
    atexit.register(_log_session_end, None, reason="atexit")

    # Clean-install nicety: make the default dicts_root exist before any
    # settings UI validates it (Issue #100 red-border state).
    _ensure_default_dicts_root(_early_config)

    # Whole-UI zoom: must be set before QApplication is constructed (Qt reads
    # QT_SCALE_FACTOR once, at construction). Restart-to-apply by nature.
    _apply_ui_zoom(_early_config)

    _configure_qt_application_policy()

    # Numbers read "0.30" and "184,200" whatever the system's number format.
    # Before QApplication, so no widget can exist yet to keep the system's
    # separators (see install_number_locale).
    install_number_locale()

    # Create application
    app = QApplication(sys.argv)
    app.setApplicationName("Anki Miner")
    app.setOrganizationName("AnkiMiner")

    # Install the crash net before any widget is built so exceptions escaping a
    # slot during tab construction are caught too (a bad path in a startup slot
    # would otherwise abort the whole process — the trailing-space batch bug).
    _install_excepthook(app, fail_fast=installer_smoke)

    # Resolve the platform's interface, fixed-width and Japanese faces before the
    # first widget exists (decision D44-B), so every widget is built and measured
    # against the font it will actually be drawn with. Fail-soft by design: a
    # missing bundled fallback logs and leaves Qt's own choice in place.
    initialize_application_fonts(app)

    # The accent focus ring is for keyboard users, and Qt's `:focus` fires on a
    # mouse click too, so clicking a pane boxed it. Installed on the application,
    # before the first widget: every dialog built later is covered without
    # knowing this exists.
    install_keyboard_focus_ring(app)

    # Set application icon
    icon_path = get_resource_dir() / "icons" / "anki_miner.svg"
    if icon_path.exists():
        app.setWindowIcon(QIcon(str(icon_path)))

    # Install UI translators BEFORE any widget is built — widgets capture their
    # tr() strings at construction time, and language is restart-to-apply (no
    # live retranslateUi). Stash on `app` so the translators outlive this call.
    app._translators = install_translators(app, _early_config.ui_language)  # type: ignore[attr-defined]

    # Seed the theme singleton from the single decoded startup config. Optional
    # local theme data must never block construction of the unstyled GUI.
    try:
        Theme.initialize(
            active=_early_config.theme,
            favorites=_early_config.theme_favorites,
            user_dir=_early_config.themes_root,
            font_scale=_dev_text_scale(),
        )
        Theme.apply_to_app(app)
    except Exception:  # noqa: BLE001 — bucket A: boot continues with Qt's default theme.
        if installer_smoke:
            raise
        logger.exception("Failed to initialize theme; continuing with Qt defaults")

    # Single-instance guard (Issue #100: double launch observed; two processes
    # contend on the shared sqlite DBs). Warn-not-block; skipped in the
    # installer smoke (no modal may ever open there). Keep the lock object
    # referenced on `app` so it lives (and auto-releases) with the process.
    if not installer_smoke:
        _instance_lock, _proceed = _acquire_instance_lock(ANKI_MINER_HOME / "instance.lock", _confirm_second_instance)
        if not _proceed:
            return
        app._instance_lock = _instance_lock  # type: ignore[attr-defined]
        # Held for the process lifetime whether or not instance.lock was ours:
        # a window past the warning has nothing else a command-line/API run can see.
        app._window_marker = _hold_window_marker(ANKI_MINER_HOME)  # type: ignore[attr-defined]
        _run_store_recovery_if_locked(
            _early_config,
            _instance_lock,
            allow_collection=_allow_store_collection,
        )

    # The focus-ring filter is off while the hidden window is built: it would be
    # called for every one of compose's ~175k style events and act on none
    # (perf, ~0.6 s of every start). Only this call: the modals before and after
    # it keep the ring.
    with suspended_keyboard_focus_ring(app):
        composed = compose_main_window(
            _early_config,
            suppress_optional_startup=installer_smoke,
        )
    window = composed.window
    stats_service = composed.stats_service
    analytics_tab = composed.analytics_tab

    # Offer what the last session left behind (D16-C). After translators and
    # every addTab, so the question is translated and Restore has somewhere to
    # put the rows; skipped in the installer smoke, where no modal may open.
    # Before commit_boot: its optional work runs inside this modal's event
    # loop, and a dictionary update resumes the very partial Discard deletes.
    if not installer_smoke:
        try:
            _offer_recovery_if_locked(window, getattr(app, "_instance_lock", None))
        except Exception:  # noqa: BLE001 — bucket A: recovery offer is skipped for this session.
            logger.exception("Could not offer the previous session's downloads and queues")

    # Full widget composition and required version save now form one commit
    # boundary. No startup worker is started before this returns successfully.
    window.commit_boot(suppress_optional=installer_smoke)

    # Config is final and the window (with its screen-issue banner) exists, so
    # this is the earliest point a stale config.language — e.g. a bundle
    # upgrade that stripped that language's engines (Task 6) — can be surfaced.
    # Optional like every other boot step below: a probe failure must not take
    # the rest of startup down with it.
    try:
        _warn_if_active_language_unavailable(window)
    except Exception:  # noqa: BLE001 — bucket A: boot continues without the banner.
        logger.exception("Could not check the active mining language's availability")

    # Show window first so the user sees the UI immediately. The stats DB open
    # runs off-thread below. The YouTube tab's episode processor is built even
    # lazier — on first Mine click — because the dictionary chain dominates
    # startup cost.
    if installer_smoke:
        app.setQuitOnLastWindowClosed(False)
    window.show()

    if installer_smoke:
        _schedule_installer_smoke(app, window)
        smoke_result = app.exec()
        # The failure branch of _schedule_installer_smoke calls app.exit() on
        # the very first event-loop tick, before window.close() ever runs --
        # so none of MainWindow's torn-down widgets get the extra loop
        # iterations that the success path's finish() gets for free. The
        # theme gallery alone deleteLater()s dozens of QObjects per rebuild
        # (settings-tab construction rebuilds it twice more after the
        # initial, empty one); left pending, PyQt/sip's interpreter-exit
        # wrapper cleanup walks into one and segfaults (SIGSEGV in
        # cleanup_qobject, confirmed with gdb). See _drain_deferred_deletes.
        _destroy_window_before_exit(app, window)
        sys.exit(smoke_result)

    # Install the main-thread stall watchdog: a heartbeat QTimer + daemon
    # monitor that logs a WARNING with the GUI stack whenever the event loop
    # blocks past the threshold. Stored on the window so it isn't GC'd; its
    # stop() is hooked into MainWindow.closeEvent (daemon=True is the backstop).
    install_stall_watchdog(window)

    _start_stats_load(window, stats_service, analytics_tab)

    # The tagger/dictionary prewarm is NOT started here. It is optional startup
    # work like every other, so it waits behind first-run setup with the rest —
    # see MainWindow._start_post_setup_boot_once.

    # Run event loop. The exit code is captured rather than handed straight to
    # sys.exit so a requested restart (D39b-A) can start the replacement only
    # after the loop has returned and this process is done with its stores.
    exit_code = app.exec()
    if window.mining_marker is not None:
        window.mining_marker.release()
    # Everything below is expected to take well under a second. If it wedges
    # instead — a worker that will not join, a sip teardown walking a dead
    # QObject — nothing of ours runs again to report it, so arm the dump first
    # and disarm it once the exit is actually reached.
    dump_stacks_later(20)
    _relaunch_if_requested(app)
    _destroy_window_before_exit(app, window)
    _release_window_marker(app)
    _log_session_end(exit_code, reason="exec-returned")
    cancel_stack_dump()
    sys.exit(exit_code)


if __name__ == "__main__":
    main()
