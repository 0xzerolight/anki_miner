"""Custom URL / custom-JSON expression-audio fetcher.

The local-audio-yomichan integration contract: a user points anki_miner at a
URL template containing ``{term}`` / ``{reading}`` / ``{language}`` placeholders.

* ``custom``      — the templated URL returns the audio bytes directly.
* ``custom_json`` — the templated URL returns an ``audioSourceList`` JSON
  document (``{"type": "audioSourceList", "audioSources": [{"url": ...}, ...]}``);
  each listed URL is tried in order, first successful download wins.

Design mirrors :class:`JPod101AudioFetcher` (shared Session/UA/size-cap plumbing
via ``download_audio_to_cache``) with two deliberate differences: NO ``.miss``
negative markers (a custom server's contents change, so a miss now may be a hit
later), and the cache directory is per-source (``audio_cache/custom_<slug>/``).
Never raises — the Phase-3 pipeline loop has no try/except by design.
"""

import contextlib
import hashlib
import logging
import re
import time
from collections.abc import Callable
from pathlib import Path
from urllib.parse import urljoin

import requests

from anki_miner.services.audio_fetch_common import (
    SourceBreaker,
    download_audio_to_cache,
    got_no_answer,
    log_fetch_outcome,
    scrub_url_secrets,
)
from anki_miner.services.audio_fetch_common import (
    classify_request_exception as _classify_request_exception,
)
from anki_miner.services.audio_fetch_common import (
    find_cached_by_stem as _find_cached_by_stem,
)
from anki_miner.services.audio_fetch_common import (
    first_candidate_hit as _first_candidate_hit,
)
from anki_miner.services.audio_fetch_common import (
    new_browser_session as _new_browser_session,
)
from anki_miner.services.audio_fetch_common import (
    new_failure_counts as _new_failure_counts,
)
from anki_miner.utils.file_utils import safe_filename
from anki_miner.utils.text_utils import is_kana_only
from anki_miner.utils.url_redaction import split_loggable_url

logger = logging.getLogger(__name__)

# Matches a ``{placeholder}`` token. Ported (with _substitute_custom_url below)
# from Yomitan ext/js/media/audio-downloader.js AudioDownloader._getCustomUrl,
# upstream commit e2ed450c2f11a591922822e77f008e70a87daf0c.
_PLACEHOLDER_RE = re.compile(r"\{([^}]*)\}")


def _substitute_custom_url(template: str, term: str, reading: str, language: str) -> str:
    """Substitute ``{term}``/``{reading}``/``{language}`` in *template*.

    Ported from Yomitan ``AudioDownloader._getCustomUrl`` (commit e2ed450). An
    unknown ``{name}`` placeholder is left intact, exactly as upstream does.
    """
    data = {"term": term, "reading": reading, "language": language}

    def _replace(match: "re.Match[str]") -> str:
        key = match.group(1)
        return data[key] if key in data else match.group(0)

    return _PLACEHOLDER_RE.sub(_replace, template)


def custom_audio_slug(url_template: str) -> str:
    """Return a short, stable, filesystem-safe slug for a custom-source URL.

    Keys the per-source cache directory (``custom_<slug>``) and the cached Anki
    media filename so two custom sources never collide. A hash (not the raw URL)
    keeps the name short and free of URL metacharacters.
    """
    return hashlib.sha1(url_template.encode("utf-8")).hexdigest()[:10]


