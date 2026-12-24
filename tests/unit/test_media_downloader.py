"""Unit tests for MediaDownloaderService (generic yt-dlp downloads).

yt-dlp is never spawned: ``run_supervised`` is patched at the
``anki_miner.services.media_downloader`` module, mirroring
``tests/unit/test_youtube_fetcher.py``.
"""

from __future__ import annotations

import json
import logging
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest

from anki_miner.config import AnkiMinerConfig
from anki_miner.exceptions import OperationCancelled
from anki_miner.exceptions.youtube import (
    BotDetectionError,
    CookieDatabaseLockedError,
    YtdlpNotFoundError,
)
from anki_miner.services import media_downloader as md
from anki_miner.services import ytdlp_invocation
from anki_miner.services.media_downloader import (
    FORMAT_PRESETS,
    DownloadOptions,
    DownloadStatus,
    MediaDownloadError,
    MediaDownloaderService,
)
from anki_miner.utils import ytdlp_resolver
from anki_miner.utils.process_supervisor import SupervisedState

# ---------------------------------------------------------------------------
# Helpers / fixtures
# ---------------------------------------------------------------------------


def _fake_result(
    returncode: int = 0,
    state: SupervisedState | None = None,
    error: BaseException | None = None,
) -> Any:
    proc = MagicMock()
    proc.returncode = returncode
    proc.stdout = ""
    proc.stderr = ""
    if state is None:
        state = SupervisedState.COMPLETED if returncode == 0 else SupervisedState.FAILED
    proc.state = state
    proc.error = error
    return proc


def _scripted_run(
    lines: list[str],
    returncode: int = 0,
    state: SupervisedState | None = None,
) -> tuple[MagicMock, Callable[..., Any]]:
    """Return (recorder, fake_run) where fake_run feeds *lines* to line_callback."""
    recorder = MagicMock()

    def fake_run(cmd: list[str], **kwargs: Any) -> Any:
        recorder(cmd, **kwargs)
        cb = kwargs.get("line_callback")
        if cb is not None:
            for line in lines:
                cb(line)
        return _fake_result(returncode, state)

    return recorder, fake_run


def _opts(**kw: Any) -> DownloadOptions:
    kw.setdefault("format_selector", "bestvideo*+bestaudio/best")
    return DownloadOptions(**kw)


@pytest.fixture
def dl_config(tmp_path: Path) -> AnkiMinerConfig:
    return AnkiMinerConfig(
        media_temp_folder=tmp_path / "media",
        jmdict_path=tmp_path / "JMdict_e",
        youtube_cookies_from_browser=None,
        youtube_cookies_file=None,
        youtube_ffmpeg_location=None,
    )


@pytest.fixture
def service(dl_config: AnkiMinerConfig) -> MediaDownloaderService:
    return MediaDownloaderService(dl_config)


@pytest.fixture(autouse=True)
def _deterministic_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    """Pin resolver + capability probes so no test shells out."""
    monkeypatch.setattr(md, "resolve_ytdlp", lambda _config: "/fake/yt-dlp")
    monkeypatch.setattr(ytdlp_invocation, "ytdlp_supports_js_runtimes", lambda _path: False)
    monkeypatch.setattr(ytdlp_invocation, "ytdlp_supports_remote_components", lambda _path: False)
    monkeypatch.setattr(ytdlp_invocation, "resolve_ffmpeg", lambda _config: "ffmpeg")
    # ffmpeg preflight (Task 11): default presets in this file use "+" format
    # selectors, so pin the resolver + PATH probe to "found" here; individual
    # preflight tests below override one or both to simulate "missing".
    monkeypatch.setattr(md, "resolve_ffmpeg", lambda _config: "ffmpeg")
    monkeypatch.setattr(md.shutil, "which", lambda _name: "/usr/bin/ffmpeg")


def _run_download(
    monkeypatch: pytest.MonkeyPatch,
    service: MediaDownloaderService,
    dest: Path,
    options: DownloadOptions,
    *,
    lines: list[str] | None = None,
    returncode: int = 0,
    state: SupervisedState | None = None,
    progress_cb: Callable[[str, float | None], None] | None = None,
) -> tuple[MagicMock, Any]:
    recorder, fake_run = _scripted_run(lines or [], returncode, state)
    monkeypatch.setattr(md, "run_supervised", fake_run)
    result = service.download(
        "https://example.com/v",
        dest,
        options,
        progress_cb=progress_cb,
    )
    return recorder, result


def _cmd(recorder: MagicMock) -> list[str]:
    return recorder.call_args[0][0]


# ---------------------------------------------------------------------------
# Preset table
# ---------------------------------------------------------------------------


def test_preset_table_exact() -> None:
    assert FORMAT_PRESETS == {
        "best": ("bestvideo*+bestaudio/best", None),
        "1440p": ("bestvideo[height<=?1440]+bestaudio/best[height<=?1440]", None),
        "1080p": ("bestvideo[height<=?1080]+bestaudio/best[height<=?1080]", None),
        "720p": ("bestvideo[height<=?720]+bestaudio/best[height<=?720]", None),
        "audio_mp3": ("bestaudio/best", "mp3"),
        "audio_m4a": ("bestaudio/best", "m4a"),
    }


@pytest.mark.parametrize("preset", ["1440p", "1080p", "720p"])
def test_capped_presets_keep_a_direct_link_with_no_height(preset: str) -> None:
    """yt-dlp's generic extractor gives a direct .mp4 link one format with no
    height; a plain [height<=N] filter drops it and the download dies with
    'Requested format is not available'. A known taller format stays capped."""
    yt_dlp = pytest.importorskip("yt_dlp")
    selector, _ = FORMAT_PRESETS[preset]

    def select(formats: list[dict[str, Any]]) -> str:
        info = {
            "id": "clip",
            "title": "clip",
            "extractor": "generic",
            "extractor_key": "Generic",
            "webpage_url": "https://example.invalid/clip.mp4",
            "formats": formats,
        }
        ydl = yt_dlp.YoutubeDL({"format": selector, "simulate": True, "quiet": True, "no_warnings": True})
        return str(ydl.process_ie_result(info, download=False)["format_id"])

    direct = {"format_id": "mp4", "url": "https://example.invalid/clip.mp4", "ext": "mp4", "vcodec": None}
    assert select([dict(direct, direct=True)]) == "mp4"
    muxed = {"ext": "mp4", "vcodec": "avc1", "acodec": "mp4a"}
    heights = (480, 720, 1080, 1440, 2160)
    cap = int(preset.removesuffix("p"))
    formats = [dict(muxed, format_id=str(h), url=f"https://example.invalid/{h}.mp4", height=h) for h in heights]
    assert select(formats) == str(cap)


# ---------------------------------------------------------------------------
# Command construction
# ---------------------------------------------------------------------------


