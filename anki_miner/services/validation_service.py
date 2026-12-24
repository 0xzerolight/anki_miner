"""Service for validating system setup and dependencies."""

import logging
import shlex
import subprocess
import sys
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from typing import overload

import requests

from anki_miner.config import AnkiMinerConfig, paths
from anki_miner.exceptions import AnkiConnectionError
from anki_miner.models import ValidationIssue, ValidationResult
from anki_miner.services._ankiconnect import post_action, redact_ankiconnect_url
from anki_miner.services.anki_note_builder import (
    always_filled_targets,
    configured_target_field_names,
    field_mapping_error,
    field_target_collision_message,
    no_note_type_message,
)
from anki_miner.services.mokuro_installer import manga_ocr_state
from anki_miner.services.resource_staleness import format_stale_family_message
from anki_miner.utils import ensure_directory
from anki_miner.utils.alass_resolver import resolve_alass
from anki_miner.utils.ffmpeg_resolver import resolve_ffmpeg, resolve_ffprobe
from anki_miner.utils.logging_ext import capped, log_summary
from anki_miner.utils.mokuro_resolver import mokuro_available, resolve_mokuro
from anki_miner.utils.subprocess_log import log_command, mask_argv
from anki_miner.utils.subprocess_utils import no_window_kwargs
from anki_miner.utils.ytdlp_resolver import managed_ytdlp_lock, resolve_ytdlp

logger = logging.getLogger(__name__)

#: How long a ``--version`` probe may run before the check reports a timeout.
_TOOL_PROBE_TIMEOUT_SECONDS = 10

#: Age at which a resolved yt-dlp earns a staleness nudge. Generous on purpose:
#: yt-dlp ships roughly monthly and a fresh install downloads the latest yt-dlp on
#: first use, so this must not fire on a healthy install that simply has auto-update
#: off and a recent manual download.
_YTDLP_STALE_AFTER_DAYS = 120

#: How long :meth:`ValidationService._check_ytdlp` waits for the yt-dlp lock before
#: reporting it busy. Bounded, not zero: at startup the validation worker and the
#: scheduled auto-update overlap, and a cold-cache SHA-256 of the managed binary or a
#: ``--version`` probe holds the lock about a second — an instant give-up mislabelled
#: a healthy install as busy. 10s rides over those and is still nothing against the
#: 3h transfer this refuses to park behind.
_YTDLP_LOCK_WAIT_SECONDS = 10.0

#: The check could not look at yt-dlp, which says nothing about whether it is
#: installed. MainWindow leaves the Settings -> YouTube button alone on this text.
YTDLP_BUSY_MESSAGE = (
    "yt-dlp is busy — a yt-dlp task is running, so its version could not be checked. "
    "Re-run this check once that task finishes."
)

#: Manga OCR's absence for manga-ocr's language. System Health reads all three
#: texts below as "Not installed" by their prefixes.
MOKURO_NOT_FOUND_MESSAGE = "mokuro not found — Utilities → Manga OCR is unavailable; install it on that tab"
#: A recogniser language with no in-app mokuro: a PATH one cannot run the
#: recogniser, so "not found" would be wrong beside it.
_APP_MOKURO_MISSING = (
    "Manga OCR in this language needs Anki Miner's own mokuro — install it on the Utilities → Manga OCR tab"
)
#: A recogniser language with the in-app mokuro but not onnxruntime or its model.
_MODEL_MISSING = "Manga OCR model not downloaded — Utilities → Manga OCR downloads the model for this language"


@dataclass(frozen=True)
class ResourceReadiness:
    """What each resource family can actually do right now.

    One object rather than three separate probes because the setup wizard's
    page base keeps exactly one live-check worker as its generation counter --
    a second concurrent probe would have no way to be recognised as stale.

    The dictionary's ``bool`` and the other two families' ``bool | None`` are
    deliberately different types. ``None`` means "nothing configured", which
    for frequency and pitch is a legitimate resting state and must never be
    rendered as a problem; a dictionary has no such state, because without one
    every mined card comes out with no definition (D26).
    """

    dictionary: tuple[bool, str]
    frequency: tuple[bool | None, str]
    pitch: tuple[bool | None, str]


def _classify_resolved(base: str, resolved: str) -> str:
    """Classify a resolved external-binary path for the success message.

    Returns a short bracketed suffix describing where the binary came from:

    - ``[system PATH]`` — the resolver returned the bare literal (PATH lookup).
    - ``[bundled]`` — the resolved path lives under the frozen ``sys._MEIPASS``.
    - ``[app-managed]`` — an in-app download under ``ANKI_MINER_HOME``.
    - ``[venv]`` — a console script beside ``sys.executable`` (a pip/pipx install).
    - ``[custom path]`` — an explicit config override / any other absolute path.

    The app-managed and venv cases exist because yt-dlp resolves through tiers the
    ffmpeg-era version of this function had no concept of; labelling both
    "[custom path]" told the user their binary came from a setting they never set.
    """
    if resolved == base:
        return "[system PATH]"
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass is not None and resolved.startswith(str(meipass)):
        return "[bundled]"
    resolved_path = Path(resolved)
    if _is_within(resolved_path, paths.ANKI_MINER_HOME):
        return "[app-managed]"
    if _is_within(resolved_path, Path(sys.executable).parent):
        return "[venv]"
    return "[custom path]"


def _is_within(candidate: Path, directory: Path) -> bool:
    """True when *candidate* sits inside *directory* (best-effort, never raises)."""
    try:
        candidate.resolve().relative_to(directory.resolve())
    except (ValueError, OSError):
        return False
    return True


