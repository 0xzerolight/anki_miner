"""Google Translate TTS expression-audio fetcher.

Synthetic text-to-speech fallback for word pronunciation audio, backed by the
``gtts`` (Google Translate TTS) library. Slotted into the audio chain AFTER
JPod101 (native recorded audio); this only fills gaps where no real recording
exists.

Design notes mirroring :class:`JPod101AudioFetcher` with deliberate
differences:

* **Fed the reading (kana), never the kanji.** Synthesizing from the kana
  reading guarantees correct pronunciation and sidesteps kanji homograph
  misreads (e.g. 辛い → からい vs つらい). An empty/whitespace reading therefore
  skips synthesis entirely.
* **No ``.miss`` negative-cache markers.** Unlike JPod101, synthetic TTS
  effectively always succeeds for valid input; any failure is transient
  (network / HTTP 429 rate limit) and must be retried on the next run, so no
  negative marker is ever written.
* **Never raises.** The Phase-3 pipeline loop that calls ``fetch`` has no
  try/except by design, so this fetcher owns all error handling and returns
  None for any unresolvable word.
"""

import contextlib
import io
import logging
import os
import tempfile
import time
from collections.abc import Callable
from pathlib import Path

import gtts  # type: ignore[import-untyped]
from gtts import gTTSError

from anki_miner.services.audio_fetch_common import (
    MAX_AUDIO_BYTES,
    SourceBreaker,
    got_no_answer,
    log_fetch_outcome,
    scrub_url_secrets,
)
from anki_miner.services.audio_fetch_common import (
    classify_request_exception as _classify_request_exception,
)
from anki_miner.services.audio_fetch_common import (
    first_candidate_hit as _first_candidate_hit,
)
from anki_miner.services.audio_fetch_common import (
    is_mp3 as _is_mp3,
)
from anki_miner.services.audio_fetch_common import (
    new_failure_counts as _new_failure_counts,
)
from anki_miner.utils.file_utils import safe_filename
from anki_miner.utils.text_utils import is_kana_only

logger = logging.getLogger(__name__)

# gtts owns the exact request URL; this names the endpoint an outcome line
# refers to so the log says which service answered (or did not).
GTTS_ENDPOINT = "https://translate.google.com/translate_tts"