class TestCommandConstruction:
    def test_command_always_has_no_playlist_and_end_of_options(
        self, monkeypatch: pytest.MonkeyPatch, service: MediaDownloaderService, tmp_path: Path
    ) -> None:
        recorder, _ = _run_download(monkeypatch, service, tmp_path, _opts())
        cmd = _cmd(recorder)
        assert cmd[0] == "/fake/yt-dlp"
        assert "--ignore-config" in cmd
        assert "--no-playlist" in cmd
        assert cmd[-2:] == ["--", "https://example.com/v"]

    def test_format_selector_passed(
        self, monkeypatch: pytest.MonkeyPatch, service: MediaDownloaderService, tmp_path: Path
    ) -> None:
        recorder, _ = _run_download(monkeypatch, service, tmp_path, _opts(format_selector="best[height<=480]"))
        cmd = _cmd(recorder)
        assert cmd[cmd.index("--format") + 1] == "best[height<=480]"

    def test_audio_preset_appends_extract_flags(
        self, monkeypatch: pytest.MonkeyPatch, service: MediaDownloaderService, tmp_path: Path
    ) -> None:
        recorder, _ = _run_download(
            monkeypatch, service, tmp_path, _opts(format_selector="bestaudio/best", extract_audio_format="mp3")
        )
        cmd = _cmd(recorder)
        assert "-x" in cmd
        assert cmd[cmd.index("--audio-format") + 1] == "mp3"

    def test_no_extract_flags_without_audio_format(
        self, monkeypatch: pytest.MonkeyPatch, service: MediaDownloaderService, tmp_path: Path
    ) -> None:
        recorder, _ = _run_download(monkeypatch, service, tmp_path, _opts())
        cmd = _cmd(recorder)
        assert "-x" not in cmd
        assert "--audio-format" not in cmd

    def test_subtitle_flags_gated(
        self, monkeypatch: pytest.MonkeyPatch, service: MediaDownloaderService, tmp_path: Path
    ) -> None:
        recorder, _ = _run_download(monkeypatch, service, tmp_path, _opts(write_subtitles=True, subtitle_langs="ja,en"))
        cmd = _cmd(recorder)
        assert "--write-subs" in cmd
        assert "--write-auto-subs" in cmd
        assert cmd[cmd.index("--sub-langs") + 1] == "ja,en"

        recorder, _ = _run_download(monkeypatch, service, tmp_path, _opts())
        cmd = _cmd(recorder)
        assert "--write-subs" not in cmd
        assert "--write-auto-subs" not in cmd
        assert "--sub-langs" not in cmd
        assert "--sub-format" not in cmd

    def test_subtitle_format_prefers_srt_with_a_best_fallback(
        self, monkeypatch: pytest.MonkeyPatch, service: MediaDownloaderService, tmp_path: Path
    ) -> None:
        """srt first, "/best" second — and the fallback tier is load-bearing.

        Left unstated, yt-dlp's ``best`` default resolves to the LAST entry of the
        extractor's format list, which on YouTube is vtt; that is why every download
        used to write vtt. Tightening this to a bare ``srt`` would break every site
        that serves no srt, so the trailing ``/best`` is pinned, not incidental.
        """
        recorder, _ = _run_download(monkeypatch, service, tmp_path, _opts(write_subtitles=True))
        cmd = _cmd(recorder)
        assert cmd[cmd.index("--sub-format") + 1] == "srt/best"
        # No ffmpeg postprocessor: a subtitle-only download must not need ffmpeg.
        assert "--convert-subs" not in cmd

    def test_embed_flags_gated(
        self, monkeypatch: pytest.MonkeyPatch, service: MediaDownloaderService, tmp_path: Path
    ) -> None:
        recorder, _ = _run_download(monkeypatch, service, tmp_path, _opts(embed_thumbnail=True, embed_metadata=True))
        cmd = _cmd(recorder)
        assert "--embed-thumbnail" in cmd
        assert "--embed-metadata" in cmd

        recorder, _ = _run_download(monkeypatch, service, tmp_path, _opts())
        cmd = _cmd(recorder)
        assert "--embed-thumbnail" not in cmd
        assert "--embed-metadata" not in cmd

    def test_paths_and_output_template(
        self, monkeypatch: pytest.MonkeyPatch, service: MediaDownloaderService, tmp_path: Path
    ) -> None:
        recorder, _ = _run_download(monkeypatch, service, tmp_path, _opts())
        cmd = _cmd(recorder)
        assert cmd[cmd.index("--paths") + 1] == f"home:{tmp_path}"
        assert cmd[cmd.index("--output") + 1] == "%(title)s [%(id)s].%(ext)s"
        assert "--newline" in cmd
        assert "--progress-template" in cmd

    def test_cookie_file_beats_browser(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, dl_config: AnkiMinerConfig
    ) -> None:
        from dataclasses import replace

        config = replace(
            dl_config,
            youtube_cookies_file=tmp_path / "cookies.txt",
            youtube_cookies_from_browser="firefox",
        )
        service = MediaDownloaderService(config)
        recorder, _ = _run_download(monkeypatch, service, tmp_path, _opts())
        cmd = _cmd(recorder)
        assert cmd[cmd.index("--cookies") + 1] == str(tmp_path / "cookies.txt")
        assert "--cookies-from-browser" not in cmd

    def test_ffmpeg_location_passed_when_resolvable(
        self, monkeypatch: pytest.MonkeyPatch, service: MediaDownloaderService, tmp_path: Path
    ) -> None:
        bundled = tmp_path / "ffmpeg-bundled"
        bundled.write_bytes(b"x")
        monkeypatch.setattr(ytdlp_invocation, "resolve_ffmpeg", lambda _config: str(bundled))
        recorder, _ = _run_download(monkeypatch, service, tmp_path, _opts())
        cmd = _cmd(recorder)
        assert cmd[cmd.index("--ffmpeg-location") + 1] == str(bundled)

    def test_the_download_argv_is_logged_at_info(
        self,
        monkeypatch: pytest.MonkeyPatch,
        service: MediaDownloaderService,
        tmp_path: Path,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        caplog.set_level(logging.INFO, logger="anki_miner.services.media_downloader")
        _run_download(monkeypatch, service, tmp_path, _opts())
        assert "yt-dlp download: argv=" in caplog.text


# ---------------------------------------------------------------------------
# Progress reporting
# ---------------------------------------------------------------------------


class TestProgress:
    def test_progress_fraction_and_na(
        self, monkeypatch: pytest.MonkeyPatch, service: MediaDownloaderService, tmp_path: Path
    ) -> None:
        seen: list[tuple[str, float | None]] = []
        _run_download(
            monkeypatch,
            service,
            tmp_path,
            _opts(),
            lines=["[ankimine_dl] 500 1000", "[ankimine_dl] 750 NA"],
            progress_cb=lambda label, frac: seen.append((label, frac)),
        )
        assert seen[0][1] == 0.5
        assert seen[1][1] is None

    def test_postprocess_marker_reports_processing(
        self, monkeypatch: pytest.MonkeyPatch, service: MediaDownloaderService, tmp_path: Path
    ) -> None:
        seen: list[tuple[str, float | None]] = []
        _run_download(
            monkeypatch,
            service,
            tmp_path,
            _opts(),
            lines=['[Merger] Merging formats into "out.mp4"'],
            progress_cb=lambda label, frac: seen.append((label, frac)),
        )
        assert len(seen) == 1
        assert seen[0][1] is None


# ---------------------------------------------------------------------------
# Result mapping
# ---------------------------------------------------------------------------


class TestResultMapping:
    def test_filename_capture_last_match_wins(
        self, monkeypatch: pytest.MonkeyPatch, service: MediaDownloaderService, tmp_path: Path
    ) -> None:
        _, result = _run_download(
            monkeypatch,
            service,
            tmp_path,
            _opts(),
            lines=[
                "[download] Destination: video.f137.mp4",
                "[download] Destination: audio.f140.m4a",
                '[Merger] Merging formats into "final.mp4"',
            ],
        )
        assert result.status is DownloadStatus.DONE
        assert result.filepath == Path("final.mp4")

    def test_extract_audio_destination_captured(
        self, monkeypatch: pytest.MonkeyPatch, service: MediaDownloaderService, tmp_path: Path
    ) -> None:
        _, result = _run_download(
            monkeypatch,
            service,
            tmp_path,
            _opts(format_selector="bestaudio/best", extract_audio_format="mp3"),
            lines=[
                "[download] Destination: song.webm",
                "[ExtractAudio] Destination: song.mp3",
            ],
        )
        assert result.filepath == Path("song.mp3")

    def test_done_without_filename_lines(
        self, monkeypatch: pytest.MonkeyPatch, service: MediaDownloaderService, tmp_path: Path
    ) -> None:
        _, result = _run_download(monkeypatch, service, tmp_path, _opts())
        assert result.status is DownloadStatus.DONE
        assert result.filepath is None

    def test_already_downloaded_maps_to_skip_status(
        self, monkeypatch: pytest.MonkeyPatch, service: MediaDownloaderService, tmp_path: Path
    ) -> None:
        _, result = _run_download(
            monkeypatch,
            service,
            tmp_path,
            _opts(),
            lines=["[download] My Video [abc].mp4 has already been downloaded"],
        )
        assert result.status is DownloadStatus.ALREADY_DOWNLOADED
        assert result.filepath == Path("My Video [abc].mp4")

    @pytest.mark.parametrize(
        "after",
        [
            ["[download] Destination: V [a].f140.m4a", '[Merger] Merging formats into "V [a].mp4"'],
            ["[download] V [a].f140.m4a has already been downloaded", '[Merger] Merging formats into "V [a].mp4"'],
        ],
    )
    def test_a_resumed_download_is_done_not_already_downloaded(
        self, monkeypatch: pytest.MonkeyPatch, service: MediaDownloaderService, tmp_path: Path, after: list[str]
    ) -> None:
        """The marker is printed per stream: a video stream left by a stopped run is not a finished file."""
        lines = ["[download] V [a].f137.mp4 has already been downloaded", *after]
        _, result = _run_download(monkeypatch, service, tmp_path, _opts(), lines=lines)
        assert result.status is DownloadStatus.DONE
        assert result.filepath == Path("V [a].mp4")

    def test_a_new_subtitle_beside_a_finished_video_is_still_already_downloaded(
        self, monkeypatch: pytest.MonkeyPatch, service: MediaDownloaderService, tmp_path: Path
    ) -> None:
        lines = [
            "[info] Writing video subtitles to: V [a].ja.srt",
            "[download] Destination: V [a].ja.srt",
            "[download] V [a].mp4 has already been downloaded",
        ]
        _, result = _run_download(monkeypatch, service, tmp_path, _opts(write_subtitles=True), lines=lines)
        assert result.status is DownloadStatus.ALREADY_DOWNLOADED

    def test_cancelled_state_returns_cancelled_result(
        self, monkeypatch: pytest.MonkeyPatch, service: MediaDownloaderService, tmp_path: Path
    ) -> None:
        _, result = _run_download(
            monkeypatch, service, tmp_path, _opts(), state=SupervisedState.CANCELLED, returncode=1
        )
        assert result.status is DownloadStatus.CANCELLED
        assert result.filepath is None

    def test_cancel_event_forwarded(
        self, monkeypatch: pytest.MonkeyPatch, service: MediaDownloaderService, tmp_path: Path
    ) -> None:
        recorder, fake_run = _scripted_run([])
        monkeypatch.setattr(md, "run_supervised", fake_run)
        event = threading.Event()
        service.download("https://example.com/v", tmp_path, _opts(), cancel_event=event)
        assert recorder.call_args.kwargs["cancel"] is event


# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------


class TestErrors:
    def test_resolver_miss_raises_ytdlp_not_found(
        self, monkeypatch: pytest.MonkeyPatch, service: MediaDownloaderService, tmp_path: Path
    ) -> None:
        def _boom(_config: AnkiMinerConfig) -> str:
            raise FileNotFoundError("no yt-dlp")

        monkeypatch.setattr(md, "resolve_ytdlp", _boom)
        with pytest.raises(YtdlpNotFoundError):
            service.download("https://example.com/v", tmp_path, _opts())

    def test_spawn_file_not_found_raises_ytdlp_not_found(
        self, monkeypatch: pytest.MonkeyPatch, service: MediaDownloaderService, tmp_path: Path
    ) -> None:
        result = _fake_result(returncode=1, state=SupervisedState.FAILED, error=FileNotFoundError("gone"))
        result.returncode = None
        monkeypatch.setattr(md, "run_supervised", lambda *a, **k: result)
        with pytest.raises(YtdlpNotFoundError):
            service.download("https://example.com/v", tmp_path, _opts())

    def test_timeout_raises_media_download_error(
        self, monkeypatch: pytest.MonkeyPatch, service: MediaDownloaderService, tmp_path: Path
    ) -> None:
        monkeypatch.setattr(md, "run_supervised", lambda *a, **k: _fake_result(1, SupervisedState.TIMED_OUT))
        with pytest.raises(MediaDownloadError, match="timed out"):
            service.download("https://example.com/v", tmp_path, _opts())

    def test_nonzero_exit_raises_media_download_error_with_tail(
        self, monkeypatch: pytest.MonkeyPatch, service: MediaDownloaderService, tmp_path: Path
    ) -> None:
        with pytest.raises(MediaDownloadError, match="something exploded"):
            _run_download(
                monkeypatch,
                service,
                tmp_path,
                _opts(),
                lines=["ERROR: something exploded"],
                returncode=1,
            )

    def test_bot_detection_marker(
        self, monkeypatch: pytest.MonkeyPatch, service: MediaDownloaderService, tmp_path: Path
    ) -> None:
        with pytest.raises(BotDetectionError):
            _run_download(
                monkeypatch,
                service,
                tmp_path,
                _opts(),
                lines=["ERROR: Sign in to confirm you're not a bot"],
                returncode=1,
            )

    def test_bot_detection_names_the_real_cookies_control(
        self, monkeypatch: pytest.MonkeyPatch, service: MediaDownloaderService, tmp_path: Path
    ) -> None:
        """B3.4b: the "Cookies file" field it named was folded into the cookies combo."""
        with pytest.raises(BotDetectionError) as caught:
            _run_download(
                monkeypatch,
                service,
                tmp_path,
                _opts(),
                lines=["ERROR: Sign in to confirm you're not a bot"],
                returncode=1,
            )
        assert "Cookies file" not in str(caught.value)
        assert "From a cookies.txt file…" in str(caught.value)

    def test_progress_flood_does_not_evict_the_classified_error(
        self, monkeypatch: pytest.MonkeyPatch, service: MediaDownloaderService, tmp_path: Path
    ) -> None:
        # Same defect as the YouTube fetcher: progress lines outnumber real
        # output on any healthy download, so retaining them in the failure tail
        # pushes the yt-dlp error out of it and blinds the classifier.
        with pytest.raises(BotDetectionError):
            _run_download(
                monkeypatch,
                service,
                tmp_path,
                _opts(),
                lines=[
                    "ERROR: Sign in to confirm you're not a bot",
                    *[f"[ankimine_dl] {n * 1024} 8315519" for n in range(1, 61)],
                ],
                returncode=1,
            )

    def test_generic_failure_message_carries_output_not_byte_counts(
        self, monkeypatch: pytest.MonkeyPatch, service: MediaDownloaderService, tmp_path: Path
    ) -> None:
        with pytest.raises(MediaDownloadError) as exc:
            _run_download(
                monkeypatch,
                service,
                tmp_path,
                _opts(),
                lines=[
                    "ERROR: something exploded",
                    *[f"[ankimine_dl] {n * 1024} 8315519" for n in range(1, 61)],
                ],
                returncode=1,
            )
        message = str(exc.value)
        assert "something exploded" in message
        assert "[ankimine_dl]" not in message

    def test_generic_failure_shows_only_the_last_error_line(
        self, monkeypatch: pytest.MonkeyPatch, service: MediaDownloaderService, tmp_path: Path
    ) -> None:
        with pytest.raises(MediaDownloadError) as exc:
            _run_download(
                monkeypatch,
                service,
                tmp_path,
                _opts(),
                lines=[
                    "[generic] Extracting URL: https://example.com/v",
                    "WARNING: [generic] Falling back on generic information extractor",
                    "ERROR: Unsupported URL: https://example.com/v",
                ],
                returncode=1,
            )
        assert str(exc.value) == "The download failed: Unsupported URL: https://example.com/v"

    def test_a_full_disk_names_the_folder(
        self, monkeypatch: pytest.MonkeyPatch, service: MediaDownloaderService, tmp_path: Path
    ) -> None:
        line = "ERROR: unable to write data: [Errno 28] No space left on device"
        with pytest.raises(MediaDownloadError) as exc:
            _run_download(monkeypatch, service, tmp_path, _opts(), lines=[line], returncode=1)
        assert str(exc.value) == f"The disk that holds {tmp_path} is full. Free some space, then try again."

    def test_a_removed_video_answers_in_one_line(
        self, monkeypatch: pytest.MonkeyPatch, service: MediaDownloaderService, tmp_path: Path
    ) -> None:
        line = "ERROR: [youtube] abc123: Video unavailable. This video has been removed by the uploader"
        with pytest.raises(MediaDownloadError, match="^This video was removed.$"):
            _run_download(monkeypatch, service, tmp_path, _opts(), lines=[line], returncode=1)

    def test_failure_without_an_error_line_keeps_the_output(
        self, monkeypatch: pytest.MonkeyPatch, service: MediaDownloaderService, tmp_path: Path
    ) -> None:
        with pytest.raises(MediaDownloadError, match="Killed"):
            _run_download(monkeypatch, service, tmp_path, _opts(), lines=["Killed"], returncode=1)

    def test_cookie_database_locked_marker(
        self, monkeypatch: pytest.MonkeyPatch, service: MediaDownloaderService, tmp_path: Path
    ) -> None:
        with pytest.raises(CookieDatabaseLockedError):
            _run_download(
                monkeypatch,
                service,
                tmp_path,
                _opts(),
                lines=["ERROR: could not copy cookies: database is locked"],
                returncode=1,
            )

    @pytest.mark.parametrize(
        ("stderr_line", "expected_phrase"),
        [
            # cookies.py:363 — the Issue #119 failure, Windows chromium.
            (
                "ERROR: Could not copy Chrome cookie database. See  "
                "https://github.com/yt-dlp/yt-dlp/issues/7271  for more info",
                "Close chrome",
            ),
            # cookies.py:1099 — DPAPI; a browser restart cannot fix it.
            (
                "ERROR: Failed to decrypt with DPAPI. See  "
                "https://github.com/yt-dlp/yt-dlp/issues/10927  for more info",
                "could not decrypt",
            ),
            # cookies.py:318 — no cookie DB under the browser's search root.
            (
                'ERROR: could not find chrome cookies database in "/home/u/.config/google-chrome"',
                "No cookie database for chrome",
            ),
        ],
    )
    def test_real_cookie_failures_get_their_own_remedy(
        self,
        monkeypatch: pytest.MonkeyPatch,
        dl_config: AnkiMinerConfig,
        tmp_path: Path,
        stderr_line: str,
        expected_phrase: str,
    ) -> None:
        """Verbatim yt-dlp cookie errors, each mapped to the remedy that fits it.

        Download reads the same cookie source the YouTube path does, so it must
        say the same thing — which is why it shares ``cookie_failure_message``
        with ``youtube_fetcher`` rather than keeping its own copy.
        """
        from dataclasses import replace

        service = MediaDownloaderService(replace(dl_config, youtube_cookies_from_browser="chrome"))
        with pytest.raises(CookieDatabaseLockedError) as excinfo:
            _run_download(
                monkeypatch,
                service,
                tmp_path,
                _opts(),
                lines=[stderr_line],
                returncode=1,
            )
        assert expected_phrase in str(excinfo.value)
        assert "github.com" not in str(excinfo.value)

    def test_format_unavailable_names_both_remedies(
        self, monkeypatch: pytest.MonkeyPatch, service: MediaDownloaderService, tmp_path: Path
    ) -> None:
        with pytest.raises(MediaDownloadError) as excinfo:
            _run_download(
                monkeypatch,
                service,
                tmp_path,
                _opts(),
                lines=["ERROR: Requested format is not available"],
                returncode=1,
            )
        message = str(excinfo.value)
        assert "yt-dlp" in message
        assert "format" in message.lower()


# ---------------------------------------------------------------------------
# Generation-lock scope
# ---------------------------------------------------------------------------


def _lock_acquirable_from_another_thread() -> bool:
    """True when a foreign thread can take the generation lock right now.

    The lock is an RLock, so probing it on the thread that may still hold it would
    always succeed; the probe has to run somewhere else to mean anything.
    """
    seen: list[bool] = []

    def probe() -> None:
        with ytdlp_resolver.managed_ytdlp_lock(blocking=False) as acquired:
            seen.append(bool(acquired))

    thread = threading.Thread(target=probe)
    thread.start()
    thread.join(10)
    assert not thread.is_alive()
    return seen == [True]


class TestGenerationLockScope:
    """A running yt-dlp blocks promotion only when it IS the managed binary.

    Holding it across a multi-hour transfer starved every other resolver caller
    (System Health validation, diagnostics, availability probes); the lock is only
    needed so the updater cannot swap the app-managed binary under a built argv.
    """

    @pytest.fixture(autouse=True)
    def _isolated_managed_dir(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        monkeypatch.setattr(ytdlp_resolver.paths, "ANKI_MINER_HOME", tmp_path / "home")

    @staticmethod
    def _lock_free_during_download(
        monkeypatch: pytest.MonkeyPatch,
        service: MediaDownloaderService,
        dest: Path,
        executable: str,
    ) -> bool:
        monkeypatch.setattr(md, "resolve_ytdlp", lambda _config: executable)
        spawned = threading.Event()
        finish = threading.Event()

        def fake_run(cmd: list[str], **kwargs: Any) -> Any:
            assert cmd[0] == executable
            spawned.set()
            assert finish.wait(10)
            return _fake_result(returncode=0)

        monkeypatch.setattr(md, "run_supervised", fake_run)

        def worker() -> None:
            service.download("https://example.com/v", dest, _opts())

        outcome: list[bool] = []
        thread = threading.Thread(target=worker)
        thread.start()
        try:
            assert spawned.wait(10), "run_supervised was never reached"
            with ytdlp_resolver.managed_slot_promotion_lock() as acquired:
                outcome.append(bool(acquired))
        finally:
            finish.set()
            thread.join(10)
        assert not thread.is_alive()
        return outcome == [True]

    def test_non_managed_binary_frees_the_lock_mid_download(
        self, monkeypatch: pytest.MonkeyPatch, service: MediaDownloaderService, tmp_path: Path
    ) -> None:
        assert self._lock_free_during_download(monkeypatch, service, tmp_path, "/usr/bin/yt-dlp")

    def test_managed_binary_blocks_promotion_mid_download(
        self, monkeypatch: pytest.MonkeyPatch, service: MediaDownloaderService, tmp_path: Path
    ) -> None:
        managed = str(tmp_path / "home" / "bin" / ytdlp_resolver.ytdlp_binary_name())
        assert not self._lock_free_during_download(monkeypatch, service, tmp_path, managed)

    def test_the_lock_is_released_after_a_managed_download(
        self, monkeypatch: pytest.MonkeyPatch, service: MediaDownloaderService, tmp_path: Path
    ) -> None:
        managed = str(tmp_path / "home" / "bin" / ytdlp_resolver.ytdlp_binary_name())
        monkeypatch.setattr(md, "resolve_ytdlp", lambda _config: managed)
        _run_download(monkeypatch, service, tmp_path, _opts())
        assert _lock_acquirable_from_another_thread()


# ---------------------------------------------------------------------------
# ffmpeg preflight (Task 11)
# ---------------------------------------------------------------------------


class TestFfmpegPreflight:
    def test_merge_preset_preflights_ffmpeg(
        self, monkeypatch: pytest.MonkeyPatch, service: MediaDownloaderService, tmp_path: Path
    ) -> None:
        monkeypatch.setattr(md, "resolve_ffmpeg", lambda *a, **k: None)
        options = _opts(format_selector="bestvideo[height<=1080]+bestaudio")
        with pytest.raises(MediaDownloadError, match="ffmpeg"):
            service.download("https://example.com/v", tmp_path, options)

    def test_audio_extract_preset_preflights_ffmpeg(
        self, monkeypatch: pytest.MonkeyPatch, service: MediaDownloaderService, tmp_path: Path
    ) -> None:
        monkeypatch.setattr(md, "resolve_ffmpeg", lambda *a, **k: None)
        options = _opts(format_selector="bestaudio/best", extract_audio_format="mp3")
        with pytest.raises(MediaDownloadError, match="ffmpeg"):
            service.download("https://example.com/v", tmp_path, options)

    def test_plain_best_preset_skips_ffmpeg_check(
        self, monkeypatch: pytest.MonkeyPatch, service: MediaDownloaderService, tmp_path: Path
    ) -> None:
        monkeypatch.setattr(md, "resolve_ffmpeg", lambda *a, **k: None)
        recorder, fake_run = _scripted_run([])
        monkeypatch.setattr(md, "run_supervised", fake_run)
        options = _opts(format_selector="best")
        service.download("https://example.com/v", tmp_path, options)  # must not raise
        recorder.assert_called_once()

    def test_best_preset_with_embed_thumbnail_preflights_ffmpeg(
        self, monkeypatch: pytest.MonkeyPatch, service: MediaDownloaderService, tmp_path: Path
    ) -> None:
        monkeypatch.setattr(md, "resolve_ffmpeg", lambda *a, **k: None)
        spawned = MagicMock()
        monkeypatch.setattr(md, "run_supervised", spawned)
        options = _opts(format_selector="best", embed_thumbnail=True)
        with pytest.raises(MediaDownloadError, match="ffmpeg"):
            service.download("https://example.com/v", tmp_path, options)
        spawned.assert_not_called()

    def test_best_preset_without_embeds_skips_ffmpeg_check(
        self, monkeypatch: pytest.MonkeyPatch, service: MediaDownloaderService, tmp_path: Path
    ) -> None:
        monkeypatch.setattr(md, "resolve_ffmpeg", lambda *a, **k: None)
        recorder, fake_run = _scripted_run([])
        monkeypatch.setattr(md, "run_supervised", fake_run)
        options = _opts(format_selector="best", embed_thumbnail=False, embed_metadata=False)
        service.download("https://example.com/v", tmp_path, options)  # must not raise
        recorder.assert_called_once()

    def test_preflight_runs_before_lock_and_spawn(
        self, monkeypatch: pytest.MonkeyPatch, service: MediaDownloaderService, tmp_path: Path
    ) -> None:
        """No transfer cost on refusal: run_supervised must never be reached."""
        monkeypatch.setattr(md, "resolve_ffmpeg", lambda *a, **k: None)
        spawned = MagicMock()
        monkeypatch.setattr(md, "run_supervised", spawned)
        options = _opts(format_selector="bestvideo*+bestaudio/best")
        with pytest.raises(MediaDownloadError, match="ffmpeg"):
            service.download("https://example.com/v", tmp_path, options)
        spawned.assert_not_called()

    def test_configured_ffmpeg_location_missing_raises(
        self, monkeypatch: pytest.MonkeyPatch, dl_config: AnkiMinerConfig, tmp_path: Path
    ) -> None:
        from dataclasses import replace

        config = replace(dl_config, youtube_ffmpeg_location=tmp_path / "nonexistent-ffmpeg")
        service = MediaDownloaderService(config)
        options = _opts(format_selector="bestvideo*+bestaudio/best")
        with pytest.raises(MediaDownloadError, match="ffmpeg"):
            service.download("https://example.com/v", tmp_path, options)

    def test_configured_ffmpeg_location_existing_skips_resolver(
        self, monkeypatch: pytest.MonkeyPatch, dl_config: AnkiMinerConfig, tmp_path: Path
    ) -> None:
        from dataclasses import replace

        configured = tmp_path / "my-ffmpeg"
        configured.write_bytes(b"x")
        config = replace(dl_config, youtube_ffmpeg_location=configured)
        service = MediaDownloaderService(config)
        # Resolver would report "missing" if consulted; the override must win
        # without ever calling it.
        monkeypatch.setattr(md, "resolve_ffmpeg", lambda *a, **k: None)
        recorder, fake_run = _scripted_run([])
        monkeypatch.setattr(md, "run_supervised", fake_run)
        options = _opts(format_selector="bestvideo*+bestaudio/best")
        service.download("https://example.com/v", tmp_path, options)  # must not raise
        recorder.assert_called_once()


class TestSubtitlesOnly:
    """DownloadOptions.subtitles_only=True: --skip-download, no ffmpeg, its own error/status mapping."""

    def test_skip_download_replaces_format_and_drops_extract_and_embed_flags(
        self, monkeypatch: pytest.MonkeyPatch, service: MediaDownloaderService, tmp_path: Path
    ) -> None:
        recorder, _ = _run_download(
            monkeypatch,
            service,
            tmp_path,
            _opts(write_subtitles=True, embed_thumbnail=True, embed_metadata=True, subtitles_only=True),
            lines=["[info] Writing video subtitles to: video [abc].ja.srt"],
        )
        cmd = _cmd(recorder)
        assert "--skip-download" in cmd
        assert "--ignore-no-formats-error" in cmd
        assert "--format" not in cmd
        assert "-x" not in cmd
        assert "--embed-thumbnail" not in cmd
        assert "--embed-metadata" not in cmd
        # Subtitle flags still ride along — that is the whole point of the mode.
        assert "--write-subs" in cmd
        assert "--write-auto-subs" in cmd
        assert cmd[cmd.index("--sub-format") + 1] == "srt/best"

    def test_ffmpeg_missing_does_not_block_a_subtitles_only_run(
        self, monkeypatch: pytest.MonkeyPatch, service: MediaDownloaderService, tmp_path: Path
    ) -> None:
        monkeypatch.setattr(md, "resolve_ffmpeg", lambda *a, **k: None)
        monkeypatch.setattr(md.shutil, "which", lambda _name: None)
        recorder, result = _run_download(
            monkeypatch,
            service,
            tmp_path,
            _opts(write_subtitles=True, subtitles_only=True),
            lines=["[info] Writing video subtitles to: video [abc].ja.srt"],
        )
        recorder.assert_called_once()
        assert result.status is DownloadStatus.DONE

    def test_no_subtitles_in_requested_languages_raises(
        self, monkeypatch: pytest.MonkeyPatch, service: MediaDownloaderService, tmp_path: Path
    ) -> None:
        """The failure rule is "nothing written, nothing already present" —
        not a scan for this specific line — but a real run says this, so it
        is what a genuine failure looks like."""
        with pytest.raises(MediaDownloadError, match="No subtitles"):
            _run_download(
                monkeypatch,
                service,
                tmp_path,
                _opts(write_subtitles=True, subtitles_only=True),
                lines=["[info] There are no subtitles for the requested languages"],
            )

    def test_bot_wall_hidden_behind_ignore_no_formats_error_is_still_diagnosed(
        self, monkeypatch: pytest.MonkeyPatch, service: MediaDownloaderService, tmp_path: Path
    ) -> None:
        """--ignore-no-formats-error (needed so an honest no-video-formats site
        does not also fail a subtitles-only run) downgrades YouTube's bot-wall
        "no formats" failure to a warning too (extractor/common.py's
        raise_no_formats/raise_login_required both gate on that flag) — yt-dlp
        then exits 0 having written nothing, and the tail must still be
        classified so this reports the real cause, not a generic "no subtitles"
        miss that hides the cookie remedy."""
        with pytest.raises(BotDetectionError):
            _run_download(
                monkeypatch,
                service,
                tmp_path,
                _opts(write_subtitles=True, subtitles_only=True),
                lines=[
                    "WARNING: [youtube] abc123: Sign in to confirm you're not a bot. "
                    "This helps protect our community. Learn more",
                    "[info] There are no subtitles for the requested languages",
                ],
            )

    def test_no_subtitles_marker_alongside_a_written_language_is_done(
        self, monkeypatch: pytest.MonkeyPatch, service: MediaDownloaderService, tmp_path: Path
    ) -> None:
        """The marker line itself is not what the failure rule checks — only
        whether anything was written or already present. This scripted
        combination cannot happen from real yt-dlp output (the marker means
        the whole requested-subtitles set was empty), but pins that a
        leftover/stray marker line never overrides an actual write."""
        _, result = _run_download(
            monkeypatch,
            service,
            tmp_path,
            _opts(write_subtitles=True, subtitles_only=True),
            lines=[
                "[info] There are no subtitles for the requested languages",
                "[info] Writing video subtitles to: video [abc].ja.srt",
            ],
        )
        assert result.status is DownloadStatus.DONE

    def test_no_subtitles_marker_is_not_an_error_outside_subtitles_only_mode(
        self, monkeypatch: pytest.MonkeyPatch, service: MediaDownloaderService, tmp_path: Path
    ) -> None:
        """A video+subs download with no matching subs still succeeds (DECIDED)."""
        _, result = _run_download(
            monkeypatch,
            service,
            tmp_path,
            _opts(write_subtitles=True),
            lines=["[info] There are no subtitles for the requested languages"],
        )
        assert result.status is DownloadStatus.DONE

    def test_rerun_reports_already_downloaded_not_done(
        self, monkeypatch: pytest.MonkeyPatch, service: MediaDownloaderService, tmp_path: Path
    ) -> None:
        _, result = _run_download(
            monkeypatch,
            service,
            tmp_path,
            _opts(write_subtitles=True, subtitles_only=True),
            lines=["[info] Video subtitle ja.srt is already present"],
        )
        assert result.status is DownloadStatus.ALREADY_DOWNLOADED

    def test_already_present_subtitle_marker_does_not_affect_a_video_subs_run(
        self, monkeypatch: pytest.MonkeyPatch, service: MediaDownloaderService, tmp_path: Path
    ) -> None:
        """A previous subtitles-only run left the subtitle on disk; a later
        video+subs run for the same URL still downloads the (new) video and
        must report DONE, not ALREADY_DOWNLOADED — the subtitle-already
        marker only means something in subtitles-only mode."""
        _, result = _run_download(
            monkeypatch,
            service,
            tmp_path,
            _opts(write_subtitles=True),
            lines=[
                "[info] Video subtitle ja.srt is already present",
                "[download] Destination: video [abc].mp4",
            ],
        )
        assert result.status is DownloadStatus.DONE

    def test_subtitles_only_mixed_already_and_written_languages_is_done(
        self, monkeypatch: pytest.MonkeyPatch, service: MediaDownloaderService, tmp_path: Path
    ) -> None:
        """ja is already on disk, en is newly written: something new happened,
        so the row must report DONE (with en's path), not ALREADY_DOWNLOADED."""
        _, result = _run_download(
            monkeypatch,
            service,
            tmp_path,
            _opts(write_subtitles=True, subtitles_only=True, subtitle_langs="ja,en"),
            lines=[
                "[info] Video subtitle ja.srt is already present",
                "[info] Writing video subtitles to: video [abc].en.srt",
            ],
        )
        assert result.status is DownloadStatus.DONE
        assert result.filepath == Path("video [abc].en.srt")

    def test_video_destination_wins_over_an_earlier_subtitle_write_line(
        self, monkeypatch: pytest.MonkeyPatch, service: MediaDownloaderService, tmp_path: Path
    ) -> None:
        """Subtitles are written before the video downloads/merges
        (YoutubeDL.py:3391 vs :3523), so the subtitle line always precedes the
        video's own destination/merge lines — last-match-wins must still land
        on the video's final path in an ordinary video+subs run."""
        _, result = _run_download(
            monkeypatch,
            service,
            tmp_path,
            _opts(write_subtitles=True),
            lines=[
                "[info] Writing video subtitles to: video [abc].ja.srt",
                "[download] Destination: video.f137.mp4",
                "[download] Destination: audio.f140.m4a",
                '[Merger] Merging formats into "video [abc].mp4"',
            ],
        )
        assert result.filepath == Path("video [abc].mp4")

    def test_inline_subtitle_write_is_captured_as_the_filepath(
        self, monkeypatch: pytest.MonkeyPatch, service: MediaDownloaderService, tmp_path: Path
    ) -> None:
        """The inline-data write path prints no '[download] Destination:' line."""
        _, result = _run_download(
            monkeypatch,
            service,
            tmp_path,
            _opts(write_subtitles=True, subtitles_only=True),
            lines=["[info] Writing video subtitles to: video [abc].ja.srt"],
        )
        assert result.filepath == Path("video [abc].ja.srt")

    def test_last_subtitle_language_written_wins_the_filepath(
        self, monkeypatch: pytest.MonkeyPatch, service: MediaDownloaderService, tmp_path: Path
    ) -> None:
        _, result = _run_download(
            monkeypatch,
            service,
            tmp_path,
            _opts(write_subtitles=True, subtitles_only=True, subtitle_langs="ja,en"),
            lines=[
                "[info] Writing video subtitles to: video [abc].ja.srt",
                "[info] Writing video subtitles to: video [abc].en.srt",
            ],
        )
        assert result.filepath == Path("video [abc].en.srt")


# ---------------------------------------------------------------------------
# Probes (track languages, playlist entries)
# ---------------------------------------------------------------------------


def _scripted_probe(
    stdout: str = "",
    stderr: str = "",
    returncode: int = 0,
    state: SupervisedState | None = None,
) -> tuple[MagicMock, Callable[..., Any]]:
    """Return (recorder, fake_run) for a probe: JSON on stdout, no line callback."""
    recorder = MagicMock()

    def fake_run(cmd: list[str], **kwargs: Any) -> Any:
        recorder(cmd, **kwargs)
        proc = _fake_result(returncode, state)
        proc.stdout = stdout
        proc.stderr = stderr
        return proc

    return recorder, fake_run


class TestProbeTracks:
    @staticmethod
    def _payload(**overrides: object) -> str:
        data: dict[str, object] = {
            "title": "Some Video",
            "subtitles": {
                "ja": [{"ext": "srt"}],
                "en": [{"ext": "vtt"}],
                "live_chat": [{"ext": "json"}],
            },
            "automatic_captions": {"ja-orig": [{"ext": "vtt"}], "fr": [{"ext": "vtt"}]},
            "formats": [
                {"format_id": "137", "language": None},
                {"format_id": "140", "language": "ja"},
                {"format_id": "141", "language": "en"},
                {"format_id": "142", "language": "ja"},
            ],
        }
        data.update(overrides)
        return json.dumps(data)

    def _probe(
        self,
        monkeypatch: pytest.MonkeyPatch,
        service: MediaDownloaderService,
        stdout: str,
    ) -> tuple[MagicMock, Any]:
        recorder, fake_run = _scripted_probe(stdout=stdout)
        monkeypatch.setattr(md, "run_supervised", fake_run)
        return recorder, service.probe_tracks("https://example.com/v")

    def test_command_shape(self, monkeypatch: pytest.MonkeyPatch, service: MediaDownloaderService) -> None:
        recorder, _ = self._probe(monkeypatch, service, self._payload())
        cmd = _cmd(recorder)
        assert "--dump-single-json" in cmd
        assert "--skip-download" in cmd
        assert "--no-playlist" in cmd
        assert cmd[-2:] == ["--", "https://example.com/v"]

    def test_probe_asks_for_subtitles(self, monkeypatch: pytest.MonkeyPatch, service: MediaDownloaderService) -> None:
        """Most extractors fill the subtitle maps only when asked to write them."""
        recorder, _ = self._probe(monkeypatch, service, self._payload())
        cmd = _cmd(recorder)
        assert "--write-subs" in cmd
        assert "--write-auto-subs" in cmd

    def test_bilibili_comment_track_is_not_a_language(
        self, monkeypatch: pytest.MonkeyPatch, service: MediaDownloaderService
    ) -> None:
        payload = json.dumps({"title": "V", "subtitles": {"danmaku": [{"ext": "xml"}], "zh-CN": [{"ext": "srt"}]}})
        _, tracks = self._probe(monkeypatch, service, payload)
        assert tracks.manual_sub_langs == ("zh-CN",)

    def test_manual_langs_exclude_live_chat(
        self, monkeypatch: pytest.MonkeyPatch, service: MediaDownloaderService
    ) -> None:
        _, tracks = self._probe(monkeypatch, service, self._payload())
        assert tracks.manual_sub_langs == ("en", "ja")

    def test_native_auto_captions_win_over_machine_translations(
        self, monkeypatch: pytest.MonkeyPatch, service: MediaDownloaderService
    ) -> None:
        """A '-orig' key marks YouTube's real auto track; every other
        automatic_captions entry is a machine translation of it and must not
        flood the picker."""
        _, tracks = self._probe(monkeypatch, service, self._payload())
        assert tracks.auto_sub_langs == ("ja",)
        assert tracks.has_auto_translations is True

    def test_without_orig_keys_all_auto_langs_are_kept(
        self, monkeypatch: pytest.MonkeyPatch, service: MediaDownloaderService
    ) -> None:
        payload = self._payload(automatic_captions={"de": [{}], "cs": [{}]})
        _, tracks = self._probe(monkeypatch, service, payload)
        assert tracks.auto_sub_langs == ("cs", "de")
        assert tracks.has_auto_translations is False

    def test_audio_langs_are_unique_and_sorted(
        self, monkeypatch: pytest.MonkeyPatch, service: MediaDownloaderService
    ) -> None:
        _, tracks = self._probe(monkeypatch, service, self._payload())
        assert tracks.audio_langs == ("en", "ja")

    def test_title_is_carried(self, monkeypatch: pytest.MonkeyPatch, service: MediaDownloaderService) -> None:
        _, tracks = self._probe(monkeypatch, service, self._payload())
        assert tracks.title == "Some Video"

    def test_missing_keys_are_tolerated(self, monkeypatch: pytest.MonkeyPatch, service: MediaDownloaderService) -> None:
        _, tracks = self._probe(monkeypatch, service, json.dumps({}))
        assert tracks == md.UrlTracks("", (), (), (), False)

    def test_non_json_output_raises(self, monkeypatch: pytest.MonkeyPatch, service: MediaDownloaderService) -> None:
        with pytest.raises(MediaDownloadError, match="could not read. Update yt-dlp"):
            self._probe(monkeypatch, service, "not json")

    def test_ytdlp_missing_is_reported_as_such(
        self, monkeypatch: pytest.MonkeyPatch, service: MediaDownloaderService
    ) -> None:
        monkeypatch.setattr(
            md,
            "run_supervised",
            lambda cmd, **kw: _fake_result(1, SupervisedState.FAILED, FileNotFoundError("no yt-dlp")),
        )
        with pytest.raises(YtdlpNotFoundError):
            service.probe_tracks("https://example.com/v")

    def test_a_failed_probe_is_classified_like_a_failed_download(
        self, monkeypatch: pytest.MonkeyPatch, service: MediaDownloaderService
    ) -> None:
        """Probes share _raise_for_error, so a login wall reads the same here."""
        recorder, fake_run = _scripted_probe(
            stderr="ERROR: Sign in to confirm you're not a bot",
            returncode=1,
            state=SupervisedState.FAILED,
        )
        monkeypatch.setattr(md, "run_supervised", fake_run)
        with pytest.raises(BotDetectionError):
            service.probe_tracks("https://example.com/v")

    def test_the_cancel_event_reaches_run_supervised(
        self, monkeypatch: pytest.MonkeyPatch, service: MediaDownloaderService
    ) -> None:
        recorder, fake_run = _scripted_probe(stdout=self._payload())
        monkeypatch.setattr(md, "run_supervised", fake_run)
        event = threading.Event()
        service.probe_tracks("https://example.com/v", cancel_event=event)
        assert recorder.call_args.kwargs["cancel"] is event

    def test_a_cancelled_probe_raises_operation_cancelled(
        self, monkeypatch: pytest.MonkeyPatch, service: MediaDownloaderService
    ) -> None:
        monkeypatch.setattr(md, "run_supervised", lambda cmd, **kw: _fake_result(1, SupervisedState.CANCELLED))
        with pytest.raises(OperationCancelled):
            service.probe_tracks("https://example.com/v")

    def test_the_probe_argv_is_logged_at_info(
        self, monkeypatch: pytest.MonkeyPatch, service: MediaDownloaderService, caplog: pytest.LogCaptureFixture
    ) -> None:
        caplog.set_level(logging.INFO, logger="anki_miner.services.media_downloader")
        self._probe(monkeypatch, service, self._payload())
        assert "yt-dlp track probe: argv=" in caplog.text


class TestProbePlaylist:
    @staticmethod
    def _payload(entries: list[object] | None = None, **overrides: object) -> str:
        data: dict[str, object] = {
            "title": "My List",
            "playlist_count": 3,
            "entries": (
                entries
                if entries is not None
                else [
                    {"title": "One", "url": "https://example.com/1", "duration": 61},
                    {"title": "Two", "url": "https://example.com/2", "duration": 62.5},
                    {"title": "Three", "url": "https://example.com/3", "duration": None},
                ]
            ),
        }
        data.update(overrides)
        return json.dumps(data)

    def _probe(
        self,
        monkeypatch: pytest.MonkeyPatch,
        service: MediaDownloaderService,
        stdout: str,
        **kwargs: Any,
    ) -> tuple[MagicMock, Any]:
        recorder, fake_run = _scripted_probe(stdout=stdout)
        monkeypatch.setattr(md, "run_supervised", fake_run)
        return recorder, service.probe_playlist("https://example.com/list", **kwargs)

    def test_command_shape(self, monkeypatch: pytest.MonkeyPatch, service: MediaDownloaderService) -> None:
        recorder, _ = self._probe(monkeypatch, service, self._payload(), limit=50)
        cmd = _cmd(recorder)
        assert "--flat-playlist" in cmd
        assert "--dump-single-json" in cmd
        assert "--no-playlist" not in cmd
        assert cmd[cmd.index("--playlist-items") + 1] == "1:51"
        assert cmd[-2:] == ["--", "https://example.com/list"]

    def test_entries_are_numbered_from_one(
        self, monkeypatch: pytest.MonkeyPatch, service: MediaDownloaderService
    ) -> None:
        _, pl = self._probe(monkeypatch, service, self._payload())
        assert [e.index for e in pl.entries] == [1, 2, 3]
        assert pl.entries[0] == md.DownloadPlaylistEntry(1, "One", "https://example.com/1", 61)
        assert pl.entries[1].duration_s == 62
        assert pl.entries[2].duration_s is None
        assert pl.title == "My List"
        assert pl.total_count == 3

    def test_unusable_entries_are_dropped_without_shifting_the_rest(
        self, monkeypatch: pytest.MonkeyPatch, service: MediaDownloaderService
    ) -> None:
        payload = self._payload(
            entries=[
                None,
                {"title": "Kept", "url": "https://example.com/k"},
                {"title": "No URL"},
            ]
        )
        _, pl = self._probe(monkeypatch, service, payload)
        assert [(e.index, e.url) for e in pl.entries] == [(1, "https://example.com/k")]

    def test_webpage_url_is_the_fallback_url_key(
        self, monkeypatch: pytest.MonkeyPatch, service: MediaDownloaderService
    ) -> None:
        payload = self._payload(entries=[{"title": "W", "webpage_url": "https://example.com/w"}])
        _, pl = self._probe(monkeypatch, service, payload)
        assert pl.entries[0].url == "https://example.com/w"

    def test_untitled_entry_falls_back_to_its_url(
        self, monkeypatch: pytest.MonkeyPatch, service: MediaDownloaderService
    ) -> None:
        payload = self._payload(entries=[{"url": "https://example.com/u"}])
        _, pl = self._probe(monkeypatch, service, payload)
        assert pl.entries[0].title == "https://example.com/u"

    def test_a_single_video_url_is_refused(
        self, monkeypatch: pytest.MonkeyPatch, service: MediaDownloaderService
    ) -> None:
        with pytest.raises(MediaDownloadError, match="not a playlist"):
            self._probe(monkeypatch, service, json.dumps({"title": "V"}))

    def test_a_playlist_of_only_unusable_entries_is_refused(
        self, monkeypatch: pytest.MonkeyPatch, service: MediaDownloaderService
    ) -> None:
        with pytest.raises(MediaDownloadError, match="no usable"):
            self._probe(monkeypatch, service, self._payload(entries=[None, {}]))

    def test_a_missing_playlist_count_is_none_not_zero(
        self, monkeypatch: pytest.MonkeyPatch, service: MediaDownloaderService
    ) -> None:
        """total_count drives the picker's truncation notice; 0 would claim an
        empty playlist for one whose size the extractor simply did not report."""
        payload = json.dumps({"title": "L", "entries": [{"title": "One", "url": "https://example.com/1"}]})
        _, pl = self._probe(monkeypatch, service, payload)
        assert pl.total_count is None

    def test_the_default_limit_is_the_module_cap(
        self, monkeypatch: pytest.MonkeyPatch, service: MediaDownloaderService
    ) -> None:
        recorder, _ = self._probe(monkeypatch, service, self._payload())
        cmd = _cmd(recorder)
        assert cmd[cmd.index("--playlist-items") + 1] == f"1:{md.PLAYLIST_PROBE_MAX + 1}"

    def test_the_cancel_event_reaches_run_supervised(
        self, monkeypatch: pytest.MonkeyPatch, service: MediaDownloaderService
    ) -> None:
        event = threading.Event()
        recorder, _ = self._probe(monkeypatch, service, self._payload(), cancel_event=event)
        assert recorder.call_args.kwargs["cancel"] is event

    @staticmethod
    def _n_entries(n: int) -> list[object]:
        return [{"title": f"V{i}", "url": f"https://example.com/{i}"} for i in range(n)]

    def test_start_shifts_the_window_and_the_numbering(
        self, monkeypatch: pytest.MonkeyPatch, service: MediaDownloaderService
    ) -> None:
        recorder, pl = self._probe(monkeypatch, service, self._payload(playlist_count=None), limit=500, start=501)
        cmd = _cmd(recorder)
        assert cmd[cmd.index("--playlist-items") + 1] == "501:1001"
        assert [e.index for e in pl.entries] == [501, 502, 503]
        assert pl.truncated is False

    def test_limit_plus_one_entries_means_truncated_and_only_limit_are_kept(
        self, monkeypatch: pytest.MonkeyPatch, service: MediaDownloaderService
    ) -> None:
        payload = self._payload(entries=self._n_entries(501), playlist_count=None)
        _, pl = self._probe(monkeypatch, service, payload, limit=500)
        assert pl.truncated is True
        assert len(pl.entries) == 500
        assert pl.entries[-1].index == 500

    def test_an_unusable_entry_inside_a_full_window_does_not_hide_the_rest(
        self, monkeypatch: pytest.MonkeyPatch, service: MediaDownloaderService
    ) -> None:
        """Truncation is judged on the raw window: one private video among 501
        must not read as 'exactly 500 usable, nothing more'."""
        raw = self._n_entries(501)
        raw[10] = {"title": "private", "url": None}
        _, pl = self._probe(monkeypatch, service, self._payload(entries=raw, playlist_count=None), limit=500)
        assert pl.truncated is True
        assert len(pl.entries) == 499  # the 501st raw entry is outside the window, the private one dropped
        assert [e.index for e in pl.entries[:3]] == [1, 2, 3]  # usable-contiguous numbering

    def test_a_count_past_the_window_means_truncated(
        self, monkeypatch: pytest.MonkeyPatch, service: MediaDownloaderService
    ) -> None:
        _, pl = self._probe(monkeypatch, service, self._payload(playlist_count=900), limit=3)
        assert pl.truncated is True

    def test_a_short_playlist_is_not_truncated(
        self, monkeypatch: pytest.MonkeyPatch, service: MediaDownloaderService
    ) -> None:
        payload = self._payload(entries=self._n_entries(20), playlist_count=None)
        _, pl = self._probe(monkeypatch, service, payload, limit=500)
        assert pl.truncated is False
        assert len(pl.entries) == 20

    @staticmethod
    def _channel(monkeypatch: pytest.MonkeyPatch, videos: int, shorts: int) -> list[str]:
        """Answer like yt-dlp on a channel link: one nested playlist per tab, each cut to the asked window."""
        windows: list[str] = []

        def fake_run(cmd: list[str], **_kwargs: Any) -> Any:
            window = cmd[cmd.index("--playlist-items") + 1]
            windows.append(window)
            first, last = (int(n) for n in window.split(":"))
            tabs = [
                {
                    "_type": "playlist",
                    "title": f"X - {tab}",
                    "webpage_url": f"https://yt/@x/{tab}",
                    "entries": [{"title": f"{tab} {n}", "url": f"https://yt/{tab}/{n}"} for n in range(1, count + 1)][
                        first - 1 : last
                    ],
                }
                for tab, count in (("videos", videos), ("shorts", shorts))
            ]
            proc = _fake_result()
            proc.stdout = json.dumps({"title": "X", "playlist_count": 2, "entries": tabs[first - 1 : last]})
            return proc

        monkeypatch.setattr(md, "run_supervised", fake_run)
        return windows

    def test_a_channel_link_lists_its_videos_not_its_tabs(
        self, monkeypatch: pytest.MonkeyPatch, service: MediaDownloaderService
    ) -> None:
        windows = self._channel(monkeypatch, videos=3, shorts=2)
        pl = service.probe_playlist("https://yt/@x", limit=5)
        assert [e.url for e in pl.entries] == [
            "https://yt/videos/1",
            "https://yt/videos/2",
            "https://yt/videos/3",
            "https://yt/shorts/1",
            "https://yt/shorts/2",
        ]
        assert [e.index for e in pl.entries] == [1, 2, 3, 4, 5]
        assert pl.total_count is None  # yt-dlp counted the tabs
        assert pl.truncated is False
        assert windows == ["1:6"]

    def test_the_next_page_of_a_channel_continues_every_tab(
        self, monkeypatch: pytest.MonkeyPatch, service: MediaDownloaderService
    ) -> None:
        self._channel(monkeypatch, videos=7, shorts=2)
        first = service.probe_playlist("https://yt/@x", limit=5)
        assert first.truncated is True
        assert len(first.entries) == 7
        second = service.probe_playlist("https://yt/@x", limit=5, start=6)
        assert [e.url for e in second.entries] == ["https://yt/videos/6", "https://yt/videos/7"]
        assert second.truncated is False

    def test_a_page_past_the_end_is_still_empty(
        self, monkeypatch: pytest.MonkeyPatch, service: MediaDownloaderService
    ) -> None:
        self._channel(monkeypatch, videos=3, shorts=2)
        with pytest.raises(MediaDownloadError, match="is empty"):
            service.probe_playlist("https://yt/@x", limit=5, start=6)

    def test_an_empty_playlist_says_so(self, monkeypatch: pytest.MonkeyPatch, service: MediaDownloaderService) -> None:
        with pytest.raises(MediaDownloadError, match="is empty"):
            self._probe(monkeypatch, service, self._payload(entries=[]))


# ---------------------------------------------------------------------------
# Audio-track language preference
# ---------------------------------------------------------------------------


class TestAudioLanguage:
    @pytest.mark.parametrize(
        ("selector", "expected"),
        [
            (
                "bestvideo*+bestaudio/best",
                "bestvideo*+bestaudio[language~='^ja(-|$)']/bestvideo*+bestaudio/best",
            ),
            (
                "bestvideo[height<=?1080]+bestaudio/best[height<=?1080]",
                "bestvideo[height<=?1080]+bestaudio[language~='^ja(-|$)']"
                "/bestvideo[height<=?1080]+bestaudio/best[height<=?1080]",
            ),
            ("bestaudio/best", "bestaudio[language~='^ja(-|$)']/bestaudio/best"),
        ],
    )
    def test_preferred_tier_is_prepended_and_the_original_is_the_fallback(self, selector: str, expected: str) -> None:
        assert md.apply_audio_language(selector, "ja") == expected

    def test_only_the_first_alternative_is_filtered(self) -> None:
        """The fallback must stay byte-identical to the unfiltered selector, or
        a video with no matching audio silently drops to a worse format than it
        would have got with no preference at all."""
        selector = "bestvideo*+bestaudio/best"
        assert md.apply_audio_language(selector, "ja").endswith(f"/{selector}")

    @pytest.mark.parametrize("lang", ["", "   "])
    def test_blank_language_leaves_the_selector_alone(self, lang: str) -> None:
        assert md.apply_audio_language("bestvideo*+bestaudio/best", lang) == "bestvideo*+bestaudio/best"

    def test_a_selector_without_bestaudio_is_left_alone(self) -> None:
        assert md.apply_audio_language("best", "ja") == "best"

    @pytest.mark.parametrize("lang", ["ja'] or bestaudio[x=", "ja ja", "../etc", "j" * 21, "ja,en"])
    def test_a_code_that_could_escape_the_filter_is_refused(self, lang: str) -> None:
        assert md.apply_audio_language("bestvideo*+bestaudio/best", lang) == "bestvideo*+bestaudio/best"

    def test_a_region_suffixed_code_is_accepted(self) -> None:
        assert md.apply_audio_language("bestaudio/best", "pt-BR") == (
            "bestaudio[language~='^pt-BR(-|$)']/bestaudio/best"
        )

    def test_build_cmd_uses_the_composed_selector(
        self, monkeypatch: pytest.MonkeyPatch, service: MediaDownloaderService, tmp_path: Path
    ) -> None:
        recorder, _ = _run_download(
            monkeypatch,
            service,
            tmp_path,
            _opts(format_selector="bestvideo*+bestaudio/best", audio_lang="ko"),
        )
        cmd = _cmd(recorder)
        assert cmd[cmd.index("--format") + 1] == (
            "bestvideo*+bestaudio[language~='^ko(-|$)']/bestvideo*+bestaudio/best"
        )

    def test_default_options_are_byte_identical_to_the_pre_change_command(
        self, monkeypatch: pytest.MonkeyPatch, service: MediaDownloaderService, tmp_path: Path
    ) -> None:
        recorder, _ = _run_download(monkeypatch, service, tmp_path, _opts(format_selector="bestvideo*+bestaudio/best"))
        cmd = _cmd(recorder)
        assert cmd[cmd.index("--format") + 1] == "bestvideo*+bestaudio/best"

    def test_the_option_defaults_to_empty(self) -> None:
        assert _opts().audio_lang == ""
