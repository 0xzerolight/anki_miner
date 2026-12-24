"""YouTube fetcher exceptions."""

from .base import AnkiMinerException


class YouTubeFetchError(AnkiMinerException):
    """Base class for YouTube fetch failures."""

    pass


class FfmpegNotFoundError(AnkiMinerException):
    """Raised when ffmpeg cannot be located during preflight."""

    pass


class BotDetectionError(YouTubeFetchError):
    """Raised when yt-dlp hits the 'sign in to confirm' anti-bot flow."""

    pass


class CookieDatabaseLockedError(YouTubeFetchError):
    """Raised when yt-dlp cannot read a cookies-from-browser database.

    Covers all three ways that source fails, which
    ``ytdlp_invocation._COOKIE_MARKERS`` tells apart and ``cookie_failure_message``
    gives distinct remedies for: the database is held open by the running browser
    (the literal locked case), its contents cannot be decrypted, or no database
    exists for the configured browser at all. One exception type serves all three
    because every caller treats them identically — each is deterministic, so each
    sits in the queue worker's ``_DETERMINISTIC_FETCH_ERRORS`` and none is worth a
    retry. The remedy the user needs lives in the message, not the type.

    ``tag`` is the classification (``cookie_locked``, ``cookie_decrypt`` or
    ``cookie_missing``; "" when unknown): ``--api fetch`` counts only a locked
    database as one running again later can get past.
    """

    def __init__(self, message: str, *, tag: str = "") -> None:
        super().__init__(message)
        self.tag = tag


class RateLimitedError(YouTubeFetchError):
    """Raised when the site answers that it is limiting this computer's requests.

    The block lasts up to an hour, so the queue worker does not repeat the
    download by itself; ``--api fetch`` reports it transient.
    """

    pass


class DiskFullError(YouTubeFetchError):
    """Raised when the disk filled up during a download.

    Deterministic: a retry downloads the same video into the same full disk.
    """

    pass


class VideoTooLongError(YouTubeFetchError):
    """Raised when a video's duration exceeds the configured maximum."""

    pass


class YouTubeTimeoutError(YouTubeFetchError):
    """Raised when a yt-dlp probe or download ran past its time limit.

    Typed so ``--api fetch`` reports it transient, a slow network can pass a
    second time, without matching message text.
    """

    pass


class DownloadTimeoutError(YouTubeTimeoutError):
    """Raised when a download ran past its three hours.

    In the queue worker's no-retry set: every attempt starts from nothing, so a
    repeat would spend the same three hours again.
    """

    pass


class YtdlpNotFoundError(YouTubeFetchError):
    """Raised when the yt-dlp executable cannot be located/executed.

    A specific subclass so callers can catch the "binary missing" case and
    steer the user to Settings → YouTube → Download yt-dlp.
    """

    pass


class NoJapaneseSubtitlesError(YouTubeFetchError):
    """Raised when yt-dlp exited 0 but wrote no subtitle file for the mining language.

    yt-dlp reports "There are no subtitles for the requested languages" as an
    *info* line and exits 0, and it writes subtitles before the video, so the whole
    video downloads after yt-dlp already knew there was nothing to write.

    This is a deterministic failure: retrying downloads the same video a second time
    and fails identically. ``YouTubeQueueWorker`` catches this subclass ahead of its
    generic ``YouTubeFetchError`` retry so the second download never happens.

    Deliberately a *subclass* of :class:`YouTubeFetchError`, unlike
    :class:`FfmpegNotFoundError` which opts out of the retry by not inheriting from
    it: ``YouTubeFetchError`` is the documented catch-all for ``fetch_video`` and
    ``process_youtube_url``, so a sibling would leak past every caller that relies on
    it. Except clauses are matched in order, which is what makes the narrower catch
    work.
    """

    pass


#: Forward-looking name for the same class. An alias, not a subclass, so every
#: existing ``except`` clause, ``issubclass`` check and ordered queue-worker
#: catch is unaffected — and ``type(exc).__name__`` keeps the spelling
#: tests/unit/test_youtube_queue_worker.py:202 asserts on the worker message.
NoSourceSubtitlesError = NoJapaneseSubtitlesError


class TranscriptionFailedError(YouTubeFetchError):
    """Raised when local transcription could not produce a subtitle for a download.

    Audio extraction or the ASR pass itself failed on this file. Deterministic:
    a retry pays for the whole download again and fails on the same media, so it
    joins the queue worker's non-retryable set alongside
    :class:`NoJapaneseSubtitlesError`.
    """

    pass


class TranscriptionProducedNothingError(YouTubeFetchError):
    """Raised when local transcription ran but recognised no speech.

    A music video or a silent clip reaches this. Deterministic for the same
    reason as :class:`TranscriptionFailedError`.

    Deliberately NOT :data:`NoSourceSubtitlesError`: that name is an alias of
    :class:`NoJapaneseSubtitlesError`, whose message and ``type().__name__`` are
    about yt-dlp writing no caption file, which is not what happened here.
    """

    pass


class DubAudioUnavailableError(YouTubeFetchError):
    """Raised on the ``auto_dub`` route when no format matches the pinned JA-audio selector.

    Deterministic — a retry re-downloads the video and fails identically, since the
    dub track (or, if the selector's video side is at fault, the video itself) is
    simply gone from what yt-dlp reports, not a transient server hiccup.

    Deliberately a *subclass* of :class:`YouTubeFetchError` for the same reason as
    :class:`NoJapaneseSubtitlesError`: it must still satisfy every caller's
    catch-all while opting out of the queue worker's retry ahead of it.
    """

    pass
