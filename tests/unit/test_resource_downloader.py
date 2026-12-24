"""Tests for the streaming resource downloader."""

from unittest.mock import MagicMock, patch

import pytest
import requests
from urllib3.exceptions import ReadTimeoutError

from anki_miner.exceptions import DownloadFailed, SetupError
from anki_miner.services import resource_downloader
from anki_miner.services.resource_downloader import download_to_temp

URL = "https://example.com/resource.zip"


def _response(
    *,
    content: bytes = b"payload-data",
    status_code: int = 200,
    headers: dict | None = None,
    chunks: list[bytes] | None = None,
) -> MagicMock:
    resp = MagicMock()
    resp.status_code = status_code
    resp.headers = headers if headers is not None else {"Content-Length": str(len(content))}
    body_chunks = chunks if chunks is not None else [content]
    resp.iter_content.side_effect = lambda chunk_size=8192: iter(body_chunks)
    if status_code >= 400:
        resp.raise_for_status.side_effect = requests.HTTPError(f"{status_code}")
    else:
        resp.raise_for_status.return_value = None
    return resp


def _part_files(d):
    return list(d.glob("*.part"))


class TestDownloadToTemp:
    def test_success_writes_part_temp_and_returns_it(self, tmp_path):
        with patch("requests.Session.get", return_value=_response(content=b"abc123")) as get:
            result = download_to_temp(URL, dest_dir=tmp_path)

        assert get.call_args.kwargs["timeout"] == (10, 60)
        assert result.parent == tmp_path
        assert result.suffix == ".part"
        assert result.exists()
        assert result.read_bytes() == b"abc123"

    def test_creates_dest_dir_if_missing(self, tmp_path):
        dest = tmp_path / "nested" / "downloads"
        with patch("requests.Session.get", return_value=_response()):
            result = download_to_temp(URL, dest_dir=dest)
        assert dest.is_dir()
        assert result.parent == dest

    def test_does_not_create_final_destination(self, tmp_path):
        # Only a .part file should appear — no non-.part artifact.
        with patch("requests.Session.get", return_value=_response(content=b"xyz")):
            download_to_temp(URL, dest_dir=tmp_path)
        all_files = list(tmp_path.iterdir())
        assert len(all_files) == 1
        assert all_files[0].suffix == ".part"

    def test_progress_callback_invoked(self, tmp_path):
        calls: list[tuple[int, int, str]] = []
        chunks = [b"aaaa", b"bbbb", b"cccc"]
        headers = {"Content-Length": "12"}
        with patch(
            "requests.Session.get",
            return_value=_response(chunks=chunks, headers=headers),
        ):
            download_to_temp(URL, dest_dir=tmp_path, progress=lambda d, t, m: calls.append((d, t, m)))

        assert calls  # invoked at least once
        # Last call reports the full downloaded size and the total from header.
        assert calls[-1][0] == 12
        assert calls[-1][1] == 12

    def test_progress_total_zero_when_no_content_length(self, tmp_path):
        calls: list[tuple[int, int, str]] = []
        with patch(
            "requests.Session.get",
            return_value=_response(content=b"data", headers={}),
        ):
            download_to_temp(URL, dest_dir=tmp_path, progress=lambda d, t, m: calls.append((d, t, m)))
        assert all(t == 0 for _, t, _ in calls)

    def test_cancellation_before_request_raises_no_files(self, tmp_path):
        get = MagicMock()
        with (
            patch("requests.Session.get", get),
            pytest.raises(SetupError, match="cancelled"),
        ):
            download_to_temp(URL, dest_dir=tmp_path, cancelled_check=lambda: True)
        get.assert_not_called()
        assert _part_files(tmp_path) == []

    def test_cancellation_mid_stream_cleans_up_and_raises(self, tmp_path):
        chunks = [b"aaaa", b"bbbb", b"cccc"]
        progress_calls: list[tuple[int, int, str]] = []
        # Allow the pre-request check and first chunk write, then cancel.
        state = {"calls": 0}

        def cancel():
            state["calls"] += 1
            return state["calls"] >= 3

        with (
            patch("requests.Session.get", return_value=_response(chunks=chunks)),
            pytest.raises(SetupError, match="cancelled"),
        ):
            download_to_temp(
                URL,
                dest_dir=tmp_path,
                cancelled_check=cancel,
                progress=lambda d, t, m: progress_calls.append((d, t, m)),
            )

        assert [downloaded for downloaded, _total, _message in progress_calls] == [0, 4, 4]
        assert progress_calls[-1][2] == "Download cancelled"
        assert _part_files(tmp_path) == []

    def test_read_timeout_override_only_changes_read_component(self, tmp_path):
        with patch("requests.Session.get", return_value=_response(content=b"abc123")) as get:
            result = download_to_temp(URL, dest_dir=tmp_path, read_timeout_seconds=1.0)

        assert result.read_bytes() == b"abc123"
        assert get.call_args.kwargs["timeout"] == (10, 1.0)

    def test_stream_read_timeout_after_cancel_request_is_classified_as_cancelled(self, tmp_path):
        cancel_checks = iter((False, True))
        response = _response(content=b"unused")
        response.iter_content.side_effect = requests.ReadTimeout("read stalled")

        with (
            patch("requests.Session.get", return_value=response),
            pytest.raises(SetupError, match="Download cancelled"),
        ):
            download_to_temp(
                URL,
                dest_dir=tmp_path,
                cancelled_check=lambda: next(cancel_checks),
                read_timeout_seconds=1.0,
            )

        assert _part_files(tmp_path) == []
        response.close.assert_called_once()

    def test_http_error_raises_setup_error_no_temp(self, tmp_path):
        with (
            patch("requests.Session.get", return_value=_response(status_code=404)),
            pytest.raises(SetupError),
        ):
            download_to_temp(URL, dest_dir=tmp_path)
        assert _part_files(tmp_path) == []

    def test_network_failure_raises_setup_error_no_temp(self, tmp_path):
        with (
            patch("requests.Session.get", side_effect=requests.ConnectionError("boom")),
            pytest.raises(SetupError),
        ):
            download_to_temp(URL, dest_dir=tmp_path)
        assert _part_files(tmp_path) == []

    def test_size_cap_exceeded_raises_and_cleans_up(self, tmp_path):
        # Patch the cap small so we don't allocate hundreds of MB in the test.
        chunks = [b"x" * 100, b"x" * 100]
        with (
            patch.object(resource_downloader, "MAX_DOWNLOAD_BYTES", 150),
            patch("requests.Session.get", return_value=_response(chunks=chunks)),
            pytest.raises(SetupError, match="size cap"),
        ):
            download_to_temp(URL, dest_dir=tmp_path)
        assert _part_files(tmp_path) == []

    def test_size_cap_param_overrides_default(self, tmp_path):
        # A response larger than a small passed max_bytes raises the size-cap
        # error, even though it is well under MAX_DOWNLOAD_BYTES.
        chunks = [b"x" * 100, b"x" * 100]
        with (
            patch("requests.Session.get", return_value=_response(chunks=chunks)),
            pytest.raises(SetupError, match="size cap"),
        ):
            download_to_temp(URL, dest_dir=tmp_path, max_bytes=150)
        assert _part_files(tmp_path) == []

    def test_size_cap_param_default_is_max_download_bytes(self, tmp_path):
        # With the default max_bytes, the cap is MAX_DOWNLOAD_BYTES: patching it
        # small triggers the cap without passing max_bytes explicitly.
        chunks = [b"x" * 100, b"x" * 100]
        with (
            patch.object(resource_downloader, "MAX_DOWNLOAD_BYTES", 150),
            patch("requests.Session.get", return_value=_response(chunks=chunks)),
            pytest.raises(SetupError, match="size cap"),
        ):
            download_to_temp(URL, dest_dir=tmp_path)
        assert _part_files(tmp_path) == []

    def test_larger_max_bytes_allows_download(self, tmp_path):
        # A response that would exceed a small cap is allowed when a larger
        # max_bytes is passed.
        chunks = [b"x" * 100, b"x" * 100]
        resp = _response(chunks=chunks, headers={"Content-Length": "200"})
        with patch("requests.Session.get", return_value=resp):
            result = download_to_temp(URL, dest_dir=tmp_path, max_bytes=10_000)
        assert result.exists()
        assert result.read_bytes() == b"x" * 200

    def test_content_length_mismatch_raises_and_cleans_up(self, tmp_path):
        # Server advertises 100 bytes but the body is short (5). Even if requests
        # didn't raise, the explicit byte-count check must reject the partial.
        resp = _response(content=b"short", headers={"Content-Length": "100"})
        with (
            patch("requests.Session.get", return_value=resp),
            pytest.raises(SetupError, match="truncated"),
        ):
            download_to_temp(URL, dest_dir=tmp_path)
        assert _part_files(tmp_path) == []

    def test_browser_user_agent_set_on_session(self):
        ua = resource_downloader._new_session().headers["User-Agent"]
        assert not ua.lower().startswith("python-requests")


