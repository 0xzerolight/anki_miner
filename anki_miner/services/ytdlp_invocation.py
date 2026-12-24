"""Shared yt-dlp argv builders and error-tail classification (D2).

:class:`~anki_miner.services.youtube_fetcher.YouTubeFetcherService` and
:class:`~anki_miner.services.media_downloader.MediaDownloaderService` both
build yt-dlp command lines (cookies, JS-runtime/EJS challenge-solver flags,
ffmpeg location) and recognize the same well-known failure signatures in
yt-dlp's stderr. This module is the single source of truth for both, so a
change to yt-dlp semantics only needs to land once instead of being kept in
sync by hand across two files.
"""

from __future__ import annotations

import logging
import re
import shutil
import subprocess
from collections.abc import Sequence
from pathlib import Path

from anki_miner.config import AnkiMinerConfig
from anki_miner.utils.failure_text import NO_INTERNET, is_offline
from anki_miner.utils.ffmpeg_resolver import resolve_ffmpeg
from anki_miner.utils.logging_ext import log_summary
from anki_miner.utils.subprocess_utils import no_window_kwargs
from anki_miner.utils.ytdlp_resolver import managed_ytdlp_lock

logger = logging.getLogger(__name__)

# Message appended to YtdlpNotFoundError so the user can self-serve the fix.
YTDLP_MISSING_HINT = "yt-dlp executable not found. Use Settings → YouTube → Download yt-dlp, then retry."

PROGRESS_RE = re.compile(r"\[ankimine_dl\] (\S+) (\S+)")


def is_progress_only(line: str) -> bool:
    """True when *line* carries a progress record and nothing else.

    The failure tails both yt-dlp services keep are DIAGNOSTIC buffers, and
    ``--progress-template`` emits one line per progress tick: measured on a real
    8-minute fetch, 45 of 60 output lines were progress. Retaining them evicted
    the yt-dlp error the tail exists to carry, so a failed download reported 20
    lines of byte counts — and ``classify_error_tail`` reading the same tail saw
    them too, which silently disabled every typed remedy (bot wall, cookie
    source, stale extractor) once a download had started. Progress belongs to
    ``progress_cb``, not to the tail.

    yt-dlp can flush a warning onto the same line as a progress record, so only
    a line with no remainder is droppable.
    """
    return PROGRESS_RE.search(line) is not None and not PROGRESS_RE.sub("", line).strip()


# Union of both services' postprocessor markers. youtube_fetcher's yt-dlp
# invocation never requests --embed-thumbnail/--embed-metadata/thumbnail
# conversion, so the markers those postprocessors emit never appear in its
# output tail — including them here is inert there and only ever matches for
# media_downloader, which does support those options.
POSTPROCESS_MARKERS = (
    "[Merger]",
    "[ExtractAudio]",
    "[EmbedThumbnail]",
    "[Metadata]",
    "[SubtitleConvertor]",
    "[ThumbnailsConvertor]",
    "[FixupM3u8]",
)

# JS runtimes yt-dlp can solve YouTube's n-challenge with. "deno" is omitted: it is
# yt-dlp's built-in default, so when the user has deno nothing needs doing. Ordered
# by preference for the failing case (node is the common Windows setup). Issue #64.
# Each maps yt-dlp's name for the runtime to the program it starts.
JS_RUNTIMES = {"node": "node", "bun": "bun", "quickjs": "qjs"}


def tail_lines(lines: Sequence[str], n: int = 20) -> str:
    """Return the last *n* lines of *lines* joined by newlines."""
    return "\n".join(list(lines)[-n:])


def last_error_line(lines: Sequence[str]) -> str | None:
    """The last ``ERROR:`` line yt-dlp printed, without that prefix; None when it printed none."""
    for line in reversed(lines):
        if line.startswith("ERROR:") and (text := line.removeprefix("ERROR:").strip()):
            return text
    return None


class _FlagProbe:
    """Whether the yt-dlp at a path recognizes one flag, asked once per path.

    Keyed on the resolved yt-dlp path, NOT a 1-entry cache: the resolved path
    changes after a self-update download, and a 1-entry cache keyed on nothing
    would then report the OLD binary's capabilities for the NEW one.

    A probe that could not run (yt-dlp missing, timeout) answers False for that
    call only -> behave as before, with a WARNING naming the flag that was
    therefore never passed. It is not kept: one slow ``--help`` would otherwise
    drop the flag for the rest of the session.
    """

    def __init__(self, flag: str) -> None:
        self._flag = flag
        self._answers: dict[str, bool] = {}

    def __call__(self, ytdlp_path: str) -> bool:
        known = self._answers.get(ytdlp_path)
        if known is not None:
            return known
        answer = _probe_flag(ytdlp_path, self._flag)
        if answer is None:
            return False
        self._answers[ytdlp_path] = answer
        return answer

    def cache_clear(self) -> None:
        """Forget every answer: the binary at a known path was replaced."""
        self._answers.clear()