@overload
def _record(key: str, ok: bool, message: str, **fields: object) -> tuple[bool, str]: ...


@overload
def _record(key: str, ok: None, message: str, **fields: object) -> tuple[None, str]: ...


def _record(key: str, ok: bool | None, message: str, **fields: object) -> tuple[bool | None, str]:
    """Log one ``Validation check:`` receipt and return the check's verdict.

    System Health renders a badge per check and keeps only the failures as
    issues, so a log read after the fact had no record of what was actually
    probed -- which binary path answered, which AnkiConnect endpoint was tried,
    which deck was looked for. Every check routes its verdict through here so
    the log carries one line per check with that subject attached.

    Returns the ``(ok, message)`` tuple unchanged so a call site stays a single
    ``return _record(...)``.

    Args:
        key: Stable check name (the grep key: ``ffmpeg``, ``ankiconnect``, ...).
        ok: True for a passing check, False for a failing one, None for an
            optional resource that is simply not configured.
        message: The user-facing detail the check returns.
        **fields: Extra subject context (``path``, ``url``, ``deck``, ...).

    Returns:
        ``(ok, message)``.
    """
    if ok is False:
        level = logging.WARNING
    elif ok is None:
        # Nothing configured is a resting state for the optional families, not
        # a problem: recorded for the inventory, not for the user's attention.
        level = logging.DEBUG
    else:
        level = logging.INFO
    log_summary(logger, "Validation check:", level=level, check=key, ok=ok, detail=message, **fields)
    return ok, message