def _synthesize_gtts_to_cache(
    cache_dir: Path,
    text: str,
    stem: str,
    delay: float,
    failure_counts: dict[str, int],
    cancelled_check: Callable[[], bool] | None,
    lang: str = "ja",
    source: str = "googletts",
    word: str = "",
    reading: str = "",
    breaker: SourceBreaker | None = None,
) -> Path | None:
    """Synthesize *text* via gTTS and atomically cache it as ``<stem>.mp3``.

    Shared synthesis leaf for the word (expression) and sentence gtts fetchers.
    Owns the whole cached-synthesis lifecycle: mkdir, cache-hit check,
    politeness sleep, gTTS call, body validation (size cap / empty / mp3
    sniff), and the atomic ``.part`` + ``os.replace`` write — callers only
    compute their stem and delegate. Never raises: any failure tallies into
    *failure_counts* (see FAILURE_KEYS) and returns None. No ``.miss`` markers
    are ever written — synthesis failures are transient (network / 429) and
    must be retried on the next run.
    """
    mp3_path = cache_dir / f"{stem}.mp3"

    try:
        cache_dir.mkdir(parents=True, exist_ok=True)

        if mp3_path.exists() and mp3_path.stat().st_size > 0:
            return mp3_path
        if breaker is not None and breaker.stopped:
            return None

        if cancelled_check is not None and cancelled_check():
            return None

        time.sleep(delay)

        if cancelled_check is not None and cancelled_check():
            return None

        # lang comes from AudioDefaults.gtts_lang. gtts.lang.tts_langs() is
        # still never called — it would make a network request.
        buffer = io.BytesIO()
        # timeout=10 bounds the synthesis HTTP request; the default None lets
        # write_to_fp block forever on a stalled connection, and cancelled_check
        # is only consulted before the call (matches the 10s cap other fetchers use).
        # lang_check=False: gTTS 2.5.4 otherwise rewrites a "deprecated" code
        # before synthesis — pt-PT silently becomes pt (the Brazilian voice). The
        # code is a profile constant, and the rewrite table is identity for every
        # other code a profile uses (tests/unit/test_gtts_regional_voice.py).
        tts = gtts.gTTS(text=text, lang=lang, timeout=10, lang_check=False)
        tts.write_to_fp(buffer)
        body = buffer.getvalue()
        if breaker is not None:
            breaker.answered()

        # Oversized body is almost certainly an error response — transient,
        # nothing written.
        if len(body) > MAX_AUDIO_BYTES:
            failure_counts["non_audio"] += 1
            log_fetch_outcome(logger, source, word or stem, reading, GTTS_ENDPOINT, bytes_=len(body), reason="oversize")
            return None

        # Empty body is a transient failure (premature close, etc.).
        if not body:
            failure_counts["connection"] += 1
            log_fetch_outcome(logger, source, word or stem, reading, GTTS_ENDPOINT, bytes_=0, reason="empty_body")
            return None

        # Reject non-audio bodies (HTML error / rate-limit pages) as
        # transient; no marker so the input is retried next run.
        if not _is_mp3(body):
            failure_counts["non_audio"] += 1
            log_fetch_outcome(logger, source, word or stem, reading, GTTS_ENDPOINT, bytes_=len(body), reason="not_mp3")
            return None

        # Write atomically: stage to a unique temp file then rename so a
        # killed process cannot leave a truncated mp3 that passes the
        # st_size > 0 cache-hit check on the next run.
        with tempfile.NamedTemporaryFile(dir=cache_dir, suffix=".part", delete=False) as tmp_fd:
            tmp_name = tmp_fd.name
            try:
                tmp_fd.write(body)
            except OSError:
                with contextlib.suppress(OSError):
                    Path(tmp_name).unlink()
                raise
        try:
            os.replace(tmp_name, mp3_path)
        except OSError:
            with contextlib.suppress(OSError):
                Path(tmp_name).unlink()
            raise
        return mp3_path

    # MemoryError is deliberately NOT part of the never-raises contract: an
    # allocation failure here must abort the run rather than let the pipeline
    # keep writing cards from a memory-starved interpreter (the same rule
    # service_factory.py applies to optional-source loading — see its module
    # docstring).
    except MemoryError:
        raise
    # Broad Exception is intentional and correct: gtts raises gTTSError and
    # assorted network/value exceptions, and the processor loops have no
    # try/except by design — the fetcher owns all error handling and must
    # never raise per the fetcher protocol contracts.
    except Exception as exc:
        if breaker is not None:
            if isinstance(exc, gTTSError) and exc.rsp is not None:
                breaker.answered()
            # gtts turns a connection failure into a gTTSError without a response.
            elif got_no_answer(exc) or (isinstance(exc, gTTSError) and exc.tts is not None):
                breaker.failed()
        # gtts wraps requests, so a network/SSL failure surfaces as a
        # requests exception _classify_request_exception recognizes; a
        # gTTSError or other synthesis fault falls to "connection".
        failure_counts[_classify_request_exception(exc)] += 1
        # The word fetcher supplies its mined form and reading; the sentence
        # fetcher has neither and passes its stem as the subject — a content
        # hash that identifies the item without dumping the reader's sentence
        # into the log.
        log_fetch_outcome(
            logger,
            source,
            word or stem,
            reading,
            GTTS_ENDPOINT,
            reason="transport",
            error=f"{type(exc).__name__}: {scrub_url_secrets(str(exc), GTTS_ENDPOINT, source)}",
        )
        return None


