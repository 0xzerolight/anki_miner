"""YouTube fetcher service: probe metadata and download video+subs via yt-dlp."""

from __future__ import annotations

import collections
import glob
import json
import logging
import re
import shutil
import sys
import threading
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Literal, NoReturn

from PyQt6.QtCore import QCoreApplication

from anki_miner.config import AnkiMinerConfig
from anki_miner.exceptions.youtube import (
    BotDetectionError,
    CookieDatabaseLockedError,
    DiskFullError,
    DownloadTimeoutError,
    DubAudioUnavailableError,
    FfmpegNotFoundError,
    NoSourceSubtitlesError,
    RateLimitedError,
    VideoTooLongError,
    YouTubeFetchError,
    YouTubeTimeoutError,
    YtdlpNotFoundError,
)
from anki_miner.models.youtube import FetchedMedia, PlaylistEntry, PlaylistInfo, SubMode, SubtitleSource, VideoInfo
from anki_miner.services import ytdlp_invocation
from anki_miner.utils.failure_text import disk_full_message
from anki_miner.utils.file_pairing import FilePairMatcher
from anki_miner.utils.logging_ext import capped, log_summary
from anki_miner.utils.process_supervisor import SupervisedState, run_supervised
from anki_miner.utils.subprocess_log import STDERR_TAIL_LINES, log_command
from anki_miner.utils.youtube_url import is_youtube_host, redact_youtube_url_for_log
from anki_miner.utils.ytdlp_resolver import resolve_ytdlp, ytdlp_generation_lock

if TYPE_CHECKING:
    from anki_miner.languages.profile import CaptionLangs

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Constants / helpers
# ---------------------------------------------------------------------------

# Beyond the local files the app mines: YouTube's webm, and what a direct media
# link can point at (yt-dlp keeps the link's own extension).
_VIDEO_EXTS = FilePairMatcher.VIDEO_EXTENSIONS | {".webm", ".flv", ".ts"}
# Subtitle formats the parser reads that a yt-dlp site serves, best first.
_SUBTITLE_EXTS = ("srt", "vtt", "ass", "ssa")
_VIDEO_ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")
# Any id another site hands back. It names the downloaded files (_resolve_outputs
# globs for it), so the characters yt-dlp's sanitize_filename replaces are out,
# path separators among them. Bilibili's is "BV12N4y1M7rh", or "BV12N4y1M7rh_p2"
# for part 2 of a multi-part video; a direct media link's is its file name.
_SITE_VIDEO_ID_RE = re.compile(r'[^"*:<>?|/\\\x00-\x1f\x7f]{1,64}')
_PLAYLIST_UNAVAILABLE_TITLES = {"[Private video]", "[Deleted video]"}

_FETCH_TIMEOUT_HOURS = 3
_YTDLP_FETCH_TIMEOUT_S = _FETCH_TIMEOUT_HOURS * 60 * 60

# yt-dlp's own lines naming the subtitle it is about to fetch, and each file it opens.
_SUBTITLE_LINE = "[info] Writing video subtitles to: "
_DESTINATION_LINE = "[download] Destination: "

# Max video height (px) fetched from YouTube; the format selector caps both the
# video and best-fallback streams. Was the hidden `config.youtube_max_height`
# knob (ARC-004: inlined, never surfaced in any panel).
YOUTUBE_MAX_HEIGHT = 720


def _probe_timeout_message(site: str, timeout_s: float) -> str:
    return f"{site} did not answer within {timeout_s:.0f} seconds. Check your connection, then retry."


def _log_probe_tail(label: str, reason: str, stderr: str | None) -> None:
    """Record what yt-dlp printed when a probe exits 0 but its output is unusable.

    ``run_supervised`` only logs the tail at WARNING when the process failed; a
    zero exit logs it at DEBUG, so a JSON/metadata surprise would otherwise lose
    the only copy of the diagnosis once the message stopped carrying it.
    """
    tail = (stderr or "").strip().splitlines()[-10:]
    logger.warning("yt-dlp %s probe %s: stderr_tail=%s", label, reason, " | ".join(tail))


# yt-dlp extractor keys spelled the way the site spells itself, for stats and
# receipts. Any other key is used as it is.
_SITE_NAMES = {"Youtube": "YouTube", "BiliBili": "Bilibili"}


def _site_name(data: dict) -> str:
    """The site a non-YouTube-host probe landed on, from yt-dlp's extractor key."""
    key = str(data.get("extractor_key") or "")
    return _SITE_NAMES.get(key, key) or "Web"