class TestRetry:
    """Retry-with-backoff on transient failures (Issue #100 flaky-network JMdict)."""

    def _no_sleep(self):
        return patch.object(resource_downloader.time, "sleep")

    def test_retries_connection_error_then_succeeds(self, tmp_path):
        with (
            self._no_sleep() as sleep,
            patch(
                "requests.Session.get",
                side_effect=[requests.ConnectionError("reset"), _response(content=b"ok")],
            ),
        ):
            result = download_to_temp(URL, dest_dir=tmp_path)
        assert result.read_bytes() == b"ok"
        assert sleep.called

    def test_retries_timeout_and_chunked_encoding(self, tmp_path):
        with (
            self._no_sleep(),
            patch(
                "requests.Session.get",
                side_effect=[
                    requests.Timeout("slow"),
                    requests.exceptions.ChunkedEncodingError("dropped mid-stream"),
                    _response(content=b"ok"),
                ],
            ),
        ):
            result = download_to_temp(URL, dest_dir=tmp_path)
        assert result.read_bytes() == b"ok"

    def test_a_server_slower_than_the_short_read_timeout_still_downloads(self, tmp_path):
        # The caller's 1 s read timeout keeps Cancel quick; it is also the time
        # the server gets for its headers, so every attempt was lost to it.
        def get(_url, *, timeout, **_kwargs):
            if timeout[1] < 10:
                raise requests.ReadTimeout("no headers yet")
            return _response(content=b"ok")

        with self._no_sleep() as sleep, patch("requests.Session.get", side_effect=get):
            result = download_to_temp(URL, dest_dir=tmp_path, read_timeout_seconds=1.0)
        assert result.read_bytes() == b"ok"
        assert not sleep.called

    def test_short_pauses_in_the_body_do_not_use_up_the_attempts(self, tmp_path):
        paused = []
        for _ in range(3):
            resp = _response()
            # requests turns a read timeout inside the body into this ConnectionError.
            resp.iter_content.side_effect = requests.ConnectionError(ReadTimeoutError(MagicMock(), URL, "timed out"))
            paused.append(resp)
        with self._no_sleep(), patch("requests.Session.get", side_effect=[*paused, _response(content=b"ok")]):
            result = download_to_temp(URL, dest_dir=tmp_path, read_timeout_seconds=1.0)
        assert result.read_bytes() == b"ok"

    def test_a_server_that_never_answers_still_fails(self, tmp_path):
        with (
            self._no_sleep(),
            patch("requests.Session.get", side_effect=requests.ReadTimeout("silent")) as get,
            pytest.raises(SetupError, match="The server did not answer"),
        ):
            download_to_temp(URL, dest_dir=tmp_path, read_timeout_seconds=1.0)
        read_timeouts = [call.kwargs["timeout"][1] for call in get.call_args_list]
        assert read_timeouts == [1.0, 2.0, 4.0, 8.0, 16.0, 32.0, 60, 60, 60]

    def test_retries_http_5xx_then_succeeds(self, tmp_path):
        err = requests.HTTPError("503")
        err.response = MagicMock(status_code=503)
        bad = _response()
        bad.raise_for_status.side_effect = err
        with (
            self._no_sleep(),
            patch("requests.Session.get", side_effect=[bad, _response(content=b"ok")]),
        ):
            result = download_to_temp(URL, dest_dir=tmp_path)
        assert result.read_bytes() == b"ok"

    def test_no_retry_on_http_404(self, tmp_path):
        # HTTPError is an OSError subclass — a naive OSError-based retry
        # predicate would retry permanent 4xx. It must fail on attempt 1.
        err = requests.HTTPError("404")
        err.response = MagicMock(status_code=404)
        bad = _response()
        bad.raise_for_status.side_effect = err
        with (
            self._no_sleep() as sleep,
            patch("requests.Session.get", side_effect=[bad]) as get,
            pytest.raises(SetupError, match=r"^The file is no longer there \(404\)\.$"),
        ):
            download_to_temp(URL, dest_dir=tmp_path)
        assert get.call_count == 1
        assert not sleep.called

    def test_no_retry_on_http_error_without_response(self, tmp_path):
        bad = _response()
        bad.raise_for_status.side_effect = requests.HTTPError("weird")
        with (
            self._no_sleep(),
            patch("requests.Session.get", side_effect=[bad]) as get,
            pytest.raises(SetupError),
        ):
            download_to_temp(URL, dest_dir=tmp_path)
        assert get.call_count == 1

    def test_gives_up_after_max_attempts(self, tmp_path):
        with (
            self._no_sleep(),
            patch("requests.Session.get", side_effect=requests.ConnectionError("down")) as get,
            pytest.raises(SetupError, match="^The server did not answer.$"),
        ):
            download_to_temp(URL, dest_dir=tmp_path)
        assert get.call_count == resource_downloader._MAX_ATTEMPTS
        assert _part_files(tmp_path) == []

    def test_cancel_during_backoff_aborts(self, tmp_path):
        cancels = iter([False, False, True])  # pre-attempt-1, in-download, in-backoff
        with (
            patch("requests.Session.get", side_effect=requests.ConnectionError("reset")),
            pytest.raises(SetupError, match="cancelled"),
        ):
            download_to_temp(URL, dest_dir=tmp_path, cancelled_check=lambda: next(cancels, True))

    def test_cancel_is_never_retried(self, tmp_path):
        cancels = iter([False, True])  # pre-attempt check passes, chunk check cancels
        with (
            self._no_sleep() as sleep,
            patch("requests.Session.get", return_value=_response(content=b"data")),
            pytest.raises(SetupError, match="cancelled"),
        ):
            download_to_temp(URL, dest_dir=tmp_path, cancelled_check=lambda: next(cancels, True))
        assert not sleep.called

    def test_retry_reports_progress(self, tmp_path):
        seen: list[str] = []
        with (
            self._no_sleep(),
            patch(
                "requests.Session.get",
                side_effect=[requests.ConnectionError("reset"), _response(content=b"ok")],
            ),
        ):
            download_to_temp(URL, dest_dir=tmp_path, progress=lambda cur, total, msg: seen.append(msg))
        assert any("Retrying download (attempt 2/3)" in m for m in seen)