class ValidationService:
    """Validate system setup and dependencies (stateless service)."""

    def __init__(self, config: AnkiMinerConfig):
        """Initialize the validation service.

        Args:
            config: Configuration to validate against
        """
        self.config = config

    def validate_setup(self) -> ValidationResult:
        """Run all validation checks.

        Returns:
            ValidationResult with status of each check

        Note:
            This method never raises exceptions - all errors are captured
            in the ValidationResult.
        """
        issues = []
        # Success messages are otherwise discarded (issues carry only failures), but
        # the Settings → YouTube status line needs the resolved version + tier. This
        # check already runs off the GUI thread, so surfacing it here is what keeps a
        # `--version` subprocess off a panel-load path.
        tool_versions: dict[str, str] = {}

        # Check AnkiConnect
        ankiconnect_ok, anki_msg = self._check_ankiconnect()
        if not ankiconnect_ok:
            issues.append(
                ValidationIssue(
                    component="AnkiConnect",
                    severity="ERROR",
                    message=anki_msg,
                )
            )

        # Check ffmpeg
        ffmpeg_ok, ffmpeg_msg = self._check_ffmpeg()
        if not ffmpeg_ok:
            issues.append(
                ValidationIssue(
                    component="ffmpeg",
                    severity="ERROR",
                    message=ffmpeg_msg,
                )
            )

        # Check ffprobe (audio-track detection depends on it)
        ffprobe_ok, ffprobe_msg = self._check_ffprobe()
        if not ffprobe_ok:
            issues.append(
                ValidationIssue(
                    component="ffprobe",
                    severity="ERROR",
                    message=ffprobe_msg,
                )
            )

        # Check alass (optional — subtitle retiming only; absent is non-fatal)
        alass_ok, alass_msg = self._check_alass()
        if not alass_ok:
            issues.append(
                ValidationIssue(
                    component="alass",
                    severity="WARNING",
                    message=alass_msg,
                )
            )

        # Check yt-dlp (optional — YouTube mining only; absent is non-fatal).
        # Previously unchecked entirely, which is why a missing yt-dlp stayed
        # invisible until the user hit a per-row "Probe failed" in the YouTube tab.
        ytdlp_ok, ytdlp_msg = self._check_ytdlp()
        tool_versions["yt-dlp"] = ytdlp_msg if ytdlp_ok else ""
        if not ytdlp_ok:
            issues.append(
                ValidationIssue(
                    component="yt-dlp",
                    severity="WARNING",
                    message=ytdlp_msg,
                )
            )
        else:
            stale_msg = self._ytdlp_staleness_warning(ytdlp_msg)
            if stale_msg is not None:
                _record("yt-dlp-age", False, stale_msg, version=ytdlp_msg.split()[0] if ytdlp_msg else None)
                issues.append(
                    ValidationIssue(
                        component="yt-dlp",
                        severity="WARNING",
                        message=stale_msg,
                    )
                )

        # Check mokuro (optional — Utilities → Manga OCR only; absent is non-fatal).
        # Manga OCR exists only for a language with the "manga_ocr" capability, so
        # elsewhere a missing mokuro is no issue; the version still records. A
        # recogniser language needs the in-app mokuro plus its parts, which
        # manga_ocr_state (the tab's own probe) decides.
        from anki_miner.languages.registry import config_language, get_profile

        mokuro_ok, mokuro_msg = self._check_mokuro()
        tool_versions["mokuro"] = mokuro_msg if mokuro_ok else ""
        profile = get_profile(config_language(self.config))
        if "manga_ocr" in profile.capabilities:
            if not profile.ocr_recognizer:
                if not mokuro_ok:
                    issues.append(ValidationIssue(component="mokuro", severity="WARNING", message=mokuro_msg))
            else:
                state = manga_ocr_state(self.config)
                if not state:
                    message = _MODEL_MISSING if state.mokuro else _APP_MOKURO_MISSING
                    issues.append(ValidationIssue(component="mokuro", severity="WARNING", message=message))

        # The mining language's engine (spaCy model, jieba, ...). Without it no
        # word parses, so it is an ERROR; the version slot names the language.
        engine_ok, engine_msg = self._check_language_engine()
        tool_versions["language-engine"] = engine_msg if engine_ok else ""
        if not engine_ok:
            issues.append(ValidationIssue(component="Language Engine", severity="ERROR", message=engine_msg))

        # Check deck exists (only if AnkiConnect is working)
        deck_ok = False
        if ankiconnect_ok:
            deck_ok, deck_msg = self._check_deck_exists()
            if not deck_ok:
                issues.append(
                    ValidationIssue(
                        component="Anki Deck",
                        severity="ERROR",
                        message=deck_msg,
                    )
                )

        # Check note type exists (only if AnkiConnect is working)
        note_type_ok = False
        if ankiconnect_ok:
            note_type_ok, note_type_msg = self._check_note_type_exists()
            if not note_type_ok:
                issues.append(
                    ValidationIssue(
                        component="Note Type",
                        severity="ERROR",
                        message=note_type_msg,
                    )
                )

        # Check field names exist on note type (only if note type is valid)
        fields_ok = False
        if ankiconnect_ok and note_type_ok:
            fields_ok, fields_msg = self._check_field_names_exist()
            if not fields_ok:
                issues.append(
                    ValidationIssue(
                        component="Field Mapping",
                        severity="WARNING",
                        message=fields_msg,
                    )
                )

        # Ensure temp folder exists
        try:
            ensure_directory(self.config.media_temp_folder)
        except Exception as e:
            logger.exception("Unexpected error creating temp folder")
            _record(
                "temp-folder",
                False,
                f"Could not create temp folder: {e}",
                path=self.config.media_temp_folder,
                error=type(e).__name__,
                cause=str(e),
            )
            issues.append(
                ValidationIssue(
                    component="Temp Folder",
                    severity="WARNING",
                    message=f"Could not create temp folder: {e}",
                )
            )
        else:
            _record("temp-folder", True, "Temp folder is writable", path=self.config.media_temp_folder)

        # Offline dictionary readiness. Reported for its own sake, not as a
        # by-product of a file existing: mining without a usable offline
        # dictionary produces cards with no definition, which is the failure the
        # first-run setup used to let people walk into by calling the dictionary
        # optional. Still a WARNING, so startup never blocks on it (mining
        # itself refuses to start without one: require_usable_offline_provider),
        # but it is now emitted for "none configured" too, which the old
        # on-disk check could not represent.
        dictionary_ok, dictionary_msg = self._check_offline_dictionary()
        if dictionary_ok:
            tool_versions["offline-dictionary"] = dictionary_msg
        else:
            issues.append(
                ValidationIssue(
                    component="Offline Dictionary",
                    severity="WARNING",
                    message=dictionary_msg,
                )
            )

        # Pitch/frequency "resource missing" warnings were removed with the
        # use_pitch_accent / use_frequency_data flags: activation is now derived
        # from the resource being present (pitch_active / frequency_active = an
        # enabled source in the chain), so a "wanted but missing" state is no
        # longer representable. That still holds.
        #
        # "Wanted but BROKEN" is a different state and is representable: the
        # source is enabled, on disk, and unusable because an app upgrade bumped
        # the index schema. Reported here so the silent failure it causes
        # (frequency: no rank and no rank filtering; pitch: blank field; audio
        # packs: cards fall through to the online sources) is not the user's
        # only clue. Nothing configured stays silent — all three families are
        # optional, and the checks return None for it.
        for component, key, check in (
            ("Frequency Sources", "frequency-sources", self._check_frequency_sources),
            ("Pitch Sources", "pitch-sources", self._check_pitch_sources),
            ("Audio Packs", "audio-packs", self._check_audio_packs),
        ):
            ok, message = check()
            if ok is None:
                # Not configured: the row renders "not configured (optional)".
                tool_versions[key] = ""
            elif ok:
                tool_versions[key] = message
            else:
                issues.append(ValidationIssue(component=component, severity="WARNING", message=message))

        return ValidationResult(
            ankiconnect_ok=ankiconnect_ok,
            ffmpeg_ok=ffmpeg_ok,
            ffprobe_ok=ffprobe_ok,
            deck_exists=deck_ok,
            note_type_exists=note_type_ok,
            field_mapping_ok=fields_ok,
            issues=issues,
            tool_versions=tool_versions,
            language_engine_ok=engine_ok,
        )

    def check_ankiconnect(self) -> tuple[bool, str]:
        """Public wrapper over :meth:`_check_ankiconnect` (setup wizard).

        Returns:
            Tuple of (success, message) — identical to the private method.
        """
        return self._check_ankiconnect()

    def check_field_names(self) -> tuple[bool, str]:
        """Public wrapper over the field-mapping check (setup wizard).

        Returns:
            Tuple of (success, message) — identical to the private method.
        """
        return self._check_field_names_exist()

    def check_deck_exists(self) -> tuple[bool, str]:
        """Public wrapper over :meth:`_check_deck_exists` (setup wizard).

        Returns:
            Tuple of (success, message) — identical to the private method.
        """
        return self._check_deck_exists()

    def check_note_type_exists(self) -> tuple[bool, str]:
        """Public wrapper over :meth:`_check_note_type_exists` (setup wizard).

        Returns:
            Tuple of (success, message) — identical to the private method.
        """
        return self._check_note_type_exists()

    def check_offline_dictionary(self) -> tuple[bool, str]:
        """Public wrapper over :meth:`_check_offline_dictionary` (setup wizard).

        Returns:
            Tuple of (success, message) — identical to the private method.
        """
        return self._check_offline_dictionary()

    def check_resource_readiness(self) -> ResourceReadiness:
        """Probe all three resource families in one pass (setup wizard).

        Goes through the public :meth:`check_offline_dictionary` for the
        dictionary leg so that wrapper stays the single dictionary-readiness
        entry point rather than becoming a second, drifting copy of the same
        question.

        Scans registry snapshots only -- see :meth:`_check_offline_dictionary`
        for why a readiness probe must never open a provider.
        """
        return ResourceReadiness(
            dictionary=self.check_offline_dictionary(),
            frequency=self._check_frequency_sources(),
            pitch=self._check_pitch_sources(),
        )

    def _check_ankiconnect(self) -> tuple[bool, str]:
        """Check if AnkiConnect is running and accessible.

        Returns:
            Tuple of (success, message)
        """
        url = self.config.ankiconnect_url
        # AI-02: the request takes the URL with its key; the receipt never shows it.
        log_url = redact_ankiconnect_url(url)
        try:
            version = post_action(
                url,
                "version",
                timeout=5,
            )
        except AnkiConnectionError as e:
            cause = e.__cause__
            if isinstance(cause, requests.exceptions.ConnectionError):
                message = "Cannot connect to Anki. Is Anki running with AnkiConnect installed?"
            elif isinstance(cause, requests.exceptions.Timeout):
                message = "Connection to AnkiConnect timed out"
            else:
                message = f"AnkiConnect error: {e}"
            return _record("ankiconnect", False, message, url=log_url, error=type(e).__name__, cause=str(e))
        except Exception as e:
            logger.exception("Unexpected error checking AnkiConnect")
            return _record(
                "ankiconnect", False, f"Unexpected error: {e}", url=log_url, error=type(e).__name__, cause=str(e)
            )
        return _record(
            "ankiconnect",
            True,
            f"AnkiConnect v{version if version is not None else 'unknown'} is running",
            url=log_url,
            version=version,
        )

    @staticmethod
    def _check_tool(
        name: str,
        resolved_path: str,
        *,
        version_flag: str = "-version",
        prefix_args: tuple[str, ...] = (),
        missing_message: str | None = None,
    ) -> tuple[bool, str]:
        """Run ``<resolved_path> <version_flag>`` and classify the result.

        Shared body for every external-binary check. ``name`` is the bare tool name
        used in messages and bundled/system/custom classification; ``resolved_path``
        is the already-resolved binary to invoke (so a frozen bundle validates the
        bundled binary, not whatever is on PATH).

        Args:
            version_flag: ffmpeg/ffprobe use the single-dash ``-version``; alass and
                yt-dlp use ``--version``.
            prefix_args: Arguments that must precede the version flag.
            missing_message: Overrides the generic not-found text for optional tools
                that want to name the feature the user loses.

        Returns:
            Tuple of (success, message)
        """
        argv = [resolved_path, *prefix_args, version_flag]
        # Logged before the run: a spawn that never happens (missing binary,
        # unverified path) still has to leave the exact command in the log.
        log_command(logger, name, argv, timeout_s=_TOOL_PROBE_TIMEOUT_SECONDS)
        rendered_argv = shlex.join(mask_argv(argv))
        try:
            result = subprocess.run(
                argv,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=_TOOL_PROBE_TIMEOUT_SECONDS,
                **no_window_kwargs(),  # hide the Windows cmd.exe flash (Issue #79)
            )

            if result.returncode != 0:
                return _record(
                    name,
                    False,
                    f"{name} returned non-zero exit code",
                    path=resolved_path,
                    argv=rendered_argv,
                    rc=result.returncode,
                )

            # Extract version from first line
            version_line = result.stdout.split("\n")[0] if result.stdout else "unknown"
            message = f"{version_line} {_classify_resolved(name, resolved_path)}"
            return _record(name, True, message, path=resolved_path)

        except FileNotFoundError:
            message = missing_message or f"{name} not found. Install it and ensure it's in PATH"
            return _record(name, False, message, path=resolved_path, argv=rendered_argv, error="FileNotFoundError")
        except subprocess.TimeoutExpired:
            return _record(
                name,
                False,
                f"{name} check timed out",
                path=resolved_path,
                argv=rendered_argv,
                error="TimeoutExpired",
            )
        except Exception as e:
            logger.exception("Unexpected error checking %s", name)
            return _record(
                name,
                False,
                f"Unexpected error: {e}",
                path=resolved_path,
                argv=rendered_argv,
                error=type(e).__name__,
            )

    def _check_ffmpeg(self) -> tuple[bool, str]:
        """Check if ffmpeg is installed and accessible.

        Routes through ``resolve_ffmpeg`` so a frozen bundle validates the
        bundled binary (not whatever happens to be on PATH) and the success
        message reports whether the resolved binary is bundled / system / custom.

        Returns:
            Tuple of (success, message)
        """
        return self._check_tool("ffmpeg", resolve_ffmpeg(self.config))

    def _check_ffprobe(self) -> tuple[bool, str]:
        """Check if ffprobe is installed and accessible.

        Mirrors ``_check_ffmpeg`` but resolves and probes ffprobe, which the
        audio-track detection depends on. Routes through ``resolve_ffprobe`` so
        a frozen bundle validates the bundled binary.

        Returns:
            Tuple of (success, message)
        """
        return self._check_tool("ffprobe", resolve_ffprobe(self.config))

    def _check_alass(self) -> tuple[bool, str]:
        """Check if alass is installed and accessible (optional/non-fatal).

        alass is used for subtitle retiming, an opt-in feature.  A missing
        binary must not block startup; callers treat ``ok=False`` as a
        non-fatal warning, not an error.

        Returns:
            Tuple of (success, message).  ``ok=False`` means alass is absent
            or misbehaving; callers should surface this as a WARNING.
        """
        return self._check_tool(
            "alass",
            resolve_alass(self.config),
            version_flag="--version",
            missing_message=(
                "alass not found — retiming will use ffsubsync only; download alass in Settings → "
                "Transcription & Alignment (on macOS, set its path there) for a fallback alignment engine"
            ),
        )

    def _check_ytdlp(self) -> tuple[bool, str]:
        """Check if yt-dlp is installed and accessible (optional/non-fatal).

        yt-dlp gates one tab (Video → YouTube), so a missing binary is a WARNING,
        not a startup blocker.

        Unlike every other check here, ``resolve_ytdlp`` is called INSIDE the try:
        it can raise ``FileNotFoundError`` when PATH resolves an unverified
        app-managed binary, and :meth:`validate_setup` has no blanket handler and
        documents itself as never raising. Resolving outside would take the whole
        startup validation down over an optional tool.

        The generation lock is taken with a bounded wait
        (``_YTDLP_LOCK_WAIT_SECONDS``): a run using the app-managed binary holds
        it for the whole transfer (up to the supervisor's 3h timeout), and
        waiting on that parked the validation worker — and every surface built
        on it — behind a download. Past the bound, report the busy state instead
        of waiting.

        Returns:
            Tuple of (success, message).
        """
        with managed_ytdlp_lock(timeout=_YTDLP_LOCK_WAIT_SECONDS) as acquired:
            if not acquired:
                return _record(
                    "yt-dlp",
                    False,
                    YTDLP_BUSY_MESSAGE,
                    reason="lock-busy",
                    waited_s=_YTDLP_LOCK_WAIT_SECONDS,
                )
            try:
                resolved = resolve_ytdlp(self.config)
            except FileNotFoundError:
                return _record(
                    "yt-dlp",
                    False,
                    "yt-dlp is present but unverified, so it will not be used. "
                    "Re-run Settings → YouTube → Download yt-dlp.",
                    reason="unverified",
                )
            return self._check_tool(
                "yt-dlp",
                resolved,
                version_flag="--version",
                prefix_args=("--ignore-config",),
                missing_message=(
                    "yt-dlp not found — YouTube mining will be unavailable; "
                    "use Settings → YouTube → Download yt-dlp to install it"
                ),
            )

    def _check_mokuro(self) -> tuple[bool, str]:
        """Check mokuro is reachable (optional/non-fatal) — without spawning it.

        ``mokuro --version`` imports torch (seconds, ~1 GB), which every startup
        sweep would pay; the resolver's executable check is the whole probe.
        """
        if not mokuro_available(self.config.mokuro_location, self.config.uv_root):
            return _record("mokuro", False, MOKURO_NOT_FOUND_MESSAGE)
        resolved = resolve_mokuro(self.config)
        return _record("mokuro", True, f"mokuro {_classify_resolved('mokuro', resolved)}", path=resolved)

    def _check_language_engine(self) -> tuple[bool, str]:
        """Can the active mining language mine here? The profile's own probe answers.

        The same ``unavailable_reason`` the boot banner, the language switch and
        the CLI read: ``find_spec`` and a pack stat, nothing imported.
        """
        from anki_miner.languages.registry import config_language, get_profile

        profile = get_profile(config_language(self.config))
        reason = profile.unavailable_reason() if profile.unavailable_reason is not None else None
        if reason:
            return _record("language-engine", False, reason, language=profile.code)
        return _record("language-engine", True, f"{profile.display_name} ({profile.code})", language=profile.code)

    def _ytdlp_staleness_warning(self, version_message: str) -> str | None:
        """Nudge opted-out users whose yt-dlp has aged out, else None.

        yt-dlp versions are ``YYYY.MM.DD``, so the first token of ``--version`` output
        dates the binary directly.

        Fires only while ``auto_update_ytdlp`` is False. That gate is load-bearing: a
        fresh install downloads the latest yt-dlp on first use, so an ungated nudge
        would nag about a setting that is already on. Gated, it reaches exactly the
        audience that needs it — existing users carrying the old opt-out default.
        """
        if self.config.auto_update_ytdlp:
            return None

        token = version_message.split()[0] if version_message else ""
        try:
            released = datetime.strptime(token, "%Y.%m.%d").date()
        except ValueError:
            # Nightly/dev builds and unexpected shapes: silence beats a false alarm.
            return None

        age_days = (date.today() - released).days
        if age_days < _YTDLP_STALE_AFTER_DAYS:
            return None
        return (
            f"yt-dlp is {age_days} days old ({token}). YouTube changes often break older "
            "versions — enable 'Keep yt-dlp up to date automatically' in "
            "Settings → YouTube, or click Update yt-dlp now."
        )

    def _check_offline_dictionary(self) -> tuple[bool, str]:
        """Check that an enabled offline dictionary can answer a lookup.

        Reads the registry snapshot only — no provider is constructed, loaded or
        closed, so nothing here takes a SQLite handle on the very indexes the
        repair route (Reimport All) may be about to replace. On Windows an open
        handle is a file lock, so a readiness probe that opened the chain would
        be able to block its own fix.

        The four failure shapes are reported apart because they have four
        different repairs: nothing configured, configured but absent, present
        but schema-stale (needs reimport), and present but empty.

        Returns:
            Tuple of (success, message). On success the message names the
            dictionaries and their entry counts.
        """
        from anki_miner.services.dictionary.registry import DictionaryRegistry

        enabled = [e for e in self.config.dictionary_chain if e.kind == "indexed" and e.enabled]
        if not enabled:
            return _record(
                "offline-dictionary",
                False,
                "No offline dictionary is enabled, so mined cards will have no definitions. "
                "Import one in Settings → Dictionaries, or use Tools → Download Recommended Resources.",
                root=self.config.dicts_root,
                reason="none-enabled",
            )

        registry = DictionaryRegistry(self.config.dicts_root)
        registry.load()
        # Before "usable": the pre-run gate refuses to mine on one stale slot,
        # whatever else in the chain works.
        stale = [meta.source_name for meta in registry.stale_enabled(self.config)]
        if stale:
            return _record(
                "offline-dictionary",
                False,
                format_stale_family_message("dictionary", stale),
                root=self.config.dicts_root,
                reason="schema-stale",
                sources=capped(stale),
            )
        usable = registry.usable_enabled(self.config)
        if usable:
            return _record(
                "offline-dictionary",
                True,
                ", ".join(f"{meta.source_name} ({meta.entry_count:,} entries)" for meta in usable),
                root=self.config.dicts_root,
                sources=capped([meta.source_name for meta in usable]),
            )
        empty = [
            meta.source_name
            for meta in (registry.get(e.dict_id) for e in enabled if e.dict_id is not None)
            if meta is not None and meta.schema_ok and meta.entry_count == 0
        ]
        if empty:
            return _record(
                "offline-dictionary",
                False,
                f"Dictionary index(es) contain no entries: {', '.join(empty)}. "
                "Reimport them in Settings → Dictionaries.",
                root=self.config.dicts_root,
                reason="empty",
                sources=capped(empty),
            )
        missing = [e.dict_id for e in enabled if e.dict_id]
        # B11: a fresh install's default chain already names the recommended
        # dictionary before anything is downloaded, so "import them again" was
        # wrong for the commonest case of all. A dictionary the language's own
        # catalogue offers is downloaded; anything else was added by hand.
        from anki_miner.languages.registry import config_language, get_profile

        try:
            catalog_ids = {spec.id for spec in get_profile(config_language(self.config)).catalog if spec.kind == "dict"}
        except (LookupError, ValueError, ImportError):
            catalog_ids = set()
        repair = (
            "Download it with Tools → Download Recommended Resources."
            if missing and set(missing) <= catalog_ids
            else "Import it again in Settings → Dictionaries."
        )
        return _record(
            "offline-dictionary",
            False,
            f"Dictionary not installed: {', '.join(missing)}. {repair}",
            root=self.config.dicts_root,
            reason="missing",
            sources=capped(missing),
        )

    def _check_frequency_sources(self) -> tuple[bool | None, str]:
        """Check that the configured frequency chain can answer a lookup.

        Reads the registry snapshot only, for the same reason
        :meth:`_check_offline_dictionary` does: a readiness probe that opened
        the chain would take a Windows file lock on the very index Reimport All
        is about to replace, and so could block its own fix.

        Frequency is optional and activation is derived from an enabled source
        existing, so "configured nothing" is not a failure — it returns ``None``
        and the row reports itself as unconfigured rather than nagging. Neither
        is "enabled but gone from disk": that state was deliberately dropped
        from validation when the ``use_frequency_data`` flag went away, and
        nothing here brings it back.

        What *is* reported is a source the user asked for that an app upgrade
        broke. A stale index is silently dropped from the chain, which costs the
        card its rank AND stops ``max_frequency_rank`` filtering — so the run
        floods the deck with rare words and says nothing.

        Returns:
            ``(None, "")`` when nothing is configured, ``(True, names)`` when
            usable, ``(False, message)`` when stale or empty.
        """
        from anki_miner.services.frequency.registry import FrequencySourceRegistry

        enabled = [e for e in self.config.frequency_chain if e.enabled and e.source_id]
        if not enabled:
            # Message stays empty: callers render "not set up (optional)" from
            # the None verdict, and the reason lives on the log line instead.
            return _record("frequency-sources", None, "", reason="none-enabled")

        registry = FrequencySourceRegistry(self.config.freqs_root)
        registry.load()
        usable = registry.usable_enabled(self.config)

        stale = [meta.source_name for meta in registry.stale_enabled(self.config)]
        if stale:
            return _record(
                "frequency-sources",
                False,
                format_stale_family_message("frequency", stale),
                root=self.config.freqs_root,
                reason="schema-stale",
                sources=capped(stale),
            )
        empty = [
            meta.source_name
            for meta in (registry.get(e.source_id) for e in enabled)
            if meta is not None and meta.schema_ok and meta.entry_count == 0
        ]
        if empty:
            return _record(
                "frequency-sources",
                False,
                f"Frequency source(s) contain no entries: {', '.join(empty)}. "
                "Reimport them in Settings → Frequency.",
                root=self.config.freqs_root,
                reason="empty",
                sources=capped(empty),
            )
        if usable:
            return _record(
                "frequency-sources",
                True,
                ", ".join(f"{meta.source_name} ({meta.entry_count:,} entries)" for meta in usable),
                root=self.config.freqs_root,
                sources=capped([meta.source_name for meta in usable]),
            )
        # Enabled but absent from disk. Not reported to the user — see the
        # docstring — but the log still says which slots went missing.
        return _record(
            "frequency-sources",
            None,
            "",
            root=self.config.freqs_root,
            reason="missing",
            sources=capped([e.source_id for e in enabled]),
        )

    def _check_pitch_sources(self) -> tuple[bool | None, str]:
        """Check that the configured pitch chain can answer a lookup.

        Same contract and same registry-snapshot-only rule as
        :meth:`_check_frequency_sources`. A stale pitch index costs the card its
        pitch field silently; an unconfigured chain is reported as unconfigured,
        never as a problem.

        Returns:
            ``(None, "")`` when nothing is configured, ``(True, names)`` when
            usable, ``(False, message)`` when stale or empty.
        """
        from anki_miner.services.pitch_accent.registry import PitchSourceRegistry

        enabled = [e for e in self.config.pitch_chain if e.enabled and e.source_id]
        if not enabled:
            return _record("pitch-sources", None, "", reason="none-enabled")

        registry = PitchSourceRegistry(self.config.pitch_root)
        registry.load()
        usable = registry.usable_enabled(self.config)

        stale = [meta.source_name for meta in registry.stale_enabled(self.config)]
        if stale:
            return _record(
                "pitch-sources",
                False,
                format_stale_family_message("pitch", stale),
                root=self.config.pitch_root,
                reason="schema-stale",
                sources=capped(stale),
            )
        empty = [
            meta.source_name
            for meta in (registry.get(e.source_id) for e in enabled)
            if meta is not None and meta.schema_ok and meta.entry_count == 0
        ]
        if empty:
            return _record(
                "pitch-sources",
                False,
                f"Pitch accent source(s) contain no entries: {', '.join(empty)}. "
                "Reimport them in Settings → Pitch Accent.",
                root=self.config.pitch_root,
                reason="empty",
                sources=capped(empty),
            )
        if usable:
            return _record(
                "pitch-sources",
                True,
                ", ".join(f"{meta.source_name} ({meta.entry_count:,} entries)" for meta in usable),
                root=self.config.pitch_root,
                sources=capped([meta.source_name for meta in usable]),
            )
        # Enabled but absent from disk. Not reported — see the docstring.
        return _record(
            "pitch-sources",
            None,
            "",
            root=self.config.pitch_root,
            reason="missing",
            sources=capped([e.source_id for e in enabled]),
        )

    def _check_audio_packs(self) -> tuple[bool | None, str]:
        """Check that the configured audio pack chain can answer a lookup.

        Same contract and same registry-snapshot-only rule as
        :meth:`_check_frequency_sources`. Audio packs are optional — a chain of
        only online sources (JPod101, Google TTS) has no index to go stale and
        is reported as unconfigured, never as a problem.

        What *is* reported is a pack the user asked for that an app upgrade
        broke: a stale index is dropped from the fetcher chain, so the card
        falls through to the online sources or gets no audio at all, silently.
        A pack whose audio folder has merely moved is not reported — that
        degrades the same way but is not upgrade damage, matching how a source
        missing from disk is treated for the other three families.

        A pack is only ever consulted when ``expression_audio`` is also mapped
        (the fetcher's two-part gate — see ``audio_stage.py``). An unmapped
        field must report the same as no enabled pack at all, never an
        OK-green for a feature that will not run.

        Returns:
            ``(None, "")`` when nothing is configured, ``(True, names)`` when
            usable, ``(False, message)`` when stale.
        """
        from anki_miner.services.audio_packs.registry import AudioPackRegistry

        if not self.config.anki_fields.get("expression_audio"):
            return _record("audio-packs", None, "", reason="expression-audio-unmapped")

        enabled_ids = [
            e.pack_id for e in self.config.expression_audio_chain if e.enabled and e.kind == "pack" and e.pack_id
        ]
        if not enabled_ids:
            return _record("audio-packs", None, "", reason="none-enabled")

        registry = AudioPackRegistry(self.config.audio_packs_root)
        registry.load()
        packs = registry.packs

        stale = [meta.source for meta in registry.stale_enabled(self.config)]
        if stale:
            return _record(
                "audio-packs",
                False,
                format_stale_family_message("audio", stale),
                root=self.config.audio_packs_root,
                reason="schema-stale",
                sources=capped(stale),
            )
        usable = [
            meta
            for meta in (packs.get(pack_id) for pack_id in enabled_ids if pack_id)
            if meta is not None and meta.schema_ok and meta.source_available
        ]
        if usable:
            return _record(
                "audio-packs",
                True,
                ", ".join(f"{meta.source} ({meta.entry_count:,} entries)" for meta in usable),
                root=self.config.audio_packs_root,
                sources=capped([meta.source for meta in usable]),
            )
        # Enabled but absent from disk, or its audio is unreachable. Not
        # reported — see the docstring.
        return _record(
            "audio-packs",
            None,
            "",
            root=self.config.audio_packs_root,
            reason="missing-or-unreachable",
            sources=capped(enabled_ids),
        )

    def _check_deck_exists(self) -> tuple[bool, str]:
        """Check if the target deck exists in Anki.

        Returns:
            Tuple of (success, message)
        """
        try:
            decks = (
                post_action(
                    self.config.ankiconnect_url,
                    "deckNames",
                    timeout=10,
                )
                or []
            )
        except AnkiConnectionError as e:
            # Surface AnkiConnect-side error payloads with the historical
            # "Error fetching decks: ..." prefix; everything else falls
            # through to "Error checking deck: ...".
            msg = str(e)
            prefix = "AnkiConnect error in 'deckNames': "
            if msg.startswith(prefix):
                message = f"Error fetching decks: {msg[len(prefix) :]}"
            else:
                message = f"Error checking deck: {e}"
            return _record("deck", False, message, deck=self.config.anki_deck_name, error=type(e).__name__, cause=msg)
        except Exception as e:
            logger.exception("Unexpected error checking deck existence")
            return _record(
                "deck",
                False,
                f"Error checking deck: {e}",
                deck=self.config.anki_deck_name,
                error=type(e).__name__,
                cause=str(e),
            )

        deck_name = self.config.anki_deck_name
        if deck_name in decks:
            return _record("deck", True, f"Deck '{deck_name}' found", deck=deck_name, decks=len(decks))
        available = ", ".join(decks[:5])
        more = "..." if len(decks) > 5 else ""
        return _record(
            "deck",
            False,
            f"Deck '{deck_name}' not found in Anki. "
            f"Pick an existing deck in Settings → Cards & Anki. "
            f"Available: {available}{more}",
            deck=deck_name,
            reason="missing",
            available=capped(decks),
        )

    def _check_note_type_exists(self) -> tuple[bool, str]:
        """Check if the note type (model) exists in Anki.

        Returns:
            Tuple of (success, message)
        """
        try:
            models = (
                post_action(
                    self.config.ankiconnect_url,
                    "modelNames",
                    timeout=10,
                )
                or []
            )
        except AnkiConnectionError as e:
            msg = str(e)
            prefix = "AnkiConnect error in 'modelNames': "
            if msg.startswith(prefix):
                message = f"Error fetching models: {msg[len(prefix) :]}"
            else:
                message = f"Error checking note type: {e}"
            return _record(
                "note-type",
                False,
                message,
                note_type=self.config.anki_note_type,
                error=type(e).__name__,
                cause=msg,
            )
        except Exception as e:
            logger.exception("Unexpected error checking note type existence")
            return _record(
                "note-type",
                False,
                f"Error checking note type: {e}",
                note_type=self.config.anki_note_type,
                error=type(e).__name__,
                cause=str(e),
            )

        note_type = self.config.anki_note_type
        if not note_type:
            # Nothing was picked, so the collection's own list answers a
            # question nobody asked. It stays in the receipt for the log.
            return _record(
                "note-type",
                False,
                no_note_type_message(),
                note_type=note_type,
                reason="unset",
                available=capped(models),
            )
        if note_type in models:
            return _record("note-type", True, f"Note type '{note_type}' found", note_type=note_type, models=len(models))
        available = ", ".join(models[:5])
        more = "..." if len(models) > 5 else ""
        return _record(
            "note-type",
            False,
            f"Note type '{note_type}' not found. Available: {available}{more}",
            note_type=note_type,
            reason="missing",
            available=capped(models),
        )

    def _check_field_names_exist(self) -> tuple[bool, str]:
        """Check configured field presence and the first-field invariant.

        Returns:
            Tuple of (success, message)
        """
        if not self.config.anki_note_type:
            # AnkiConnect answers modelFieldNames("") with an error, which this
            # method renders as "Error fetching fields" — a broken connection,
            # for a note type nobody has picked. The wizard calls this check on
            # its own, so it has to answer the real question by itself.
            return _record("field-mapping", False, no_note_type_message(), note_type="", reason="no-note-type")
        try:
            actual_fields_list = (
                post_action(
                    self.config.ankiconnect_url,
                    "modelFieldNames",
                    params={"modelName": self.config.anki_note_type},
                    timeout=10,
                )
                or []
            )
        except AnkiConnectionError as e:
            msg = str(e)
            prefix = "AnkiConnect error in 'modelFieldNames': "
            if msg.startswith(prefix):
                message = f"Error fetching fields: {msg[len(prefix) :]}"
            else:
                message = f"Error checking fields: {e}"
            return _record(
                "field-mapping",
                False,
                message,
                note_type=self.config.anki_note_type,
                error=type(e).__name__,
                cause=msg,
            )
        except Exception as e:
            logger.exception("Unexpected error checking field names")
            return _record(
                "field-mapping",
                False,
                f"Error checking fields: {e}",
                note_type=self.config.anki_note_type,
                error=type(e).__name__,
                cause=str(e),
            )

        targets = [target for target in self.config.anki_fields.values() if target]
        if self.config.card_type:
            marker_target = self.config.card_type_marker_fields.get(self.config.card_type, "")
            if marker_target:
                targets.append(marker_target)
        collision_error = field_target_collision_message(self.config.anki_note_type, targets)
        if collision_error:
            return _record(
                "field-mapping",
                False,
                collision_error,
                note_type=self.config.anki_note_type,
                reason="target-collision",
                targets=capped(targets),
            )

        configured_fields = configured_target_field_names(self.config)
        mapping_error = field_mapping_error(
            self.config.anki_note_type,
            actual_fields_list,
            configured_fields,
            always_filled_targets(self.config),
        )
        if mapping_error:
            return _record(
                "field-mapping",
                False,
                mapping_error,
                note_type=self.config.anki_note_type,
                reason="mapping",
                configured=capped(sorted(configured_fields)),
                actual=capped(actual_fields_list),
            )
        return _record(
            "field-mapping",
            True,
            "All configured fields exist",
            note_type=self.config.anki_note_type,
            fields=len(configured_fields),
        )