#: Guards against an older yt-dlp that lacks the flag: passing an unknown option
#: would break all YouTube mining.
ytdlp_supports_js_runtimes = _FlagProbe("--js-runtimes")

#: Probed separately from ``--js-runtimes`` so an older yt-dlp that knows one
#: flag but not the other still degrades safely. Issue #64.
ytdlp_supports_remote_components = _FlagProbe("--remote-components")


def _probe_flag(ytdlp_path: str, flag: str) -> bool | None:
    """Run ``yt-dlp --help`` once and report whether it lists *flag*; None when it could not run.

    Not cached itself: the two public probes carry the caches (their
    ``cache_clear`` is a pinned test seam), and each keeps its own so an older
    binary that knows one flag but not the other still degrades per flag.

    The failure branch is the reason this exists. A probe that fails silently
    drops the flag from every later argv, and the user then sees "n challenge
    solving failed" — the visible symptom of Issue #64 — with nothing in the log
    connecting it to a probe that never ran. The success branch records both
    capabilities, because one ``--help`` answers both questions and knowing
    which flags the resolved binary accepts is what makes a pasted argv readable.
    """
    try:
        with managed_ytdlp_lock(ytdlp_path):
            proc = subprocess.run(
                [ytdlp_path, "--ignore-config", "--help"],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=30,
                **no_window_kwargs(),  # hide the Windows cmd.exe flash (Issue #79)
            )
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError) as exc:
        log_summary(
            logger,
            "yt-dlp capability probe failed",
            level=logging.WARNING,
            flag=flag,
            path=ytdlp_path,
            exc=f"{type(exc).__name__}: {exc}",
        )
        return None
    help_text = proc.stdout or ""
    log_summary(
        logger,
        "yt-dlp capability",
        level=logging.DEBUG,
        js_runtimes="--js-runtimes" in help_text,
        remote_components="--remote-components" in help_text,
        path=ytdlp_path,
    )
    return flag in help_text


def cookie_args(config: AnkiMinerConfig) -> list[str]:
    """yt-dlp cookie flags.

    A cookies file (``--cookies``) takes precedence over the browser
    dropdown (``--cookies-from-browser``); the two flags are mutually
    exclusive — yt-dlp errors if both are passed.

    Which of the three sources a run actually used is the first question of
    every bot-wall and cookie-decrypt report, and precedence makes it
    unguessable from the settings alone: a leftover cookies file silently wins
    over the browser the user just picked. The source is therefore recorded at
    INFO. The cookie file's PATH is logged verbatim (locked decision: a path is
    a path); its CONTENTS never reach a log.
    """
    if config.youtube_cookies_file:
        log_summary(logger, "yt-dlp cookie source", source="file", value=config.youtube_cookies_file)
        return ["--cookies", str(config.youtube_cookies_file)]
    if config.youtube_cookies_from_browser:
        log_summary(logger, "yt-dlp cookie source", source="browser", value=config.youtube_cookies_from_browser)
        return ["--cookies-from-browser", config.youtube_cookies_from_browser]
    log_summary(logger, "yt-dlp cookie source", source="none", value=None)
    return []


def js_runtime_args(config: AnkiMinerConfig, executable: str) -> list[str]:
    """Enable an available JS runtime so yt-dlp can solve the n-challenge.

    YouTube extraction needs a JavaScript runtime, but yt-dlp's
    ``--js-runtimes`` defaults to deno only. When the user has node (or bun /
    quickjs) but not deno, extraction fails with "n challenge solving failed".
    Auto-pass the first available runtime. No-op when the installed yt-dlp
    lacks the flag or no supported runtime is on PATH (deno, yt-dlp's default,
    needs no flag). Issue #64.

    *config* is accepted (but currently unused) so all argv-builder functions
    in this module share one calling convention; the capability probe is keyed
    solely on the resolved binary path.
    """
    if not ytdlp_supports_js_runtimes(executable):
        return []
    for runtime, program in JS_RUNTIMES.items():
        if shutil.which(program):
            return ["--js-runtimes", runtime]
    return []


def remote_component_args(config: AnkiMinerConfig, executable: str) -> list[str]:
    """Allow yt-dlp to fetch the EJS challenge-solver script when needed.

    A JS runtime alone is not enough: yt-dlp (>= ~2026.03) split YouTube
    challenge solving into a runtime *plus* the EJS solver script (the
    ``yt-dlp-ejs`` component), which it no longer auto-downloads. Without it,
    signature / n-sig solving fails ("Remote component challenge solver
    script ... was skipped"). ``ejs:github`` enables fetching it on first use
    (then yt-dlp caches it); ``ejs:npm`` is Deno/Bun-only, so github is the
    node-safe choice.

    Not gated on a runtime being found: deno-only users (whom
    ``js_runtime_args`` deliberately skips, deno being yt-dlp's default) need
    the solver script too. Harmless when EJS is already bundled or pip-installed
    — yt-dlp prefers a local copy and the flag only *allows* a fetch when one is
    missing. No-op when the installed yt-dlp lacks the flag. Issue #64.

    *config* is accepted (but currently unused) — see ``js_runtime_args``.
    """
    if not ytdlp_supports_remote_components(executable):
        return []
    return ["--remote-components", "ejs:github"]