class TestProgressGate:
    """The coalescer that keeps a 600 MB transfer from flooding the GUI thread."""

    def _gate(self, sink, *, interval=1.0):
        clock = {"t": 0.0}
        gate = resource_downloader._ProgressGate(
            sink,
            min_interval_s=interval,
            clock=lambda: clock["t"],
        )
        return gate, clock

    def test_drops_updates_inside_the_window_and_emits_after_it(self):
        seen: list[int] = []
        gate, clock = self._gate(lambda d, _t, _m: seen.append(d))

        gate.emit(0, 100, "start", force=True)
        clock["t"] = 0.4
        gate.emit(10, 100, "run")
        clock["t"] = 0.9
        gate.emit(20, 100, "run")
        clock["t"] = 1.1
        gate.emit(30, 100, "run")

        assert seen == [0, 30]

    def test_forced_landmark_always_emits_and_restarts_the_window(self):
        seen: list[int] = []
        gate, clock = self._gate(lambda d, _t, _m: seen.append(d))

        gate.emit(0, 100, "start", force=True)
        clock["t"] = 0.1
        gate.emit(10, 100, "landmark", force=True)
        clock["t"] = 0.2
        gate.emit(20, 100, "run")
        clock["t"] = 1.2
        gate.emit(30, 100, "run")

        assert seen == [0, 10, 30]

    def test_no_callback_is_a_silent_no_op(self):
        gate, _clock = self._gate(None)
        gate.emit(1, 2, "x", force=True)  # must not raise


