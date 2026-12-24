"""Service for interacting with Anki via AnkiConnect."""

import html
import logging
import math
import re
import sqlite3
import time
from collections import Counter
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

import requests
from PyQt6.QtCore import QCoreApplication

from anki_miner.config import AnkiMinerConfig, paths
from anki_miner.exceptions import AnkiActionError, AnkiBusyError, AnkiConnectionError, SetupError
from anki_miner.interfaces import ProgressCallback
from anki_miner.languages.profile import CARD_FRONT_KEY
from anki_miner.models import AnkiWriteState, CardPayload
from anki_miner.services._ankiconnect import _expect_list, escape_anki_search, post_action, post_multi
from anki_miner.services.anki_media_store import (
    _MEDIA_FIELD_ATTRS,
    NOTE_MEDIA_KINDS,
    AnkiMediaStore,
    replay_note_media,
)
from anki_miner.services.anki_note_builder import (
    _RAW_HTML_FIELD_KEYS,
    BuiltNote,
    _strip_for_dedup,
    always_filled_targets,
    build_note,
    configured_target_field_names,
    field_mapping_error,
    field_target_collision_message,
    missing_note_type_message,
)
from anki_miner.services.anki_note_builder import (
    OPTIONAL_FIELD_KEYS as _OPTIONAL_FIELD_KEYS,
)
from anki_miner.services.anki_note_builder import (
    REQUIRED_FIELD_KEYS as _REQUIRED_FIELD_KEYS,
)
from anki_miner.services.anki_note_cache import NOTE_CACHE_FILENAME, AnkiNoteCache, CachedNote, fields_digest
from anki_miner.services.expression_field import ExpressionFieldResolver, scan_field_names
from anki_miner.utils.i18n import tr_format
from anki_miner.utils.logging_ext import capped, log_summary

if TYPE_CHECKING:
    # Type-only. profile.py imports services.resource_catalog, which runs
    # services/__init__: a module that init imports eagerly must not import
    # `languages.profile` at module level. Lazily loaded ones may, as
    # anki_note_builder does for CARD_FRONT_KEY.
    from anki_miner.languages.profile import ScriptSupport

logger = logging.getLogger(__name__)

# Matches any hiragana, katakana, or CJK ideograph (kanji)
_JAPANESE_RE = re.compile(r"[\u3040-\u309F\u30A0-\u30FF\u4E00-\u9FFF\u3400-\u4DBF]")

# updateNoteFields batching. Styled glossary fields run 10-20 KB each, so a
# count-only chunk of 500 notes can hit ~7-8 MB in one `multi` body and trip the
# AnkiConnect oversized-body connection reset (mirrors anki_media_store's
# _MEDIA_BATCH_MAX_BYTES). Bound each POST by cumulative serialized field bytes
# AND note count, with a per-note fallback when a chunk still trips the reset.
_UPDATE_NOTES_CHUNK = 500
_UPDATE_NOTES_MAX_BYTES = 4 * 1024 * 1024

# In-place retry for the read-only duplicate probes (canAddNotes /
# canAddNotesWithErrorDetail). A read timeout on these means Anki accepted the
# connection but was too busy to answer (sync, dialog, database check); the
# probes write nothing, so replaying them is safe even after an earlier chunk's
# addNotes confirmed a write — exactly the window where the queue-level D30-B
# whole-item retry is locked out. Values mirror the worker's MAX_ATTEMPTS /
# RETRY_DELAY_S (gui/workers/_queue_worker_base.py), not imported from there:
# services must not import gui.
_PROBE_ATTEMPTS = 3
_PROBE_RETRY_DELAY_S = 8.0

# Evidence budget for the "cards silently not created" receipt: how many refused
# words and distinct refusal reasons reach the log line, and how many notes the
# diagnostic error-detail probe re-submits. The probe is read-only, runs at most
# once per run, and uses a short timeout with NO retry — it must never lengthen
# a failing run (contrast _PROBE_ATTEMPTS above, which guards real creation).
_FAILED_WORDS_LOGGED = 20
_NULL_SLOT_PROBE_NOTES = 20
_NULL_SLOT_PROBE_TIMEOUT_S = 15
# Longest refusal string kept per reason; AnkiConnect errors are short, but a
# stack-trace-shaped one must not swallow the line.
_NULL_REASON_CHARS = 120

# The known-words scan reads note fields 1000 notes per notesInfo request, and
# asks for modification times (a few bytes per note) 5000 at a time.
_NOTES_INFO_BATCH = 1000
_NOTES_MOD_TIME_BATCH = 5000
# A cached row whose mod lies within this many seconds before its own fetch
# time is refetched: an edit in the same second as the read keeps the mod, and
# the slack covers an Anki clock up to two minutes behind ours.
_NOTE_CACHE_SAME_SECOND_SLACK_S = 120
# What makes the persisted note cache unusable for one call: a locked, read-only
# or malformed file (sqlite3.Error), a missing or read-only home (OSError), a
# row that does not decode (ValueError). Each falls back to the full scan.
_NOTE_CACHE_ERRORS = (sqlite3.Error, OSError, ValueError)

# addNotes/addNote: the base timeout, plus a second for each note-level media
# entry the request carries (AnkiConnect 24.7.25.0 stores those one file at a
# time, at the per-file cost storeMediaFile has), capped.
_ADD_NOTES_TIMEOUT_S = 60
_ADD_NOTES_TIMEOUT_CAP_S = 600


def _media_entries(note: Mapping) -> int:
    """How many note-level media entries ``note`` carries."""
    return sum(len(note.get(kind) or ()) for kind in NOTE_MEDIA_KINDS)


def _add_notes_timeout(notes: Sequence[Mapping]) -> int:
    return min(_ADD_NOTES_TIMEOUT_CAP_S, _ADD_NOTES_TIMEOUT_S + sum(_media_entries(note) for note in notes))


def _without_media(note: dict) -> dict:
    """``note`` without its note-level media entries: a probe must store nothing."""
    return {key: value for key, value in note.items() if key not in NOTE_MEDIA_KINDS}


def _chunk_note_updates(
    updates: list[tuple[int, dict[str, str]]],
) -> Iterator[list[tuple[int, dict[str, str]]]]:
    """Yield ``(note_id, fields)`` sublists bounded by count and serialized-field bytes.

    Flushes the current chunk before adding a note that would push it past
    ``_UPDATE_NOTES_CHUNK`` notes or ``_UPDATE_NOTES_MAX_BYTES`` of cumulative
    field bytes. A single note larger than the byte budget still ships alone.
    Mirrors ``anki_media_store._chunk_media_actions``.
    """
    chunk: list[tuple[int, dict[str, str]]] = []
    chunk_bytes = 0
    for nid, fields in updates:
        entry_bytes = sum(len(v.encode("utf-8")) for v in fields.values())
        if chunk and (len(chunk) >= _UPDATE_NOTES_CHUNK or chunk_bytes + entry_bytes > _UPDATE_NOTES_MAX_BYTES):
            yield chunk
            chunk = []
            chunk_bytes = 0
        chunk.append((nid, fields))
        chunk_bytes += entry_bytes
    if chunk:
        yield chunk


# Yomitan's backend.js `_findDuplicates` classifies a note as a duplicate iff
# canAddNotesWithErrorDetail's per-note error string contains this exact literal
# (ext/js/background/backend.js:656, upstream e2ed450). A bare "duplicate"
# substring match — the previous approach — also swallowed genuine "…is a
# duplicate…"-free rejections, mislabeling bad field mappings as duplicates.
_DUPLICATE_ERROR_SUBSTRING = "cannot create note because it is a duplicate"

# AnkiConnect returns this top-level error for an action an older build lacks.
# Yomitan (partitionAddibleNotes) falls back to two diffed canAddNotes calls
# when canAddNotesWithErrorDetail is unavailable (backend.js:695).
_UNSUPPORTED_ACTION_SUBSTRING = "unsupported action"


def _is_int(value: object) -> bool:
    """An int from a JSON reply; ``True``/``False`` are not."""
    return isinstance(value, int) and not isinstance(value, bool)


def _is_model_id_map(value: object) -> bool:
    """A ``modelNamesAndIds`` reply: note type name -> id."""
    return isinstance(value, dict) and all(isinstance(k, str) and _is_int(v) for k, v in value.items())


def is_anki_closed_error(exc: BaseException) -> bool:
    """Whether *exc* is a refused or dropped connection: Anki is closed, not merely slow."""
    return isinstance(exc, AnkiConnectionError) and isinstance(exc.__cause__, requests.exceptions.ConnectionError)


def is_transient_anki_transport_error(exc: BaseException) -> bool:
    """Whether *exc* is an AnkiConnect failure a later attempt could survive.

    Source-proven only, and deliberately narrow: the exception must be an
    :class:`AnkiConnectionError` chained from a real ``requests`` connection or
    timeout error — the two ``raise ... from e`` sites in
    ``_ankiconnect.post_action``/``post_multi``. Everything else keeps its
    ``__cause__`` empty or carries a deterministic one (an AnkiConnect-side
    error payload, an HTTP status, an unparseable body), and re-running it just
    fails the same way.

    Transience alone never authorizes a retry — the caller must also hold
    :attr:`AnkiWriteState.NO_NOTE_WRITE`, since a dropped connection *during*
    ``addNotes`` is both transient and unsafe to replay.
    """
    if not isinstance(exc, AnkiConnectionError):
        return False
    return isinstance(exc.__cause__, (requests.exceptions.ConnectionError, requests.exceptions.Timeout))


#: AnkiConnect ``sync`` hands the work to Anki's own sync and answers; a slow
#: AnkiWeb round trip must not read as a dead Anki (AI-03). Also how long
#: :meth:`AnkiService.sync` waits for that sync to finish.
_SYNC_TIMEOUT_S = 120

#: How long a run that starts while Anki syncs waits for it (I1-015).
BUSY_WAIT_S = 30

#: How often :meth:`AnkiService.wait_until_free` asks whether Anki's sync has finished.
_SYNC_POLL_S = 1.0


class _NotesRefused(AnkiConnectionError):
    """The check before adding turned notes away for a reason other than a duplicate.

    ``refusals`` maps each such note's index to Anki's reason (``None`` where an
    older AnkiConnect gives none); ``duplicates`` is the check's verdict per note.
    ``create_cards_batch`` leaves those notes out; every other caller fails on it.
    """

    def __init__(self, word: str, duplicates: list[bool], refusals: dict[int, str | None]) -> None:
        reason = next(iter(refusals.values()))
        super().__init__(f"Anki refused the card for '{word}'" + (f": {reason}" if reason else "."))
        self.duplicates = duplicates
        self.refusals = refusals


def sync_after_run(config: AnkiMinerConfig, cards_created: int, cancelled: Callable[[], bool] | None = None) -> bool:
    """Sync Anki once after a run that added cards (AI-03, owner ruling R6).

    The one rule every run end calls (the mining screens now; the command line
    after the merge): nothing unless Settings → Cards & Anki → "Sync Anki
    after mining" is on and the run added at least one card. A failure — Anki
    closed, no AnkiWeb login, a sync still running when the wait runs out — is
    one WARNING line and never fails the run. *cancelled* ends the wait early.

    Returns:
        True when Anki accepted the sync request; False when skipped or failed.
    """
    if not config.sync_anki_after_run or cards_created <= 0:
        return False
    try:
        AnkiService(config).sync(cancelled)
    except (AnkiConnectionError, ValueError) as exc:
        # ValueError: an incomplete field map refuses AnkiService itself.
        log_summary(
            logger,
            "Anki sync after run failed",
            level=logging.WARNING,
            cards=cards_created,
            exc_type=type(exc).__name__,
            error=str(exc),
        )
        return False
    log_summary(logger, "Anki sync after run", cards=cards_created)
    return True


