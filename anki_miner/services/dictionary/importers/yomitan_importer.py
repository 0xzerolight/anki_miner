"""Yomitan zip → SQLite index importer."""

from __future__ import annotations

import html
import itertools
import json
import logging
import marshal
import os
import re
import shutil
import tempfile
import time
import zipfile
from collections import Counter, deque
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from dataclasses import field as dataclass_field
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, TypeVar

from anki_miner.exceptions import AlreadyInstalledError, SetupError, raise_if_cancelled
from anki_miner.languages._spaced.form_of import NON_LEMMA_TAG
from anki_miner.services._sqlite_index import (
    language_identity,
    read_slot_language,
    resolve_auto_store_id,
    write_ownership_marker,
)
from anki_miner.services._staging import claim_managed_slot, promote_staged_dir, repair_managed_slot
from anki_miner.services.dictionary.schema_validation import (
    ensure_bank_array,
    is_valid_term_bank_entry,
)
from anki_miner.services.dictionary.storage import (
    SCHEMA_VERSION,
    ContentCodec,
    DictRow,
    TagMeta,
    build_content_dict,
    bulk_insert,
    create_index,
    create_lookup_indexes,
    write_meta,
    write_tags,
)
from anki_miner.services.dictionary.yomitan_renderer import (
    dict_media_safe_basename,
    render_glossary_entry,
)
from anki_miner.services.dictionary.zip_safety import (
    extract_members,
    raise_if_index_nested,
    read_member,
    validate_zip_safe,
)
from anki_miner.utils.logging_ext import capped, log_summary
from anki_miner.utils.slug import slugify
from anki_miner.utils.timing import timed_phase

if TYPE_CHECKING:
    from concurrent.futures import Executor, Future

logger = logging.getLogger(__name__)

ProgressFn = Callable[[int, int, str], None]
# (banks_done, bank_total) as each term bank is consumed. Separate from
# ``ProgressFn`` because that contract is deliberately indeterminate during the
# load — the ROW total is unknown until the last bank is parsed, so batch events
# report ``total == 0``. The BANK count is known before the first bank opens,
# which is the only determinate denominator this import has. Consumers whose
# progress UI cannot render a running count without a fraction use this.
BankProgressFn = Callable[[int, int], None]

# Insert-phase ``progress`` calls report (current, total) in units of
# ``_PROGRESS_SCALE`` per term bank rather than raw bank counts: within a
# bank, ``bank_yielded / bank_size`` supplies a sub-bank fraction, so a
# single-bank dict no longer sits at 0% for the whole insert and then jumps
# to 100%. See ``on_insert_progress`` in ``import_yomitan_zip``.
_PROGRESS_SCALE = 1000

# index.json is a tiny metadata file (title, revision, format, a handful of
# scalar fields). Cap how much we ever pull into memory when *peeking* at a zip
# the user picked for a reimport slot (derive_dict_id_from_zip), so a small zip
# carrying a multi-GB highly-compressible index.json cannot OOM the process.
# The full-import path is already protected by validate_zip_safe's total-size
# cap before extraction; this guards the peek path that bypasses it. 8 MiB is
# orders of magnitude beyond any legitimate index.json.
MAX_INDEX_JSON_BYTES = 8 * 1024 * 1024

# How many concrete member identifiers ("term_bank_3.json#41", "svg/x.eps") the
# single skipped-rows WARNING carries. Enough to see the shape of the problem —
# one bad bank, one bad media folder — without the line growing with the size of
# a broken dictionary. A count is the answer to "how many"; the examples are the
# answer to "which one do I open".
_SKIP_EXAMPLE_LIMIT = 20


def _record_skip(skipped: Counter[str], examples: list[str], kind: str, member: str) -> None:
    """Count one skipped input under ``kind``, keeping bounded examples.

    Per-row logging is forbidden here: a dictionary with a million malformed
    rows would write a million lines. Every skip site funnels through this, and
    the totals are reported once by the caller's summary.
    """
    skipped[kind] += 1
    if len(examples) < _SKIP_EXAMPLE_LIMIT:
        examples.append(member)


# The renderer escapes every attribute value (``>`` becomes ``&gt;``), so a
# ``<`` … ``>`` run in its output is always exactly one tag. Over that markup the
# two regexes give the verdict an HTML parse gives (checked on every row of
# Jitendex, JMdict and a Wiktionary dictionary) at a twentieth of the cost; the
# parse was half the import time.
_TAG_RE = re.compile(r"<[^>]*>")
_IMG_WITH_SRC_RE = re.compile(r'<img\b[^>]*\ssrc="(?!\s*")')


def _has_rendered_glossary_content(content: str) -> bool:
    """Whether rendered glossary HTML shows anything: visible text or an image."""
    if not content:
        return False
    if _IMG_WITH_SRC_RE.search(content):
        return True
    return bool(html.unescape(_TAG_RE.sub("", content)).strip())


# A worker's memory follows its bank: it peaked at 113 MB on Jitendex's banks
# (under 5 MB of JSON each) and at 353-363 MB on a Wiktionary dictionary's
# 25-28 MB banks (perf audit 2026-11-28). Eight workers on small banks took
# Jitendex from 12.0 s to 7.5 s at four; on big banks eight would hold ~3 GB,
# so any bank over the limit keeps the pool at four.
_SMALL_BANK_BYTES = 8_000_000
_SMALL_BANK_WORKERS = 8
_LARGE_BANK_WORKERS = 4


def desktop_import_workers() -> int:
    """Worker processes a desktop import renders term banks with, at most eight.

    One core stays with the app and the SQLite writer. The bank-size half of
    the rule (four when any term bank is over 8 MB) is applied by
    :func:`import_yomitan_zip`, the first place the bank sizes are known.
    """
    return min(_SMALL_BANK_WORKERS, max(1, (os.cpu_count() or 1) - 1))


def _bank_workers(workers: int, term_files: list[Path]) -> int:
    """``workers``, capped at four when any term bank is over ``_SMALL_BANK_BYTES``.

    Four or fewer (Android's one included) is returned without a ``stat``.
    """
    if workers <= _LARGE_BANK_WORKERS:
        return workers
    if any(path.stat().st_size > _SMALL_BANK_BYTES for path in term_files):
        return _LARGE_BANK_WORKERS
    return workers