class YouTubeFetcherService:
    """Probe and download YouTube video+subtitles via yt-dlp.

    This service does not keep any cross-call state.
    """

    def __init__(
        self,
        config: AnkiMinerConfig,
    ) -> None:
        self._config = config

    def _ytdlp(self) -> str:
        """Resolve the yt-dlp executable to invoke for this fetcher's config.

        Picks up a config override, the app-managed downloaded copy
        (~/.anki_miner/bin/), a bundled binary, or the bare literal on PATH.
        """
        try:
            return resolve_ytdlp(self._config)
        except FileNotFoundError as exc:
            raise YtdlpNotFoundError(ytdlp_invocation.YTDLP_MISSING_HINT) from exc

    def _captions(self) -> CaptionLangs:
        """The mining language's yt-dlp caption/audio-track parameters.

        Imported function-locally so ``services`` keeps no import-time
        dependency on ``anki_miner.languages``.
        """
        from anki_miner.languages.registry import config_language, get_profile

        return get_profile(config_language(self._config)).captions

    # ------------------------------------------------------------------
    # probe_metadata
    # ------------------------------------------------------------------

    def probe_metadata(self, url: str, timeout_s: float = 60.0) -> VideoInfo:
        """Run yt-dlp --dump-single-json and return a VideoInfo.

        A link on another site (Bilibili, …) takes the same probe plus
        ``--write-subs``: those extractors fill ``subtitles`` only when asked to
        write them (yt-dlp's ``InfoExtractor.extract_subtitles``), and ``-J``
        implies ``--simulate``, so nothing is written. ``--no-playlist`` stays
        on every host, so a collection entry that is itself a multi-part video
        probes as its first part.

        Args:
            url: Video URL to probe (YouTube or another yt-dlp site).
            timeout_s: subprocess timeout in seconds. On timeout, yt-dlp is
                killed and YouTubeTimeoutError is raised.

        Raises:
            BotDetectionError / CookieDatabaseLockedError: well-known yt-dlp
                failure modes detected in the tail of stderr. A probe passes the
                configured cookie flags, so it fails on an unreadable cookie
                source exactly as a fetch does — see :meth:`_classified_error`.
            YouTubeFetchError: yt-dlp crashed, returned non-JSON, or omitted
                required keys.
            VideoTooLongError: video duration exceeds configured maximum.
        """
        logger.info("youtube probe starting: %s", redact_youtube_url_for_log(url))
        youtube = is_youtube_host(url)
        mode_args = ["--no-playlist"] if youtube else ["--no-playlist", "--write-subs"]
        data, stderr = self._run_probe(url, mode_args, timeout_s)
        return self._video_info(data, stderr, youtube=youtube)

    def probe_link(self, url: str, timeout_s: float = 60.0) -> VideoInfo | PlaylistInfo:
        """Probe a pasted link: one video or, on a site other than YouTube, a playlist.

        A YouTube link is sorted into video or playlist from its URL before it
        gets here, so it takes :meth:`probe_metadata` unchanged. Another site's
        link can only be told apart by asking yt-dlp: a Bilibili multi-part
        video (分P) or collection answers ``_type == "playlist"``. So this probe
        drops ``--no-playlist`` and lists entries flat, asking for one more
        than the queue cap (the over-cap contract of :meth:`probe_playlist`).
        A single video under these flags answers with its full metadata.
        """
        if is_youtube_host(url):
            return self.probe_metadata(url, timeout_s)
        logger.info("youtube probe starting: %s", redact_youtube_url_for_log(url))
        cap = self._config.youtube_playlist_max
        data, stderr = self._run_probe(
            url, ["--flat-playlist", "--playlist-items", f"1:{cap + 1}", "--write-subs"], timeout_s
        )
        if data.get("_type") == "playlist":
            return self._playlist_info(data, youtube=False)
        return self._video_info(data, stderr, youtube=False)

    def _run_probe(self, url: str, mode_args: list[str], timeout_s: float) -> tuple[dict, str]:
        """Run one ``--dump-single-json`` probe of *url*; return its JSON and stderr.

        *mode_args* follow ``--dump-single-json``. ``["--no-playlist"]`` is
        exactly the historical YouTube probe. Raises what :meth:`probe_metadata`
        documents for a failed run.
        """
        with ytdlp_generation_lock() as release_unless_managed:
            cmd: list[str] = [
                self._ytdlp(),
                "--ignore-config",
                "--skip-download",
                "--dump-single-json",
                *mode_args,
            ]
            cmd.extend(ytdlp_invocation.cookie_args(self._config))
            cmd.extend(ytdlp_invocation.js_runtime_args(self._config, self._ytdlp()))
            cmd.extend(ytdlp_invocation.remote_component_args(self._config, self._ytdlp()))
            # End-of-options separator: a '-'/'--'-leading URL must not be parsed
            # as a yt-dlp option (e.g. --update-to self-replaces the binary on the
            # probe alone, --config-location loads a planted --exec config). T-34.
            cmd.append("--")
            cmd.append(url)
            # INFO, not the DEBUG run_supervised already emits: a probe failure is
            # user-facing, and its argv is the record a support report needs.
            log_command(logger, "yt-dlp probe", cmd, timeout_s=timeout_s, level=logging.INFO)
            # A managed-slot run stays counted so promotion waits for it; see
            # ytdlp_generation_lock. Must stay the last statement before the spawn.
            release_unless_managed(cmd[0])
            proc = run_supervised(
                cmd,
                timeout_s=timeout_s,
                op="yt-dlp probe",
            )

        if isinstance(proc.error, FileNotFoundError):
            raise YtdlpNotFoundError(ytdlp_invocation.YTDLP_MISSING_HINT) from proc.error
        if proc.state is SupervisedState.TIMED_OUT:
            raise YouTubeTimeoutError(
                _probe_timeout_message("YouTube" if is_youtube_host(url) else "The site", timeout_s)
            )

        if proc.state is SupervisedState.FAILED:
            if proc.returncode is None and proc.error is not None:
                raise YouTubeFetchError(f"yt-dlp metadata probe failed: {proc.error}") from proc.error
            self._raise_for_probe_error("metadata", proc.returncode, proc.stderr)

        try:
            data = json.loads(proc.stdout)
        except json.JSONDecodeError as e:
            # A zero exit only logs its tail at DEBUG, so record it here: the
            # banner carries the remedy, the log carries what yt-dlp printed.
            _log_probe_tail("metadata", "non-JSON output", proc.stderr)
            raise YouTubeFetchError(
                "yt-dlp could not read this video's details — update yt-dlp in Settings → YouTube, then retry."
            ) from e
        return data, proc.stderr or ""

    def _video_info(self, data: dict, stderr: str, *, youtube: bool) -> VideoInfo:
        """Build the :class:`VideoInfo` for one probed video (see :meth:`probe_metadata`)."""
        try:
            video_id = data["id"]
            title = data["title"]
        except KeyError as e:
            _log_probe_tail("metadata", "incomplete metadata", stderr)
            raise YouTubeFetchError(
                "yt-dlp returned incomplete details for this video — update yt-dlp in Settings → YouTube, then retry."
            ) from e

        if not youtube and data.get("_type", "video") != "video":
            # A Bilibili interactive video answers "playlist" even under
            # --no-playlist, and an old segmented one answers "multi_video":
            # the fetch would leave several video files. YouTube is untouched.
            raise YouTubeFetchError("This link is not a single video, so it cannot be mined.")
        id_re = _VIDEO_ID_RE if youtube else _SITE_VIDEO_ID_RE
        if not isinstance(video_id, str) or not id_re.fullmatch(video_id):
            raise YouTubeFetchError(f"Unexpected video id format: {video_id!r}")

        # Live streams report ``duration: null``, and yt-dlp drops the key when
        # the extractor supplies none (a direct media link, many non-YouTube
        # sites). ``int(None)`` would raise an uncaught TypeError, bypassing the
        # caller's "Live streams not supported" rejection. Treat an unknown
        # length as 0 so a VideoInfo is built and the is_live branch fires (a
        # finite 0 also can't trip max-duration). T-28.
        duration = data.get("duration")
        duration_s = 0 if duration is None else int(duration)
        if duration_s > self._config.youtube_max_duration_s:
            raise VideoTooLongError(
                f"This video is {round(duration_s / 60)} minutes long — the limit in "
                f"Settings → YouTube is {round(self._config.youtube_max_duration_s / 60)}."
            )

        captions = self._captions()
        subs = data.get("subtitles") or {}
        auto_captions = data.get("automatic_captions") or {}
        manual_tracks = [subs.get(code) or [] for code in captions.accepted_codes]
        if not youtube:
            # YouTube converts every track to srt; another site may serve only a
            # format the parser cannot read (ndr.de: ttml), which is no subtitle.
            manual_tracks = [[fmt for fmt in track if fmt.get("ext") in _SUBTITLE_EXTS] for track in manual_tracks]
        has_manual_ja = any(manual_tracks)
        has_auto_ja = self._has_native_auto_ja(data, captions=captions)
        # Auto-dub relaxation: machine-translated ja captions are normally
        # rejected because they do not match the audio — but when YouTube also
        # carries a Japanese (auto-dub) audio track, captions and dub come from
        # the same translation pipeline, so together they are mineable. The
        # fetch side requests that track fail-closed (see _build_fetch_cmd).
        has_dub_ja = (
            (not has_auto_ja)
            and bool(auto_captions.get(captions.primary))
            and self._has_ja_audio_track(data, captions=captions)
        )

        logger.info("youtube probe ok: id=%s duration=%s", video_id, duration_s)
        return VideoInfo(
            video_id=video_id,
            title=str(title),
            duration_s=duration_s,
            has_manual_ja_subs=has_manual_ja,
            has_auto_ja_subs=has_auto_ja,
            has_dub_ja_subs=has_dub_ja,
            is_live=bool(data.get("is_live")),
            is_age_restricted=int(data.get("age_limit") or 0) >= 18,
            site="YouTube" if youtube else _site_name(data),
            # Bilibili withholds every CC track from a logged-out probe and says
            # so only in this warning. The captions-only refusal names the remedy.
            subtitles_need_login="only available when logged in" in stderr.lower(),
        )

    # ------------------------------------------------------------------
    # probe_playlist
    # ------------------------------------------------------------------

    def probe_playlist(self, url: str, limit: int, timeout_s: float = 120.0) -> PlaylistInfo:
        """Run yt-dlp --flat-playlist --dump-single-json and return a PlaylistInfo.

        Fetches up to ``limit + 1`` entries so callers can detect when the
        playlist exceeds the cap without an extra round-trip.  Truncation to
        ``limit`` is the caller's responsibility; this method returns all
        fetched entries.

        **Over-cap detection contract**

        Private, deleted, or otherwise unavailable entries are dropped from
        ``PlaylistInfo.entries`` while this method parses the yt-dlp output
        (``unavailable_count`` counts the private and deleted ones).  That means ``len(entries) == limit`` does not unambiguously signal
        "exactly at cap" — one of the fetched slots may have been an unusable
        entry, leaving fewer usable ones in the list.

        Callers should treat the playlist as over-cap when *either* of these
        conditions holds:

        * ``len(info.entries) > limit`` — the reliable entry-count signal; OR
        * ``info.total_count is not None and info.total_count > limit`` — the
          authoritative playlist-size signal when yt-dlp reports it.

        When ``total_count`` is ``None`` and unusable entries were silently
        skipped within the fetched window, over-cap detection may produce a
        false negative (caller sees ``len(entries) <= limit`` and concludes the
        playlist fits).  This is an acceptable trade-off: the worst case is
        that the caller queues up to ``limit`` videos without showing an
        over-cap confirmation.

        Args:
            url: YouTube playlist URL to probe.
            limit: maximum entries the caller wants; the command requests
                ``limit + 1`` from yt-dlp for over-cap detection.
            timeout_s: subprocess timeout in seconds.  On timeout, yt-dlp is
                killed and YouTubeTimeoutError is raised.

        Raises:
            BotDetectionError / CookieDatabaseLockedError: well-known yt-dlp
                failure modes detected in the tail of stderr — see
                :meth:`probe_metadata`.
            YouTubeFetchError: yt-dlp crashed, returned non-JSON, the URL is
                not a playlist (missing / non-list ``entries`` key), or all
                entries were unusable (private / deleted / bad id).
        """
        logger.info(
            "youtube playlist probe starting: %s (limit=%s)",
            redact_youtube_url_for_log(url),
            limit,
        )
        with ytdlp_generation_lock() as release_unless_managed:
            cmd: list[str] = [
                self._ytdlp(),
                "--ignore-config",
                "--skip-download",
                "--flat-playlist",
                "--dump-single-json",
                "--playlist-items",
                f"1:{limit + 1}",
            ]
            cmd.extend(ytdlp_invocation.cookie_args(self._config))
            cmd.extend(ytdlp_invocation.js_runtime_args(self._config, self._ytdlp()))
            cmd.extend(ytdlp_invocation.remote_component_args(self._config, self._ytdlp()))
            # End-of-options separator before the user URL — see probe_metadata. T-34.
            cmd.append("--")
            cmd.append(url)
            # INFO, not the DEBUG run_supervised already emits: a probe failure is
            # user-facing, and its argv is the record a support report needs.
            log_command(logger, "yt-dlp probe", cmd, timeout_s=timeout_s, level=logging.INFO)
            # A managed-slot run stays counted so promotion waits for it; see
            # ytdlp_generation_lock. Must stay the last statement before the spawn.
            release_unless_managed(cmd[0])
            proc = run_supervised(
                cmd,
                timeout_s=timeout_s,
                op="yt-dlp probe",
            )

        if isinstance(proc.error, FileNotFoundError):
            raise YtdlpNotFoundError(ytdlp_invocation.YTDLP_MISSING_HINT) from proc.error
        if proc.state is SupervisedState.TIMED_OUT:
            raise YouTubeTimeoutError(_probe_timeout_message("YouTube", timeout_s))

        if proc.state is SupervisedState.FAILED:
            if proc.returncode is None and proc.error is not None:
                raise YouTubeFetchError(f"yt-dlp playlist probe failed: {proc.error}") from proc.error
            self._raise_for_probe_error("playlist", proc.returncode, proc.stderr)

        try:
            data = json.loads(proc.stdout)
        except json.JSONDecodeError as e:
            _log_probe_tail("playlist", "non-JSON output", proc.stderr)
            raise YouTubeFetchError(
                "yt-dlp could not read this playlist's details — update yt-dlp in Settings → YouTube, then retry."
            ) from e

        return self._playlist_info(data, youtube=True)

    def _playlist_info(self, data: dict, *, youtube: bool) -> PlaylistInfo:
        """Build a :class:`PlaylistInfo` from a flat playlist probe's JSON.

        A YouTube entry must carry an 11-character id and is queued under its
        canonical watch URL. Another site's flat entry carries its own URL (a
        Bilibili part is ``…/video/BV…?p=N``) and often no id or title. Its
        ``video_id`` then falls back to the URL: the add flow dedups on it
        until the entry's own probe replaces it with yt-dlp's id.
        """
        raw_entries = data.get("entries")
        if not isinstance(raw_entries, list):
            raise YouTubeFetchError("That URL is not a playlist — paste a playlist URL.")

        playlist_id: str | None = data.get("id") or None
        raw_title = data.get("title") or ""
        title = str(raw_title) if raw_title else "Playlist"
        raw_count = data.get("playlist_count")
        total_count: int | None = int(raw_count) if raw_count is not None else None

        entries: list[PlaylistEntry] = []
        unavailable = 0
        for raw in raw_entries:
            if raw is None:
                logger.debug("playlist probe: skipping null entry")
                continue

            if youtube:
                raw_id = raw.get("id")
                if not raw_id or not _VIDEO_ID_RE.match(str(raw_id)):
                    logger.debug("playlist probe: skipping entry with bad/missing id: %r", raw_id)
                    continue
                video_id = str(raw_id)
                entry_url = f"https://www.youtube.com/watch?v={video_id}"
            else:
                entry_url = str(raw.get("url") or "")
                if not entry_url.startswith(("http://", "https://")):
                    logger.debug("playlist probe: skipping entry with no web link: %r", entry_url)
                    continue
                video_id = str(raw.get("id") or entry_url)

            entry_title_raw = raw.get("title") or ""
            entry_title = str(entry_title_raw) if entry_title_raw else video_id

            if entry_title in _PLAYLIST_UNAVAILABLE_TITLES:
                logger.debug("playlist probe: skipping unavailable entry: %r", entry_title)
                unavailable += 1
                continue

            raw_duration = raw.get("duration")
            duration_s: int | None = int(raw_duration) if raw_duration is not None else None

            entries.append(
                PlaylistEntry(
                    video_id=video_id,
                    title=entry_title,
                    duration_s=duration_s,
                    url=entry_url,
                )
            )

        if not entries:
            raise YouTubeFetchError("Playlist contains no accessible videos.")

        logger.info(
            "youtube playlist probe ok: id=%s title=%r entries=%s unavailable=%s",
            playlist_id,
            title,
            len(entries),
            unavailable,
        )
        return PlaylistInfo(
            playlist_id=playlist_id,
            title=title,
            entries=tuple(entries),
            total_count=total_count,
            unavailable_count=unavailable,
        )

    @staticmethod
    def _has_native_auto_ja(data: dict, *, captions: CaptionLangs | None = None) -> bool:
        """Detect native Japanese auto-captions, ignoring auto-translated ones.

        The mere presence of ``automatic_captions.ja`` does NOT mean the video is
        Japanese: yt-dlp lists auto-*translated* tracks under the same key. Getting
        this wrong is user-visible in both directions — a false positive mines
        machine-translated Japanese, a false negative rejects a perfectly good video
        with "No Japanese subtitles available for this video."

        The reliable signal is the ``<lang>-orig`` key, not the ``language`` field:

        - yt-dlp registers ``automatic_captions["<code>-orig"]`` only for the ASR
          track's *own* language (``_video.py``: the ``lang_code == f"a-{code}"``
          branch, and the ``isTranslatable`` branch), and both of those branches call
          ``set_audio_lang_from_orig_subs_lang`` — the very function that derives the
          top-level ``language``.
        - ``language`` is therefore a *derivative*, and one that
          ``info_dict.update(best_format)`` later overwrites from the selected audio
          format. On a video with dubbed audio tracks it can name the dub, not the
          original, which is how genuinely Japanese videos got rejected.

        Verified against live YouTube: a Japanese video exposes both ``ja`` and
        ``ja-orig``; an English video exposes ``ja`` (machine-translated) plus
        ``en-orig`` and no ``ja-orig``.

        The track itself is looked up under every code the profile owns, not one
        fixed key: YouTube files a Chinese ASR track under ``zh-Hans`` or
        ``zh-Hant`` depending on the video. ``own_codes`` keeps a profile whose
        ``codes`` name another language as a fetch fallback (yue) from answering
        for that language. The steps below then decide whether the track that
        answered is native, in order:

        1. ``ja-orig`` present -> native.
        2. Some *other* ``<lang>-orig`` present -> not native. The ``-orig`` machinery
           ran and named a non-Japanese original, so the bare ``ja`` here is a
           translation.
        3. No ``*-orig`` key at all -> fall back to the ``language`` check. ``-orig``
           registration is conditional (it needs a non-empty ``translationLanguages``,
           which only web/mweb player responses carry, or an ``isTranslatable``
           track), so its absence proves nothing. Rejecting here would newly break
           genuinely native videos. The check reads all of ``codes``, not
           ``own_codes``: a track the profile owns has already answered, and
           ``language`` carries the video's own tag, which for Cantonese is as
           often zh-HK as yue.

        The old per-track ``"from "`` / ``"translated"`` name check is deliberately
        gone: yt-dlp appends that marker only under ``if is_manual_subs``, so an
        auto-translated track is named plainly "Japanese" and the check was dead code
        for this dict. It still works for *manual* subs, which is why the manual
        branch in :meth:`probe_metadata` keeps it.

        ``captions=None`` means the Japanese literals, so an unbound call keeps
        the pre-profile behaviour exactly.
        """
        orig_keys = ("ja-orig",) if captions is None else captions.orig_codes
        codes = ("ja",) if captions is None else captions.codes
        accepted = ("ja",) if captions is None else captions.accepted_codes
        accept_bare = True if captions is None else captions.bare_fallback
        auto = data.get("automatic_captions") or {}
        if not any(auto.get(code) for code in accepted):
            return False

        if any(auto.get(key) for key in orig_keys):
            return True

        if any(key.endswith("-orig") and value for key, value in auto.items()):
            return False

        lang = (data.get("language") or "").lower()
        if not lang:
            return True
        return accept_bare and lang in {code.lower() for code in codes}

    @staticmethod
    def _has_ja_audio_track(data: dict, *, captions: CaptionLangs | None = None) -> bool:
        """Detect a Japanese audio-only format among the probed formats.

        This is the fetch-side reachability check for the auto-dub route: the
        ``auto_dub`` format selector asks for ``bestaudio[language~='^ja(-|$)']``,
        which can only ever match an audio-only format, so that is what we
        require here. A muxed format's ``language`` names its container audio
        (the original), never a dub, and ``bestaudio`` cannot select it.

        On a genuinely Japanese video the original audio-only track also
        matches ("ja audio track" is the semantic, dub or not) — harmless,
        because ``classify_probe_result`` only consults the dub flag after
        the native routes have already been ruled out.

        Matches ``ja`` exactly or a regional variant like ``ja-JP``; a plain
        prefix test would also admit unrelated codes (e.g. ``jav``), so the
        variant must be dash-separated. The anchored pattern comes from the
        profile — the same string ``_build_fetch_cmd``'s auto-dub format
        selector hands to yt-dlp, so probe and fetch can never disagree.
        ``captions=None`` means the Japanese literal.
        """
        pattern = re.compile("^ja(-|$)" if captions is None else captions.audio_pattern)
        for fmt in data.get("formats") or []:
            if fmt.get("vcodec") not in (None, "none"):
                continue
            lang = (fmt.get("language") or "").lower()
            if pattern.match(lang):
                return True
        return False

    # ------------------------------------------------------------------
    # fetch_video
    # ------------------------------------------------------------------

    def fetch_video(
        self,
        url: str,
        video_id: str,
        workspace: Path,
        sub_mode: SubMode,
        progress_cb: Callable[[str, float | None], None] | None = None,
        cancel_event: threading.Event | None = None,
        *,
        fallback_allowed: bool = False,
    ) -> FetchedMedia:
        """Download the video + Japanese subtitles into *workspace*.

        Args:
            fallback_allowed: When *sub_mode* is ``"manual_only"``, also accept
                native auto-captions if the manual track turns out to be
                unavailable at download time. Callers pass the probe's
                ``has_auto_ja_subs`` so the fallback can only reach a track already
                certified native — never a machine translation. Ignored for
                ``"auto_dub"``, which always fetches the machine-translated ja
                captions together with the Japanese auto-dub audio track.

        Raises:
            FfmpegNotFoundError: ffmpeg preflight failed.
            BotDetectionError / CookieDatabaseLockedError: well-known yt-dlp
                failure modes detected in the tail of stderr.
            NoJapaneseSubtitlesError: yt-dlp succeeded but wrote no subtitle.
            DownloadTimeoutError: yt-dlp ran past the download deadline.
            YouTubeFetchError: any other non-zero exit, cancellation, or
                missing/zero-byte output file.
        """
        log_summary(
            logger,
            "youtube fetch starting",
            id=video_id,
            url=redact_youtube_url_for_log(url),
            sub_mode=sub_mode,
            fallback_allowed=fallback_allowed,
            workspace=workspace,
        )
        self._preflight_ffmpeg()

        tail: collections.deque[str] = collections.deque(maxlen=50)
        postprocessing_seen = False
        subtitle_path: str | None = None
        in_subtitle = False

        def handle_line(line: str) -> None:
            nonlocal postprocessing_seen, subtitle_path, in_subtitle
            # A pure progress line is not a diagnostic; keeping it would evict
            # the yt-dlp error this tail exists to carry. See is_progress_only.
            if not ytdlp_invocation.is_progress_only(line):
                tail.append(line)
            # yt-dlp counts every file from 0 to 100% and fetches the subtitle
            # first; its share says nothing about the video, so it shows none.
            if line.startswith(_SUBTITLE_LINE):
                subtitle_path = line.removeprefix(_SUBTITLE_LINE).strip()
            elif line.startswith(_DESTINATION_LINE):
                in_subtitle = line.removeprefix(_DESTINATION_LINE).strip() == subtitle_path
            m = ytdlp_invocation.PROGRESS_RE.search(line)
            if m is not None:
                if progress_cb is not None:
                    downloaded_s, total_s = m.group(1), m.group(2)
                    if total_s == "NA" or in_subtitle:
                        progress_cb(QCoreApplication.translate("YouTubeFetcher", "Downloading video"), None)
                    else:
                        try:
                            downloaded = float(downloaded_s)
                            total = float(total_s)
                            frac = downloaded / total if total > 0 else None
                        except ValueError:
                            frac = None
                        progress_cb(QCoreApplication.translate("YouTubeFetcher", "Downloading video"), frac)
                return
            if not postprocessing_seen and self._is_postprocess_line(line):
                postprocessing_seen = True
                if progress_cb is not None:
                    progress_cb(QCoreApplication.translate("YouTubeFetcher", "Merging audio and video"), None)

        with ytdlp_generation_lock() as release_unless_managed:
            cmd = self._build_fetch_cmd(url, workspace, sub_mode, fallback_allowed=fallback_allowed)
            # INFO: the format selector, the cookie source and the resolved yt-dlp
            # path are the three facts a failed fetch is diagnosed from, and a user
            # who hits one has not enabled debug logging first.
            log_command(logger, "yt-dlp fetch", cmd, timeout_s=_YTDLP_FETCH_TIMEOUT_S, level=logging.INFO)
            # Drops the lock before the fetch; a managed-slot run stays counted so
            # promotion waits for it. See ytdlp_generation_lock. Must stay the last
            # statement before the spawn.
            release_unless_managed(cmd[0])
            process_result = run_supervised(
                cmd,
                timeout_s=_YTDLP_FETCH_TIMEOUT_S,
                cancel=cancel_event,
                line_callback=handle_line,
                combine_stderr=True,
                retain_output=False,
                op="yt-dlp fetch",
                noise_filter=ytdlp_invocation.is_progress_only,
            )
        if isinstance(process_result.error, FileNotFoundError):
            raise YtdlpNotFoundError(ytdlp_invocation.YTDLP_MISSING_HINT) from process_result.error
        if process_result.state is SupervisedState.CANCELLED:
            raise YouTubeFetchError("Cancelled by user")
        if process_result.state is SupervisedState.TIMED_OUT:
            raise DownloadTimeoutError(f"The download did not finish within {_FETCH_TIMEOUT_HOURS} hours.")
        if process_result.state is SupervisedState.FAILED:
            if process_result.returncode is None and process_result.error is not None:
                raise YouTubeFetchError(f"yt-dlp process failed: {process_result.error}") from process_result.error
            self._raise_for_error(tail, sub_mode, workspace)

        self._log_success_tail(tail)

        # Success: locate output files by globbing on video_id.
        result = self._resolve_outputs(workspace, video_id, sub_mode)
        logger.info(
            "youtube fetch complete: video=%s subs=%s",
            result.video_file.name,
            result.subtitle_file.name if result.subtitle_file is not None else "(transcribe)",
        )
        return result

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _preflight_ffmpeg(self) -> None:
        loc = self._config.youtube_ffmpeg_location
        if loc is not None:
            p = Path(loc)
            if not (p.exists() and p.is_file()):
                raise FfmpegNotFoundError(f"Configured ffmpeg location does not exist: {p}")
            return
        # No explicit override: a bundled/resolved absolute binary satisfies the
        # preflight; otherwise fall back to the historical PATH check.
        if ytdlp_invocation.effective_ffmpeg_location(self._config) is not None:
            return
        if shutil.which("ffmpeg") is None:
            raise FfmpegNotFoundError("ffmpeg not found — install ffmpeg and restart.")

    def _build_fetch_cmd(
        self,
        url: str,
        workspace: Path,
        sub_mode: SubMode,
        *,
        fallback_allowed: bool = False,
    ) -> list[str]:
        max_height = YOUTUBE_MAX_HEIGHT
        captions = self._captions()
        # Route the workspace directory through --paths (a literal path) and keep
        # -o a bare, relative template. Embedding the (user-configurable) temp
        # folder in the -o template treated any '%' in the path as a template
        # metacharacter, so a folder like "100% Japanese" produced an invalid
        # template and the fetch failed with a misleading "outputs are missing".
        output_tpl = "%(id)s.%(ext)s"
        # "<=?" keeps a format whose height is unknown: a direct video link's
        # one format has none, and a plain "<=" filter drops it, so the fetch
        # failed with "Requested format is not available". Known heights stay capped.
        fmt = f"bestvideo[height<=?{max_height}]+bestaudio/best[height<=?{max_height}]"
        if sub_mode == "auto_dub":
            # Auto-dub route: the ja captions are machine-translated, matching
            # the Japanese auto-dub audio track — so that exact track must be
            # fetched. language~='^ja(-|$)' is a regex-anchored match, same as
            # the probe's _has_ja_audio_track: it catches "ja" and regional
            # "ja-JP" but not an unrelated code that merely starts with "ja"
            # (e.g. "jav", Javanese) — a bare [language^=ja] prefix test would
            # admit that. The selector deliberately has NO "/bestaudio"
            # fallback, because falling back to the original (non-JA) audio
            # would silently mine MT subs against foreign audio. If the dub
            # vanished since the probe, the fetch fails and _raise_for_error
            # names the cause.
            fmt = f"bestvideo[height<=?{max_height}]+bestaudio[language~='{captions.audio_pattern}']"

        cmd: list[str] = [self._ytdlp(), "--ignore-config"]
        # yt-dlp already implements manual-preferred-with-auto-fallback: in
        # process_subtitles, manual subs load first and automatic_captions only fill
        # languages not already present, so passing both flags needs no second
        # invocation. That preference is per language code, though: with several
        # codes in --sub-lang a video can leave a manual file under one and an auto
        # file under another, and their names do not tell the two apart, so
        # _resolve_outputs ranks them by the profile's code order either way.
        #
        # The auto flag is gated on fallback_allowed rather than passed
        # unconditionally, because for a non-Japanese-audio video
        # automatic_captions["ja"] is a MACHINE TRANSLATION (yt-dlp requests it with
        # {'tlang': ...}). Ungated, a manual_only video whose manual track vanished
        # between probe and fetch would silently mine translated Japanese — exactly
        # the false positive _has_native_auto_ja exists to prevent. Callers pass the
        # probe's has_auto_ja_subs, so the fallback only fires where the auto track
        # was already certified native.
        if sub_mode == "manual_only":
            cmd.append("--write-sub")
            if fallback_allowed:
                cmd.append("--write-auto-sub")
                # The one record of which of the two a written file is: see
                # _is_auto_track, which reads it and deletes it.
                cmd.append("--write-info-json")
        elif sub_mode in ("auto_only", "auto_dub"):
            cmd.append("--write-auto-sub")
        elif sub_mode == "transcribe":
            # The subtitle comes from local ASR on the downloaded file, so ask
            # yt-dlp for none. Every other flag below is unchanged: the download
            # itself is identical to a caption run.
            pass
        else:  # pragma: no cover - exhaustiveness guard
            raise ValueError(f"Unsupported sub_mode: {sub_mode!r}")

        cmd.append("--no-playlist")
        if sub_mode != "transcribe":
            cmd.extend(
                [
                    # Every code the profile lists, in preference order: yt-dlp
                    # fullmatches each one, so asking for a single code rejected
                    # the regional and other-script spellings of the same
                    # language. Several requested codes can mean several files;
                    # _resolve_outputs picks by that same order.
                    "--sub-lang",
                    ",".join(captions.codes),
                    # YouTube serves srt among its caption formats, so ask for it
                    # outright. The old "vtt/best" + "--convert-subs srt" pair
                    # predates that and paid an ffmpeg postprocessor to reach the
                    # same bytes. vtt stays as a middle tier because pysubs2 parses
                    # it natively, so a fall-through still yields a usable subtitle.
                    # ass/ssa are what bilibili.tv and others serve instead.
                    "--sub-format",
                    "/".join((*_SUBTITLE_EXTS, "best")),
                ]
            )

        cmd.extend(
            [
                "--format",
                fmt,
                # The "home:" prefix is explicit so a Windows drive letter in the
                # path (e.g. "C:\\...") is never mistaken for a --paths TYPE.
                "--paths",
                f"home:{workspace}",
                "--output",
                output_tpl,
                "--newline",
                "--progress-template",
                "download:[ankimine_dl] %(progress.downloaded_bytes)s %(progress.total_bytes)s",
                "--retries",
                "3",
                "--fragment-retries",
                "3",
                "--socket-timeout",
                "30",
            ]
        )

        cmd.extend(ytdlp_invocation.cookie_args(self._config))
        cmd.extend(ytdlp_invocation.js_runtime_args(self._config, self._ytdlp()))
        cmd.extend(ytdlp_invocation.remote_component_args(self._config, self._ytdlp()))
        ffmpeg_location = ytdlp_invocation.effective_ffmpeg_location(self._config)
        if ffmpeg_location is not None:
            cmd.extend(["--ffmpeg-location", ffmpeg_location])

        # End-of-options separator before the user URL — see probe_metadata. T-34.
        cmd.append("--")
        cmd.append(url)
        return cmd

    @staticmethod
    def _log_failure_tail(tail: collections.deque[str]) -> None:
        """Record the last 20 non-progress output lines of a failed yt-dlp run."""
        lines = list(tail)[-STDERR_TAIL_LINES:]
        if not lines:
            logger.warning("yt-dlp failed with no output")
            return
        # The tail is an argument, never concatenated into the format string: a
        # yt-dlp line containing '%' would otherwise break %-formatting.
        logger.warning("yt-dlp failed, output tail:%s", "".join(f"\n  {line}" for line in lines))

    @staticmethod
    def _log_success_tail(tail: collections.deque[str]) -> None:
        """Surface yt-dlp's own warnings from a run that still succeeded.

        A fetch that exits zero can still have fallen back — a stale extractor
        warning, a subtitle track yt-dlp declined to write — and that line is
        the only warning of the next failure. Progress ticks never reach this
        deque (``is_progress_only``), so the count is a count of real output.
        """
        notable = [line for line in tail if "WARNING:" in line or "ERROR:" in line]
        if not notable:
            logger.debug("yt-dlp output lines: count=%d", len(tail))
            return
        for line in capped(notable, 20):
            logger.warning("yt-dlp: %s", line)

    @staticmethod
    def _is_postprocess_line(line: str) -> bool:
        if any(marker in line for marker in ytdlp_invocation.POSTPROCESS_MARKERS):
            return True
        return "[download] 100%" in line and "Deleting original file" in line

    def _classified_error(
        self,
        tail: collections.deque[str],
        sub_mode: SubMode | None,
        workspace: Path | None = None,
    ) -> YouTubeFetchError | None:
        """Return a typed error for a recognized yt-dlp failure, else None.

        Shared by every yt-dlp call site in this service — the two probes and
        the fetch — so a login wall, a cookie-source failure or a stale
        extractor reads the same whether it surfaces while checking a URL or
        while downloading it. Probes pass ``sub_mode=None`` and no workspace; the
        branches that need them guard on it explicitly.

        Returning (rather than raising) lets each caller keep its own wording
        for the unrecognized case, which differs: a probe says "probe failed",
        the fetch says "exited non-zero".
        """
        joined_lower = "\n".join(tail).lower()
        classification = ytdlp_invocation.classify_error_tail(joined_lower)
        # Which signature matched (or that none did) decides the message the user
        # reads and, in the queue worker, whether the item is retried at all — so
        # the classification is recorded next to the tail it was derived from.
        log_summary(
            logger,
            "yt-dlp classify",
            tag=classification,
            sub_mode=sub_mode,
            tail_lines=len(tail),
        )

        if classification == "bot":
            return BotDetectionError(
                ytdlp_invocation.login_with_cookies_message(self._config, "YouTube", "YouTube")
                or "YouTube requires login — set a cookies source in Settings → YouTube, then retry."
            )

        if classification in ytdlp_invocation.COOKIE_TAGS:
            return CookieDatabaseLockedError(
                ytdlp_invocation.cookie_failure_message(
                    str(classification),
                    self._config.youtube_cookies_from_browser,
                    joined_lower,
                    platform=sys.platform,
                ),
                tag=str(classification),
            )

        if classification == "disk_full" and workspace is not None:
            return DiskFullError(disk_full_message(workspace.parent))

        if classification == "rate_limited":
            return RateLimitedError(ytdlp_invocation.rate_limit_message(joined_lower))

        if classification in ytdlp_invocation.UNAVAILABLE_MESSAGES:
            return YouTubeFetchError(ytdlp_invocation.UNAVAILABLE_MESSAGES[classification])

        # Extractor-freshness failures. YouTube keeps rolling out DRM and SABR-only
        # streaming experiments per client, and an older yt-dlp then finds no usable
        # format at all. The raw stderr for this is "Requested format is not
        # available", which reads like a bad --format string rather than "your yt-dlp
        # is too old" — so name the actual remedy. (classify_error_tail's shared
        # "format_missing" covers the "requested format" marker; the two extra
        # markers below are YouTube-specific and stay local.)
        stale_extractor_markers = (
            "only images are available",
            "drm protected",
        )
        if classification == "format_missing" or any(marker in joined_lower for marker in stale_extractor_markers):
            if sub_mode == "auto_dub" and "requested format is not available" in joined_lower:
                # On this route the format selector pins the JA dub track with
                # no fallback, so "no format" almost always means either side of
                # the selector went missing between probe and fetch — the dub
                # track, or the video stream it is paired with — and "update
                # yt-dlp" would send the user to the wrong remedy. Deterministic:
                # a retry re-fetches the same selector against the same missing
                # format and fails identically, so this is typed to opt out of
                # the queue worker's automatic retry (_DETERMINISTIC_FETCH_ERRORS).
                #
                # Unreachable from a probe: probes pass sub_mode=None, and a probe
                # requests no format at all, so it cannot fail to match one.
                return DubAudioUnavailableError(
                    "The dub audio track this video listed is no longer available — " "pick another subtitle source."
                )
            return YouTubeFetchError(
                "The site served no downloadable format — update yt-dlp in Settings → YouTube, then retry."
            )

        return None

    def _raise_for_error(self, tail: collections.deque[str], sub_mode: SubMode, workspace: Path) -> None:
        """Raise the fetch-side failure for a non-zero yt-dlp exit.

        The tail is logged here rather than left to the exception: a typed
        failure (bot wall, cookie source) replaces yt-dlp's own text with a
        remedy, so without this record the words yt-dlp actually printed never
        reach the log at all.
        """
        self._log_failure_tail(tail)
        error = self._classified_error(tail, sub_mode, workspace)
        if error is not None:
            raise error
        raise YouTubeFetchError("yt-dlp could not download this video — see the log for what it reported.")

    def _raise_for_probe_error(self, label: str, returncode: int | None, stderr: str | None) -> NoReturn:
        """Raise the probe-side failure for a non-zero yt-dlp exit.

        A probe fails for most of the same reasons a fetch does — the cookie
        source is unreadable, YouTube wants a login, the extractor is stale —
        so it runs the same classifier and only falls back to the verbatim tail
        when nothing matches. The verbatim fallback is deliberate: an
        unrecognized yt-dlp error is more useful on screen in full than
        paraphrased (pinned by test_long_multiline_probe_error_stays_off_the_row).
        """
        # No tail log here: a probe keeps its output, so run_supervised already
        # logged this exact tail at WARNING with the argv. Only the fetch, which
        # runs with retain_output=False and classifies from its own callback
        # buffer, has to record the lines it decided on.
        lines = (stderr or "").strip().splitlines()[-20:]
        error = self._classified_error(collections.deque(lines), None)
        if error is not None:
            raise error
        raise YouTubeFetchError(f"yt-dlp {label} probe failed (exit {returncode}): {chr(10).join(lines)}")

    def _resolve_outputs(self, workspace: Path, video_id: str, sub_mode: SubMode) -> FetchedMedia:
        from anki_miner.languages.registry import config_language, get_profile

        captions = self._captions()
        candidates = list(workspace.glob(f"{glob.escape(video_id)}*"))
        video_candidates: list[Path] = []
        by_code: dict[str, list[Path]] = {}
        for c in candidates:
            # Normally "<id>.ja.srt" (the first --sub-format tier). Accept
            # "<id>.ja.vtt" too: the tier list falls through to vtt on a source that
            # serves no srt — and pysubs2 parses vtt natively, so refusing it threw
            # away a perfectly usable subtitle and reported "expected output files
            # are missing" instead. The same goes for ass and ssa.
            #
            # No "ja-orig" handling here on purpose: yt-dlp matches --sub-lang with a
            # regex fullmatch, so "ja" can never select the "ja-orig" track and such a
            # file can never be written.
            code = next(
                (code for code in captions.codes if c.name.endswith(tuple(f".{code}.{ext}" for ext in _SUBTITLE_EXTS))),
                None,
            )
            if code is not None:
                by_code.setdefault(code, []).append(c)
                continue
            if c.suffix.lower() in _VIDEO_EXTS:
                video_candidates.append(c)

        if len(video_candidates) > 1:
            names = sorted(p.name for p in video_candidates)
            logger.warning("youtube fetch ambiguous video outputs: workspace=%s names=%s", workspace, names)
            raise YouTubeFetchError("The download left more than one video file.")

        # --sub-lang asks for every code the profile lists, so a video carrying
        # both scripts legitimately leaves one file per code. The codes order is
        # the preference list, so take the earliest code that was written and
        # judge ambiguity within it alone.
        picked_code = next((code for code in captions.codes if code in by_code), None)
        subtitle_candidates = by_code[picked_code] if picked_code is not None else []
        picked_auto = sub_mode != "manual_only" or self._is_auto_track(workspace, video_id, picked_code)

        # Prefer srt when both survive — one fetch writes a single subtitle per
        # code, so a second one is a leftover from an earlier run in a reused
        # workspace, not an ambiguity. Only complain about a genuine tie.
        srt_candidates = [p for p in subtitle_candidates if p.name.endswith(".srt")]
        preferred = srt_candidates or subtitle_candidates
        if len(preferred) > 1:
            names = sorted(p.name for p in preferred)
            logger.warning("youtube fetch ambiguous subtitle outputs: workspace=%s names=%s", workspace, names)
            raise YouTubeFetchError("The download left more than one subtitle file.")

        video_file = video_candidates[0] if video_candidates else None
        subtitle_file = preferred[0] if preferred else None

        if sub_mode == "transcribe":
            # No caption was requested, so a missing subtitle is the expected
            # outcome, not the deterministic failure below. The video checks
            # still run: a truncated download must not reach the ASR pass.
            if video_file is None:
                logger.warning("youtube fetch produced no video file: workspace=%s", workspace)
                raise YouTubeFetchError("The download produced no video file.")
            self._assert_nonempty(video_file, "video")
            return FetchedMedia(video_file=video_file, subtitle_file=None, sub_source="generated")

        if video_file is not None and subtitle_file is None:
            # yt-dlp writes subtitles before the video and reports
            # "There are no subtitles for the requested languages" as an info line
            # while still exiting 0, so we only learn this after paying for the whole
            # download. Deterministic, so the queue worker must not retry it.
            label = get_profile(config_language(self._config)).english_name or "source"
            logger.warning("youtube fetch wrote no subtitle: label=%s mode=%s", label, sub_mode)
            raise NoSourceSubtitlesError(
                f"The video downloaded, but its {label} subtitle track was no longer available."
            )
        if video_file is None or subtitle_file is None:
            logger.warning(
                "youtube fetch missing outputs: workspace=%s video=%s subtitle=%s",
                workspace,
                video_file,
                subtitle_file,
            )
            raise YouTubeFetchError("The download is missing its video or subtitle file.")
        self._assert_nonempty(video_file, "video")
        self._assert_nonempty(subtitle_file, "subtitle")

        sub_source: Literal["manual", "auto"] = "auto" if picked_auto else "manual"
        return FetchedMedia(
            video_file=video_file,
            subtitle_file=subtitle_file,
            sub_source=sub_source,
        )

    @staticmethod
    def _is_auto_track(workspace: Path, video_id: str, code: str | None) -> bool:
        """Whether a ``manual_only`` fetch filled *code* from the auto-captions.

        yt-dlp takes the auto track for a code with no manual one, so a video
        whose manual track is only ``en-GB`` also leaves an auto ``en`` file,
        which ranks first. The record is deleted once read: it can hold the
        site's cookies, and the workspace may be the caller's.
        """
        record = workspace / f"{video_id}.info.json"
        try:
            manual = json.loads(record.read_text(encoding="utf-8")).get("subtitles") or {}
            record.unlink()
        except OSError:  # none is written unless auto-captions were allowed too
            return False
        return code not in manual

    @staticmethod
    def _assert_nonempty(path: Path, label: str) -> None:
        """Reject an output yt-dlp created but never filled."""
        try:
            size = path.stat().st_size
        except OSError as e:
            logger.warning("youtube fetch output unreadable: label=%s path=%s", label, path)
            raise YouTubeFetchError(f"The downloaded {label} file could not be read.") from e
        if size <= 0:
            logger.warning("youtube fetch output empty: label=%s path=%s", label, path)
            raise YouTubeFetchError(f"The downloaded {label} file is empty.")