def effective_ffmpeg_location(config: AnkiMinerConfig) -> str | None:
    """Resolve the ffmpeg path to hand yt-dlp, or None to rely on PATH.

    Precedence:
    1. ``youtube_ffmpeg_location`` explicit override (existence is validated
       separately by the caller, e.g. ``YouTubeFetcherService._preflight_ffmpeg``).
    2. ``resolve_ffmpeg(config)`` — picks up the bundled binary in frozen
       builds (or a ``ffmpeg_location`` override). Returned only when it is a
       real absolute file; the bare literal ``"ffmpeg"`` means "use PATH".

    Returns:
        An absolute file path string, or ``None`` to let yt-dlp do its own
        PATH lookup.
    """
    loc = config.youtube_ffmpeg_location
    if loc is not None:
        return str(loc)
    resolved = resolve_ffmpeg(config)
    if resolved != "ffmpeg" and Path(resolved).is_file():
        return resolved
    return None


#: Cookie-source classifications, in match order. Every marker here is a literal
#: substring of a message yt-dlp really emits — cited by ``yt_dlp/cookies.py``
#: line so the next yt-dlp bump has one place to re-check.
#:
#: DO NOT invent a signature for this table. A marker matching nothing is
#: indistinguishable from a marker matching everything until a user hits it:
#: the pre-2026-08 table matched only ``"database is locked"``, which no yt-dlp
#: release emits (chromium *and* firefox copy the DB first — ``cookies.py``
#: ``_open_database_copy`` — so sqlite never reports a lock), and the branch sat
#: dead on every platform because the tests fed it a hand-written string. The
#: tests in ``tests/unit/test_ytdlp_invocation.py`` now paste yt-dlp's own text.
_COOKIE_MARKERS: tuple[tuple[tuple[str, ...], str], ...] = (
    # cookies.py:363 — Windows-only PermissionError(errno 13) while shutil.copy'ing
    # a chromium cookie DB the running browser holds open. yt-dlp issue #7271.
    (("could not copy", "cookie database"), "cookie_locked"),
    # cookies.py:1099 — DPAPI/app-bound-encryption decrypt failure. Closing the
    # browser does NOT clear this one. yt-dlp issue #10927.
    (("failed to decrypt with dpapi",), "cookie_decrypt"),
    # cookies.py:146 and :318 — FileNotFoundError, no cookie DB under the browser's
    # search root: browser not installed, or its profile lives somewhere else
    # (Flatpak/Snap Firefox is the common Linux case).
    (("cookies database in",), "cookie_missing"),
    # Legacy sqlite wording. No current yt-dlp emits it, but a user may have
    # pinned an old build, and keeping it costs one tuple.
    (("database is locked",), "cookie_locked"),
    (("database locked",), "cookie_locked"),
)

#: The tags :func:`cookie_failure_message` accepts. Callers branch on membership
#: rather than listing the tags themselves, so adding a fourth cookie signature
#: stays a one-line change to ``_COOKIE_MARKERS``.
COOKIE_TAGS: frozenset[str] = frozenset(tag for _markers, tag in _COOKIE_MARKERS)


#: Why a video cannot be had, for :data:`UNAVAILABLE_MESSAGES`. YouTube's own
#: words, which yt-dlp prints after "ERROR: [youtube] <id>:" (_video.py:4048-4075);
#: the last is yt-dlp's (extractor/common.py:1257).
_UNAVAILABLE_MARKERS: tuple[tuple[str, str], ...] = (
    ("private video", "private"),
    ("members-only content", "members_only"),
    ("this video has been removed", "removed"),
    ("this video is no longer available", "removed"),
    ("in your country", "geo_blocked"),
    ("due to geo restriction", "geo_blocked"),
)

#: Tag from :func:`classify_error_tail` -> the whole message.
UNAVAILABLE_MESSAGES: dict[str, str] = {
    "private": "This video is private.",
    "removed": "This video was removed.",
    "members_only": "This video is for channel members only.",
    "geo_blocked": "This video is not available in your country.",
    "offline": NO_INTERNET,
}