@dataclass
class _BankResult:
    """One term bank, rendered: what ``rows()`` needs to replay it in order."""

    rows: list[DictRow]
    entry_count: int
    malformed: int = 0
    skipped: Counter[str] = dataclass_field(default_factory=Counter)
    skip_examples: list[str] = dataclass_field(default_factory=list)
    media_paths: set[str] = dataclass_field(default_factory=set)


def _read_bank(term_file: Path) -> list[Any]:
    try:
        entries = json.loads(term_file.read_text(encoding="utf-8-sig"))
    except json.JSONDecodeError as e:
        raise SetupError(f"Invalid {term_file.name}: {e}") from e
    # A bank whose top-level JSON is not an array is wholly
    # unreadable — raise instead of skipping every "entry".
    return ensure_bank_array(entries, term_file.name)


def _definition_tags(entry: list[Any]) -> list[str]:
    return [t for t in str(entry[2]).split(" ") if t] if len(entry) > 2 and entry[2] else []


# Rows from four evenly spaced banks make a preset dictionary as good as one
# drawn from the whole dictionary (measured on Jitendex, JMdict and a
# Wiktionary dictionary). The first bank alone is not: a dictionary that
# groups one kind of row first compressed less than half as well from it.
_SAMPLE_BANKS = 4
_SAMPLE_ROWS_PER_BANK = 128


def _sample_files(term_files: list[Path]) -> list[Path]:
    """Up to ``_SAMPLE_BANKS`` banks, evenly spaced from the first to the last."""
    last = len(term_files) - 1
    picks = sorted({round(i * last / (_SAMPLE_BANKS - 1)) for i in range(_SAMPLE_BANKS)})
    return [term_files[i] for i in picks]