class GoogleTranslateAudioFetcher:
    """Synthesizes word pronunciation audio via Google Translate TTS.

    Successful syntheses are cached on disk as ``.mp3`` files. No negative
    markers are written: failures are transient and retried on the next run.
    Implements the :class:`~anki_miner.interfaces.ExpressionAudioFetcher`
    protocol structurally; ``fetch`` never raises.
    """

    def __init__(
        self,
        cache_dir: Path,
        delay: float = 0.2,
        *,
        gtts_lang: str = "ja",
        cache_stem_prefix: str = "googletts",
        speakable: Callable[[str, str], str | None] | None = None,
    ):
        """Initialize with cache directory and rate-limiting delay.

        Args:
            cache_dir: Directory for cached mp3s (caller passes
                ``~/.anki_miner/audio_cache/googletts/``).
            delay: Seconds to wait before each synthesis request.
            gtts_lang: gTTS language code (``AudioDefaults.gtts_lang``).
            cache_stem_prefix: Cache/media filename prefix
                (``AudioDefaults.cache_stem_prefix``).
            speakable: The text to synthesise for a ``(mined_form, reading)``
                pair, or None to skip it (``AudioDefaults.speakable``). ``None``
                keeps the Japanese gate: the reading, only when it is kana.
        """
        self._cache_dir = cache_dir
        # NaN must clamp to 0.0 (time.sleep(nan) raises); the >= comparison
        # is False for nan, so the else branch handles it.
        self._delay = delay if delay >= 0.0 else 0.0
        self._gtts_lang = gtts_lang
        # Stems double as Anki media filenames: without the language namespace a
        # zh and a ja card for one shared hanzi reuse each other's audio.
        self._cache_stem_prefix = cache_stem_prefix
        self._speakable = speakable
        # Per-run failure-cause tally (see FAILURE_KEYS). Synthetic TTS keeps no
        # negative markers, so every non-hit is a transient failure; bumped only
        # in the branches below. Read via stats().
        self._failure_counts = _new_failure_counts()
        self.breaker = SourceBreaker("Google Translate")

    def _speakable_text(self, mined_form: str, reading: str) -> str | None:
        """The text to synthesise for this pair, or None when the pair is skipped."""
        if not mined_form.strip():
            return None
        if self._speakable is None:
            return reading if is_kana_only(reading.strip()) else None
        text = self._speakable(mined_form, reading)
        return text if text and text.strip() else None

    def fetch(
        self,
        mined_form: str,
        reading: str,
        cancelled_check: Callable[[], bool] | None = None,
    ) -> Path | None:
        """Synthesize pronunciation audio for a word.

        Args:
            mined_form: Word as mined onto the card (kanji/surface form). Keys
                the cache filename; sent to the synthesizer only when the
                profile's ``speakable`` returns it (zh characters).
            reading: Kana reading of the word. This is what is fed to gTTS so
                the pronunciation is correct and homograph-safe, or what the
                profile's ``speakable`` returns for the pair. Without one, a
                reading that is empty, whitespace-only, or not pure kana (the
                tokenizer's OOV fallback is the kanji surface) skips synthesis
                entirely — feeding kanji to gTTS would make Google guess the
                reading, trading correct-by-luck audio on non-homographs for
                wrong audio on homographs, which this fetcher's design forbids.
            cancelled_check: Optional zero-argument callable that returns True
                when the caller has requested cancellation. Consulted after the
                input guards, again immediately before ``time.sleep``, and once
                more before synthesis. Returns None immediately when it fires —
                no cache writes.

        Returns:
            Path to a cached mp3, or None if unavailable. Never raises.
        """
        text = self._speakable_text(mined_form, reading)
        if text is None:
            return None

        if cancelled_check is not None and cancelled_check():
            return None

        # Synthesize from the speakable text (for ja the kana reading,
        # homograph-safe); mined_form only keys the cache filename. The shared
        # leaf owns cache-hit, sleep, synthesis, validation, and the atomic write.
        return _synthesize_gtts_to_cache(
            self._cache_dir,
            text=text,
            stem=safe_filename(f"{self._cache_stem_prefix}_{mined_form}_{reading}"),
            delay=self._delay,
            failure_counts=self._failure_counts,
            cancelled_check=cancelled_check,
            lang=self._gtts_lang,
            word=mined_form,
            reading=reading,
            breaker=self.breaker,
        )

    def fetch_candidates(
        self,
        candidates: list[tuple[str, str]],
        cancelled_check: Callable[[], bool] | None = None,
    ) -> Path | None:
        """Try each candidate form, returning the first synthesized hit."""
        return _first_candidate_hit(self, candidates, cancelled_check)

    def has_cached(self, mined_form: str, reading: str) -> bool | None:
        """Answer from disk alone whether :meth:`fetch` would produce audio.

        Zero network, never raises. ``True`` for a non-empty cached mp3;
        ``False`` only where the input guards refuse synthesis outright (a
        pair with nothing speakable, such as a Japanese non-kana reading, is
        never synthesized); otherwise ``None``. There is
        deliberately no definitive-miss answer: this fetcher writes no
        ``.miss`` markers because synthesis failures are transient, so an
        uncached word is "unknown", never "no".

        Duck-typed like :meth:`stats` and :meth:`close` — see the chain's
        ``has_cached_candidates``.
        """
        if self._speakable_text(mined_form, reading) is None:
            return False
        stem = safe_filename(f"{self._cache_stem_prefix}_{mined_form}_{reading}")
        try:
            mp3_path = self._cache_dir / f"{stem}.mp3"
            if mp3_path.exists() and mp3_path.stat().st_size > 0:
                return True
        except OSError:
            return None
        return None

    def stats(self) -> dict[str, int]:
        """Return a copy of this run's failure-cause counts (see FAILURE_KEYS).

        Duck-typed like ``close()``; the chain aggregates it to diagnose the
        dominant audio-failure cause in the pipeline summary.
        """
        return dict(self._failure_counts)

    def close(self) -> None:
        """No-op: gtts opens a per-call connection, no persistent handle to release.

        Present so the chain's duck-typed ``close()`` fan-out (between
        sequential mining runs) treats this fetcher uniformly.
        """
        # Nothing to close — gtts manages its own per-synthesis HTTP request.
        pass
