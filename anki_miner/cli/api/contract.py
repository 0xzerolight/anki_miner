"""The API's wire vocabulary: schema, commands, stable error codes (API.md)."""

from __future__ import annotations

from anki_miner.exceptions import AnkiBusyError, AnkiConnectionError

API_SCHEMA = 1
COMMANDS = (
    "mine",
    "check",
    "version",
    "profiles",
    "settings-export",
    "render",
    "media",
    "settings-import",
    "setup",
    "fetch",
    "transcribe",
    "sync",
    "extract",
    "video-ocr",
    "retime",
    "ocr",
    "inspect",
    "assess",
)
#: Commands that turn files into files, one run per episode (``jobs.py``): ``<name> FILE``.
JOB_COMMANDS = (
    "fetch",
    "transcribe",
    "sync",
    "extract",
    "video-ocr",
    "retime",
    "ocr",
    "assess",
)
#: What this build adds beyond 3.5.0's API, by stable name (API.md, "version"). One name per
#: addition, appended when it ships; a caller checks a name instead of comparing versions.
FEATURES = (
    "sentence-rules-off",
    "bold-target",
    "named-words-whitelisted",
    "script-fold",
    "filter-names",
    "word-from-line",
    "dry-run",
    "render",
    "media",
    "settings-import",
    "setup",
    "fetch",
    "beside-window",
    "transcribe",
    "sync",
    "tracks",
    "video-ocr",
    "retime",
    "reading",
    "manga",
    "audio-episodes",
    "check-speech-ocr",
    "setup-speech-ocr",
    "ocr",
    "inspect",
    "assess",
    "card-session",
    "mine-readiness-v1",
    "sentence-render",
    "media-audio-only",
    "settings-export-no-keys",
    "media-plan-v1",
    "prepared-media-v1",
    "line-skip",
)

BUSY = "BUSY"
ANKI_UNREACHABLE = "ANKI_UNREACHABLE"
SETUP_ERROR = "SETUP_ERROR"  # the proposal's smaller version of the six setup codes
PROFILE_UNREADABLE = "PROFILE_UNREADABLE"
SUBTITLE_UNREADABLE = "SUBTITLE_UNREADABLE"
VIDEO_UNREADABLE = "VIDEO_UNREADABLE"
BAD_RUN_FILE = "BAD_RUN_FILE"
BAD_ARGUMENTS = "BAD_ARGUMENTS"  # not in the proposal: a command line that does not parse
MINING_FAILED = "MINING_FAILED"  # not in the proposal: the pipeline returned a failure
CANCELLED = "CANCELLED"  # a run, or a whole call (setup)
YOUTUBE_REFUSED = "YOUTUBE_REFUSED"  # fetch: a video Video -> YouTube refuses before downloading
FETCH_FAILED = "FETCH_FAILED"  # fetch: the probe, download or subtitle step failed
SOURCE_UNREADABLE = "SOURCE_UNREADABLE"  # a book, text, manga volume or web article that does not load
AUDIO_UNREADABLE = "AUDIO_UNREADABLE"  # an audio file that does not open
OCR_FAILED = "OCR_FAILED"  # ocr: mokuro failed on a volume
TRACK_NOT_FOUND = "TRACK_NOT_FOUND"  # no subtitle track has that index
TRACK_NOT_TEXT = "TRACK_NOT_TEXT"  # extract: an image track (PGS, VobSub) has no text to copy
TRACK_NOT_IMAGE = "TRACK_NOT_IMAGE"  # video-ocr: a text track needs no OCR (extract copies it)
INTERNAL = "INTERNAL"


class ApiError(Exception):
    """A refusal or failure with its stable code; ``message`` is the English text."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def setup_failure(exc: BaseException) -> ApiError:
    """A preflight exception as its code: a dead connection or a busy (syncing) Anki is ANKI_UNREACHABLE.

    The rest are SETUP_ERROR.
    """
    from anki_miner.services.anki_service import is_transient_anki_transport_error

    if isinstance(exc, AnkiBusyError) or (
        isinstance(exc, AnkiConnectionError) and is_transient_anki_transport_error(exc)
    ):
        return ApiError(ANKI_UNREACHABLE, str(exc))
    return ApiError(SETUP_ERROR, str(exc))


def run_verdict(run_id: str, *, error: ApiError | None = None, file: str | None = None) -> dict[str, object]:
    """One entry of a verdict's ``runs``."""
    return {
        "run_id": run_id,
        "ok": error is None,
        "error": error.code if error else None,
        "message": error.message if error else None,
        "file": file,
    }
