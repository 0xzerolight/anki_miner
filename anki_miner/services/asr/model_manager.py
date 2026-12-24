"""ASR model management — download and presence checks.

Stateless functions that take ``models_root`` explicitly so they have no
coupling to the global config. Callers are responsible for passing
``config.asr_models_root``.
"""

import contextlib
import logging
import os
import shutil
import tempfile
import threading
from collections.abc import Iterator
from pathlib import Path

from anki_miner.exceptions import DownloadFailed, SetupError
from anki_miner.interfaces.progress import DownloadProgressFn
from anki_miner.services._install_common import sweep_stale
from anki_miner.services.asr import _engine
from anki_miner.utils.atomic_io import atomic_replace_dir, reconcile_backups_in
from anki_miner.utils.logging_ext import log_summary

logger = logging.getLogger(__name__)

KNOWN_MODELS: frozenset[str] = frozenset({"large-v3", "small"})
DEFAULT_MODEL: str = "large-v3"

#: Approximate download size per Whisper model, in MB. faster-whisper's
#: CTranslate2 weights on Hugging Face (Systran/faster-whisper-<name>):
#: large-v3's model.bin is about 3.09 GB, small's about 484 MB.
MODEL_APPROX_MB: dict[str, int] = {"large-v3": 3090, "small": 480}

#: Folder name prefix of a download a dropped connection stopped; the next try continues it.
_PARTIAL_PREFIX = ".partial-"

#: How often a running download's folder is measured.
_PROGRESS_INTERVAL_S = 1.0

#: Whisper language tokens only large-v3's vocabulary has (it added <|yue|>);
#: `small` stops at 99 languages. Value: the code such a model decodes the
#: language with instead, or None to refuse (owner ruling 2026-10-08).
_LARGE_V3_ONLY_LANGUAGES: dict[str, str | None] = {"yue": None}


def decode_language(model_name: str, language: str) -> str:
    """The Whisper code *model_name* transcribes *language* with. Raises SetupError when it cannot."""
    if model_name == DEFAULT_MODEL or language not in _LARGE_V3_ONLY_LANGUAGES:
        return language
    substitute = _LARGE_V3_ONLY_LANGUAGES[language]
    if substitute is None:
        raise SetupError(
            f"The {model_name} speech model cannot transcribe this language ({language}). "
            "Choose large-v3 in Settings → Transcription & Alignment."
        )
    return substitute


#: Files faster-whisper / ctranslate2 require alongside ``model.bin`` for a
#: model to actually load. We require at least ``config.json`` so a download
#: interrupted before the metadata landed is not mistaken for a complete model.
_REQUIRED_SIBLING = "config.json"


def _name_matches(part: str, name: str) -> bool:
    """Return True if directory-name *part* corresponds to model *name*.

    Anchored to the faster-whisper HF-cache convention
    ``models--<org>--faster-whisper-<name>`` (so ``large`` does not match a
    ``large-v3`` directory), while still accepting a flat
    ``faster-whisper-<name>`` or bare ``<name>`` layout.
    """
    return part == name or part.endswith(f"faster-whisper-{name}")


def is_downloaded(name: str, models_root: Path) -> bool:
    """Return True if the model *name* is present **and complete** in *models_root*.

    Presence of ``model.bin`` alone is not sufficient: an interrupted download
    can leave a truncated ``model.bin`` (or one without its metadata) that would
    then fail at load time with an opaque ctranslate2 error. We therefore require:

    1. a ``model.bin`` whose containing path has an ancestor directory matching
       *name* (see :func:`_name_matches`, anchored to the faster-whisper layout);
    2. a non-empty ``model.bin`` (resolving symlinks — HF stores the real bytes
       in a ``blobs/`` blob the snapshot links to);
    3. the required ``config.json`` sibling in the same directory.

    Note that :func:`download` promotes models into *models_root* atomically, so
    in normal operation *models_root* never contains a partial model; this check
    is defense-in-depth against externally corrupted or pre-existing caches.

    Args:
        name: Model identifier (must be in ``KNOWN_MODELS``).
        models_root: Directory that contains downloaded model subdirectories;
            typically ``config.asr_models_root``.

    Returns:
        ``True`` if a complete model is present, ``False`` otherwise.
    """
    reconcile_backups_in(models_root)
    if not models_root.exists():
        return False
    for candidate in models_root.rglob("model.bin"):
        if candidate.parent == models_root:
            # model.bin sitting directly in models_root itself — not a valid layout
            continue
        rel_parts = candidate.relative_to(models_root).parts
        if any(".bak-" in part or part.startswith((".staging-", _PARTIAL_PREFIX)) for part in rel_parts):
            continue
        if not any(_name_matches(part, name) for part in rel_parts):
            continue
        # Integrity: non-empty payload + required metadata sibling present.
        try:
            if candidate.stat().st_size == 0:
                continue
        except OSError as exc:
            # Dangling symlink (incomplete download) — treat as not present.
            # DEBUG: the app then offers to download a model the user believes
            # is already there, and the path is what says which file is broken.
            logger.debug(
                "Ignored failure during ASR model integrity stat of %s: %s: %s",
                candidate,
                type(exc).__name__,
                exc,
            )
            continue
        if not (candidate.parent / _REQUIRED_SIBLING).is_file():
            continue
        return True
    return False