class TestProgressCoalescing:
    """Chunk-level throttling: at most one UI update per window, landmarks always."""

    def test_high_rate_transfer_emits_only_landmarks(self, tmp_path, monkeypatch):
        # A window far longer than the test can take: every non-landmark emit
        # is throttled away, so what survives is exactly the landmark set.
        monkeypatch.setattr(resource_downloader, "PROGRESS_MIN_INTERVAL_S", 3600.0)
        chunks = [b"x" * 8 for _ in range(50)]
        calls: list[tuple[int, int, str]] = []

        with patch(
            "requests.Session.get",
            return_value=_response(chunks=chunks, headers={"Content-Length": "400"}),
        ):
            download_to_temp(URL, dest_dir=tmp_path, progress=lambda d, t, m: calls.append((d, t, m)))

        # Phase start, first byte, final byte — and nothing in between.
        assert [downloaded for downloaded, _total, _message in calls] == [0, 8, 400]
        assert {message for _d, _t, message in calls} == {"Downloading"}

    def test_cancellation_is_checked_on_every_raw_chunk_while_throttled(self, tmp_path, monkeypatch):
        monkeypatch.setattr(resource_downloader, "PROGRESS_MIN_INTERVAL_S", 3600.0)
        chunks = [b"x" * 8 for _ in range(50)]
        checks = {"n": 0}
        calls: list[tuple[int, int, str]] = []

        def cancelled() -> bool:
            checks["n"] += 1
            return False

        with patch(
            "requests.Session.get",
            return_value=_response(chunks=chunks, headers={"Content-Length": "400"}),
        ):
            download_to_temp(
                URL,
                dest_dir=tmp_path,
                cancelled_check=cancelled,
                progress=lambda d, t, m: calls.append((d, t, m)),
            )

        # One pre-request check plus one per raw chunk, regardless of throttling.
        assert checks["n"] == len(chunks) + 1
        assert len(calls) == 3

    def test_progress_message_never_carries_the_url(self, tmp_path):
        calls: list[str] = []
        with patch("requests.Session.get", return_value=_response(content=b"abc")):
            download_to_temp(URL, dest_dir=tmp_path, progress=lambda _d, _t, m: calls.append(m))
        assert calls
        assert all(URL not in message for message in calls)

    def test_failure_emits_a_forced_terminal_update(self, tmp_path):
        calls: list[tuple[int, int, str]] = []
        response = _response(content=b"unused")
        response.iter_content.side_effect = requests.ConnectionError("dropped")

        with (
            patch("requests.Session.get", return_value=response),
            patch.object(resource_downloader.time, "sleep"),
            pytest.raises(SetupError),
        ):
            download_to_temp(URL, dest_dir=tmp_path, progress=lambda d, t, m: calls.append((d, t, m)))

        assert calls[-1][2] == "Download failed"

    def test_size_cap_abort_emits_a_forced_terminal_update(self, tmp_path):
        calls: list[tuple[int, int, str]] = []
        chunks = [b"x" * 100, b"x" * 100]

        with (
            patch("requests.Session.get", return_value=_response(chunks=chunks)),
            pytest.raises(SetupError, match="size cap"),
        ):
            download_to_temp(
                URL,
                dest_dir=tmp_path,
                max_bytes=150,
                progress=lambda d, t, m: calls.append((d, t, m)),
            )

        assert calls[-1][2] == "Download failed"