class CustomAudioFetcher:
    """Fetches word pronunciation audio from a user-configured URL template.

    Conforms to the :class:`~anki_miner.interfaces.ExpressionAudioFetcher`
    Protocol structurally (never raises; returns Path or None).
    """

    def __init__(
        self,
        url_template: str,
        kind: str,
        cache_dir: Path,
        file_prefix: str,
        delay: float = 0.2,
        language: str = "ja",
        speakable: Callable[[str, str], str | None] | None = None,
    ) -> None:
        """Initialize the fetcher.

        Args:
            url_template: The user's URL with ``{term}``/``{reading}``/
                ``{language}`` placeholders.
            kind: ``"custom"`` (direct audio) or ``"custom_json"`` (audioSourceList).
            cache_dir: Per-source cache directory (``audio_cache/custom_<slug>/``).
            file_prefix: Prefix for the cached Anki media filename; must be
                globally unique across sources (the factory uses
                ``custom_<slug>``).
            delay: Seconds to wait before the first network request per word.
            language: Value substituted for ``{language}``
                (``AudioDefaults.custom_fetcher_language``).
            speakable: ``AudioDefaults.speakable``, used here as the gate only:
                a pair it returns nothing for is skipped. The URL still carries
                ``{term}``/``{reading}``. ``None`` keeps the Japanese kana gate.
        """
        self._url_template = url_template
        self._kind = kind
        self._cache_dir = cache_dir
        self._file_prefix = file_prefix
        # NaN must clamp to 0.0 (time.sleep(nan) raises); the >= comparison is
        # False for nan, so the else branch handles it.
        self._delay = delay if delay >= 0.0 else 0.0
        self._language = language
        self._speakable = speakable
        self._session = _new_browser_session()
        self._failure_counts = _new_failure_counts()
        # The host names the source in the Activity Log; a URL may hold a key.
        loggable = split_loggable_url(url_template)
        self.breaker = SourceBreaker(loggable[1] if loggable is not None and loggable[1] else "Custom URL")

    def _accepts(self, mined_form: str, reading: str) -> bool:
        """Whether the input guard lets this pair through to the cache or the network."""
        if not mined_form.strip():
            return False
        if self._speakable is None:
            return is_kana_only(reading.strip())
        text = self._speakable(mined_form, reading)
        return bool(text and text.strip())

    def fetch(
        self,
        mined_form: str,
        reading: str,
        cancelled_check: Callable[[], bool] | None = None,
    ) -> Path | None:
        """Fetch pronunciation audio for a word. Never raises.

        A ``reading`` that is not kana-only skips the fetch, the same guard
        JPod101 and Google TTS apply. The reading feeds the URL template's
        ``{reading}`` and is the only thing disambiguating a homograph there —
        but a token the tokenizer left without one falls back to the kanji
        surface (``models/word.py``), and a reading-agnostic local-audio-yomichan
        source answers a kanji ``reading=`` anyway, so 辛い would fetch からい
        audio for a つらい card and cache it permanently. Empty readings are
        covered by the same check. A profile ``speakable`` replaces the kana
        check for languages whose reading slot is not kana.
        """
        if not self._accepts(mined_form, reading):
            return None
        if cancelled_check is not None and cancelled_check():
            return None

        stem = safe_filename(f"{self._file_prefix}_{mined_form}_{reading}")
        existing = _find_cached_by_stem(self._cache_dir, stem)
        if existing is not None:
            return existing
        if self.breaker.stopped:
            return None

        if cancelled_check is not None and cancelled_check():
            return None
        time.sleep(self._delay)
        if cancelled_check is not None and cancelled_check():
            return None

        endpoint = _substitute_custom_url(self._url_template, mined_form, reading, self._language)
        audio_urls = (
            self._resolve_json_sources(endpoint, mined_form, reading) if self._kind == "custom_json" else [endpoint]
        )

        for audio_url in audio_urls:
            if cancelled_check is not None and cancelled_check():
                return None
            result = download_audio_to_cache(
                self._session,
                audio_url,
                self._cache_dir,
                stem,
                failure_counts=self._failure_counts,
                cancelled_check=cancelled_check,
                source=self._kind,
                word=mined_form,
                reading=reading,
                breaker=self.breaker,
            )
            if result is not None:
                return result
        return None

    def _resolve_json_sources(self, url: str, mined_form: str = "", reading: str = "") -> list[str]:
        """GET the custom-json endpoint and return its audio URLs (never raises).

        Manual shape check (no JSON-Schema engine): the document must be an
        object with ``type == "audioSourceList"`` and an ``audioSources`` list;
        each item contributes its string ``url`` (relative URLs normalized
        against the endpoint). Any malformed/failed response yields ``[]``.

        *mined_form* and *reading* only label the outcome log lines.
        """
        try:
            response = self._session.get(url, timeout=10)
            self.breaker.answered()
            try:
                if response.status_code != 200:
                    self._failure_counts["http_status"] += 1
                    log_fetch_outcome(
                        logger,
                        self._kind,
                        mined_form,
                        reading,
                        url,
                        status=response.status_code,
                        reason="http_status",
                    )
                    return []
                data = response.json()
                base = response.url
            finally:
                response.close()
        except ValueError as exc:
            # ValueError covers json.JSONDecodeError (non-JSON body).
            self._failure_counts["non_audio"] += 1
            log_fetch_outcome(
                logger,
                self._kind,
                mined_form,
                reading,
                url,
                reason="not_json",
                error=f"{type(exc).__name__}: {scrub_url_secrets(str(exc), url, self._kind)}",
            )
            return []
        except (requests.RequestException, OSError) as exc:
            if got_no_answer(exc):
                self.breaker.failed()
            self._failure_counts[_classify_request_exception(exc)] += 1
            log_fetch_outcome(
                logger,
                self._kind,
                mined_form,
                reading,
                url,
                reason="transport",
                error=f"{type(exc).__name__}: {scrub_url_secrets(str(exc), url, self._kind)}",
            )
            return []

        if not isinstance(data, dict) or data.get("type") != "audioSourceList":
            log_fetch_outcome(logger, self._kind, mined_form, reading, url, reason="not_audio_source_list")
            return []
        sources = data.get("audioSources")
        if not isinstance(sources, list):
            log_fetch_outcome(logger, self._kind, mined_form, reading, url, reason="not_audio_source_list")
            return []
        urls: list[str] = []
        for item in sources:
            if not isinstance(item, dict):
                continue
            candidate = item.get("url")
            if isinstance(candidate, str) and candidate:
                # urljoin raises ValueError ("Invalid IPv6 URL") on a malformed
                # server-supplied candidate (e.g. "http://[bad"); skip the bad
                # source rather than break the never-raises contract.
                with contextlib.suppress(ValueError):
                    urls.append(urljoin(base, candidate))
        return urls

    def fetch_candidates(
        self,
        candidates: list[tuple[str, str]],
        cancelled_check: Callable[[], bool] | None = None,
    ) -> Path | None:
        """Try each candidate form, returning the first custom-source hit."""
        return _first_candidate_hit(self, candidates, cancelled_check)

    def has_cached(self, mined_form: str, reading: str) -> bool | None:
        """Answer from disk alone whether :meth:`fetch` would produce audio.

        Zero network, never raises. ``True`` for anything already in this
        source's own cache directory (any extension — ``find_cached_by_stem``
        is the same lookup ``fetch`` makes), ``False`` only where the input
        guards refuse the pair, ``None`` otherwise: a custom server's contents
        change, so this fetcher keeps no negative markers and a cold word is
        never a definitive miss.

        Duck-typed like :meth:`stats` and :meth:`close` — see the chain's
        ``has_cached_candidates``.
        """
        if not self._accepts(mined_form, reading):
            return False
        stem = safe_filename(f"{self._file_prefix}_{mined_form}_{reading}")
        return True if _find_cached_by_stem(self._cache_dir, stem) is not None else None

    def stats(self) -> dict[str, int]:
        """Return a copy of this run's failure-cause counts (see FAILURE_KEYS)."""
        return dict(self._failure_counts)

    def close(self) -> None:
        """Close the underlying ``requests.Session`` (release the per-run socket)."""
        self._session.close()