def classify_probe_result(
    info: VideoInfo, config: AnkiMinerConfig, source: SubtitleSource
) -> tuple[bool, str | None, SubMode | None]:
    """Classify a probe result against the run's requested subtitle source.

    ``source`` is required, with no default: it decides whether a caption-less
    video is refused or transcribed, and a default would silently reinstate the
    refusal for callers that forgot to thread the user's choice through.

    Lives beside :meth:`YouTubeFetcherService.probe_metadata` so the YouTube tab
    and the command line (``anki_miner.cli``) share one policy.

    Returns:
        (is_mineable, error_message, resolved_sub_mode). On success
        ``is_mineable`` is True, ``error_message`` is None, and
        ``resolved_sub_mode`` is the chosen sub mode. On failure the
        triple's first element is False and ``error_message`` describes
        why the video cannot be mined.
    """
    if info.is_live:
        return False, "Live streams are not supported.", None
    if info.duration_s > config.youtube_max_duration_s:
        minutes_limit = max(1, config.youtube_max_duration_s // 60)
        return False, f"Video exceeds max duration ({minutes_limit} min).", None
    if info.is_age_restricted and not (config.youtube_cookies_from_browser or config.youtube_cookies_file):
        # Either cookies source bypasses YouTube's age gate; the fetcher's
        # _cookie_args() honors both --cookies-from-browser and --cookies <file>.
        return (
            False,
            "Age-restricted video. In Settings → YouTube, set Cookies from browser to your browser, "
            'or to "From a cookies.txt file…" for an exported cookies.txt, then retry.',
            None,
        )
    if source == "transcribe":
        # The user asked for local transcription outright. Skip the caption
        # cascade entirely: a badly-timed auto track must not win over the ASR
        # pass that was explicitly requested.
        return True, None, "transcribe"
    if info.has_manual_ja_subs:
        return True, None, "manual_only"
    if info.has_auto_ja_subs:
        return True, None, "auto_only"
    if info.has_dub_ja_subs:
        # Auto-dub route: MT ja captions matched by a JA dub audio track (see
        # VideoInfo.has_dub_ja_subs). Lowest priority — a real manual track or
        # native captions always describe the video better than the dub pipeline.
        return True, None, "auto_dub"
    if source == "auto":
        # No caption track of any kind. Auto pays for a local transcription
        # rather than refusing the video, which is the whole point of the
        # picker: the user's alternative was Download + Generate + Video/Single.
        return True, None, "transcribe"
    # Imported function-locally, like the rest of this module, so ``services``
    # keeps no import-time dependency on ``anki_miner.languages``.
    from anki_miner.languages.registry import config_language, get_profile

    # english_name, like the fetcher's NoSourceSubtitlesError: a zh run used
    # to be refused with "No Japanese subtitles available".
    label = get_profile(config_language(config)).english_name or "source"
    message = f"No {label} subtitles available for this video."
    if info.subtitles_need_login:
        # Bilibili's warning fires for cookies from a browser that is not
        # logged in to it too, so the remedy names both halves.
        message += (
            " This site shows its subtitles only to logged-in users — log in to it in your browser,"
            " then pick that browser under Cookies in Settings → YouTube."
        )
    return False, message, None