def _staged_bytes(staging: Path) -> int:
    """Bytes in *staging*, partial files included; a snapshot's links to blobs are not counted twice."""
    total = 0
    for path in staging.rglob("*"):
        # A finished file is renamed while this walks.
        with contextlib.suppress(OSError):
            if path.is_file() and not path.is_symlink():
                total += path.stat().st_size
    return total


@contextlib.contextmanager
def _measured(name: str, staging: Path, progress: DownloadProgressFn | None) -> Iterator[None]:
    """Report the size of *staging* against the model's known size while the body runs.

    The download itself is one blocking call that reports nothing. The known
    size is approximate, so the report stops at 99% until the call returns.
    """
    total = MODEL_APPROX_MB.get(name, 0) * 1_000_000
    if progress is None or not total:
        yield
        return
    stop = threading.Event()

    def _poll() -> None:
        while not stop.wait(_PROGRESS_INTERVAL_S):
            progress(min(_staged_bytes(staging), total * 99 // 100), total, "Downloading")

    poller = threading.Thread(target=_poll, name="asr-model-progress", daemon=True)
    poller.start()
    try:
        yield
    finally:
        stop.set()
        poller.join()


def _keep_partial(staging: Path, partial: Path) -> None:
    """Move what a dropped connection left to *partial*, for the next try.

    ``refs`` goes first: offline, huggingface_hub follows it to the snapshot
    folder and returns that as the finished model without checking its files.
    """
    with contextlib.suppress(OSError):
        if not _staged_bytes(staging):
            return
        for refs in staging.glob("models--*/refs"):
            shutil.rmtree(refs)
        os.replace(staging, partial)


def download(name: str, models_root: Path, cancel_event=None, progress: DownloadProgressFn | None = None) -> None:
    """Download model *name* into *models_root* atomically.

    The model is fetched into a private staging directory *inside* ``models_root``
    (same filesystem, so promotion is atomic) and only moved into place on
    success. A failure, exception, or a ``cancel_event`` set mid-download promotes
    nothing — no partial model is ever visible to :func:`is_downloaded`. After a
    dropped connection the staged files are kept and the next call continues
    them; huggingface_hub names a partial file after its content hash, so a
    model that changed in between starts over.

    Args:
        name: Model identifier (must be in ``KNOWN_MODELS``).
        models_root: Target directory; created if it does not exist.
        cancel_event: Optional ``threading.Event``. Checked before the download
            starts and after it returns; the underlying HF download itself is a
            single blocking call and cannot be interrupted mid-transfer, so a
            mid-download cancel takes effect once the transfer finishes — at
            which point nothing is promoted.
        progress: Optional callback, given the approximate bytes so far and the
            model's approximate size about once a second.

    Raises:
        DownloadFailed: the connection failed. Any other error of the library
            is raised unchanged.
    """
    logger.info(
        "ASR model install: host=%s expected_bytes=%s model=%s",
        "huggingface.co",
        "-",
        name,
    )
    if cancel_event is not None and cancel_event.is_set():
        return
    models_root.mkdir(parents=True, exist_ok=True)
    # Reclaim orphans from a previous killed download: a hard kill skips the
    # finally below, and nothing says which of its bytes reached the disk. Only
    # one model download runs at a time, and sweep_stale does not enter ggml/.
    sweep_stale(models_root)

    staging = Path(tempfile.mkdtemp(prefix=f".staging-{name}-", dir=models_root))
    partial = models_root / f"{_PARTIAL_PREFIX}{name}"
    try:
        if partial.is_dir():
            staging.rmdir()
            os.replace(partial, staging)
            logger.info("Continuing the ASR model download: model=%s bytes=%d", name, _staged_bytes(staging))
        # cache_dir (NOT download_root): faster-whisper's download_model has no
        # download_root param — that belongs to WhisperModel. cache_dir lays out
        # the HF cache tree (models--Systran--faster-whisper-<name>/snapshots/…)
        # that both is_downloaded and WhisperModel(download_root=…,
        # local_files_only=True) expect. output_dir would flatten it and break both.
        try:
            with _measured(name, staging, progress):
                _engine.get_download_fn()(name, cache_dir=str(staging))
        except _engine.download_connection_errors() as exc:
            _keep_partial(staging, partial)
            # The library's text speaks of hubs, snapshots and revisions: log only.
            logger.warning("ASR model download failed: model=%s error=%s: %s", name, type(exc).__name__, exc)
            raise DownloadFailed(
                "The model could not be downloaded. Check your internet connection and try again."
            ) from exc

        if cancel_event is not None and cancel_event.is_set():
            # Cancelled after the transfer completed; discard the staged copy.
            return

        # A partial file of an older version of the model was not continued.
        for leftover in staging.rglob("*.incomplete"):
            leftover.unlink()

        byte_count = sum(path.stat().st_size for path in staging.rglob("*") if path.is_file())

        # Promote each top-level staged entry into models_root atomically.
        for entry in staging.iterdir():
            dest = models_root / entry.name
            if entry.is_dir():
                atomic_replace_dir(entry, dest)
            else:
                os.replace(entry, dest)
        log_summary(
            logger,
            "ASR model install done",
            installed=name,
            bytes=byte_count,
        )
    finally:
        # Best-effort cleanup on success or an already-failing install path.
        shutil.rmtree(staging, ignore_errors=True)