def _sample_bank(term_file: Path, *, dict_id: str) -> list[str]:
    """Rendered glossaries of evenly spaced rows of one bank, for the preset dictionary."""
    entries = _read_bank(term_file)
    samples: list[str] = []
    for entry in entries[:: max(1, len(entries) // _SAMPLE_ROWS_PER_BANK)][:_SAMPLE_ROWS_PER_BANK]:
        if not is_valid_term_bank_entry(entry):
            continue
        glossary = entry[5] if isinstance(entry[5], list) else [entry[5]]
        content = render_glossary_entry(
            glossary, definition_tags=_definition_tags(entry), dict_id=dict_id, media_collector=set()
        )
        if _has_rendered_glossary_content(content):
            samples.append(content)
    return samples


# Jitendex and JMdict write one row per spelling of an entry, each carrying the
# same glossary, next to each other: a fifth of Jitendex's rows and over a third
# of JMdict's repeat a glossary already rendered in the same run of rows. The
# rendered row is a pure function of (glossary, "forms" tag), so a repeat
# reuses the encoded bytes; ``==`` on the parsed JSON is a C-level walk that
# stops at the first difference. Its media paths were collected the first time.
_REUSE_WINDOW = 8


# Format 2 writes no back-references or interned-string marks: those follow
# reference counts and interning, and would make two same glossaries marshal
# differently.
_MARSHAL_VERSION = 2


@dataclass
class _Rendered:
    """One distinct glossary of the current run and what it rendered to."""

    glossary: list[Any]
    forms: bool
    #: Encoded content, or None when the glossary renders to nothing.
    encoded: bytes | None
    #: ``marshal`` bytes of ``glossary``, made on its first ``==`` match.
    exact: bytes | None = None

    def matches(self, glossary: list[Any], forms: bool) -> bool:
        """Whether ``glossary`` renders exactly as this one did.

        ``==`` first, a C-level walk that stops at the first difference. It calls
        ``{"width": True}`` and ``{"width": 1}`` equal, and dicts with the same
        items in another order equal, which the renderer outputs differently;
        ``marshal`` writes every scalar's type and keeps dict order, so equal
        bytes settle it. A glossary nested too deep for either check is rendered
        on its own.
        """
        if self.forms is not forms:
            return False
        try:
            if self.glossary != glossary:
                return False
            if self.exact is None:
                self.exact = marshal.dumps(self.glossary, _MARSHAL_VERSION)
            return marshal.dumps(glossary, _MARSHAL_VERSION) == self.exact
        # Python 3.11 bounds the == walk by the recursion limit (about 1000
        # levels); 3.12+ uses a deeper C-stack limit. marshal stops at 2000.
        except (RecursionError, ValueError):
            return False


def _render_bank(term_file: Path, *, sequenced: bool, dict_id: str, content_dict: bytes) -> _BankResult:
    """Read, check, render and encode one term bank. Module-level so a pool can run it."""
    entries = _read_bank(term_file)
    codec = ContentCodec(content_dict)
    bank = _BankResult(rows=[], entry_count=len(entries))
    recent: deque[_Rendered] = deque(maxlen=_REUSE_WINDOW)
    run_sequence: object = object()
    for row_index, entry in enumerate(entries):
        # Structural gate the loop below implicitly assumes (list of
        # >= 6 positions, non-blank term). Count skips so a
        # drastically-reduced import is surfaced, not silent.
        member = f"{term_file.name}#{row_index}"
        if not is_valid_term_bank_entry(entry):
            bank.malformed += 1
            _record_skip(bank.skipped, bank.skip_examples, "term_bank_arity", member)
            continue
        term = str(entry[0]).strip()
        reading = str(entry[1]) if entry[1] else None
        # score (col 5) and sequence (col 7) are arity-checked by
        # is_valid_term_bank_entry but not type-checked: a present-but-
        # non-numeric value (e.g. score:"high") would raise out of this
        # bank and abort the whole import. Count+skip the entry
        # instead, matching how malformed entries are handled above.
        try:
            score = int(entry[4]) if len(entry) > 4 and entry[4] is not None else 0
            sequence = int(entry[6]) if sequenced and len(entry) > 6 and entry[6] is not None else None
        except (TypeError, ValueError):
            bank.malformed += 1
            _record_skip(bank.skipped, bank.skip_examples, "term_bank_numeric", member)
            continue
        glossary = entry[5] if isinstance(entry[5], list) else [entry[5]]
        # Yomitan term-bank tag columns: column 3 (entry[2]) is
        # `definitionTags`; column 8 (entry[7]) is `termTags`. Distinct
        # tags are separated by an ASCII space, but a multi-word tag
        # NAME carries an internal non-breaking space (U+00A0) — e.g.
        # Jitendex's "priority form", "rarely used form".
        # Split on ASCII space ONLY (arg-less .split() also breaks on
        # nbsp, shattering the name into fragments that never match the
        # nbsp-keyed tags-table row, so the tag's grammar or commonness
        # category is lost). The provider splits on " " too, so
        # the stored string must use ASCII spaces BETWEEN tags and keep
        # the nbsp WITHIN each name. We union both columns (definitionTags
        # first, preserving order) and store on `DictRow.tags`.
        definition_tags = _definition_tags(entry)
        extra_term_tags = [t for t in str(entry[7]).split(" ") if t] if len(entry) > 7 and entry[7] else []
        all_tags = definition_tags + extra_term_tags
        # A row of nothing but deinflection pairs names another headword and
        # defines nothing. wty tags such rows ``non-lemma`` itself; KRDICT 2.0.0
        # leaves them untagged (케찹 -> 케첩), and the lookup would then print the
        # bare target as the definition instead of the target's own entry.
        if NON_LEMMA_TAG not in all_tags and all(isinstance(member, list) for member in glossary):
            all_tags.append(NON_LEMMA_TAG)
        # Column 4 (entry[3]) is `ruleIdentifiers`: the space-separated
        # deinflection condition flags. Stored raw on DictRow.rules for
        # the schema-v3 deinflector-fallback consumer (plan item 5.2).
        rules = str(entry[3]) if len(entry) > 3 and entry[3] else ""
        # Raw column 7, not ``sequence``: an unsequenced dictionary's rows still
        # group by it, and a missing column groups as None.
        row_sequence = entry[6] if len(entry) > 6 else None
        if row_sequence != run_sequence:
            recent.clear()
            run_sequence = row_sequence
        forms = "forms" in definition_tags
        seen = next((rendered for rendered in recent if rendered.matches(glossary, forms)), None)
        if seen is not None:
            encoded = seen.encoded
        else:
            content = render_glossary_entry(
                glossary,
                definition_tags=definition_tags,
                dict_id=dict_id,
                media_collector=bank.media_paths,
            )
            encoded = codec.encode(content) if _has_rendered_glossary_content(content) else None
            recent.append(_Rendered(glossary, forms, encoded))
        if encoded is None:
            # Not counted into skipped_malformed (the row parsed
            # fine, it just renders to nothing), but it is still a
            # row the user paid for and did not get.
            _record_skip(bank.skipped, bank.skip_examples, "empty_glossary", member)
            continue
        bank.rows.append(
            DictRow(
                term=term,
                reading=reading,
                content=encoded,
                tags=" ".join(all_tags),
                rules=rules,
                score=score,
                sequence=sequence,
            )
        )
    return bank


_T = TypeVar("_T")


@contextmanager
def _bank_pool(workers: int, banks: int) -> Iterator[Executor | None]:
    """A process pool for rendering banks, or ``None`` to render them here.

    Leaving the block stops the pool and waits for any bank still being read,
    so nothing touches the extracted files once the caller removes them.
    """
    if workers <= 1 or banks <= 1:
        yield None
        return
    # Imported here: Android's embedded Python has no working multiprocessing,
    # and only desktop callers ask for workers. Spawn, not fork: the GUI calls
    # this from a QThread, and forking a threaded process can deadlock the child.
    import multiprocessing
    from concurrent.futures import ProcessPoolExecutor

    executor = ProcessPoolExecutor(max_workers=min(workers, banks), mp_context=multiprocessing.get_context("spawn"))
    try:
        yield executor
    finally:
        executor.shutdown(wait=True, cancel_futures=True)


def _in_file_order(
    pool: Executor | None, task: Callable[..., _T], paths: list[Path], window: int, **kwargs: Any
) -> Iterator[_T]:
    """``task(path, **kwargs)`` for each path, results in path order.

    With a pool at most ``window`` paths are in flight, so row ids, progress
    and skip examples come out as the serial import's do.
    """
    if pool is None:
        yield from (task(path, **kwargs) for path in paths)
        return
    queued = iter(paths)
    pending: deque[Future[_T]] = deque(pool.submit(task, path, **kwargs) for path in itertools.islice(queued, window))
    while pending:
        result = pending.popleft().result()
        following = next(queued, None)
        if following is not None:
            pending.append(pool.submit(task, following, **kwargs))
        yield result


@dataclass(frozen=True)
class YomitanImportResult:
    dict_id: str
    source_name: str
    source_revision: str
    entry_count: int
    # Structurally-malformed term-bank entries skipped during import (surfaced
    # to the user so a drastically-reduced import doesn't pass unnoticed).
    skipped_malformed: int = 0
    # Context-rich warnings for referenced media that could not be copied
    # (unsupported type / failed image decode), surfaced instead of silently
    # dropped.
    media_warnings: tuple[str, ...] = ()
    # The dictionary's declared ``sourceLanguage`` (S19) and whether it names a
    # language other than the one this import is stamped for; surfaced as a
    # receipt note, never a refusal.
    source_language: str = ""
    source_language_mismatch: bool = False


def import_yomitan_zip(
    zip_path: Path,
    dest_root: Path,
    *,
    progress: ProgressFn | None = None,
    bank_progress: BankProgressFn | None = None,
    overwrite: bool = False,
    cancel_check: Callable[[], bool] | None = None,
    dict_id: str | None = None,
    before_promote: Callable[[], None] | None = None,
    language: str = "ja",
    workers: int = 1,
) -> YomitanImportResult:
    """Import a Yomitan zip into dest_root/<dict_id>/index.sqlite.

    Args:
        zip_path: Path to the Yomitan-format zip file.
        dest_root: Folder under which <dict_id>/ will be created (typically
                   ~/.anki_miner/dicts/).
        progress: Optional (current, total, message) callback. ``total == 0``
                  means the stage is indeterminate; consumers must call
                  ``setRange(0, 0)``. During entry insertion, calls are
                  determinate against the term-bank count scaled by
                  ``_PROGRESS_SCALE``: ``(files_done * SCALE + within_bank_
                  fraction, total_term_files * SCALE, "Inserted N entries")``,
                  where the within-bank fraction is ``bank_yielded /
                  bank_size`` for the bank currently being consumed (the row
                  total isn't known until the last bank is parsed, so the
                  bank count is the only determinate denominator available —
                  the scale gives a sub-bank reading instead of holding at
                  0% for the whole insert). A terminal ``(total, total, ...)``
                  call fires once ``bulk_insert`` returns, and the same full
                  numerator carries through the "Finalizing import" stage
                  marker (the bar holds 100% while the lookup indexes build).
        bank_progress: Optional (banks_done, bank_total) callback, fired when a
                  term bank is *parsed* — i.e. as soon as it opens, before any
                  of its rows are inserted. The only determinate denominator
                  this import has — ``progress`` stays indeterminate during the
                  load because the row total is unknown until the last bank is
                  parsed. For consumers that need a fraction rather than a
                  running count.
        overwrite: If True and the destination dict_id already exists, the old
                   folder is renamed to <dict_id>.bak-<timestamp> then removed
                   on success. If False, raises SetupError.
        cancel_check: Optional zero-arg predicate; if it returns True, the
                      import aborts and partial files are cleaned up.
        dict_id: Optional on-disk slot override. When given, the dict is stored
                 under this fixed folder name instead of one derived from the
                 zip's title+revision. Callers pin a stable slot (e.g. the
                 recommended-resource id ``"jmdict-english"`` or an existing slot on
                 re-import) so a title that embeds a changing release date does
                 not fork a new directory every download. Display name still
                 comes from the zip title; only the folder name is pinned.
        before_promote: Optional last-moment guard run immediately before the
                        staged directory replaces the managed slot.
        language: Mining language stamped into the index meta. Defaults to
                  ``"ja"``, the pre-transition value for every existing caller.
        workers: Processes that render term banks. 1 renders in this process,
                 the only choice on Android, whose embedded Python cannot start
                 a pool; desktop callers pass :func:`desktop_import_workers`.
                 At most 4 when any term bank is over 8 MB. The index is the
                 same either way.

    Raises:
        SetupError: On invalid input, format mismatch, or already-exists when
                    overwrite=False.
    """
    if not zip_path.exists():
        raise SetupError(f"Yomitan zip not found: {zip_path}")

    started_at = time.perf_counter()
    with timed_phase("yomitan_import", logger), tempfile.TemporaryDirectory(prefix="anki_miner_yomitan_") as tmp:
        tmp_path = Path(tmp)
        if progress:
            progress(0, 0, "Validating archive")
        try:
            with zipfile.ZipFile(zip_path, "r") as zf:
                validate_zip_safe(zf, tmp_path)
                if progress:
                    progress(0, 0, "Extracting archive")
                extract_members(zf, tmp_path, cancel_check=cancel_check)
        except zipfile.BadZipFile as e:
            raise SetupError(f"Corrupt zip file: {e}") from e

        index_file = tmp_path / "index.json"
        if not index_file.exists():
            nested = [str(p.relative_to(tmp_path)) for p in tmp_path.rglob("index.json")]
            raise_if_index_nested(nested, missing_msg="Zip missing required index.json")

        try:
            index = json.loads(index_file.read_text(encoding="utf-8-sig"))
        except json.JSONDecodeError as e:
            raise SetupError(f"Invalid index.json: {e}") from e
        if not isinstance(index, dict):
            raise SetupError("Invalid index.json: expected a JSON object")

        title = str(index.get("title", "")).strip()
        revision = str(index.get("revision", "")).strip()
        format_version = index.get("format")
        if not isinstance(format_version, int) or isinstance(format_version, bool):
            # Yomitan's index schema: "version" is an alias for "format".
            format_version = index.get("version")
        if not isinstance(format_version, int) or isinstance(format_version, bool) or format_version < 3:
            raise SetupError(f"Unsupported Yomitan format version {format_version!r}; need format >= 3")
        if not title:
            raise SetupError("index.json missing required 'title'")
        # Term-bank sequence numbers mean something only in a dictionary that
        # declares itself sequenced (Yomitan's optional flag, false when absent).
        # KRDICT declares false yet writes 1 on every row; stored, that number
        # put every homograph of a word into one render group under one merged
        # tag line (못: "Noun, ⭐⭐, Adverb, ⭐⭐⭐" over both "nail" and "not").
        sequenced = index.get("sequenced") is True

        # A caller-supplied slot pins the on-disk folder to a stable name; else
        # derive it from title+revision (the historical behavior).
        if dict_id is None:
            dict_id = resolve_auto_store_id(
                dest_root,
                _derive_dict_id(title, revision),
                "dictionary",
                {"source_name": title, "source_revision": revision, **language_identity(language)},
            )

        # Start receipt: the zip the user picked and the slot it lands in. The
        # pair is what turns "I imported it and got half the entries" into a
        # file someone can open.
        log_summary(logger, "Yomitan import", zip=zip_path, dict_id=dict_id, title=title, revision=revision)

        # Fail fast on an already-imported dict BEFORE any staging/rendering
        # work (mirrors Yomitan checking dictionaryExists right after reading
        # index.json). The late check below the atomic rename stays as a
        # race backstop. dest_root may not exist yet — .exists() is False then.
        final_path = claim_managed_slot(dest_root, dict_id, "dictionary", overwrite=overwrite, noun="Dictionary")

        # Enumerate term bank files for progress totals
        term_files = sorted(tmp_path.glob("term_bank_*.json"))
        if not term_files:
            if any(tmp_path.glob("term_meta_bank_*.json")):
                raise SetupError(
                    "This is a frequency or pitch list, not a dictionary. "
                    "Add it on the Frequency or Pitch Accent page in Settings."
                )
            raise SetupError("Zip contains no term_bank_*.json files")
        workers = _bank_workers(workers, term_files)

        # Stage to a temp dict folder, then atomic-rename
        staging = tmp_path / "_staging" / dict_id
        staging.mkdir(parents=True, exist_ok=True)
        write_ownership_marker(staging, dict_id, "dictionary")
        db_path = staging / "index.sqlite"
        # Tables only: the lookup indexes are built once after the rows land.
        create_index(db_path, with_lookup_indexes=False)

        total_entries = 0
        skipped_malformed = 0
        # One bucket per malformed-row class, plus bounded example members, so
        # a reduced import is diagnosable from a single WARNING at the end.
        skipped: Counter[str] = Counter()
        skip_examples: list[str] = []
        # Collects dict-internal asset paths (e.g. "sankoku8/svg-accent/X.svg")
        # referenced by `<img>` nodes during structured-content rendering. After
        # rows are inserted we copy each file out of the zip so AnkiService can
        # later upload it via AnkiConnect storeMediaFile.
        media_paths: set[str] = set()

        bank_total = len(term_files)
        banks_done = 0
        # Independent of banks_done/bank_total above: files_done/total_files
        # back only the ProgressFn insert-phase contract (on_insert_progress
        # below), which needs its own after-the-fact "fully consumed" count
        # rather than bank_progress's before-the-loop "starting bank N" one.
        total_files = len(term_files)
        files_done = 0
        # Denominator/numerator for the within-bank fraction ``on_insert_
        # progress`` reads at arbitrary generator-suspension points (bulk_
        # insert pulls rows in chunks). Reset per bank so a fraction from the
        # PREVIOUS bank can never leak into the next one's readout.
        bank_size = 1
        bank_yielded = 0

        def rows(banks: Iterator[_BankResult]) -> Iterator[DictRow]:
            nonlocal total_entries, skipped_malformed, banks_done, files_done, bank_size, bank_yielded
            while True:
                raise_if_cancelled(cancel_check)
                bank = next(banks, None)
                if bank is None:
                    return
                bank_size = max(1, bank.entry_count)
                bank_yielded = 0
                banks_done += 1
                if bank_progress is not None:
                    bank_progress(banks_done, bank_total)
                skipped_malformed += bank.malformed
                skipped.update(bank.skipped)
                for member in bank.skip_examples:
                    if len(skip_examples) < _SKIP_EXAMPLE_LIMIT:
                        skip_examples.append(member)
                media_paths.update(bank.media_paths)
                for row in bank.rows:
                    total_entries += 1
                    bank_yielded += 1
                    yield row
                files_done += 1

        if progress:
            progress(0, 0, "Inserting entries")

        def on_insert_progress(inserted: int) -> None:
            if progress:
                total = total_files * _PROGRESS_SCALE
                cur = files_done * _PROGRESS_SCALE + min(
                    _PROGRESS_SCALE - 1, (_PROGRESS_SCALE * bank_yielded) // bank_size
                )
                # bulk_insert's trailing (post-loop) flush fires after the
                # generator has been fully exhausted: files_done has already
                # advanced to total_files for the just-finished bank, but
                # bank_yielded/bank_size still hold that bank's own (capped)
                # fraction, so the sum above can run past total. Clamp so the
                # raw values stay monotonic — never let the wire number exceed
                # what "done" means, even though a real progress widget would
                # have no-op'd the out-of-range value anyway.
                # NOTE: "Inserted {n:,} entries" is an internal English
                # contract string — resource_download_worker._ItemPhaseReporter
                # .importing parses it with a regex to recover the real entry
                # count (``cur`` here is a bank-derived progress unit, not an
                # entry count). Never reword or translate without updating
                # that regex.
                progress(min(cur, total), total, f"Inserted {inserted:,} entries")

        # Import-side key folding MUST match the query side (IndexedDictProvider),
        # which resolves its DictKeyFolding from the SAME language this import
        # stamps into meta below. A mismatch is silent: the rows land under keys
        # no query ever builds, so every lookup misses with no exception and no
        # log line. The import is function-local because languages/ja/support.py
        # delegates back into services/dictionary/storage.py — a module-level one
        # would make that a load-order question for no benefit.
        from anki_miner.languages.registry import get_profile

        profile = get_profile(language)
        with _bank_pool(workers, len(term_files)) as pool:
            samples = _in_file_order(pool, _sample_bank, _sample_files(term_files), workers, dict_id=dict_id)
            content_dict = build_content_dict([sample for bank_samples in samples for sample in bank_samples])
            banks = _in_file_order(
                pool,
                _render_bank,
                term_files,
                workers,
                sequenced=sequenced,
                dict_id=dict_id,
                content_dict=content_dict,
            )
            bulk_insert(
                db_path,
                rows(banks),
                progress=on_insert_progress if progress else None,
                cancel_check=cancel_check,
                keys=profile.dict_keys,
                content_dict=content_dict,
            )

        if progress:
            # NOTE: "Inserted {n:,} entries" is an internal English contract
            # string — resource_download_worker._ItemPhaseReporter.importing
            # parses it with a regex to recover the real entry count (current
            # here is a bank-derived progress unit, not an entry count).
            # Never reword or translate this without updating that regex.
            progress(
                total_files * _PROGRESS_SCALE, total_files * _PROGRESS_SCALE, f"Inserted {total_entries:,} entries"
            )
            # Same full numerator as above rather than the old (0, 0): the bar
            # holds 100% while the lookup indexes build instead of dropping
            # back to a busy spinner right after finishing the insert.
            progress(total_files * _PROGRESS_SCALE, total_files * _PROGRESS_SCALE, "Finalizing import")
        raise_if_cancelled(cancel_check)

        # Deferred to here so the load did not maintain two B-trees per insert.
        create_lookup_indexes(db_path)
        raise_if_cancelled(cancel_check)

        # Tag metadata (schema v3): glob tag_bank_*.json + convert any legacy
        # index.json tagMeta so the provider can read each tag's category: gender
        # and aspect tags become the envelope's `data-am-grammar`, frequent/popular
        # tags mark common rows. Absent tags simply leave the table empty.
        tag_metas = _collect_tags(tmp_path, index, skipped, skip_examples)
        if tag_metas:
            write_tags(db_path, tag_metas)
        raise_if_cancelled(cancel_check)

        media_warnings, media_copied = _copy_dict_media(
            tmp_path,
            staging / "media",
            media_paths,
            dict_id=dict_id,
            skipped=skipped,
            skip_examples=skip_examples,
        )
        raise_if_cancelled(cancel_check)

        meta = {
            "schema_version": str(SCHEMA_VERSION),
            "format": "yomitan",
            "source_name": title,
            "source_revision": revision,
            "import_date": datetime.now(UTC).isoformat(),
            "entry_count": str(total_entries),
            # Mining language this dictionary serves. Read back by the registries
            # and (Stage 1B) used to skip a mismatched chain entry.
            "language": language,
        }
        # Attribution metadata (author / attribution / description) shown in the
        # dictionary settings list.
        meta.update(_read_attribution_meta(index))
        # Yomitan dictionaries ship a root `styles.css` that styles their
        # structured-content DOM (tag pills, example boxes, forms tables — Issue
        # #87). Capture it so the provider can emit it scoped per card, matching
        # Yomitan/asbplayer rendering. Only stored when present and sanely sized.
        styles_css = _read_styles_css(tmp_path)
        if styles_css:
            meta["styles_css"] = styles_css

        write_meta(db_path, meta)
        raise_if_cancelled(cancel_check)

        # Persist the source zip alongside index.sqlite so "Reimport All" can
        # rebuild without the user re-picking the file. Lives in staging so
        # the atomic rename below promotes it together with the index.
        shutil.copy2(zip_path, staging / "source.zip")
        raise_if_cancelled(cancel_check)

        # Move staging into dest_root atomically. final_path was computed up
        # front for the early duplicate check; this late check is the race
        # backstop (dir may have appeared since staging began).
        final_path.parent.mkdir(parents=True, exist_ok=True)

        # Pre-check stays here (the helper owns only the promote skeleton).
        if os.path.lexists(final_path) and not overwrite:
            raise AlreadyInstalledError(f"Dictionary '{dict_id}' already exists")
        raise_if_cancelled(cancel_check)
        promote_staged_dir(
            staging,
            final_path,
            mover=shutil.move,
            overwrite=overwrite,
            before_promote=before_promote,
        )

        source_language = _read_source_language(index)
        result = YomitanImportResult(
            dict_id=dict_id,
            source_name=title,
            source_revision=revision,
            entry_count=total_entries,
            skipped_malformed=skipped_malformed,
            media_warnings=tuple(media_warnings),
            source_language=source_language,
            source_language_mismatch=declares_other_language(source_language, profile.code, profile.wiktionary_code),
        )

        media_rejected = sum(count for kind, count in skipped.items() if kind.startswith("media_"))
        log_summary(
            logger,
            "Yomitan import done",
            dict_id=dict_id,
            entries=total_entries,
            tags=len(tag_metas),
            media_copied=media_copied,
            media_rejected=media_rejected,
            skipped_malformed=skipped_malformed,
            elapsed=f"{time.perf_counter() - started_at:.2f}s",
        )
        if skipped:
            # ONE line for the whole import, whatever the row count: the
            # per-class totals say how bad it is, the examples say where to
            # look. Ordered highest-count-first so the dominant class leads.
            log_summary(
                logger,
                "Yomitan import skipped rows",
                level=logging.WARNING,
                dict_id=dict_id,
                **dict(skipped.most_common()),
                first_members=capped(skip_examples, _SKIP_EXAMPLE_LIMIT),
            )

    if progress:
        completed = max(total_entries, 1)
        progress(completed, completed, "Done")
    return result


def repair_yomitan_zip(
    zip_path: Path,
    dest_root: Path,
    *,
    dict_id: str,
    progress: ProgressFn | None = None,
    cancel_check: Callable[[], bool] | None = None,
    workers: int = 1,
) -> YomitanImportResult:
    """Explicitly repair ``dict_id``, retaining an invalid prior slot as quarantine."""
    # Read the stamp before the rebuild: repair_managed_slot may quarantine the
    # slot, and a re-import would otherwise fall back to the "ja" default.
    language = read_slot_language(dest_root / dict_id)
    return repair_managed_slot(
        zip_path,
        dest_root,
        dict_id,
        "dictionary",
        lambda source, overwrite: import_yomitan_zip(
            source,
            dest_root,
            progress=progress,
            overwrite=overwrite,
            cancel_check=cancel_check,
            dict_id=dict_id,
            language=language,
            workers=workers,
        ),
    )


def declares_other_language(source_language: str, code: str, wiktionary_code: str) -> bool:
    """Whether an ``index.json`` ``sourceLanguage`` names another language.

    Compares the primary subtag, casefolded, with the active profile's ``code``
    and ``wiktionary_code`` (an hr import declaring ``sh`` is hr's own). An
    undeclared language is never a mismatch: most dictionaries declare nothing.
    """
    primary = source_language.strip().split("-", 1)[0].casefold()
    return bool(primary) and primary not in {code, wiktionary_code} - {""}


def _read_source_language(index: dict) -> str:
    value = index.get("sourceLanguage")
    return value.strip() if isinstance(value, str) else ""


# Informational index.json fields surfaced verbatim to the user. Stored when
# present as a non-blank string.
_INFO_FIELDS = ("author", "attribution", "description")


def _read_attribution_meta(index: dict) -> dict[str, str]:
    """Extract attribution metadata from a Yomitan ``index.json``.

    Mirrors Yomitan ``DictionaryImporter._createSummary``
    (ext/js/dictionary/dictionary-importer.js, upstream e2ed450): ``author`` /
    ``attribution`` / ``description`` are copied through as strings.
    """
    meta: dict[str, str] = {}
    for field in _INFO_FIELDS:
        value = index.get(field)
        if isinstance(value, str) and value.strip():
            meta[field] = value
    return meta


def _collect_tags(
    zip_root: Path,
    index: dict,
    skipped: Counter[str],
    skip_examples: list[str],
) -> list[TagMeta]:
    """Gather tag metadata from ``tag_bank_*.json`` + legacy ``index.json`` tagMeta.

    Tag-bank files are read in sorted order and converted first; the legacy
    inline ``tagMeta`` object is appended last so, under ``write_tags``'
    last-wins upsert, an index-level definition overrides a same-named bank one
    (mirrors Yomitan pushing ``_addOldIndexTags`` after the bank tags). A tag
    that fails structural conversion is skipped, never aborting the import —
    counted into ``skipped`` so a dictionary that lost all its tag metadata says
    so once instead of silently losing its grammar and commonness tags.
    """
    tags: list[TagMeta] = []
    for tag_file in sorted(zip_root.glob("tag_bank_*.json")):
        try:
            entries = json.loads(tag_file.read_text(encoding="utf-8-sig"))
        except json.JSONDecodeError as e:
            raise SetupError(f"Invalid {tag_file.name}: {e}") from e
        ensure_bank_array(entries, tag_file.name)
        for row_index, entry in enumerate(entries):
            tag = _convert_tag_bank_entry(entry)
            if tag is None:
                _record_skip(skipped, skip_examples, "tag_bank_malformed", f"{tag_file.name}#{row_index}")
                continue
            tags.append(tag)
    index_tags, index_tag_skips = _convert_old_index_tag_meta(index.get("tagMeta"))
    for name in index_tag_skips:
        _record_skip(skipped, skip_examples, "index_tag_meta_malformed", f"index.json:tagMeta[{name}]")
    tags.extend(index_tags)
    return tags


def _convert_tag_bank_entry(entry: Any) -> TagMeta | None:
    """Convert one tag-bank 5-tuple into a :class:`TagMeta`, or None if malformed.

    Ported from Yomitan ``DictionaryImporter._convertTagBankEntry``
    (ext/js/dictionary/dictionary-importer.js, upstream e2ed450): the tuple is
    ``[name, category, order, notes, score]``. ``order`` maps to the ``ord``
    column (SQL keyword clash). A blank name or a non-numeric order/score is
    dropped rather than crashing the whole import.
    """
    if not isinstance(entry, list) or len(entry) < 5:
        return None
    try:
        name = str(entry[0])
        if not name:
            return None
        return TagMeta(
            name=name,
            category=str(entry[1]) if entry[1] is not None else "",
            ord=int(entry[2]) if entry[2] is not None else 0,
            notes=str(entry[3]) if entry[3] is not None else "",
            score=float(entry[4]) if entry[4] is not None else 0.0,
        )
    except (TypeError, ValueError):
        return None


def _convert_old_index_tag_meta(tag_meta: Any) -> tuple[list[TagMeta], list[str]]:
    """Convert legacy ``index.json`` ``tagMeta`` into :class:`TagMeta` rows.

    Ported from Yomitan ``DictionaryImporter._addOldIndexTags`` (upstream
    e2ed450): ``tagMeta`` is an object mapping ``name`` → ``{category, order,
    notes, score}``. Non-dict values are skipped.

    Returns the converted rows and the names of the entries that were dropped,
    so the caller can count them into its one skip summary.
    """
    if not isinstance(tag_meta, dict):
        return [], []
    out: list[TagMeta] = []
    dropped: list[str] = []
    for name, value in tag_meta.items():
        if not isinstance(value, dict):
            dropped.append(str(name))
            continue
        try:
            order = value.get("order")
            score = value.get("score")
            out.append(
                TagMeta(
                    name=str(name),
                    category=str(value.get("category", "")),
                    ord=int(order) if order is not None else 0,
                    notes=str(value.get("notes", "")),
                    score=float(score) if score is not None else 0.0,
                )
            )
        except (TypeError, ValueError):
            dropped.append(str(name))
            continue
    return out, dropped


# A dictionary `styles.css` is a few KB in practice (Jitendex's is ~6 KB). Cap
# what we ingest so a hostile zip carrying a giant stylesheet cannot bloat the
# index/sidecar; the scoper applies the same cap when rendering.
_MAX_STYLES_CSS_BYTES = 512 * 1024


def _read_styles_css(zip_root: Path) -> str:
    """Return the dictionary's root ``styles.css`` text, or ``""`` if absent,
    oversized, or unreadable."""
    styles_file = zip_root / "styles.css"
    try:
        if not styles_file.is_file() or styles_file.stat().st_size > _MAX_STYLES_CSS_BYTES:
            return ""
        return styles_file.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeDecodeError):
        return ""


# Image extensions Yomitan recognizes for dictionary media, ported from
# `getImageMediaTypeFromFileName` (ext/js/media/media-util.js, upstream
# e2ed450). A referenced asset outside this set is not a valid image and is
# skipped with a warning rather than copied blindly into Anki's media store.
_MEDIA_EXTENSION_WHITELIST = frozenset(
    {
        ".apng",
        ".avif",
        ".bmp",
        ".gif",
        ".ico",
        ".cur",
        ".jpg",
        ".jpeg",
        ".jfif",
        ".pjpeg",
        ".pjp",
        ".png",
        ".svg",
        ".tif",
        ".tiff",
        ".webp",
    }
)


def _image_decodes(path: Path) -> bool:
    """Return True if ``path`` decodes as an image (or Pillow is unavailable).

    Pillow is an optional dependency; when absent we skip the probe and assume
    the file is fine (extension whitelist already applied). ``Image.verify()``
    is the cheap header-integrity check — it catches truncated/garbage files a
    dictionary might ship without decoding full pixel data.
    """
    try:
        from PIL import Image
    except ImportError:
        return True
    try:
        with Image.open(path) as im:
            im.verify()
        return True
    except Exception:  # noqa: BLE001 — any Pillow failure means "won't decode"
        return False


def _copy_dict_media(
    zip_root: Path,
    dest: Path,
    rel_paths: set[str],
    *,
    dict_id: str,
    skipped: Counter[str],
    skip_examples: list[str],
) -> tuple[list[str], int]:
    """Copy referenced asset files out of the unzipped Yomitan tree.

    For each path encountered by the renderer (e.g. `sankoku8/svg-accent/X.svg`),
    we copy the file to ``dest/<flattened-basename>`` so AnkiService can later
    locate it via ``<dicts_root>/<dict_id>/media/<flattened-basename>``. The
    flattened form matches what the renderer wrote into the Anki `<img src>`,
    so this is a stable, reversible mapping.

    Assets whose extension is outside :data:`_MEDIA_EXTENSION_WHITELIST`, or
    that fail a Pillow decode probe (SVG excepted — it is text, not a raster
    Pillow can open), are skipped and reported in the returned warning list
    instead of being copied blindly. Returns the collected warnings (empty on a
    clean import) and how many assets were actually copied; every rejection is
    also counted into ``skipped`` under its own ``media_*`` class, because a
    dictionary whose images all vanished imports "successfully" otherwise.
    The ``media/`` dir is created lazily so a dict whose every referenced asset
    is bad leaves no empty folder behind.
    """
    warnings: list[str] = []
    copied = 0
    if not rel_paths:
        return warnings, copied
    zip_root_resolved = zip_root.resolve()
    dest_created = False
    for rel in sorted(rel_paths):
        safe = dict_media_safe_basename(rel)
        if safe is None:
            _record_skip(skipped, skip_examples, "media_unsafe_name", rel)
            continue
        src = zip_root / rel
        # Path traversal guard — the rel string came from inside structured
        # content (dictionary-supplied data); never trust it implicitly.
        try:
            src_resolved = src.resolve()
            src_resolved.relative_to(zip_root_resolved)
        except (OSError, ValueError):
            _record_skip(skipped, skip_examples, "media_outside_zip", rel)
            continue
        if not src_resolved.is_file():
            _record_skip(skipped, skip_examples, "media_missing", rel)
            continue
        ext = Path(rel).suffix.lower()
        if ext not in _MEDIA_EXTENSION_WHITELIST:
            warnings.append(f'"{rel}" referenced by {dict_id} has an unsupported media type "{ext}"')
            _record_skip(skipped, skip_examples, "media_unsupported_type", rel)
            continue
        if ext != ".svg" and not _image_decodes(src_resolved):
            warnings.append(f'"{rel}" referenced by {dict_id} failed to decode as an image')
            _record_skip(skipped, skip_examples, "media_decode_failed", rel)
            continue
        if not dest_created:
            dest.mkdir(parents=True, exist_ok=True)
            dest_created = True
        shutil.copy2(src_resolved, dest / safe)
        copied += 1
    return warnings, copied


def _derive_dict_id(title: str, revision: str) -> str:
    """Compute the canonical on-disk `dict_id` for a Yomitan dictionary.

    The on-disk folder name is `<slug(title)>` optionally suffixed with
    `-<slug(revision)>` when revision is non-empty. This mirrors the historical
    rule used by :func:`import_yomitan_zip`.
    """
    return _slug(title) + ("-" + _slug(revision) if revision else "")


def read_yomitan_index(zip_path: Path) -> dict[str, Any]:
    """Read a Yomitan zip's `index.json` without importing it (bounded, validated as an object).

    Raises:
        SetupError: zip is missing or corrupt, or `index.json` is missing,
                    oversized, not JSON, or not an object.
    """
    if not zip_path.exists():
        raise SetupError(f"Yomitan zip not found: {zip_path}")
    try:
        with zipfile.ZipFile(zip_path, "r") as zf:
            try:
                info = zf.getinfo("index.json")
            except KeyError:
                raise_if_index_nested(zf.namelist(), missing_msg="Zip missing required index.json")
            # Reject on the DECLARED uncompressed size before reading a single
            # byte (a malicious archive can lie here, but a lie that *under*-
            # reports is still capped by the bounded read below).
            if info.file_size > MAX_INDEX_JSON_BYTES:
                raise SetupError(
                    f"index.json is implausibly large ({info.file_size:,} > {MAX_INDEX_JSON_BYTES:,} bytes)"
                )
            # Bounded read (+1 to detect overflow past the cap) so a zip that
            # under-declares its size still cannot balloon memory.
            raw_bytes = read_member(zf, "index.json", limit=MAX_INDEX_JSON_BYTES)
            if len(raw_bytes) > MAX_INDEX_JSON_BYTES:
                raise SetupError(f"index.json exceeds the {MAX_INDEX_JSON_BYTES:,}-byte cap")
            raw = raw_bytes.decode("utf-8-sig")
    except zipfile.BadZipFile as e:
        raise SetupError(f"Corrupt zip file: {e}") from e

    try:
        index = json.loads(raw)
    except json.JSONDecodeError as e:
        raise SetupError(f"Invalid index.json: {e}") from e
    if not isinstance(index, dict):
        raise SetupError("Invalid index.json: expected a JSON object")
    return index


def read_yomitan_title_revision(zip_path: Path) -> tuple[str, str]:
    """Read a Yomitan zip's title and revision without importing it.

    Shared by :func:`derive_dict_id_from_zip`, :func:`read_yomitan_title`
    and the Re-import source guard.

    Raises:
        SetupError: as :func:`read_yomitan_index`, or `title` is empty.
    """
    index = read_yomitan_index(zip_path)
    title = str(index.get("title", "")).strip()
    revision = str(index.get("revision", "")).strip()
    if not title:
        raise SetupError("index.json missing required 'title'")
    return title, revision


def derive_dict_id_from_zip(zip_path: Path) -> str:
    """Peek at a Yomitan zip's `index.json` and return its derived `dict_id`.

    Used by the Settings UI to validate that a user-picked zip matches the
    stale slot they're re-importing — without invoking the full importer.

    Raises:
        SetupError: zip is missing, corrupt, missing `index.json`, or
                    `index.json` lacks a non-empty `title` field.
    """
    title, revision = read_yomitan_title_revision(zip_path)
    return _derive_dict_id(title, revision)


def read_yomitan_title(zip_path: Path) -> str:
    """Return a Yomitan zip's raw `index.json` title (display name, not a slug).

    The reimport-slot guard needs the human title (e.g. ``"Jitendex.org
    [2026-06-06]"``) to base-match against an existing catalog slot, not the
    slugified id `derive_dict_id_from_zip` returns.

    Raises: same as :func:`derive_dict_id_from_zip`.
    """
    title, _ = read_yomitan_title_revision(zip_path)
    return title


def _slug(text: str) -> str:
    """ASCII slug suitable for a directory name. CJK falls through as hex codepoints."""
    return slugify(text, fallback="dict")