def classify_error_tail(joined_lower: str) -> str | None:
    """Classify a well-known yt-dlp failure signature from lower-cased stderr tail.

    Returns ``"bot"`` (login/bot-check wall), one of the three cookie-source
    tags in :data:`_COOKIE_MARKERS` (``"cookie_locked"`` / ``"cookie_decrypt"`` /
    ``"cookie_missing"`` — pass any of them to :func:`cookie_failure_message`),
    ``"disk_full"``, ``"rate_limited"`` (see :func:`rate_limit_message`), a key of :data:`UNAVAILABLE_MESSAGES`, ``"format_missing"`` (no matching format), or ``None`` when nothing
    recognizable matched. Each caller maps the classification to its own
    exception type; a caller with additional, service-specific failure
    signatures (e.g. youtube_fetcher's extractor-freshness markers) layers its
    own extra checks around this result.
    """
    if "sign in" in joined_lower and "confirm" in joined_lower:
        return "bot"
    for markers, tag in _COOKIE_MARKERS:
        if all(marker in joined_lower for marker in markers):
            return tag
    # yt_dlp/downloader/http.py:277, strerror(ENOSPC) after "unable to write data:".
    if "no space left on device" in joined_lower:
        return "disk_full"
    # Only what yt-dlp gave up on: it also warns about a request it then repeats.
    errors = "\n".join(line for line in joined_lower.splitlines() if line.startswith("error:"))
    # The sentence is yt-dlp's own (extractor/youtube/_video.py:4072); the status is
    # what a throttled request, usually the subtitle one, ends in.
    if "rate-limited by youtube" in joined_lower or "http error 429" in errors:
        return "rate_limited"
    for marker, tag in _UNAVAILABLE_MARKERS:
        if marker in errors:
            return tag
    if is_offline(errors):
        return "offline"
    if "requested format is not available" in joined_lower:
        return "format_missing"
    return None


def login_with_cookies_message(config: AnkiMinerConfig, site: str, site_again: str) -> str | None:
    """The login wall's remedy when cookies are already set; None when none are.

    Names the source :func:`cookie_args` passed, so the file comes first here too.
    *site* starts the sentence and *site_again* names it a second time.
    """
    if config.youtube_cookies_file:
        return f"{site} still asks for a login with your cookies.txt. Export a new one, then retry."
    if config.youtube_cookies_from_browser:
        # yt-dlp's value is "browser[+keyring][:profile]", in lower case.
        browser = re.split(r"[+:]", config.youtube_cookies_from_browser)[0].capitalize()
        return (
            f"{site} still asks for a login with the cookies from {browser}. "
            f"Log in to {site_again} in {browser}, then retry."
        )
    return None


def rate_limit_message(joined_lower: str) -> str:
    """The message for a ``"rate_limited"`` tail; names YouTube only when the tail does."""
    site = "YouTube" if "youtube" in joined_lower else "The site"
    return f"{site} is limiting your downloads. Wait up to an hour, then retry."


def cookie_failure_message(tag: str, browser: str | None, joined_lower: str, *, platform: str) -> str:
    """Build the user-facing remedy for a cookie-source classification.

    The three tags fail for different reasons and want different remedies, so
    "close the browser" is wrong for two of them: a DPAPI failure survives every
    browser restart, and a missing database means the browser or profile was
    never there to lock.

    Args:
        tag: a cookie tag from :func:`classify_error_tail`.
        browser: the configured ``--cookies-from-browser`` value, or None.
        joined_lower: the lower-cased stderr tail, for sub-case guidance.
        platform: ``sys.platform`` of the caller, for platform-specific hints.

    Returns:
        One sentence naming the remedy, phrased against Settings → YouTube.
    """
    named = browser or "the browser"
    if tag == "cookie_decrypt":
        return (
            f"Windows could not decrypt {named}'s cookies — restarting it does not help; "
            "use a cookies.txt in Settings → YouTube."
        )
    if tag == "cookie_missing":
        msg = f"No cookie database for {named} — pick another browser or a cookies.txt file in Settings → YouTube."
        # Flatpak/Snap Firefox keeps its profile outside ~/.mozilla, so yt-dlp
        # searches the right path and finds nothing. Only tell a Firefox user
        # this: on a Chrome miss it is noise pointing at the wrong browser.
        if platform.startswith("linux") and browser is not None and "firefox" in browser.lower():
            msg += (
                " If you installed Firefox via Flatpak or Snap, use the "
                "system-package Firefox instead, or use the cookies.txt route."
            )
        return msg
    msg = (
        f"Cookie database is locked. Close {named} and retry, "
        'or in Settings → YouTube, set Cookies from browser to "None".'
    )
    if platform.startswith("linux") and ("profile" in joined_lower and "not found" in joined_lower):
        msg += (
            " If you installed Firefox via Flatpak or Snap, use the "
            'system-package Firefox instead, or choose "From a cookies.txt file…" '
            "under Cookies from browser in Settings → YouTube."
        )
    return msg