def _http_error(status: int) -> requests.HTTPError:
    return requests.HTTPError(f"{status} for url: {URL}", response=MagicMock(status_code=status))


@pytest.mark.parametrize(
    ("exc", "message"),
    [
        (_http_error(403), "The server refused the download (403)."),
        (_http_error(404), "The file is no longer there (404)."),
        (_http_error(503), "The server had an error (503)."),
        (
            requests.ConnectionError(
                "HTTPSConnectionPool(host='github.com', port=443): Max retries exceeded with url: /x (Caused by "
                "NameResolutionError(\"Failed to resolve 'github.com' ([Errno -3] Temporary failure in name "
                'resolution)"))'
            ),
            "No internet connection.",
        ),
        (requests.ConnectionError("Connection refused"), "The server did not answer."),
        (requests.ReadTimeout("read timed out"), "The server did not answer."),
        (requests.exceptions.SSLError("certificate verify failed"), "The server could not be reached securely."),
        (requests.exceptions.ChunkedEncodingError("broken"), "The connection dropped during the download."),
        (requests.exceptions.InvalidURL("bad"), "The download failed."),
        (PermissionError(13, "Permission denied"), "The file could not be saved: Permission denied."),
    ],
)
def test_a_failed_download_gives_its_reason_in_plain_words(tmp_path, monkeypatch, exc, message):
    monkeypatch.setattr(resource_downloader, "_sleep_with_cancel", lambda *_a: None)
    monkeypatch.setattr(resource_downloader, "_download_once", MagicMock(side_effect=exc))
    with pytest.raises(DownloadFailed) as caught:
        download_to_temp(URL, dest_dir=tmp_path)
    assert str(caught.value) == message
    assert caught.value.__cause__ is exc


@pytest.mark.parametrize("resumable", [False, True])
def test_a_full_disk_names_the_folder_being_written(tmp_path, resumable):
    dest, resume_root = tmp_path / "dest", tmp_path / "resume"
    response = _response(content=b"data", headers={"Content-Length": "4", "ETag": '"v1"'})
    full = OSError(28, "No space left on device")
    options = {"resume_key": "x", "resume_root": resume_root} if resumable else {}
    response.iter_content.side_effect = full
    with patch("requests.Session.get", return_value=response), pytest.raises(DownloadFailed) as caught:
        download_to_temp(URL, dest_dir=dest, **options)
    folder = resume_root if resumable else dest
    assert str(caught.value) == f"The disk that holds {folder} is full. Free some space, then try again."