class AnkiService:
    """Service for interacting with Anki via AnkiConnect (stateless service)."""

    # Field-mapping contract lives in anki_note_builder; aliased here because
    # callers and tests reference the keys via the service class.
    REQUIRED_FIELD_KEYS = _REQUIRED_FIELD_KEYS
    OPTIONAL_FIELD_KEYS = _OPTIONAL_FIELD_KEYS

    def __init__(
        self,
        config: AnkiMinerConfig,
        *,
        script: "ScriptSupport | None" = None,
        dedup_fold: Callable[[str], str] | None = None,
        note_cache_path: Path | None = None,
    ):
        """Initialize the Anki service.

        Args:
            config: Configuration for Anki integration
            script: Script support for the vocabulary-scan gate. ``None``
                resolves it from the configured mining language.
            dedup_fold: The comparison fold for the vocabulary scan (S3).
                ``None`` resolves it from the configured mining language,
                the same rule as ``script``; ja/ko profiles declare
                none, so the key stays the Anki-stripped first field.
            note_cache_path: The known-words scan's note cache file.
                ``None`` is ``anki_note_cache.sqlite`` in the app home,
                resolved at each scan (``paths.ANKI_MINER_HOME``, so the
                test-home isolation redirects it).

        Raises:
            ValueError: If required field keys are missing from config
        """
        self.config = config
        # Resolved here, not at the call sites: fifteen constructions exist and
        # only one is a composition root, so a caller-supplied default would
        # leave fourteen scanning for Japanese under a Korean config. The lookup
        # is unconditional even when `script` is injected, because the extra
        # card-field keys below come off the same profile; `get_profile` answers
        # from a process-wide cache, and the import stays function-local (see
        # the TYPE_CHECKING note at the top of the module).
        from anki_miner.languages.registry import config_language, get_profile

        profile = get_profile(config_language(config))
        if script is None:
            script = profile.script
        if dedup_fold is None:
            dedup_fold = profile.dedup_fold
        self._dedup_fold = dedup_fold
        # Logical card-field keys this language adds beyond anki_note_builder's
        # frozen sets, computed once and threaded into every build_note call.
        # ja/ko/zh declare only keys those sets already carry, so both come out
        # empty and the note stays byte-identical; a fourth language's keys
        # arrive here instead of growing the central sets.
        declared = frozenset(spec.key for spec in profile.extra_card_fields)
        self._extra_optional_keys = declared - _OPTIONAL_FIELD_KEYS
        self._extra_raw_html_keys = frozenset(
            spec.key for spec in profile.extra_card_fields if spec.raw_html
        ) - frozenset(_RAW_HTML_FIELD_KEYS)
        # S21: an rtl language's word and sentence fields carry dir + lang, and
        # a Han language's sentence carries lang alone so the reviewer's font
        # fallback picks Chinese glyph shapes rather than Japanese ones. A
        # profile declaring neither builds the note it always did.
        self._content_direction = profile.content_style.direction
        self._content_lang = profile.code
        self._card_lang = profile.content_style.card_lang
        # Unannotated on purpose: mypy takes the narrowed ScriptSupport from the
        # parameter, and an annotation here would be evaluated at runtime on
        # Python <= 3.13 (this module has no `from __future__ import
        # annotations`), which a TYPE_CHECKING-only name cannot survive.
        self._script = script
        # Sentence punctuation of the mining language; the known-words scan
        # uses it to tell a word field from a sentence field (expression_field).
        self._sentence_rules = profile.sentence_rules
        # What this service can prove about note writes (D30). Only ever
        # escalated by create_cards_batch; reset per mining run by
        # EpisodeProcessor._run_pipeline, which is the sole run boundary.
        # A service that has not submitted anything has written nothing.
        self.anki_write_state: AnkiWriteState = AnkiWriteState.NO_NOTE_WRITE
        self.last_created_note_ids: list[int] = []
        # Positionally aligned mined forms for the confirmed IDs above. Unlike
        # ProcessingResult.mined_forms, this is not a known_words.db undo
        # receipt; EpisodeProcessor consumes it to promote only cards Anki
        # created.
        self.last_created_mined_forms: list[str] = []
        # Positionally aligned source lemmas for the same IDs, which need not
        # map one-to-one to mined forms. Consumed only by
        # EpisodeProcessor._stamp_whitelist_coverage, which zips them with
        # last_created_mined_forms to fold each confirmed card's lemma into
        # the run's whitelist-coverage "mined" set.
        self.last_created_lemmas: list[str] = []
        self._cancelled_check: Callable[[], bool] | None = None
        # Number of notes not created during the last create_cards_batch call.
        # Combines both sources:
        #   - notes the pre-add duplicate probe (_probe_duplicates) classified as
        #     duplicates before submission — the authoritative, per-note-attributed
        #     count (Anki flagged the same Expression as an existing card or another
        #     note in the batch)
        #   - any residual null slots in the addNotes result for notes the probe
        #     had cleared (a rare race — a duplicate landed between probe and add);
        #     folded in so a created-vs-submitted gap is never silent
        # Read by the pipeline to report skips.
        self.last_skipped_duplicates: int = 0
        # Number of media files (screenshots/audio) that could not be stored in
        # Anki during the last create_cards_batch call. Read by the pipeline to
        # warn the user when cards land with empty media fields. Mirrored from
        # the media store after each upload pass.
        self.last_media_store_failures: int = 0
        # Why each payload of the last create_cards_batch call did not become a
        # note, by mined_form: "duplicate" (the pre-add probe or the scanned-
        # vocabulary admission refused it, or Anki did when it was added on its
        # own), "refused" (Anki did not add it: the pre-add check turned it away,
        # a null addNotes slot, or an error answer once it was added on its own) or
        # "uncertain" (its request failed in flight, so Anki may hold it). A
        # payload in neither this nor last_created_mined_forms was never
        # submitted (a Stop, or an earlier failure). Read by the --api result's
        # word statuses.
        self.last_not_created: dict[str, str] = {}
        # Anki's own message for each "refused" word that got one, by
        # mined_form (a null addNotes slot carries none). The --api row's reason.
        self.last_refusal_reasons: dict[str, str] = {}
        # Owns the storeMediaFile upload pipeline (chunking, per-file fallback)
        # and the per-run dict-media upload cache.
        self._media_store = AnkiMediaStore(config)
        # Session-scoped cache for get_existing_vocabulary. None means
        # unpopulated; subsequent calls return the cached set without
        # re-querying AnkiConnect. Call invalidate_existing_vocabulary_cache()
        # to force a refresh (e.g. after card creation or a manual sync).
        self._existing_vocab_cache: set[str] | None = None
        # F-01: the same scan narrowed to reviewed cards, cached the same way.
        # It only scores text (Readability, i+1); the set above stays the
        # mining exclusion and the Deck Filter duplicate gate.
        self._reviewed_vocab_cache: set[str] | None = None
        # Per card-creation run (_start_duplicate_run): the note type's first
        # field, the one Anki keys duplicates on, read fresh each run; None
        # until a run reads it. And the word-field forms already carded, read
        # once per run and only when the word is not that first field.
        self._first_field: str | None = None
        self._carded_word_forms: set[str] | None = None
        # The note cache that lets a scan reread only notes changed since the
        # last one (_cached_notes_fields); its clock stamps each refresh.
        self._note_cache_path = note_cache_path
        self._note_cache_clock: Callable[[], float] = time.time

        # Validate required field keys upfront
        missing = self.REQUIRED_FIELD_KEYS - set(config.anki_fields.keys())
        if missing:
            raise ValueError(f"Missing required anki_fields keys: {', '.join(sorted(missing))}")

    def get_note_type_fields(self, model_name: str | None = None) -> list[str]:
        """Get field names for a note type from AnkiConnect.

        Args:
            model_name: Note type name. Uses config value if None.

        Returns:
            List of field names, or empty list on error.
        """
        name = model_name or self.config.anki_note_type
        logger.debug("Anki get note type fields: note_type=%s", name)
        try:
            result = post_action(
                self.config.ankiconnect_url,
                "modelFieldNames",
                params={"modelName": name},
                timeout=15,
            )
        except AnkiConnectionError as exc:
            log_summary(
                logger,
                "Anki get note type fields done",
                level=logging.WARNING,
                note_type=name,
                fields=0,
                fallback=True,
                error_type=type(exc).__name__,
            )
            return []
        fields = list(result or [])
        logger.debug("Anki get note type fields done: fields=%d", len(fields))
        return fields

    def get_deck_names(self) -> list[str]:
        """Get all deck names from AnkiConnect.

        Returns:
            List of deck names, or empty list on error.
        """
        try:
            result = post_action(
                self.config.ankiconnect_url,
                "deckNames",
                timeout=15,
            )
        except AnkiConnectionError as exc:
            log_summary(
                logger,
                "Anki get deck names done",
                level=logging.WARNING,
                decks=0,
                fallback=True,
                error_type=type(exc).__name__,
            )
            return []
        decks = list(result or [])
        logger.debug("Anki get deck names done: decks=%d", len(decks))
        return decks

    def collection_answers(self) -> bool:
        """Whether Anki is open with a readable collection. Quiet: the wait loop polls it."""
        try:
            # A collection always holds a deck, so an empty answer is not ready yet.
            return bool(post_action(self.config.ankiconnect_url, "deckNames", timeout=5))
        except AnkiConnectionError:
            return False

    def get_model_names(self) -> list[str]:
        """Get all note type (model) names from AnkiConnect.

        Mirrors :meth:`get_deck_names`: swallows :class:`AnkiConnectionError`
        and returns an empty list so a read-only probe never raises.

        Returns:
            List of note type names, or empty list on error.
        """
        try:
            result = post_action(
                self.config.ankiconnect_url,
                "modelNames",
                timeout=15,
            )
        except AnkiConnectionError as exc:
            log_summary(
                logger,
                "Anki get model names done",
                level=logging.WARNING,
                models=0,
                fallback=True,
                error_type=type(exc).__name__,
            )
            return []
        models = list(result or [])
        logger.debug("Anki get model names done: models=%d", len(models))
        return models

    def ensure_deck(self, deck_name: str) -> None:
        """Create the named deck in Anki via AnkiConnect.

        Idempotent: if the deck already exists, AnkiConnect returns its
        existing id without error — this method is safe to call unconditionally
        before routing cards to a deck.

        Raises:
            AnkiConnectionError: On connection failure or AnkiConnect error.
        """
        logger.debug("Anki ensure deck: deck=%s", deck_name)
        post_action(
            self.config.ankiconnect_url,
            "createDeck",
            params={"deck": deck_name},
            timeout=15,
        )
        logger.debug("Anki ensure deck done: deck=%s", deck_name)

    def delete_deck_if_empty(self, deck_name: str) -> bool:
        """Delete the named deck only when it and its subdecks hold no card.

        AnkiConnect's ``deleteDecks`` requires ``cardsToo``, so the emptiness
        check is what keeps every card safe.

        Returns:
            True when the deck was deleted.

        Raises:
            AnkiConnectionError: On connection failure or AnkiConnect error.
        """
        query = f'deck:"{escape_anki_search(deck_name)}"'
        cards = _expect_list(
            post_action(self.config.ankiconnect_url, "findCards", params={"query": query}, timeout=15) or [],
            "findCards",
        )
        if cards:
            logger.debug("Anki delete empty deck skipped: deck=%s cards=%d", deck_name, len(cards))
            return False
        post_action(
            self.config.ankiconnect_url,
            "deleteDecks",
            params={"decks": [deck_name], "cardsToo": True},
            timeout=15,
        )
        logger.debug("Anki delete empty deck done: deck=%s", deck_name)
        return True

    def note_type_names(self) -> list[str]:
        """Every note type in the collection (AnkiConnect ``modelNames``)."""
        names = _expect_list(
            post_action(self.config.ankiconnect_url, "modelNames", timeout=15) or [],
            "modelNames",
            elem_type=str,
        )
        logger.debug("Anki note type names done: note_types=%d", len(names))
        return names

    def note_type_field_names(self, note_type: str) -> set[str]:
        """Field names defined on ``note_type`` (AnkiConnect ``modelFieldNames``)."""
        return set(self.ordered_note_type_field_names(note_type))

    def ordered_note_type_field_names(self, note_type: str) -> list[str]:
        """Field names defined on ``note_type``, preserving Anki's order."""
        return self._ordered_note_type_field_names(note_type)

    def _ordered_note_type_field_names(self, note_type: str) -> list[str]:
        """Ordered field names defined on ``note_type``."""
        logger.debug("Anki note type field names: note_type=%s", note_type)
        fields = _expect_list(
            post_action(
                self.config.ankiconnect_url,
                "modelFieldNames",
                params={"modelName": note_type},
                timeout=15,
            )
            or [],
            "modelFieldNames",
            elem_type=str,
        )
        logger.debug("Anki note type field names done: fields=%d", len(fields))
        return fields

    def verify_card_target(self) -> None:
        """Validate note type, field mapping, and that the target deck exists.

        Pure check — creates nothing. Decks are no longer auto-created on the
        mining path: the Settings → Anki deck dropdown only offers decks that
        really exist, so a configured deck that is missing is a user-visible
        error rather than a silently-created stray deck. ``ensure_deck`` is
        also used by Deck Filter, which never calls this check at all: it
        creates its own target deck directly via ``ensure_deck`` and copies
        notes into it (see ``services/deck_filter.py``).

        Raises:
            SetupError: note type missing, field mapping invalid, or the
                configured deck absent from the collection.
            AnkiConnectionError: AnkiConnect unreachable or errors.
        """
        logger.debug(
            "Anki verify card target: deck=%s note_type=%s",
            self.config.anki_deck_name,
            self.config.anki_note_type,
        )
        models = self.note_type_names()
        if self.config.anki_note_type not in models:
            raise SetupError(missing_note_type_message(self.config.anki_note_type, models))

        targets = [target for target in self.config.anki_fields.values() if target]
        # The active card-type marker is written too (build_note stamps "x" into
        # it), so a marker sharing a target field would silently overwrite that
        # field after preflight passed. Inactive markers are never written and
        # may collide freely.
        if self.config.card_type:
            marker_target = self.config.card_type_marker_fields.get(self.config.card_type, "")
            if marker_target:
                targets.append(marker_target)
        collision_error = field_target_collision_message(self.config.anki_note_type, targets)
        if collision_error:
            raise SetupError(collision_error)

        ordered_actual = self.ordered_note_type_field_names(self.config.anki_note_type)
        actual = set(ordered_actual)
        required = configured_target_field_names(self.config)
        mapping_error = field_mapping_error(
            self.config.anki_note_type,
            ordered_actual,
            required,
            always_filled_targets(self.config),
        )
        if mapping_error:
            raise SetupError(mapping_error)

        decks = post_action(self.config.ankiconnect_url, "deckNames", timeout=15) or []
        if self.config.anki_deck_name not in decks:
            # The deck list is diagnostics, not the sentence (A8-34) — the deck
            # dropdown this points at shows the same list live.
            logger.warning(
                "Anki deck missing: wanted=%s available=%s",
                self.config.anki_deck_name,
                sorted(decks),
            )
            raise SetupError(
                f"Deck '{self.config.anki_deck_name}' is not in Anki — "
                f"pick an existing deck in Settings → Cards & Anki."
            )
        logger.debug(
            "Anki verify card target done: models=%d fields=%d configured=%d decks=%d",
            len(models),
            len(actual),
            len(required),
            len(decks),
        )

    def _build_vocab_query(self) -> str:
        """Build the findNotes query for known-words detection.

        Starts from the whole collection (``deck:*``) and negates each excluded
        deck (Issue #38). In Anki search, ``deck:"Name"`` matches the deck *and
        its subdecks*, so a parent exclusion covers nested decks automatically.
        Deck names are double-quoted; backslashes, quotes, and Anki's glob
        metacharacters (``*`` = any run, ``_`` = any single char, which Anki
        treats as wildcards even inside ``deck:"..."``) are escaped so a name
        like ``Core_2k`` matches literally instead of over-excluding ``CoreX2k``.

        ``ignore_suspended_cards`` appends ``-is:suspended``. ``findNotes`` maps
        card matches to their notes, so a note drops out only when every one of
        its cards is suspended (or in an excluded deck).
        """
        query = "deck:*"
        for deck in self.config.excluded_decks:
            query += f' -deck:"{escape_anki_search(deck)}"'
        if self.config.ignore_suspended_cards:
            query += " -is:suspended"
        logger.debug("Anki vocab query: query=%s", query)
        return query

    def _scan_is_narrowed(self) -> bool:
        """Whether the vocab query leaves out notes Anki's duplicate rule still sees.

        Excluded decks and ignored suspended cards both keep words mineable that
        Anki would refuse as collection duplicates, so card creation then admits
        notes against the scanned vocabulary instead (see
        :meth:`_admit_against_scanned_vocabulary`). ``allow_duplicate_cards``
        already lets every note past that rule.
        """
        return bool(
            (self.config.excluded_decks or self.config.ignore_suspended_cards) and not self.config.allow_duplicate_cards
        )

    def _note_type_first_field(self) -> str:
        """The first field of the note type cards go into: the one Anki keys duplicates on."""
        names = self.ordered_note_type_field_names(self.config.anki_note_type)
        return names[0] if names else ""

    def _start_duplicate_run(self) -> None:
        """Read the note type's field order for this run and drop the last run's word-field scan."""
        self._first_field = self._note_type_first_field()
        self._carded_word_forms = None

    def _checks_word_itself(self) -> bool:
        """Whether this run judges duplicates by the word field, with Anki's own check off.

        Anki keys duplicates on a note type's first field only. With the word
        mapped to a later field (a sentence-first note type), Anki would
        compare sentences: the second word mined from one subtitle line would
        be refused, and a word already carded would pass. Such a run asks Anki
        only whether each note is valid (:meth:`_validate_notes_addible`),
        judges duplicates in :meth:`_word_field_duplicates`, and adds every
        note with ``allowDuplicate``.
        """
        return self._first_field is not None and self._first_field != self.config.anki_fields["word"]

    def _build_reviewed_query(self) -> str:
        """The vocab query narrowed to notes with a card reviewed at least once (F-01).

        ``findNotes`` maps card matches to their notes, so a note qualifies when
        at least one of its cards is not new. No ``-is:suspended`` clause of its
        own: a card reviewed and later suspended still counts as known (owner
        ruling C1; many users suspend cards they already know) unless
        ``ignore_suspended_cards`` put one in the vocab query.
        """
        return self._build_vocab_query() + " -is:new"

    def get_reviewed_vocabulary(self) -> set[str]:
        """Card fronts whose note has a card reviewed at least once (F-01).

        The knowledge set for scoring text when Settings → Word Filters →
        "Count a word as known only after its card has been reviewed" is on.
        Never the mining exclusion: :meth:`get_existing_vocabulary` keeps every
        card, so an unreviewed word is still never mined twice. Cached for the
        session like that set and cleared with it.

        Raises:
            AnkiConnectionError: on any failure. The caller falls back to the
                every-card set (``known_word_db.collect_knowledge_forms``); an
                empty set here would read as "nothing is known".
        """
        if self._reviewed_vocab_cache is None:
            self._reviewed_vocab_cache = self._collect_first_field_forms(self._build_reviewed_query(), warn_empty=False)
        return self._reviewed_vocab_cache

    def find_notes(self, query: str) -> list[int]:
        """Return note IDs matching an Anki search ``query`` (AnkiConnect ``findNotes``)."""
        logger.debug("Anki find notes: query=%s", query)
        note_ids = _expect_list(
            post_action(self.config.ankiconnect_url, "findNotes", params={"query": query}, timeout=30) or [],
            "findNotes",
            elem_type=int,
        )
        logger.debug("Anki find notes done: notes=%d", len(note_ids))
        return note_ids

    def gui_browse_notes(self, note_ids: Sequence[int]) -> None:
        """Open Anki's card browser on ``note_ids`` (AnkiConnect ``guiBrowse``).

        Backs the run receipt's "Show in Anki" (D4): the answer to "where are
        my cards?" is Anki's own browser, searched by note id so it shows
        exactly what this run added. Nothing is written.

        Raises:
            AnkiConnectionError: AnkiConnect is unreachable or refused.
        """
        ids = [int(note_id) for note_id in note_ids]
        if not ids:
            return
        log_summary(logger, "Anki browse notes", notes=len(ids))
        post_action(
            self.config.ankiconnect_url,
            "guiBrowse",
            params={"query": "nid:" + ",".join(str(note_id) for note_id in ids)},
            timeout=15,
        )

    def sync(self, cancelled: Callable[[], bool] | None = None) -> None:
        """Ask Anki to sync the collection with AnkiWeb and wait for it to finish.

        AI-03: called through :func:`sync_after_run` only. AnkiConnect starts
        Anki's own sync; a collection that needs a one-way full sync makes Anki
        ask the user, which is why the setting is off by default.

        AnkiConnect answers ``sync`` as soon as Anki takes it and refuses every
        collection action as busy until the sync ends, so a run that returned
        here would hand the next run a busy Anki. This waits until Anki is free
        (:meth:`wait_until_free`), for at most ``_SYNC_TIMEOUT_S``. An
        AnkiConnect that syncs before it answers is free at the first poll.

        Raises:
            AnkiBusyError: Anki was still syncing when the wait ran out.
            AnkiConnectionError: AnkiConnect is unreachable or refused.
        """
        log_summary(logger, "Anki sync requested")
        post_action(self.config.ankiconnect_url, "sync", timeout=_SYNC_TIMEOUT_S)
        self.wait_until_free(_SYNC_TIMEOUT_S, cancelled)

    def wait_until_free(
        self,
        limit_s: float,
        cancelled: Callable[[], bool] | None = None,
        on_wait: Callable[[], None] | None = None,
    ) -> None:
        """Poll a cheap collection action until Anki answers it, for at most *limit_s*.

        *on_wait* is called once, when Anki turns out to be busy. A *cancelled*
        that reports true stops the wait.

        Raises:
            AnkiBusyError: Anki was still syncing when the wait ran out.
            AnkiConnectionError: AnkiConnect is unreachable or refused.
        """
        deadline = time.monotonic() + limit_s
        waiting = False
        while True:
            try:
                post_action(self.config.ankiconnect_url, "deckNames", timeout=15)
                return
            except AnkiBusyError:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise
            if not waiting:
                waiting = True
                log_summary(logger, "Anki sync running, waiting", limit=f"{limit_s}s")
                if on_wait is not None:
                    on_wait()
            if cancelled is not None and cancelled():
                return
            time.sleep(min(_SYNC_POLL_S, remaining))

    def media_dir_path(self) -> Path | None:
        """Return Anki's ``collection.media`` folder (AnkiConnect ``getMediaDirPath``).

        None when AnkiConnect answers with something that is not a path. An
        unreachable Anki raises AnkiConnectionError, like :meth:`find_notes`.
        """
        result = post_action(self.config.ankiconnect_url, "getMediaDirPath", timeout=15)
        if not isinstance(result, str) or not result:
            logger.warning("Anki media dir unavailable: result_type=%s", type(result).__name__)
            return None
        return Path(result)

    def notes_info(self, note_ids: list[int]) -> list[dict]:
        """Return per-note info dicts for ``note_ids`` (``notesInfo``); ``[]`` for empty input.

        Each dict carries ``noteId`` and a ``fields`` map ``{name: {"value": …}}``;
        a deleted note comes back as ``{}``.
        """
        logger.debug("Anki notes info: notes=%d", len(note_ids))
        if not note_ids:
            logger.debug("Anki notes info done: notes=%d", 0)
            return []
        notes = _expect_list(
            post_action(self.config.ankiconnect_url, "notesInfo", params={"notes": note_ids}, timeout=60) or [],
            "notesInfo",
            elem_type=dict,
        )
        logger.debug("Anki notes info done: notes=%d", len(notes))
        return notes

    def update_notes_fields(self, updates: list[tuple[int, dict[str, str]]]) -> list[int]:
        """Overwrite fields on many notes in one batch (``updateNoteFields`` via ``post_multi``).

        ``updates`` is ``[(note_id, {field_name: value})]``. Returns the ordered
        note IDs whose updates AnkiConnect confirmed. This writes note *content*
        (fields the app already fills at mining time), never note-type styling.
        Returns ``[]`` for empty input.
        """
        if not updates:
            return []
        updated_note_ids: list[int] = []
        for chunk in _chunk_note_updates(updates):
            updated_note_ids.extend(self._post_note_update_chunk(chunk))
        return updated_note_ids

    def _post_note_update_chunk(self, chunk: list[tuple[int, dict[str, str]]]) -> list[int]:
        """POST one ``updateNoteFields`` chunk via ``multi``; fall back per-note on transport failure.

        Returns ordered note IDs updated without an AnkiConnect error. A chunk
        oversized enough to trip the connection reset, or a malformed result
        cardinality, surfaces as an ``AnkiConnectionError``; we then retry each
        note in its own tiny POST (like
        ``AnkiMediaStore._store_media_files_individually``) so one bad chunk
        doesn't abort the whole backfill.
        """
        actions = [
            {"action": "updateNoteFields", "version": 6, "params": {"note": {"id": nid, "fields": fields}}}
            for nid, fields in chunk
        ]
        try:
            results = _expect_list(
                post_multi(self.config.ankiconnect_url, actions, timeout=60),
                "multi",
                len(actions),
            )
        except AnkiConnectionError as e:
            logger.warning(
                "updateNoteFields multi POST failed (%s); retrying %d note(s) individually",
                e,
                len(actions),
            )
            return self._update_notes_individually(chunk)
        return [
            nid
            for (nid, _fields), sub in zip(chunk, results, strict=True)
            if not (isinstance(sub, dict) and sub.get("error"))
        ]

    def _update_notes_individually(self, chunk: list[tuple[int, dict[str, str]]]) -> list[int]:
        """Per-note ``updateNoteFields`` fallback (tiny bodies) for a failed-multi chunk."""
        updated_note_ids: list[int] = []
        for nid, fields in chunk:
            try:
                post_action(
                    self.config.ankiconnect_url,
                    "updateNoteFields",
                    params={"note": {"id": nid, "fields": fields}},
                    timeout=60,
                )
                updated_note_ids.append(nid)
            except AnkiConnectionError as e:
                logger.warning("Failed to update note %s individually: %s", nid, e)
        return updated_note_ids

    def add_tags(self, note_ids: list[int], tags: str) -> None:
        """Add ``tags`` to notes (AnkiConnect ``addTags``); no-op for empty input.

        Used by the Card Backfill tool to mark touched notes so users can find
        (and revert) them in Anki's browser. ``addTags`` returns null, so there
        is nothing to parse; chunked to keep request bodies small.
        """
        logger.debug("Anki add tags: notes=%d tag=%s", len(note_ids), tags)
        for start in range(0, len(note_ids), 500):
            chunk = note_ids[start : start + 500]
            post_action(
                self.config.ankiconnect_url,
                "addTags",
                params={"notes": chunk, "tags": tags},
                timeout=60,
            )
        logger.debug("Anki add tags done: notes=%d", len(note_ids))

    def get_existing_vocabulary(self) -> set[str]:
        """Get all Japanese vocabulary words already in Anki.

        Queries the collection (minus any ``config.excluded_decks``; see
        :meth:`_build_vocab_query`) and extracts the first field from each note,
        which by Anki convention is always the expression/word being studied.
        Only words containing Japanese characters are included.

        Returns:
            Set of Expression (first-field) values already in the
            collection, dedup-normalized (HTML/media-stripped, NFC) — i.e.
            ``mined_form`` strings, not lemmas.

        Raises:
            AnkiConnectionError: on any failure, a slow Anki's timeout included.
                Never an empty set: every known word would then be offered for
                mining (I1-007).
        """
        if self._existing_vocab_cache is not None:
            logger.debug("get_existing_vocabulary: returning %d words from cache", len(self._existing_vocab_cache))
            return self._existing_vocab_cache

        self._existing_vocab_cache = self._collect_first_field_forms(self._build_vocab_query())
        return self._existing_vocab_cache

    def _is_target_script(self, text: str) -> bool:
        """Whether *text* is written in the mining language's script."""
        return self._script.contains_target_script(text)

    def _dedup_key(self, value: str) -> str:
        """The comparison key for a first-field value: Anki's strip, then the language fold."""
        key = _strip_for_dedup(value)
        return self._dedup_fold(key) if key and self._dedup_fold is not None else key

    def _find_note_ids(self, query: str) -> list[int]:
        """AnkiConnect ``findNotes`` for ``query``."""
        return _expect_list(
            post_action(
                self.config.ankiconnect_url,
                "findNotes",
                params={"query": query},
                timeout=30,
            )
            or [],
            "findNotes",
            elem_type=int,
        )

    def _notes_fields(self, note_ids: list[int]) -> Iterator[tuple[object, dict]]:
        """``(modelName, fields)`` of each note, in ``note_ids`` order.

        A deleted note and a malformed row (non-dict or empty ``fields``) are
        skipped. Reads through the note cache (:meth:`_cached_notes_fields`),
        which refetches only notes changed since they were cached; when the
        cache or AnkiConnect cannot support that, the full read
        (:meth:`_fetch_notes_fields`) runs instead, with the same result.
        """
        if not note_ids:
            return
        rows = self._cached_notes_fields(note_ids)
        if rows is None:
            yield from self._fetch_notes_fields(note_ids)
        else:
            yield from rows

    def _notes_info_batch(self, note_ids: list[int]) -> list[dict]:
        """One ``notesInfo`` request for at most :data:`_NOTES_INFO_BATCH` notes."""
        return _expect_list(
            post_action(
                self.config.ankiconnect_url,
                "notesInfo",
                params={"notes": note_ids},
                timeout=30,
            )
            or [],
            "notesInfo",
            elem_type=dict,
        )

    def _fetch_notes_fields(self, note_ids: list[int]) -> Iterator[tuple[object, dict]]:
        """``(modelName, fields)`` of each note, read with ``notesInfo`` 1000 at a time.

        Batched to avoid timeouts on large collections. A deleted note comes
        back as ``{}`` and a malformed row may carry a non-dict ``fields``;
        both are skipped.
        """
        for i in range(0, len(note_ids), _NOTES_INFO_BATCH):
            for note in self._notes_info_batch(note_ids[i : i + _NOTES_INFO_BATCH]):
                fields = note.get("fields")
                if isinstance(fields, dict) and fields:
                    yield note.get("modelName"), fields

    def _cached_notes_fields(self, note_ids: list[int]) -> list[tuple[object, dict]] | None:
        """What :meth:`_fetch_notes_fields` yields, rereading only notes changed since they were cached.

        ``None`` sends the caller to the full read: AnkiConnect lacks an action
        this needs or answers one in the wrong shape (an older or forked
        add-on; logged at debug), or the cache file fails (one warning). The
        whole list is built and the cache written and closed before the caller
        sees a row, so a fallback never repeats a row and an abandoned scan
        holds no database lock. ``notesInfo`` errors raise as they do in the
        full read.

        A cached note is reused only when all of these still hold (see
        ``anki_note_cache``): its ``mod`` equals the one ``notesModTime``
        reports now and lies more than the slack before its own fetch time;
        its note type keeps its name↔id pair and its ordered field names; and
        it holds every field this configuration can read
        (``expression_field.scan_field_names``).
        """
        url = self.config.ankiconnect_url
        cache = AnkiNoteCache(
            self._note_cache_path or paths.ANKI_MINER_HOME / NOTE_CACHE_FILENAME,
            clock=self._note_cache_clock,
        )
        try:
            profile = post_action(url, "getActiveProfile", timeout=15)
            model_ids = post_action(url, "modelNamesAndIds", timeout=15)
        except AnkiConnectionError as exc:
            logger.debug("Anki note cache skipped: step=profile error=%s", exc)
            return None
        if not isinstance(profile, str) or not _is_model_id_map(model_ids):
            logger.debug("Anki note cache skipped: step=profile reason=reply_shape")
            return None
        scope = f"{url}|{profile}"
        try:
            cached = cache.load(scope)
        except _NOTE_CACHE_ERRORS as exc:
            self._warn_note_cache(cache.path, exc)
            return None

        fetched_at = cache.now()
        try:
            mods = self._notes_mod_times(note_ids)
            # Only note types whose name still names the same type: a renamed
            # one's rows are refetched below, never looked up by a stale name.
            cached_models = sorted(
                {
                    row.model
                    for nid in note_ids
                    if (row := cached.get(nid)) is not None and model_ids.get(row.model) == row.model_id
                }
            )
            model_fields = self._model_field_lists(cached_models)
        except AnkiConnectionError as exc:
            logger.debug("Anki note cache skipped: step=mod_times error=%s", exc)
            return None
        if mods is None or model_fields is None:
            logger.debug("Anki note cache skipped: step=mod_times reason=reply_shape")
            return None

        word_field = self.config.anki_fields["word"]
        # (note type, its ordered field names) -> (field-list digest, the fields
        # this configuration reads). Worked out once per note type, not per note:
        # per note it cost seconds on a 27k-note collection.
        layouts: dict[tuple[str, tuple[str, ...]], tuple[str, list[str]]] = {}

        def layout(model: str, field_names: Sequence[str]) -> tuple[str, list[str]]:
            key = (model, tuple(field_names))
            if key not in layouts:
                mapped = word_field if model == self.config.anki_note_type else ""
                layouts[key] = (fields_digest(field_names), scan_field_names(field_names, mapped))
            return layouts[key]

        # Per cached note type: its current field-list digest and the fields
        # this configuration needs from each of its notes.
        current = {
            model: (layout(model, names)[0], frozenset(layout(model, names)[1]))
            for model, names in model_fields.items()
        }
        rows: dict[int, tuple[object, dict]] = {}
        stale: list[int] = []
        try:
            for nid, mod in zip(note_ids, mods, strict=True):
                if mod is None:
                    continue  # deleted since findNotes, as notesInfo's {} row
                row = cached.get(nid)
                if (
                    row is not None
                    and row.mod == mod
                    and row.mod < math.floor(row.fetched_at) - _NOTE_CACHE_SAME_SECOND_SLACK_S
                    and model_ids.get(row.model) == row.model_id
                    and row.model in current
                    and row.fields_digest == current[row.model][0]
                ):
                    fields = row.fields()
                    if current[row.model][1] <= fields.keys():
                        rows[nid] = (row.model, fields)
                        continue
                stale.append(nid)
        except _NOTE_CACHE_ERRORS as exc:
            self._warn_note_cache(cache.path, exc)
            return None

        reused = len(rows)
        mod_of = dict(zip(note_ids, mods, strict=True))
        refreshed: list[tuple[int, CachedNote]] = []
        for i in range(0, len(stale), _NOTES_INFO_BATCH):
            chunk = stale[i : i + _NOTES_INFO_BATCH]
            notes = self._notes_info_batch(chunk)
            if len(notes) != len(chunk):
                logger.debug("Anki note cache skipped: step=notes_info reason=reply_length")
                return None
            for nid, note in zip(chunk, notes, strict=True):
                note_fields = note.get("fields")
                if not (isinstance(note_fields, dict) and note_fields):
                    continue  # deleted or malformed: skipped, never cached
                model = note.get("modelName")
                rows[nid] = (model, note_fields)
                mod = mod_of[nid]
                if not isinstance(model, str) or (model_id := model_ids.get(model)) is None or mod is None:
                    continue  # no note type name, or one created since modelNamesAndIds: not cached
                digest, kept = layout(model, list(note_fields))
                refreshed.append(
                    (
                        nid,
                        CachedNote.of(
                            mod=mod,
                            fetched_at=fetched_at,
                            model=model,
                            model_id=model_id,
                            digest=digest,
                            fields={name: note_fields[name] for name in kept},
                        ),
                    )
                )
        result = [rows[nid] for nid in note_ids if nid in rows]
        try:
            cache.store(scope, refreshed)
        except _NOTE_CACHE_ERRORS as exc:
            self._warn_note_cache(cache.path, exc)
            return None
        logger.debug(
            "Anki note cache: notes=%d reused=%d fetched=%d stored=%d",
            len(note_ids),
            reused,
            len(stale),
            len(refreshed),
        )
        return result

    @staticmethod
    def _warn_note_cache(path: Path, exc: Exception) -> None:
        log_summary(
            logger,
            "Anki note cache unusable, reading every note",
            level=logging.WARNING,
            path=path,
            exc_type=type(exc).__name__,
            error=str(exc),
        )

    def _notes_mod_times(self, note_ids: list[int]) -> list[int | None] | None:
        """Each note's ``mod`` (``notesModTime``), ``None`` for a deleted one; ``None`` on a wrong-shaped reply."""
        mods: list[int | None] = []
        for i in range(0, len(note_ids), _NOTES_MOD_TIME_BATCH):
            chunk = note_ids[i : i + _NOTES_MOD_TIME_BATCH]
            reply = post_action(self.config.ankiconnect_url, "notesModTime", params={"notes": chunk}, timeout=30)
            if not isinstance(reply, list) or len(reply) != len(chunk):
                return None
            for nid, row in zip(chunk, reply, strict=True):
                if row == {}:
                    mods.append(None)
                elif isinstance(row, dict) and row.get("noteId") == nid and _is_int(row.get("mod")):
                    mods.append(row["mod"])
                else:
                    return None
        return mods

    def _model_field_lists(self, models: list[str]) -> dict[str, list[str]] | None:
        """``modelFieldNames`` of each note type, in one ``multi``; ``None`` on a wrong-shaped reply."""
        if not models:
            return {}
        actions = [{"action": "modelFieldNames", "version": 6, "params": {"modelName": model}} for model in models]
        replies = post_multi(self.config.ankiconnect_url, actions, timeout=15)
        if not isinstance(replies, list) or len(replies) != len(models):
            return None
        lists: dict[str, list[str]] = {}
        for model, reply in zip(models, replies, strict=True):
            if isinstance(reply, dict):
                if reply.get("error") or "result" not in reply:
                    return None
                reply = reply["result"]
            if not isinstance(reply, list) or not all(isinstance(name, str) for name in reply):
                return None
            lists[model] = reply
        return lists

    def _word_field_forms(self) -> set[str]:
        """The word field of every note of the note type cards go into, dedup-normalized.

        Anki's duplicate rule, moved off the first field: the same note type
        across the collection, or only the deck cards go into when
        ``allow_duplicate_cards`` scopes duplicates to it (Deck Builder),
        children excluded as AnkiConnect's deck scope does. Unlike the
        known-words scan, every value counts, in the mining script or not.
        Raises ``AnkiConnectionError``: a duplicate check that cannot read the
        collection must not pass every word.
        """
        query = f'note:"{escape_anki_search(self.config.anki_note_type)}"'
        if self.config.allow_duplicate_cards:
            deck = escape_anki_search(self.config.anki_deck_name)
            query += f' deck:"{deck}" -deck:"{deck}::*"'
        word_field = self.config.anki_fields["word"]
        forms: set[str] = set()
        note_ids = self._find_note_ids(query)
        for _model, fields in self._notes_fields(note_ids):
            field_info = fields.get(word_field)
            if isinstance(field_info, dict) and (key := self._dedup_key(str(field_info.get("value", "")))):
                forms.add(key)
        log_summary(logger, "Anki word field scan", notes=len(note_ids), forms=len(forms), field=word_field)
        return forms

    def _collect_first_field_forms(self, query: str, *, warn_empty: bool = True) -> set[str]:
        """Run ``query`` and return the dedup-normalized in-script expressions.

        The findNotes → notesInfo → per-note expression scan shared by
        :meth:`get_existing_vocabulary` and
        :meth:`get_vocabulary_excluding_deck`. Which field is the expression
        is decided per note type from the notes themselves
        (``services/expression_field.py``): the first field unless it does not
        hold words. Raises ``AnkiConnectionError`` on transport failure;
        degradation policy belongs to the callers. ``warn_empty=False`` skips
        the empty-collection warning: a collection with no reviewed card is not
        an empty one.
        """
        note_ids = self._find_note_ids(query)

        if not note_ids:
            if warn_empty:
                logger.warning(
                    "No notes found in Anki collection. "
                    "If you have cards in Anki, check that AnkiConnect can access them.",
                )
            return set()

        existing_words: set[str] = set()
        # Which field is the expression is decided per note type from the
        # notes themselves — the first field by Anki convention, unless it
        # does not hold words (a sentence-first or index-first shared deck).
        # See services/expression_field.py. The note type cards go into is the
        # exception: a word mapped to a later field is read as mapped.
        resolver = ExpressionFieldResolver(
            script=self._script,
            sentence_rules=self._sentence_rules,
            mapped={self.config.anki_note_type: self.config.anki_fields["word"]},
        )

        def collect(ready: list[tuple[Mapping[str, object], str]]) -> None:
            for note_fields, field_name in ready:
                field_info = note_fields[field_name]
                if not isinstance(field_info, dict):
                    # Malformed field entry (not a {value, order} object).
                    continue
                # Normalize the way Anki dedups (strip HTML/media, unescape,
                # NFC) so a markup-wrapped Expression matches the plain
                # `mined_form` the filter compares against — otherwise the
                # word slips the filter and AnkiConnect rejects it as a
                # duplicate at addNotes time.
                word = self._dedup_key(field_info.get("value", ""))
                if word and self._is_target_script(word):
                    existing_words.add(word)

        for model, fields in self._notes_fields(note_ids):
            collect(resolver.feed(model, fields))
        collect(resolver.flush())

        log_summary(
            logger,
            "Anki known words scan",
            notes=len(note_ids),
            forms=len(existing_words),
            note_types=len(resolver.chosen),
            expression_fields=capped(f"{model}: {name}" for model, name in resolver.overrides().items()),
        )
        return existing_words

    def get_vocabulary_excluding_deck(self, deck: str) -> set[str]:
        """Existing-vocabulary scan that additionally negates ``deck``.

        Used by the Deck Filter tool: the source deck's own expressions must
        not count as "known", otherwise every note in the deck being filtered
        would be dropped against itself. Appending the negation is idempotent
        when ``deck`` is already in ``config.excluded_decks``.

        Never reads or writes the session vocab cache — the cache holds the
        answer for :meth:`_build_vocab_query`'s shape, and this query's answer
        must not leak into callers of :meth:`get_existing_vocabulary`. Raises
        ``AnkiConnectionError`` on any failure: a degraded empty set would
        silently classify the whole source deck as unknown-but-known-elsewhere
        and produce a wrong plan.
        """
        query = self._build_vocab_query() + f' -deck:"{escape_anki_search(deck)}"'
        return self._collect_first_field_forms(query)

    def invalidate_existing_vocabulary_cache(self) -> None:
        """Invalidate the session-scoped vocabulary cache.

        The next call to ``get_existing_vocabulary`` will re-query AnkiConnect.
        Call this after creating new cards or after a manual Anki sync so that
        the filter reflects the updated collection.
        """
        self._existing_vocab_cache = None
        self._reviewed_vocab_cache = None

    def forget_sent_dict_media(self) -> None:
        """Send dictionary images again: a new run may meet another collection."""
        self._media_store.forget_sent_dict_media()

    @property
    def _dict_media_uploaded(self) -> set[str]:
        """Dict-media srcs already shipped this run (owned by the media store)."""
        return self._media_store._dict_media_uploaded

    def _upload_dict_media_batch(self, word_data_list: list["CardPayload"]) -> None:
        """Batch-upload all dict-media assets referenced across the whole card batch.

        Delegates to :meth:`AnkiMediaStore.upload_dict_media`: srcs are cached
        only after a confirmed successful store (missing-on-disk srcs are
        cached deliberately so they are not retried on every card); a failed
        upload stays uncached so the next batch retries it.
        """
        self._media_store.upload_dict_media(word_data_list)

    def set_cancelled_check(self, cancelled: Callable[[], bool] | None) -> None:
        """Install the live Phase-5 cancellation predicate for one call."""
        self._cancelled_check = cancelled

    def _build_note(self, item: CardPayload, stored_files: set[str]) -> BuiltNote:
        """``build_note`` with this language's extra card-field keys attached.

        The one place the profile-derived key sets, content direction and card
        language tag meet the builder, so the dedup probe, the addibility probe
        and the submitted note are all mapped the same way.
        """
        return build_note(
            item,
            self.config,
            stored_files,
            extra_optional_keys=self._extra_optional_keys,
            extra_raw_html_keys=self._extra_raw_html_keys,
            content_direction=self._content_direction,
            content_lang=self._content_lang,
            card_lang=self._card_lang,
        )

    def create_cards_batch(
        self,
        word_data_list: list[CardPayload],
        progress_callback: ProgressCallback | None = None,
    ) -> list[int]:
        """Create multiple Anki cards in batches.

        Args:
            word_data_list: List of CardPayload objects to submit
            progress_callback: Optional callback for progress reporting

        Returns:
            Ordered note IDs successfully created and confirmed by AnkiConnect.
        """
        log_summary(
            logger,
            "Anki create cards",
            cards=len(word_data_list),
            deck=self.config.anki_deck_name,
            note_type=self.config.anki_note_type,
        )
        if not word_data_list:
            self._reset_last_run()
            log_summary(
                logger,
                "Anki create cards done",
                cards=0,
                created=0,
                not_created=0,
                media_failed=0,
                duplicates=0,
                bold_used=0,
                bold_fallback=0,
                failed_words=[],
                null_reasons=[],
            )
            return []

        self._reset_last_run()
        skipped_duplicates = 0
        probed_duplicates = 0
        all_created_ids: list[int] = []

        if progress_callback:
            progress_callback.on_start(
                len(word_data_list),
                QCoreApplication.translate("AnkiService", "Creating Anki cards"),
            )

        self._start_duplicate_run()
        own_check = self._checks_word_itself()

        not_created: dict[str, str] = {}
        if self._scan_is_narrowed():
            candidate_payloads, refused, scan_admitted = self._admit_against_scanned_vocabulary(word_data_list)
            skipped_duplicates = len(refused)
            not_created.update(dict.fromkeys(refused, "duplicate"))
        else:
            candidate_payloads = list(word_data_list)
            scan_admitted = [False] * len(candidate_payloads)
        probed_duplicates = skipped_duplicates

        # Create surviving notes in batches. AnkiConnect accepts arbitrary array
        # sizes; 100 cuts round-trips ~2x vs 50 with no observed errors on a
        # representative deck. Larger sizes (200+) show diminishing returns
        # because note construction time inside Anki dominates over HTTP.
        batch_size = 100
        total_created = 0
        # mined_forms of cards actually created (non-null id) this run, for the
        # incremental cache merge in the finally. Only created words are merged —
        # see the rationale there (F10).
        created_forms: list[str] = []
        # The rendered front of each created note that has its own (ko 學校
        # carded as 학교): the collection holds the front, not the mined form.
        created_fronts: list[str] = []
        created_lemmas: list[str] = []
        # "Cards silently not created" evidence: the words whose addNotes slot
        # came back null despite the duplicate probe clearing them, plus a
        # bounded sample of those payloads for the after-the-run explanation
        # probe. Without these the receipt only ever said how MANY cards were
        # missing, never which or why.
        failed_words: list[str] = []
        null_notes: list[dict] = []
        refusal_reasons: dict[str, str] = {}
        # Diagnostic counters for the bold path (Issue #20). Surface whether
        # the precomputed bolded strings actually made it to the note body,
        # so users who enable the option but see no bold can tell from the
        # log whether the parse populated the fields.
        bold_used = 0
        bold_fallback = 0
        media_store_failures = 0
        in_flight: list[str] = []
        cancelled_between_batches = False
        # Whether Anki reads the files of each card media folder seen this call by path.
        readable: dict[Path, bool] = {}
        # Notes the pre-add check refused, and the first such refusal.
        refused_by_check = 0
        first_refusal: _NotesRefused | None = None

        def settle(
            payloads: list[CardPayload], built: list[dict], note_ids: list[int | None], reason: str | None = None
        ) -> None:
            """Record what Anki made of *built*: ids align with *payloads*, None = not created.

            A None is a note the probe had cleared that Anki still didn't create
            (a duplicate that landed between probe and add, or a refusal), with
            Anki's *reason* when a note added on its own was refused. A
            duplicate or a reason-less null slot (usually a race duplicate) is
            folded into the skipped-duplicates count; a refusal with any other
            reason is not a duplicate and reaches the user as refused.
            """
            nonlocal skipped_duplicates, total_created
            total_created += sum(1 for nid in note_ids if nid is not None)
            for item, note, nid in zip(payloads, built, note_ids, strict=True):
                form = item.word.mined_form
                if nid is not None:
                    all_created_ids.append(nid)
                    created_forms.append(form)
                    created_lemmas.append(item.word.lemma)
                    if front := (item.extra_fields or {}).get(CARD_FRONT_KEY):
                        created_fronts.append(front)
                elif reason is not None and _DUPLICATE_ERROR_SUBSTRING in reason:
                    skipped_duplicates += 1
                    not_created[form] = "duplicate"
                else:
                    failed_words.append(form)
                    not_created[form] = "refused"
                    if reason is not None:
                        refusal_reasons[form] = reason
                    else:
                        skipped_duplicates += 1
                        if len(null_notes) < _NULL_SLOT_PROBE_NOTES:
                            # A sample for the after-the-run explanation probe; the
                            # probe itself must not run inside the loop (see below).
                            null_notes.append(note)

        # Persist progress even if a later batch raises. Earlier batches'
        # cards already exist in Anki; on a mid-run failure we must still
        # record their note IDs (so Undo works) and invalidate the now-stale
        # vocab cache before the error propagates — otherwise those cards are
        # orphaned with no record. The `finally` runs on success AND failure.
        try:
            for i in range(0, len(candidate_payloads), batch_size):
                if self._cancelled_check is not None and self._cancelled_check():
                    cancelled_between_batches = True
                    break

                candidate_batch = candidate_payloads[i : i + batch_size]
                batch_scan_admitted = scan_admitted[i : i + batch_size]
                # Probe each chunk only after the prior chunk's addNotes response.
                # A repeated first field crossing the 100-note boundary then sees
                # the first note in Anki and is rejected before any of its media is
                # uploaded. Scanned-vocabulary admission deliberately permits collection
                # duplicates, but still validates every locally admitted note with
                # duplicates allowed so bad fields fail before media side effects.
                probe_notes = [self._build_note(item, set()).note for item in candidate_batch]
                # A note Anki refuses here costs its own card, not the run, as
                # one refused at addNotes does.
                admitted_at = [k for k, admitted in enumerate(batch_scan_admitted) if admitted]
                probed_at = [k for k, admitted in enumerate(batch_scan_admitted) if not admitted]
                batch_refused: dict[int, str | None] = {}
                try:
                    self._validate_notes_addible([probe_notes[k] for k in admitted_at])
                except _NotesRefused as e:
                    first_refusal = first_refusal or e
                    batch_refused.update((admitted_at[k], reason) for k, reason in e.refusals.items())
                try:
                    probe_flags = self._probe_duplicates([probe_notes[k] for k in probed_at])
                except _NotesRefused as e:
                    first_refusal = first_refusal or e
                    probe_flags = e.duplicates
                    batch_refused.update((probed_at[k], reason) for k, reason in e.refusals.items())
                is_duplicate = [False] * len(candidate_batch)
                for k, duplicate in zip(probed_at, probe_flags, strict=True):
                    is_duplicate[k] = duplicate
                for k, reason in batch_refused.items():
                    form = candidate_batch[k].word.mined_form
                    failed_words.append(form)
                    not_created[form] = "refused"
                    if reason:
                        refusal_reasons[form] = reason
                refused_by_check += len(batch_refused)
                not_created.update(
                    (item.word.mined_form, "duplicate")
                    for item, duplicate in zip(candidate_batch, is_duplicate, strict=True)
                    if duplicate
                )
                addable_at = [k for k, duplicate in enumerate(is_duplicate) if not duplicate and k not in batch_refused]
                batch = [candidate_batch[k] for k in addable_at]
                batch_allow_duplicate = [batch_scan_admitted[k] for k in addable_at]
                batch_duplicates = sum(is_duplicate)
                skipped_duplicates += batch_duplicates
                probed_duplicates += batch_duplicates

                if not batch:
                    continue

                # Once per folder: does Anki read its files by path? Then that
                # media rides inside addNotes (_attach_card_media); the rest is
                # uploaded. Per folder, because a sandboxed Anki may read one (its
                # own media folder, a deck source's clips) and not another (/tmp),
                # and addNotes writes an unreadable file's error into the field.
                if samples := self._media_store.sample_card_media(batch, readable):
                    confirmed = self._media_store.store_by_path_only(samples)
                    readable.update((path.parent, name in confirmed) for name, path in samples.items())
                    logger.debug("Anki card media folders readable by path: %s", readable)

                # Upload only this confirmed-to-be-addable batch. A Stop after
                # it commits prevents every later batch's media and notes.
                entries: list[dict[str, list[dict]] | None]
                if any(readable.values()):
                    self._upload_dict_media_batch(batch)
                    entries, stored_files, failures = self._attach_card_media(batch, readable)
                    media_store_failures += failures
                else:
                    stored_files = self._store_media_files_batch(batch)
                    media_store_failures += self.last_media_store_failures
                    self._upload_dict_media_batch(batch)
                    entries = [None] * len(batch)

                # Build notes array for this batch (field mapping lives in
                # anki_note_builder).
                notes = []
                for item, item_entries, allow_duplicate in zip(batch, entries, batch_allow_duplicate, strict=True):
                    built = self._build_note(item, stored_files if item_entries is None else set())
                    if built.used_precomputed_bold:
                        bold_used += 1
                    if built.used_bold_fallback:
                        bold_fallback += 1
                    note = built.note
                    if item_entries:
                        note.update(item_entries)
                    # Scan-admitted, or judged on the word field: Anki's own
                    # check would compare the wrong field (_checks_word_itself).
                    if allow_duplicate or own_check:
                        note["options"] = {"allowDuplicate": True}
                    notes.append(note)

                # The request's words stay "uncertain" if it escapes (D30).
                in_flight = [item.word.mined_form for item in batch]
                try:
                    note_ids = self._submit_add_notes(notes)
                except AnkiActionError as e:
                    # Anki answered with an error and rolled the whole request
                    # back. Add the batch's notes one at a time, so a note Anki
                    # refuses costs one card instead of the run (Z-28). Each is
                    # settled as it lands: a connection lost part-way leaves the
                    # cards already made on record and only its own note uncertain.
                    log_summary(
                        logger,
                        "Anki refused a batch, adding its notes one at a time",
                        level=logging.WARNING,
                        notes=len(notes),
                        error=e.anki_error[:_NULL_REASON_CHARS],
                    )
                    for item, note in zip(batch, notes, strict=True):
                        in_flight = [item.word.mined_form]
                        note_id, reason = self._add_note_alone(note)
                        in_flight = []
                        settle([item], [note], [note_id], reason)
                else:
                    in_flight = []
                    # note_ids align positionally with `batch` (both derive from
                    # the same probe partition and addNotes is length-checked by
                    # _expect_list).
                    settle(batch, notes, note_ids)

                if progress_callback:
                    # Report the CUMULATIVE run total, never per-chunk figures:
                    # a per-batch "{batch_created}/{len(batch)}" reads as
                    # "100/100 cards done" on every full chunk regardless of
                    # the real run total (the reported Issue: misleading
                    # "Cards created: 100/100").
                    progress_callback.on_progress(
                        min(i + len(candidate_batch) + skipped_duplicates, len(word_data_list)),
                        tr_format(
                            QCoreApplication.translate("AnkiService", "Cards created: %1/%2"),
                            total_created,
                            len(word_data_list),
                        ),
                    )
            if first_refusal is not None and refused_by_check == len(candidate_payloads):
                # Every card refused before anything was added: the setup is wrong.
                raise first_refusal
        except AnkiBusyError:
            # Refused before the action ran: the words in flight were never submitted.
            in_flight = []
            raise
        finally:
            # Record whatever batches completed (all of them on success, the
            # earlier ones on a mid-run failure). Runs before the exception
            # re-raises.
            not_created.update(dict.fromkeys(in_flight, "uncertain"))
            self.last_not_created = not_created
            self.last_refusal_reasons = refusal_reasons
            self.last_created_note_ids = all_created_ids
            self.last_created_mined_forms = created_forms
            self.last_created_lemmas = created_lemmas
            self.last_skipped_duplicates = skipped_duplicates
            self.last_media_store_failures = media_store_failures
            # Incremental merge: if the cache is already populated, union the
            # mined_forms of cards actually CREATED this run into it, plus each
            # one's rendered front, so subsequent episodes (within the same batch
            # run) get a cheap cache hit instead of a full collection re-scan.
            # Only created words are merged — NOT every attempted word: a null
            # addNotes slot is usually a duplicate (already in the collection, and
            # thus already in the cache from the initial scan), but it can also be
            # a non-duplicate silent rejection (bad model/field) for a word that is
            # NOT in the collection. Merging those would wrongly mark them "known"
            # and filter them out of later batch items. When the cache is None
            # (not yet populated), leave it None so the next call scans normally.
            if self._existing_vocab_cache is not None:
                for form in (*created_forms, *created_fronts):
                    key = self._dedup_key(form)
                    if key and self._is_target_script(key):
                        self._existing_vocab_cache.add(key)

        if progress_callback and not cancelled_between_batches:
            progress_callback.on_complete()
        if skipped_duplicates > 0:
            logger.info(
                "%d note(s) were not created (likely already in your collection).",
                skipped_duplicates,
            )
        if self.config.bold_target_in_sentence and word_data_list:
            logger.info(
                "bold_target_in_sentence=on: precomputed bold used on %d/%d cards (escape fallback: %d)",
                bold_used,
                len(word_data_list),
                bold_fallback,
            )
        # Ask AnkiConnect why, but only for the report this exists to serve: a
        # run that submitted notes and created NOTHING. One read-only request,
        # after every batch is done, on a run that already produced no cards -
        # so it cannot slow a working run, cannot multiply across batches, and
        # cannot interleave with the writes above. A partial run keeps
        # `failed_words` alone; the words are enough to find the cards by hand.
        null_reasons = Counter(reason[:_NULL_REASON_CHARS] for reason in refusal_reasons.values())
        if null_notes and total_created == 0 and not cancelled_between_batches:
            null_reasons.update(self._explain_null_slots(null_notes))
        log_summary(
            logger,
            "Anki create cards done",
            cards=len(word_data_list),
            created=total_created,
            not_created=skipped_duplicates,
            media_failed=self.last_media_store_failures,
            duplicates=probed_duplicates,
            bold_used=bold_used,
            bold_fallback=bold_fallback,
            failed_words=capped(failed_words, _FAILED_WORDS_LOGGED),
            null_reasons=capped(
                (f"{count}x{reason}" for reason, count in null_reasons.most_common()),
                _FAILED_WORDS_LOGGED,
            ),
        )
        return list(all_created_ids)

    def duplicate_fronts(self, word_data_list: list[CardPayload]) -> set[str]:
        """The mined forms :meth:`create_cards_batch` would refuse as duplicates, adding nothing.

        The ``--api`` dry run's duplicate check, the branch create_cards_batch
        takes: scanned-vocabulary admission when it applies (those notes are then
        added with duplicates allowed, never probed), else the per-note probe,
        whose note options keep ``allow_duplicate_cards``' deck scope, judged on
        the word field when the word is not the note type's first field. Raises
        ``AnkiConnectionError`` when Anki does not answer.
        """
        self._start_duplicate_run()
        if self._scan_is_narrowed():
            candidates, refused, scan_admitted = self._admit_against_scanned_vocabulary(word_data_list)
        else:
            candidates, refused, scan_admitted = list(word_data_list), [], [False] * len(word_data_list)
        probed = [item for item, admitted in zip(candidates, scan_admitted, strict=True) if not admitted]
        notes = [self._build_note(item, set()).note for item in probed]
        try:
            flags = self._probe_duplicates(notes) if notes else []
        except _NotesRefused as e:
            # create_cards_batch leaves a refused card out and goes on: the rest keep their verdict.
            flags = e.duplicates
        return set(refused) | {item.word.mined_form for item, dup in zip(probed, flags, strict=True) if dup}

    def _reset_last_run(self) -> None:
        """Clear the per-call receipts before a new ``create_cards_batch`` run."""
        self.last_created_note_ids = []
        self.last_created_mined_forms = []
        self.last_created_lemmas = []
        self.last_skipped_duplicates = 0
        self.last_media_store_failures = 0
        self.last_not_created = {}
        self.last_refusal_reasons = {}

    def _admit_against_scanned_vocabulary(
        self, word_data_list: list[CardPayload]
    ) -> tuple[list[CardPayload], list[str], list[bool]]:
        """Admit payloads whose first field is absent from the scanned vocabulary.

        Returns the admitted payloads, in order, the refused payloads' mined
        forms, and per admitted payload whether the scan admitted it. A first
        field outside the mining language's script (vi ``mua``) never reaches
        the scan, so its absence there proves nothing: it is passed on to the
        per-note duplicate probe instead, with Anki's duplicate rule in force.
        """
        # The normal Phase-2 admission query deliberately leaves out the
        # excluded decks and, when ignored, all-suspended notes. Reuse that same answer here, then allow admitted notes past
        # Anki's collection-wide duplicate rule. Keep a local seen set so
        # one run still submits a given first field at most once.
        # This answer authorizes bypassing Anki's collection-wide duplicate
        # rule, so a failed scan raises rather than reading as an empty one.
        existing = self.get_existing_vocabulary()
        seen: set[str] = set()
        candidate_payloads: list[CardPayload] = []
        refused: list[str] = []
        scan_admitted: list[bool] = []
        for item in word_data_list:
            note = self._build_note(item, set()).note
            fields = note.get("fields") or {}
            first_value = next(iter(fields.values()), "")
            key = self._dedup_key(first_value if isinstance(first_value, str) else "")
            duplicate = bool(key and (key in existing or key in seen))
            if duplicate:
                refused.append(item.word.mined_form)
            else:
                candidate_payloads.append(item)
                scan_admitted.append(not key or self._is_target_script(key))
            if key:
                seen.add(key)
        return candidate_payloads, refused, scan_admitted

    def _submit_add_notes(self, notes: list[dict]) -> list[int | None]:
        """POST one ``addNotes`` request under the D30 write-state guard.

        ``post_action`` raises ``AnkiConnectionError`` for connection failures,
        transport errors, and AnkiConnect-side error payloads. ``_expect_list``
        enforces the addNotes contract: a list of exactly ``len(notes)`` slots,
        each an id (int) or null (None). Callers zip the slots positionally
        against ``notes``, so that length check is load-bearing.
        """
        # Note-write provenance (D30). From the moment the request
        # leaves this process until a VALIDATED response comes back,
        # the honest answer is "we cannot tell": a dropped
        # connection or an unreadable body may well have created the
        # notes. Anything that escapes between these two lines
        # therefore leaves NOTE_WRITE_UNCERTAIN behind, which blocks
        # automatic retry. Only the validated response downgrades it
        # again — and only back to what held BEFORE this batch, so a
        # later all-duplicate batch cannot erase an earlier batch's
        # confirmed write. So does an error ANSWER (AnkiActionError):
        # AnkiConnect rolls the whole request back before it answers
        # with one, so Anki holds none of its notes. And so does a busy
        # refusal (AnkiBusyError), sent before the action runs.
        state_before_request = self.anki_write_state
        self.anki_write_state = AnkiWriteState.NOTE_WRITE_UNCERTAIN
        logger.debug("Anki write state: %s", self.anki_write_state.value)
        try:
            reply = post_action(
                self.config.ankiconnect_url,
                "addNotes",
                params={"notes": notes},
                timeout=_add_notes_timeout(notes),
            )
        except (AnkiActionError, AnkiBusyError):
            self.anki_write_state = state_before_request
            raise
        note_ids = _expect_list(reply, "addNotes", len(notes), (int, type(None)))
        if any(nid is not None for nid in note_ids):
            self.anki_write_state = AnkiWriteState.NOTE_WRITE_CONFIRMED
        else:
            self.anki_write_state = state_before_request
        logger.debug("Anki write state: %s", self.anki_write_state.value)
        return note_ids

    def _add_note_alone(self, note: dict) -> tuple[int | None, str | None]:
        """Add one note with ``addNote``: its id, or None and Anki's reason when it refuses.

        For a batch whose ``addNotes`` Anki answered with an error and rolled
        back: its notes go one at a time, so one refusal costs one card.
        ``addNote``, not a one-note ``addNotes``, because it answers with Anki's
        own message on every AnkiConnect build (``addNotes`` wraps it in a
        list, or older builds answer a bare null). Same write-state guard as
        :meth:`_submit_add_notes`; a dropped connection or an unreadable reply
        raises with the state left uncertain, a busy Anki with it restored.
        """
        state_before_request = self.anki_write_state
        self.anki_write_state = AnkiWriteState.NOTE_WRITE_UNCERTAIN
        try:
            note_id = post_action(
                self.config.ankiconnect_url, "addNote", params={"note": note}, timeout=_add_notes_timeout([note])
            )
        except AnkiActionError as e:
            self.anki_write_state = state_before_request
            return None, e.anki_error
        except AnkiBusyError:
            self.anki_write_state = state_before_request
            raise
        if note_id is None:
            self.anki_write_state = state_before_request
            return None, None
        if not isinstance(note_id, int) or isinstance(note_id, bool):
            raise AnkiConnectionError("Anki sent an unusable reply.")
        self.anki_write_state = AnkiWriteState.NOTE_WRITE_CONFIRMED
        return note_id, None

    def add_notes_raw(self, notes: list[dict]) -> list[int | None]:
        """POST caller-built note dicts via ``addNotes`` in chunks of 100.

        Unlike :meth:`create_cards_batch`, the caller owns every part of the
        payload — ``deckName``, ``modelName``, ``fields``, ``tags``,
        ``options`` (the Deck Filter tool copies scan-time notes verbatim into
        a new deck). No duplicate probe and no media upload happen here; a
        same-collection copy's ``<img>``/``[sound:]`` refs already resolve.

        Returns ids positionally aligned with ``notes`` (``None`` = not
        created). A chunk Anki answers with an error was rolled back whole, so
        its notes go one at a time and a refused one costs only itself; the
        reasons are logged. Write provenance mirrors ``create_cards_batch``: the state
        is ``NOTE_WRITE_UNCERTAIN`` while a chunk is in flight (and stays so
        if the request escapes), ``NOTE_WRITE_CONFIRMED`` once any id comes
        back non-null, else restored to what held before the chunk.
        """
        log_summary(logger, "Anki add raw notes", notes=len(notes))
        results: list[int | None] = []
        refusals: Counter[str] = Counter()
        batch_size = 100
        for i in range(0, len(notes), batch_size):
            chunk = notes[i : i + batch_size]
            try:
                results.extend(self._submit_add_notes(chunk))
            except AnkiActionError:
                for note in chunk:
                    note_id, reason = self._add_note_alone(note)
                    results.append(note_id)
                    if reason is not None:
                        refusals[reason[:_NULL_REASON_CHARS]] += 1
        log_summary(
            logger,
            "Anki add raw notes done",
            notes=len(notes),
            created=sum(1 for nid in results if nid is not None),
            refused=capped((f"{count}x{reason}" for reason, count in refusals.most_common()), _FAILED_WORDS_LOGGED),
        )
        return results

    @staticmethod
    def _strip_note_for_probe(note: dict, first_field: str | None) -> dict:
        """Return a shallow clone of ``note`` keeping its word and the note type's first field.

        Ported from Yomitan ``Backend._stripNotesArray``
        (``ext/js/background/backend.js``, upstream e2ed450). Anki dedups on the
        first field only, so shipping the rest — definition/glossary fields can
        carry megabytes of rendered HTML — just to ask "is this a duplicate?"
        wastes bandwidth and AnkiConnect time. ``build_note`` emits the word
        field first and it stays first here, so :meth:`_word_value` names the
        word. ``first_field`` is the note type's own first field
        (:meth:`_start_duplicate_run`); when the word is mapped elsewhere it is
        kept too, or Anki would call every probe empty. ``None`` (no run read
        it) or the word's own field keeps the word alone.
        """
        stripped = _without_media(note)
        fields = note.get("fields") or {}
        kept = dict.fromkeys(name for name in (next(iter(fields), None), first_field) if name)
        stripped["fields"] = {name: fields.get(name, "") for name in kept}
        return stripped

    @staticmethod
    def _word_value(note: dict) -> str:
        """The card front of a built or probe note — the word every rejection must name.

        ``build_note`` emits the word field first and :meth:`_strip_note_for_probe`
        keeps it first, so a note's first field value is the spelling the user
        sees on the card, wherever the note type puts that field.
        """
        fields = note.get("fields") or {}
        return str(next(iter(fields.values()), ""))

    def _post_probe_with_retry(self, action: str, params: dict, timeout: int) -> object:
        """``post_action`` for the read-only duplicate probes, with bounded retry.

        Retries ONLY source-proven transient transport failures
        (:func:`is_transient_anki_transport_error`: a connection drop or a
        timeout, i.e. Anki busy) — an AnkiConnect-side payload error such as
        "unsupported action" re-raises on the first attempt so the callers'
        fallback branches fire unchanged. Safe precisely because these probes
        write nothing; never route ``addNotes`` (or any other write) through
        here — replaying a write could duplicate cards (D30).

        The between-attempt wait sleeps in 1s slices checking
        ``self._cancelled_check`` so Stop lands promptly instead of sitting out
        the delay.
        """
        for attempt in range(1, _PROBE_ATTEMPTS + 1):
            try:
                return post_action(self.config.ankiconnect_url, action, params=params, timeout=timeout)
            except AnkiConnectionError as e:
                cancelled = self._cancelled_check is not None and self._cancelled_check()
                if not is_transient_anki_transport_error(e) or attempt == _PROBE_ATTEMPTS or cancelled:
                    raise
                logger.warning(
                    "Anki probe transient failure, retrying: action=%s attempt=%d/%d error=%s",
                    action,
                    attempt,
                    _PROBE_ATTEMPTS,
                    type(e.__cause__).__name__,
                )
                deadline = time.monotonic() + _PROBE_RETRY_DELAY_S
                while time.monotonic() < deadline:
                    if self._cancelled_check is not None and self._cancelled_check():
                        raise
                    time.sleep(min(1.0, max(0.0, deadline - time.monotonic())))
        raise AssertionError("unreachable: every attempt returns or raises")

    def _explain_null_slots(self, notes: list[dict]) -> Counter[str]:
        """Count AnkiConnect's own reasons for refusing *notes*; never raise.

        Diagnostic only, for the ``Anki create cards done`` receipt: a null
        ``addNotes`` slot for a note the duplicate probe had cleared is the
        "cards silently not created" report, and the per-note error string is
        the only thing that separates a raced duplicate from a bad field
        mapping. Read-only (``canAddNotesWithErrorDetail`` writes nothing), sent
        at most once per run - after every batch, only when the run created
        nothing - with a short timeout and no retry. Every failure, including an
        older AnkiConnect that lacks the action, degrades to an empty counter so
        the receipt still prints.
        """
        reasons: Counter[str] = Counter()
        if not notes:
            return reasons
        try:
            result = post_action(
                self.config.ankiconnect_url,
                "canAddNotesWithErrorDetail",
                params={"notes": [_without_media(note) for note in notes]},
                timeout=_NULL_SLOT_PROBE_TIMEOUT_S,
            )
        except Exception as e:  # noqa: BLE001 — bucket diagnostic probe: evidence is optional, the run is not
            logger.debug(
                "Anki null-slot probe unavailable: notes=%d exc=%s error=%s",
                len(notes),
                type(e).__name__,
                e,
            )
            return reasons
        if not isinstance(result, list):
            return reasons
        for item in result:
            if not isinstance(item, dict):
                continue
            error = item.get("error")
            if isinstance(error, str) and error:
                reasons[error[:_NULL_REASON_CHARS]] += 1
            elif item.get("canAdd") is True:
                # Addable now, refused a moment ago: the collection changed
                # under the run (a concurrent sync, or Anki's own dedup).
                reasons["addable on re-probe"] += 1
        return reasons

    def _probe_duplicates(self, notes: list[dict]) -> list[bool]:
        """Return, per note, whether AnkiConnect would reject it as a duplicate.

        Ported from Yomitan ``Backend.partitionAddibleNotes`` /
        ``_findDuplicates`` (``ext/js/background/backend.js``) and
        ``AnkiConnect.canAddNotesWithErrorDetail``
        (``ext/js/comm/anki-connect.js``), upstream e2ed450. Sends first-field-only
        clones with ``allowDuplicate: False`` (merged over each note's own
        options, e.g. ``duplicateScope``) so ``canAdd`` reflects duplicate status,
        then classifies a note as a duplicate iff its per-note error contains the
        literal duplicate substring. Any OTHER non-null error (an empty first
        field, a bad field mapping) is surfaced as a :class:`_NotesRefused`
        rather than silently miscounted as a duplicate — the core fix over the old
        null-slot inference. On an older AnkiConnect without
        ``canAddNotesWithErrorDetail`` (top-level "unsupported action"), falls back
        to two diffed ``canAddNotes`` calls.

        A note that leaves ``allowDuplicate`` off and repeats the front of an
        earlier note in the same call is a duplicate too. ``canAdd`` judges
        each note against the collection alone, but ``addNotes`` adds in order
        and rolls the whole request back on one in-request duplicate. Two mined
        forms can share a front: ko sends 學校 with the hangul front 학교 beside
        a mined 학교.

        A run whose word is not the note type's first field
        (:meth:`_checks_word_itself`) judges duplicates on the word field
        instead (:meth:`_word_field_duplicates`) and asks Anki only whether the
        rest are valid, so a real refusal still surfaces before any media
        upload.

        Raises:
            _NotesRefused: Anki turned away one or more notes that are not duplicates.
            AnkiConnectionError: connection/transport failure or a malformed response.
        """
        logger.debug("Anki duplicate probe: notes=%d", len(notes))
        if not notes:
            logger.debug("Anki duplicate probe done: duplicates=%d", 0)
            return []

        if self._checks_word_itself():
            flags = self._word_field_duplicates(notes)
            kept = [k for k, duplicate in enumerate(flags) if not duplicate]
            try:
                self._validate_notes_addible([notes[k] for k in kept])
            except _NotesRefused as e:
                refusals = {kept[k]: reason for k, reason in e.refusals.items()}
                raise _NotesRefused(self._word_value(notes[min(refusals)]), flags, refusals) from None
            logger.debug("Anki duplicate probe done: duplicates=%d word_field=true", sum(flags))
            return flags

        stripped = [self._strip_note_for_probe(note, self._first_field) for note in notes]
        # Flip allowDuplicate off (Yomitan notesNoDuplicatesAllowed) so a
        # duplicate reports canAdd=false with the duplicate error; keep the note's
        # own options otherwise. Normal-path notes carry no options, so this is
        # AnkiConnect's default anyway; an allow_duplicate_cards note keeps
        # duplicateScope.
        no_dup = [{**note, "options": {**note.get("options", {}), "allowDuplicate": False}} for note in stripped]

        try:
            result = _expect_list(
                self._post_probe_with_retry(
                    "canAddNotesWithErrorDetail",
                    params={"notes": no_dup},
                    timeout=60,
                ),
                "canAddNotesWithErrorDetail",
                len(notes),
                dict,
            )
        except AnkiConnectionError as e:
            if _UNSUPPORTED_ACTION_SUBSTRING in str(e).lower():
                logger.debug(
                    "Anki duplicate probe fallback: reason=unsupported_action error_type=%s",
                    type(e).__name__,
                )
                fallback_result = self._mark_repeated_fronts(
                    stripped, self._probe_duplicates_fallback(stripped, no_dup)
                )
                logger.debug("Anki duplicate probe done: duplicates=%d", sum(fallback_result))
                return fallback_result
            raise

        is_duplicate: list[bool] = []
        refused: dict[int, str | None] = {}
        for i, item in enumerate(result):
            error = item.get("error")
            if not isinstance(error, str):
                # canAdd=true (error null): addable, not a duplicate.
                is_duplicate.append(False)
            elif _DUPLICATE_ERROR_SUBSTRING in error:
                is_duplicate.append(True)
            else:
                # A genuine, non-duplicate rejection: surface it instead of
                # mislabeling it a duplicate and silently dropping the card.
                logger.debug(
                    "Anki duplicate probe rejected: index=%d can_add=%s error=%s",
                    i,
                    item.get("canAdd"),
                    error,
                )
                is_duplicate.append(False)
                refused[i] = error
        is_duplicate = self._mark_repeated_fronts(stripped, is_duplicate)
        if refused:
            raise _NotesRefused(self._word_value(no_dup[min(refused)]), is_duplicate, refused)
        logger.debug("Anki duplicate probe done: duplicates=%d", sum(is_duplicate))
        return is_duplicate

    def _mark_repeated_fronts(self, notes: list[dict], is_duplicate: list[bool]) -> list[bool]:
        """``is_duplicate`` with every repeat of an earlier note's front marked too.

        Only for a note that leaves ``allowDuplicate`` off, read from the note's
        own options: that flag is what decides the rollback. With it on
        (allow_duplicate_cards, whose repeats phase 2 deliberately keeps)
        addNotes creates the repeat instead of failing the request.

        Keyed by ``_dedup_key``, the fold every other dedup site uses (S3).
        It is broader than Anki's checksum, but safe here: without duplicates
        allowed, phase 2's word-identity fold has already merged any two words
        it would join (de Hund/hund), so they never meet in one probe.
        """
        seen: set[str] = set()
        marked: list[bool] = []
        for note, duplicate in zip(notes, is_duplicate, strict=True):
            front = self._dedup_key(self._word_value(note))
            allowed = bool((note.get("options") or {}).get("allowDuplicate"))
            marked.append(duplicate or (front in seen and not allowed))
            if front:
                seen.add(front)
        return marked

    def _word_field_duplicates(self, notes: list[dict]) -> list[bool]:
        """Per note, whether its word is already carded: Anki's duplicate rule on the word field.

        Against :meth:`_word_field_forms`, read once per run, keyed by
        ``_dedup_key`` like every other dedup site, then with
        :meth:`_mark_repeated_fronts` for repeats inside ``notes``. A word let
        through counts as carded for the rest of the run unless its note allows
        duplicates, as Anki would have seen it land before the next batch.
        """
        if self._carded_word_forms is None:
            self._carded_word_forms = self._word_field_forms()
        carded = self._carded_word_forms
        keys = [self._dedup_key(self._word_value(note)) for note in notes]
        flags = self._mark_repeated_fronts(notes, [bool(key) and key in carded for key in keys])
        for note, key, duplicate in zip(notes, keys, flags, strict=True):
            if key and not duplicate and not (note.get("options") or {}).get("allowDuplicate"):
                carded.add(key)
        return flags

    def _validate_notes_addible(self, notes: list[dict]) -> None:
        """Raise :class:`_NotesRefused` if any first-field-only note is invalid with duplicates allowed."""
        if not notes:
            return

        stripped = [self._strip_note_for_probe(note, self._first_field) for note in notes]
        dup_allowed = [{**note, "options": {**note.get("options", {}), "allowDuplicate": True}} for note in stripped]
        refused: dict[int, str | None] = {}
        try:
            result = _expect_list(
                self._post_probe_with_retry(
                    "canAddNotesWithErrorDetail",
                    params={"notes": dup_allowed},
                    timeout=60,
                ),
                "canAddNotesWithErrorDetail",
                len(notes),
                dict,
            )
        except AnkiConnectionError as e:
            if _UNSUPPORTED_ACTION_SUBSTRING not in str(e).lower():
                raise
            addible = _expect_list(
                self._post_probe_with_retry(
                    "canAddNotes",
                    params={"notes": dup_allowed},
                    timeout=60,
                ),
                "canAddNotes",
                len(notes),
                bool,
            )
            refused = {index: None for index, can_add in enumerate(addible) if not can_add}
        else:
            for index, item in enumerate(result):
                error = item.get("error")
                if error is not None or item.get("canAdd") is not True:
                    refused[index] = error if isinstance(error, str) and error else None
        if refused:
            raise _NotesRefused(self._word_value(dup_allowed[min(refused)]), [False] * len(notes), refused)

    def _probe_duplicates_fallback(self, stripped: list[dict], no_dup: list[dict]) -> list[bool]:
        """Classify duplicates via two diffed ``canAddNotes`` calls.

        Ported from Yomitan ``Backend._findDuplicatesFallback``
        (``ext/js/background/backend.js``, upstream e2ed450), used when the newer
        ``canAddNotesWithErrorDetail`` is unavailable. A note is a duplicate iff it
        is addable with duplicates allowed but not with duplicates disallowed.
        ``stripped`` carries each note's own options, which for the normal mining
        path omit ``allowDuplicate`` — so, unlike upstream (whose notes default it
        on), we force ``allowDuplicate: True`` on the duplicates-allowed arm to
        make the diff meaningful.
        """
        logger.debug("Anki duplicate fallback probe: notes=%d", len(stripped))
        dup_allowed = [{**note, "options": {**note.get("options", {}), "allowDuplicate": True}} for note in stripped]
        with_dup = _expect_list(
            self._post_probe_with_retry(
                "canAddNotes",
                params={"notes": dup_allowed},
                timeout=60,
            ),
            "canAddNotes",
            len(stripped),
            bool,
        )
        without_dup = _expect_list(
            self._post_probe_with_retry(
                "canAddNotes",
                params={"notes": no_dup},
                timeout=60,
            ),
            "canAddNotes",
            len(no_dup),
            bool,
        )
        is_duplicate = [w != wo for w, wo in zip(with_dup, without_dup, strict=True)]
        logger.debug("Anki duplicate fallback probe done: duplicates=%d", sum(is_duplicate))
        return is_duplicate

    def upload_dict_media(self, html_fields: list[str]) -> dict[str, str]:
        """Upload the dict-media files the HTML references; return ``{src: confirmed name}``.

        HTML-oriented sibling of :meth:`_upload_dict_media_batch`, for callers
        that hold field values rather than cards (Card Backfill). A referenced
        src absent from the result was not stored.
        """
        return self._media_store.upload_dict_media_srcs(html_fields)

    def store_media_files(self, paths_by_filename: dict[str, Path]) -> dict[str, str]:
        """Upload loose media files; return ``{sent name: confirmed name}``.

        Path-oriented sibling of the ``CardPayload``-oriented
        :meth:`_store_media_files_batch`, for callers that hold files rather
        than cards (Card Backfill). Names are content-addressed, so a file
        mining already uploaded resolves to the same media entry rather than a
        duplicate. A name absent from the result was not stored.
        """
        logger.debug("Anki store media files: files=%d", len(paths_by_filename))
        stored = self._media_store.store_files(paths_by_filename)
        logger.debug("Anki store media files done: stored=%d", len(stored))
        return stored

    def replace_media_files(self, paths_by_filename: Mapping[str, Path]) -> set[str]:
        """Replace media files under their exact names; return the names Anki confirmed.

        For clips notes already reference (the Volume tool), where
        :meth:`store_media_files` would store a renamed copy beside the old one.
        """
        return self._media_store.replace_files(paths_by_filename)

    def retrieve_media_files(self, filenames: Sequence[str]) -> dict[str, bytes]:
        """Read media files back from Anki in one request; a missing file is absent from the answer."""
        return self._media_store.retrieve_files(filenames)

    def _attach_card_media(
        self, batch: list[CardPayload], readable: Mapping[Path, bool]
    ) -> tuple[list[dict[str, list[dict]] | None], set[str], int]:
        """Card media of one batch as note-level ``addNotes`` entries, where that changes no field.

        The current AnkiConnect lists the whole media folder once per
        ``storeMediaFile`` but once per ``addNotes`` request for the media the
        notes carry: on a 76k-file collection 0.33 s a file against ~1 s for a
        whole batch. A payload takes that route only when it provably ends up
        with the field text :meth:`_build_note` writes after an upload: every
        file sits in a folder Anki reads by path (``readable``), every
        file name needs no HTML escaping (the current AnkiConnect escapes
        refs, 24.7.25.0 does not, ours escapes only the picture), and its
        entries, replayed in AnkiConnect's order onto the note built without
        media, give exactly that note (two keys on one field, a ref that
        changes under ``defuse_cloze``, … do not). Every other payload's media
        is uploaded as before.

        Writes the stored names back onto each ``MediaData`` as
        :meth:`AnkiMediaStore.store_batch` does. Returns per payload its
        ``{kind: [entry]}`` (``None``: its note references the uploaded names
        in ``stored_files``), the names uploaded that way, and how many files
        could be neither attached nor uploaded (counted as ``store_batch``
        counts them).
        """
        store = self._media_store
        paths_by_filename, refs, vanished = store.collect_card_media(batch)
        names = store.content_addressed(paths_by_filename)
        plans: list[dict[str, list[dict]] | None] = []
        # Each payload's (attribute, pre-hash name) pairs, read before any name is written back.
        item_files: list[list[tuple[str, str]]] = []
        attached: set[str] = set()
        uploads: dict[str, Path] = {}
        for item in batch:
            entries: dict[str, list[dict]] = {}
            final: dict[str, Any] = {}
            by_path = True
            for field_key, fn_attr, _path_attr in _MEDIA_FIELD_ATTRS:
                field = self.config.anki_fields.get(field_key)
                orig = getattr(item.media, fn_attr)
                if not field or orig not in names:
                    continue
                final[fn_attr] = names[orig]
                by_path = by_path and readable.get(paths_by_filename[orig].parent, False)
                entry = {"path": str(paths_by_filename[orig].absolute()), "filename": names[orig], "fields": [field]}
                entries.setdefault("picture" if field_key == "picture" else "audio", []).append(entry)
            uploaded = replace(item, media=replace(item.media, **final))
            expected = self._build_note(uploaded, set(final.values())).note["fields"]
            bare = self._build_note(item, set()).note["fields"]
            files = [
                (fn_attr, getattr(item.media, fn_attr))
                for field_key, fn_attr, _path_attr in _MEDIA_FIELD_ATTRS
                if self.config.anki_fields.get(field_key) and getattr(item.media, fn_attr) in refs
            ]
            item_files.append(files)
            if (
                by_path
                and all(html.escape(name) == name for name in final.values())
                and replay_note_media(bare, entries) == expected
            ):
                plans.append(entries)
                attached.update(orig for _attr, orig in files if orig in names)
            else:
                plans.append(None)
                uploads.update((orig, paths_by_filename[orig]) for _attr, orig in files if orig in paths_by_filename)

        rename = store.store_files(uploads) if uploads else {}
        for item, plan, files in zip(batch, plans, item_files, strict=True):
            confirmed = names if plan is not None else rename
            for fn_attr, orig in files:
                if orig in confirmed:
                    setattr(item.media, fn_attr, confirmed[orig])
        failures = len(vanished) + sum(1 for orig in paths_by_filename if orig not in rename and orig not in attached)
        logger.debug(
            "Anki card media inside addNotes: notes=%d attached=%d uploaded=%d failed=%d",
            sum(plan is not None for plan in plans),
            len(attached),
            len(rename),
            failures,
        )
        return plans, set(rename.values()), failures

    def _store_media_files_batch(
        self,
        word_data_list: list[CardPayload],
    ) -> set[str]:
        """Store card media (screenshots/audio) via the media store.

        Delegates to :meth:`AnkiMediaStore.store_batch` (chunked ``multi``
        POSTs with a per-file fallback) and mirrors its failure count onto
        ``self.last_media_store_failures`` so callers can surface it to the
        user instead of silently creating cards with empty media fields.

        Args:
            word_data_list: List of CardPayload objects whose media should be uploaded

        Returns:
            Set of filenames that were successfully stored
        """
        logger.debug("Anki store media files: cards=%d", len(word_data_list))
        stored = self._media_store.store_batch(word_data_list)
        self.last_media_store_failures = self._media_store.last_store_failures
        logger.debug(
            "Anki store media files done: files=%d failed=%d",
            len(stored),
            self.last_media_store_failures,
        )
        return stored

    def delete_notes(self, note_ids: list[int]) -> int:
        """Delete notes from Anki by their IDs.

        Note: AnkiConnect's deleteNotes action does not report per-note
        success/failure, so this returns the number of notes *requested*
        for deletion, not a verified count.

        Args:
            note_ids: List of Anki note IDs to delete

        Returns:
            Number of notes requested for deletion (assumes all succeeded
            if no error was raised)

        Raises:
            AnkiConnectionError: On any AnkiConnect failure — connection
                refused, transport error, JSON parse failure, or an error
                payload in the ``deleteNotes`` response.
        """
        log_summary(logger, "Anki delete notes", notes=len(note_ids))
        if not note_ids:
            log_summary(logger, "Anki delete notes done", notes=0)
            return 0

        post_action(
            self.config.ankiconnect_url,
            "deleteNotes",
            params={"notes": note_ids},
            timeout=30,
        )
        self.invalidate_existing_vocabulary_cache()
        deleted = len(note_ids)
        log_summary(logger, "Anki delete notes done", notes=deleted)
        return deleted
