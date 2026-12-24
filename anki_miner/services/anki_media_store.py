"""Media upload pipeline for AnkiConnect: batched ``storeMediaFile`` actions.

Split out of ``AnkiService`` so the chunk-budget logic and dict-media src
resolution are unit-testable without HTTP mocks. ``AnkiMediaStore`` owns the
shared upload path used by both card media (screenshots/audio) and
dictionary-bundled assets referenced from definition/glossary HTML:
``_build_store_media_action`` → ``_chunk_media_actions`` (count + byte
budget) → ``_store_media_chunk`` (per-file fallback on a failed ``multi``
POST).

``store_batch`` deduplicates filenames first (cheap, no I/O), then
``store_files`` asks Anki to read each card media file from its local ``path``
(tiny bodies). Files Anki cannot read that way are uploaded inline: base64
encoding happens lazily inside ``_stream_encode_chunks`` as each chunk is
assembled, so only one chunk's worth of encoded data (~256 KB) is resident in
memory at a time.  ``_chunk_media_actions`` chunks the pre-built by-path
actions and the ``upload_dict_media`` actions.
"""

import base64
import hashlib
import html
import logging
import re
import unicodedata
from collections.abc import Container, Iterable, Iterator, Mapping, Sequence
from dataclasses import replace
from pathlib import Path
from urllib.parse import urlsplit

from anki_miner.config import AnkiMinerConfig
from anki_miner.exceptions import AnkiConnectionError
from anki_miner.models import CardPayload, MediaData
from anki_miner.services._ankiconnect import post_action, post_multi
from anki_miner.services.dictionary.yomitan_renderer import DICT_MEDIA_CLASS
from anki_miner.utils.logging_ext import log_summary

logger = logging.getLogger(__name__)

# (filename_attr, path_attr) pairs on MediaData that carry an uploadable file.
# Iterated by store_batch to collect sources and to propagate content-hashed
# stored names back onto the payload before note building.
_MEDIA_FIELD_ATTRS = (
    ("picture", "screenshot_filename", "screenshot_path"),
    ("audio", "audio_filename", "audio_path"),
    ("expression_audio", "expression_audio_filename", "expression_audio_path"),
)

# `<img>` tags emitted by yomitan_renderer for dictionary-bundled assets carry
# `class="anki-miner-dict-media"`. Capture the whole tag, then pull `src` out —
# attribute order in the rendered HTML is fixed but a single regex makes the
# scan tolerant of future renderer reshuffles.
_DICT_MEDIA_IMG_RE = re.compile(
    rf'<img\b[^>]*class="[^"]*\b{re.escape(DICT_MEDIA_CLASS)}\b[^"]*"[^>]*>',
    re.IGNORECASE,
)
_IMG_SRC_RE = re.compile(r'src="([^"]+)"', re.IGNORECASE)
_GLOSS_IMAGE_LINK_RE = re.compile(
    r'<a\b[^>]*class="[^"]*\bgloss-image-link\b[^"]*"[^>]*>.*?</a>',
    re.IGNORECASE | re.DOTALL,
)
_MASK_IMAGE_URL_RE = re.compile(
    r"(?P<prefix>--image:\s*url\(&quot;)(?P<src>.*?)(?P<suffix>&quot;\))",
    re.IGNORECASE,
)

# Media uploads are base64-heavy; a smaller chunk than the 100-note addNotes
# batch keeps individual request payloads manageable.
_MEDIA_BATCH_CHUNK = 50
# AnkiConnect's web server (web.py ``WebClient.advance``) reads a request with
# ``recv(1024)`` and rebuilds its whole buffer on every read, so receiving a
# body costs time proportional to its size squared, on Anki's main thread (Anki
# freezes meanwhile). A 4 MB ``multi`` took ~15 s on a user's Windows machine;
# past the 30 s timeout the send fails and requests reports a ConnectionError
# ("Is Anki running?") — the "reset on big batches" once seen at ~7-8 MB
# (Issue: media files not stored on big batches). Total receive time grows
# linearly with the batch size, so keep batches small; much below this,
# AnkiConnect's 25 ms poll tick per request dominates instead.
_MEDIA_BATCH_MAX_BYTES = 256 * 1024
_MAX_MEDIA_FILE_BYTES = 32 * 1024 * 1024
# A by-path chunk's body is tiny, but Anki stores each file before it answers,
# and the current AnkiConnect lists the whole media folder once per
# storeMediaFile (over 0.6 s a file at ~75k files on a user's machine). A
# 50-file chunk then outlives a flat 30 s timeout, and the timeout sent every
# file again inline although Anki was still storing them. So a by-path chunk
# gets 2 s a file on top of the base, capped; an inline chunk keeps 30 s.
_MEDIA_TIMEOUT_S = 30
_MEDIA_PATH_TIMEOUT_PER_FILE_S = 2
_MEDIA_PATH_TIMEOUT_CAP_S = 300


#: Note-level media kinds of ``addNotes``, in the order both AnkiConnect
#: generations attach them to a note (2026 rewrite ``legacy.py stage_media``;
#: 24.7.25.0 ``addMediaFromNote``).
NOTE_MEDIA_KINDS = ("audio", "video", "picture")


def note_media_ref(kind: str, filename: str) -> str:
    """The field text AnkiConnect appends for one note-level media entry.

    The current AnkiConnect escapes the name, 24.7.25.0 does not, so this is
    what both write only for a name ``html.escape`` leaves unchanged.
    """
    return f'<img src="{filename}">' if kind == "picture" else f"[sound:{filename}]"


def replay_note_media(fields: Mapping[str, str], entries: Mapping[str, list[dict]]) -> dict[str, str]:
    """``fields`` as AnkiConnect leaves them after attaching ``entries`` (``{kind: [entry]}``).

    Every entry's ref is appended to each of its ``fields``, kinds in
    :data:`NOTE_MEDIA_KINDS` order and entries in list order within a kind.
    """
    replayed = dict(fields)
    for kind in NOTE_MEDIA_KINDS:
        for entry in entries.get(kind, ()):
            ref = note_media_ref(kind, entry["filename"])
            for field in entry["fields"]:
                replayed[field] = replayed.get(field, "") + ref
    return replayed


def _extract_dict_media_srcs(definition_html: str) -> list[str]:
    """Return every dict-media `src` referenced in a definition HTML blob.

    The renderer HTML-escapes the src (``escape(img_src, quote=True)``), so a
    basename carrying ``&``/``"``/``<`` appears here as ``&amp;`` etc. Unescape it
    back to the on-disk / browser-requested name so downstream disk resolution
    (``_resolve_dict_media_path``), the ``storeMediaFile`` name, and the upload
    cache all key on the same unescaped string (else the file never matches on
    disk and re-misses forever).
    """
    if not definition_html:
        return []
    out: list[str] = []
    for tag in _DICT_MEDIA_IMG_RE.findall(definition_html):
        m = _IMG_SRC_RE.search(tag)
        if m:
            out.append(html.unescape(m.group(1)))
    return out


def _rewrite_dict_media_srcs(definition_html: str, stored_names: dict[str, str]) -> str:
    """Rewrite tagged image and paired mask URLs to confirmed filenames."""
    if not definition_html or not stored_names:
        return definition_html

    def rewrite_tag(match: re.Match[str]) -> str:
        tag = match.group(0)

        def rewrite_src(src_match: re.Match[str]) -> str:
            logical_name = html.unescape(src_match.group(1))
            actual_name = stored_names.get(logical_name)
            if actual_name is None:
                return src_match.group(0)
            return f'src="{html.escape(actual_name, quote=True)}"'

        return _IMG_SRC_RE.sub(rewrite_src, tag, count=1)

    rewritten = _DICT_MEDIA_IMG_RE.sub(rewrite_tag, definition_html)

    def rewrite_envelope(match: re.Match[str]) -> str:
        envelope = match.group(0)
        if _DICT_MEDIA_IMG_RE.search(envelope) is None:
            return envelope

        def rewrite_mask(mask_match: re.Match[str]) -> str:
            logical_name = html.unescape(mask_match.group("src"))
            actual_name = stored_names.get(logical_name)
            if actual_name is None:
                return mask_match.group(0)
            escaped_name = html.escape(actual_name, quote=True)
            return f"{mask_match.group('prefix')}{escaped_name}{mask_match.group('suffix')}"

        return _MASK_IMAGE_URL_RE.sub(rewrite_mask, envelope)

    return _GLOSS_IMAGE_LINK_RE.sub(rewrite_envelope, rewritten)


def _resolve_dict_media_path(src: str, dicts_root: Path) -> Path | None:
    """Map an Anki-side dict-media filename back to the file on disk.

    The renderer formats src as ``<dict_id>__<flattened-basename>``. dict_id is
    a lowercase-ASCII slug with hyphens (importer guarantees no double-`__`),
    so we split on the first ``__``. The resolved path must stay inside the
    dicts_root tree.
    """
    if "__" not in src:
        return None
    dict_id, _, safe = src.partition("__")
    if not dict_id or not safe or "/" in safe or "\\" in safe or ".." in safe:
        return None
    try:
        root_resolved = dicts_root.resolve()
        candidate = (dicts_root / dict_id / "media" / safe).resolve()
        candidate.relative_to(root_resolved)
    except (OSError, ValueError):
        return None
    if not candidate.is_file():
        return None
    return candidate


def _chunk_media_actions(items: list[tuple[str, dict]]) -> Iterator[list[tuple[str, dict]]]:
    """Yield (filename, action) sublists bounded by count and base64 byte budget.

    Flushes the current chunk before adding an action that would push it past
    ``_MEDIA_BATCH_CHUNK`` actions or ``_MEDIA_BATCH_MAX_BYTES`` of base64
    data. A single action larger than the byte budget still ships alone.
    """
    chunk: list[tuple[str, dict]] = []
    chunk_bytes = 0
    for filename, action in items:
        action_bytes = len(action["params"].get("data", ""))
        if chunk and (len(chunk) >= _MEDIA_BATCH_CHUNK or chunk_bytes + action_bytes > _MEDIA_BATCH_MAX_BYTES):
            yield chunk
            chunk = []
            chunk_bytes = 0
        chunk.append((filename, action))
        chunk_bytes += action_bytes
    if chunk:
        yield chunk


def _stream_encode_chunks(
    items: Iterable[tuple[str, Path]],
) -> Iterator[list[tuple[str, str, dict]]]:
    """Yield chunks of ``(orig_filename, stored_filename, action)`` triples.

    ``orig_filename`` is the pre-hash name the payload carries; ``stored_filename``
    is the content-addressed name actually sent to AnkiConnect (and set as
    ``action.params.filename``), so the caller can propagate it back onto the
    payload after a confirmed store (7.5).

    Unlike ``_chunk_media_actions`` (which requires actions to be pre-built),
    this generator encodes each file only when it is about to be added to the
    current chunk.  File size is estimated via ``stat()`` (base64 expansion
    ratio ≈ 4/3) before encoding so the byte budget can be checked without
    reading file contents twice.  Only one chunk's worth of encoded data is
    resident in memory at a time; the caller discards each chunk after its POST.

    Files that cannot be read (``OSError``) or stat'd are logged as warnings
    and skipped — consistent with ``_build_store_media_action`` behaviour.
    """
    chunk: list[tuple[str, str, dict]] = []
    chunk_bytes = 0
    for filename, src_path in items:
        # Estimate encoded size from file size to decide whether to flush first.
        try:
            raw_size = src_path.stat().st_size
        except OSError as e:
            logger.warning("Failed to stat media file %s: %s", filename, e)
            continue
        if raw_size > _MAX_MEDIA_FILE_BYTES:
            logger.warning(
                "Media file %s is %d bytes (cap %d); skipping upload",
                filename,
                raw_size,
                _MAX_MEDIA_FILE_BYTES,
            )
            continue
        # base64 encodes 3 raw bytes → 4 ASCII chars; round up to next 4-byte
        # boundary.  The +3 before integer division handles the padding.
        estimated_bytes = ((raw_size + 2) // 3) * 4

        if chunk and (len(chunk) >= _MEDIA_BATCH_CHUNK or chunk_bytes + estimated_bytes > _MEDIA_BATCH_MAX_BYTES):
            yield chunk
            chunk = []
            chunk_bytes = 0

        # Encode now — just before it enters the chunk. Card media is
        # content-hashed so cross-episode same-name/different-bytes clips no
        # longer overwrite each other in Anki's media collection.
        action = _build_store_media_action(filename, src_path, content_hash=True)
        if action is None:
            # _build_store_media_action already logged the warning.
            continue
        stored_name = action["params"]["filename"]
        chunk.append((filename, stored_name, action))
        chunk_bytes += len(action["params"].get("data", ""))

    if chunk:
        yield chunk


def _content_addressed_name(filename: str, content: bytes) -> str:
    """Return ``{stem}_{sha1[:12]}{ext}`` for a content-addressed Anki media name.

    Ported concept from Yomitan ``ext/js/data/anki-util.js``
    ``mediaFileNameHashOrTimestamp`` / ``generateAnkiNoteMediaFileName`` (upstream
    commit e2ed450): a SHA-1 of the file bytes replaces the collision-prone
    ``{word}_{timestamp}`` name so same content re-mines to one deterministic name
    while different content (OP/ED karaoke at the same offset across episodes) can
    no longer overwrite a prior card's clip via ``storeMediaFile``.
    """
    digest = hashlib.sha1(content).hexdigest()[:12]  # noqa: S324 - content address, not security
    p = Path(filename)
    return f"{p.stem}_{digest}{p.suffix}"


def _build_store_media_action(
    filename: str, src_path: Path, content_hash: bool = False, by_path: bool = False
) -> dict | None:
    """Build a ``storeMediaFile`` action dict for use in a ``multi`` envelope.

    Returns ``None`` and logs a warning if the file cannot be read. When
    ``content_hash`` is True the stored ``params.filename`` is content-addressed
    (``{stem}_{sha1[:12]}{ext}``) so distinct bytes never collide on one Anki
    media name (7.5). The dict-media path passes False so the src name the
    rendered ``<img>`` references is preserved.

    ``by_path`` sends the file's absolute ``path`` for Anki to read itself
    instead of inline base64 ``data``, so the request body stays tiny. The file
    is still read here: it is validated and content-hashed the same way.
    """
    try:
        raw_size = src_path.stat().st_size
        if raw_size > _MAX_MEDIA_FILE_BYTES:
            logger.warning(
                "Media file %s is %d bytes (cap %d); skipping upload",
                filename,
                raw_size,
                _MAX_MEDIA_FILE_BYTES,
            )
            return None
        with open(src_path, "rb") as f:
            # BufferedReader can allocate the full requested size for every tiny clip.
            # One extra byte detects growth since stat. Keep the same hard limit on a retry.
            raw = f.read(raw_size + 1)
            if len(raw) > raw_size:
                raw += f.read(_MAX_MEDIA_FILE_BYTES + 1 - len(raw))
    except OSError as e:
        logger.warning("Failed to read media file %s: %s", filename, e)
        return None
    if len(raw) > _MAX_MEDIA_FILE_BYTES:
        logger.warning("Media file %s exceeds the %d-byte cap; skipping upload", filename, _MAX_MEDIA_FILE_BYTES)
        return None
    stored_name = _content_addressed_name(filename, raw) if content_hash else filename
    if by_path:
        params = {"filename": stored_name, "path": str(src_path.absolute())}
    else:
        params = {"filename": stored_name, "data": base64.b64encode(raw).decode("utf-8")}
    return {
        "action": "storeMediaFile",
        "version": 6,
        "params": params,
    }


class AnkiMediaStore:
    """Stores card media and dict-bundled assets in Anki via AnkiConnect."""

    def __init__(self, config: AnkiMinerConfig):
        self.config = config
        # Number of media files (screenshots/audio) that could not be stored
        # in Anki during the last store_batch call. Mirrored onto
        # AnkiService.last_media_store_failures so the pipeline can warn the
        # user when cards land with empty media fields.
        self.last_store_failures: int = 0
        # Per-store-lifetime cache of dict-media filenames already shipped to
        # AnkiConnect this run. Avoids re-uploading the same accent SVG once
        # per card across a 5000-word batch.
        self._dict_media_uploaded: set[str] = set()
        # Logical rendered src -> Anki-confirmed stored filename. Anki may
        # sanitize a name or choose a collision-safe suffix; later payloads must
        # reuse that exact answer instead of the logical src.
        self._dict_media_names: dict[str, str] = {}
        # Anki's media folder, once asked; None when it is not one we can read.
        self._local_media_dir: Path | None = None
        self._media_dir_asked = False

    def forget_sent_dict_media(self) -> None:
        """Forget which dict-media files were shipped, so the next run ships its own."""
        self._dict_media_uploaded.clear()
        self._dict_media_names.clear()
        self._local_media_dir = None
        self._media_dir_asked = False

    def _ask_local_media_dir(self) -> Path | None:
        """Anki's ``collection.media`` when this machine can read it, asked once per run; else ``None``.

        Only for an Anki on a loopback address: another computer's answer can
        name a path that exists here too, holding this computer's collection.
        """
        if not self._media_dir_asked:
            self._media_dir_asked = True
            try:
                if urlsplit(self.config.ankiconnect_url).hostname not in ("127.0.0.1", "localhost", "::1"):
                    return None
                answer = post_action(self.config.ankiconnect_url, "getMediaDirPath", timeout=15)
                if isinstance(answer, str) and answer and Path(answer).is_dir():
                    self._local_media_dir = Path(answer)
            except (AnkiConnectionError, OSError, ValueError) as e:
                logger.debug("Anki media folder unknown, sending every dictionary image: %s", e)
        return self._local_media_dir

    @staticmethod
    def _already_in_anki(media_dir: Path | None, filename: str, action: dict) -> bool:
        """Whether ``media_dir`` holds the action's exact bytes under ``filename``.

        ``storeMediaFile`` with ``deleteExisting: false`` would then write nothing
        and answer ``filename``. Anki turns a name into NFC, so any other one is sent.
        """
        if media_dir is None or not unicodedata.is_normalized("NFC", filename):
            return False
        try:
            return (media_dir / filename).read_bytes() == base64.b64decode(action["params"]["data"])
        except (OSError, ValueError):
            return False

    def store_files(self, paths_by_filename: dict[str, Path]) -> dict[str, str]:
        """Upload files to Anki's media collection; return the confirmed names.

        ``{pre-hash filename: content-addressed name AnkiConnect confirmed}``. A
        file absent from the returned mapping was not stored — unreadable, over
        the size cap, or rejected by its sub-action — and the caller must not
        reference it from a note.

        Files go by ``path`` first: Anki reads them from disk, so no body
        reaches AnkiConnect's quadratic reader. Only the files Anki could not
        read that way (Flatpak's private /tmp, WSL to Windows, a remote Anki)
        are then uploaded inline. Encoding is streamed per chunk, so only one
        chunk's base64 (~256 KB) is resident at a time; the caller discards
        each chunk after its POST.

        The engine behind :meth:`store_batch`, exposed directly for callers that
        hold file paths rather than ``CardPayload`` objects (Card Backfill).
        Owns no failure accounting: ``store_batch`` keeps its own, and a
        path-holding caller counts requested-minus-returned.
        """
        rename: dict[str, str] = {}
        # Unreadable or over-cap files are warned about here and dropped, not
        # retried inline below.
        by_path, orig_by_sent = self._by_path_actions(paths_by_filename)
        # Path actions carry no data, so only the action-count budget splits them.
        for path_chunk in _chunk_media_actions(by_path):
            for sent, stored_name in self._store_media_chunk(path_chunk).items():
                rename[orig_by_sent[sent]] = stored_name

        leftovers = {orig: paths_by_filename[orig] for orig in orig_by_sent.values() if orig not in rename}
        if not leftovers:
            return rename
        log_summary(logger, "Media not stored by path; uploading inline", files=len(leftovers))
        for chunk in _stream_encode_chunks(leftovers.items()):
            result_map = self._store_media_chunk([(sent, action) for _, sent, action in chunk])
            for orig, sent, _ in chunk:
                actual = result_map.get(sent)
                if actual is not None:
                    rename[orig] = actual
        return rename

    @staticmethod
    def _by_path_actions(paths_by_filename: Mapping[str, Path]) -> tuple[list[tuple[str, dict]], dict[str, str]]:
        """Content-addressed by-path ``storeMediaFile`` actions, and each sent name's pre-hash name.

        Unreadable or over-cap files are warned about and left out.
        """
        by_path: list[tuple[str, dict]] = []
        orig_by_sent: dict[str, str] = {}
        for orig, src_path in paths_by_filename.items():
            action = _build_store_media_action(orig, src_path, content_hash=True, by_path=True)
            if action is not None:
                sent = action["params"]["filename"]
                by_path.append((sent, action))
                orig_by_sent[sent] = orig
        return by_path, orig_by_sent

    def content_addressed(self, paths_by_filename: Mapping[str, Path]) -> dict[str, str]:
        """``{pre-hash name: content-addressed name}`` of the files :meth:`store_files` would send.

        The same validation as the upload (unreadable and over-cap files are
        warned about and left out), for card media that travels inside
        ``addNotes`` instead of through ``storeMediaFile``.
        """
        _actions, orig_by_sent = self._by_path_actions(paths_by_filename)
        return {orig: sent for sent, orig in orig_by_sent.items()}

    def store_by_path_only(self, paths_by_filename: Mapping[str, Path]) -> dict[str, str]:
        """Store files by path in one ``multi``, with no inline retry; return the confirmed names.

        ``{pre-hash name: name Anki confirmed}``: a file left out was not
        stored, because Anki could not read its path (Flatpak's private /tmp,
        WSL, a remote Anki) or it failed validation. The caller learns from it
        which folders Anki reads.
        """
        by_path, orig_by_sent = self._by_path_actions(paths_by_filename)
        if not by_path:
            return {}
        return {orig_by_sent[sent]: stored for sent, stored in self._store_media_chunk(by_path).items()}

    def replace_files(self, paths_by_filename: Mapping[str, Path]) -> set[str]:
        """Store files under their exact names, over whatever Anki holds there; return the replaced names.

        For media that notes already reference (the Volume tool), so no
        content-addressed rename: ``storeMediaFile`` with its default
        ``deleteExisting``. A name counts only when Anki answers with that same
        name; under any other one the notes would keep playing the old file.
        By path first, then inline, as :meth:`store_files` sends.
        """
        stored: dict[str, str] = {}
        pending = dict(paths_by_filename)
        for by_path in (True, False):
            # An unreadable or over-cap file is warned about here and dropped.
            actions = [
                (name, action)
                for name, path in pending.items()
                if (action := _build_store_media_action(name, path, by_path=by_path)) is not None
            ]
            for chunk in _chunk_media_actions(actions):
                stored.update(self._store_media_chunk(chunk))
            pending = {name: pending[name] for name, _action in actions if name not in stored}
        for name, actual in stored.items():
            if actual != name:
                logger.warning("Anki stored a replacement under another name: sent=%s stored=%s", name, actual)
        return {name for name, actual in stored.items() if actual == name}

    def retrieve_files(self, filenames: Sequence[str]) -> dict[str, bytes]:
        """Read media files back in one ``multi``; a file Anki does not have is absent from the answer.

        Through AnkiConnect rather than the media folder, so a remote Anki works.
        """
        actions = [
            {"action": "retrieveMediaFile", "version": 6, "params": {"filename": filename}} for filename in filenames
        ]
        found: dict[str, bytes] = {}
        sub_results = post_multi(self.config.ankiconnect_url, actions, timeout=_MEDIA_TIMEOUT_S)
        for filename, sub_result in zip(filenames, sub_results, strict=True):
            data = sub_result.get("result") if isinstance(sub_result, dict) else sub_result
            if isinstance(sub_result, dict) and sub_result.get("error"):
                logger.warning("Failed to read media file %s from Anki: %s", filename, sub_result["error"])
            elif isinstance(data, str) and data:  # false: no such file
                try:
                    found[filename] = base64.b64decode(data)
                except ValueError as e:
                    logger.warning("Media file %s came back from Anki unreadable: %s", filename, e)
        return found

    def collect_card_media(
        self, word_data_list: list[CardPayload]
    ) -> tuple[dict[str, Path], dict[str, list[tuple[MediaData, str]]], set[str]]:
        """The card media files of ``word_data_list`` whose field is mapped, deduplicated by name.

        Returns ``{pre-hash name: path}`` of the files on disk (first writer
        wins: one name is one content), every ``(MediaData, attribute)`` that
        names each file, and the names whose file vanished from disk before
        upload (warned about once each).
        """
        paths_by_filename: dict[str, Path] = {}
        # Track filenames that had a path on disk at pipeline time but vanished
        # before we could upload them (e.g. user deleted audio_cache/jpod101/
        # mid-run — the documented retry procedure for miss markers). These are
        # distinct from legitimately absent media (filename or src_path is
        # None/empty — silently skipped). Vanished files can't be uploaded but
        # they should count as failures so the caller can warn the user about
        # cards landing with empty fields.
        vanished: set[str] = set()
        # Every (MediaData, filename_attr) that referenced each pre-hash name, so
        # the confirmed stored name can be written back onto all of them.
        refs: dict[str, list[tuple[MediaData, str]]] = {}
        for item in word_data_list:
            media = item.media
            for field_key, fn_attr, path_attr in _MEDIA_FIELD_ATTRS:
                if not self.config.anki_fields.get(field_key):
                    continue
                filename = getattr(media, fn_attr)
                src_path = getattr(media, path_attr)
                if not filename or not src_path:
                    # Legitimately absent — no media for this field, stay silent.
                    continue
                refs.setdefault(filename, []).append((media, fn_attr))
                if not src_path.exists():
                    # Had a path but the file is gone; count as a failure unless
                    # already deduped (first encounter owns the failure slot).
                    if filename not in paths_by_filename and filename not in vanished:
                        logger.warning("Media source file vanished before upload: %s", filename)
                        vanished.add(filename)
                    continue
                if filename in paths_by_filename:
                    continue
                paths_by_filename[filename] = src_path
        return paths_by_filename, refs, vanished

    def sample_card_media(self, word_data_list: list[CardPayload], known: Container[Path]) -> dict[str, Path]:
        """One mapped card media file on disk per folder not in ``known``, as ``{pre-hash name: path}``."""
        samples: dict[str, Path] = {}
        sampled: set[Path] = set()
        for item in word_data_list:
            for field_key, fn_attr, path_attr in _MEDIA_FIELD_ATTRS:
                filename = getattr(item.media, fn_attr)
                src_path = getattr(item.media, path_attr)
                if not self.config.anki_fields.get(field_key) or not filename or not src_path:
                    continue
                if src_path.parent in known or src_path.parent in sampled or filename in samples:
                    continue
                if src_path.exists():
                    samples[filename] = src_path
                    sampled.add(src_path.parent)
        return samples

    def store_batch(self, word_data_list: list[CardPayload]) -> set[str]:
        """Store all media files in Anki collection via batched ``multi`` POSTs.

        Deduplicates filenames first (cheap, no I/O), then streams base64
        encoding lazily via ``_stream_encode_chunks``: only one chunk's worth
        of encoded data (~256 KB) is resident in memory at a time.  Each chunk
        is POSTed and its encoded data dropped before the next chunk is
        assembled.  Files that cannot be read (OSError) are logged and skipped
        at encode time.  If a chunk's ``multi`` POST fails with a transport
        error (AnkiConnect resets the connection on oversized bodies), the chunk
        is retried one file at a time via single ``storeMediaFile`` POSTs.
        Per-sub-action AnkiConnect errors (sub-result with an ``"error"`` key)
        exclude that filename from the returned set.

        Card media is content-hashed at encode time (7.5): the stored name is
        ``{stem}_{sha1[:12]}{ext}``, and the final name AnkiConnect confirms is
        propagated back onto every ``MediaData`` field that referenced the
        pre-hash name — so ``build_note`` (which only references filenames in the
        returned set) points cards at the actually-stored name.

        Sets ``self.last_store_failures`` to the count of files that could
        not be stored so callers can surface it to the user instead of silently
        creating cards with empty media fields.  Files whose source path was set
        but vanished from disk before upload are also counted as failures.

        Args:
            word_data_list: List of CardPayload objects whose media should be uploaded

        Returns:
            Set of the final (content-hashed / AnkiConnect-confirmed) filenames
            that were successfully stored
        """
        # Dedup by filename first (cheap, no encoding).  First writer wins —
        # duplicate filenames point at the same content, so whichever path we
        # pick encodes the same bytes.
        paths_by_filename, refs, vanished = self.collect_card_media(word_data_list)

        if not paths_by_filename:
            self.last_store_failures = len(vanished)
            return set()

        # pre-hash name -> final stored name (content hash, or AnkiConnect's own
        # rename if it differs from what we sent).
        rename = self.store_files(paths_by_filename)
        stored_finals = set(rename.values())

        # Propagate the final Anki-side name onto every payload that referenced
        # the pre-hash name so build_note points cards at the stored file.
        for orig, final in rename.items():
            for media, attr in refs.get(orig, ()):
                setattr(media, attr, final)

        # Every collected file is either stored (in ``rename``) or a failure.
        # Counting off ``paths_by_filename`` (not just the files that survived
        # stat/encode into a chunk) means a file that fails stat()/open() inside
        # _stream_encode_chunks is still counted, so the user is warned about the
        # resulting empty media field instead of it being silently undercounted.
        self.last_store_failures = len(paths_by_filename) - len(rename) + len(vanished)
        return stored_finals

    def upload_dict_media(self, word_data_list: list[CardPayload]) -> None:
        """Batch-upload all dict-media assets referenced across the whole card batch.

        Scans each item's ``definition`` and ``extra_fields["glossary"]`` for
        ``<img class="anki-miner-dict-media" src="…">`` tags, collects the union
        of un-uploaded srcs, resolves each to a file path, and ships them through
        the same pipeline as card screenshots/audio: ``_build_store_media_action``
        → ``_chunk_media_actions`` (count + byte budget) → ``_store_media_chunk``
        (per-file fallback on a failed ``multi`` POST).

        Missing-on-disk srcs are logged as warnings and added to
        ``_dict_media_uploaded`` so they are not retried on every card (identical
        to the old per-card behavior). Otherwise a src is cached only after a
        confirmed successful store — a failed upload stays uncached so the next
        batch retries it.
        """
        html_fields: list[str] = []
        for item in word_data_list:
            for html_field in (
                item.definition,
                item.extra_fields.get("glossary") if item.extra_fields else None,
            ):
                if isinstance(html_field, str):
                    html_fields.append(html_field)
        self.upload_dict_media_srcs(html_fields)

        # CardPayload is frozen, so replace entries in the caller-owned list.
        # AnkiService builds notes only after this pass and therefore sees the
        # exact confirmed names in both Definition and Glossary.
        for index, item in enumerate(word_data_list):
            definition = _rewrite_dict_media_srcs(item.definition, self._dict_media_names)
            extra_fields = item.extra_fields
            if extra_fields and isinstance(extra_fields.get("glossary"), str):
                glossary = _rewrite_dict_media_srcs(extra_fields["glossary"], self._dict_media_names)
                if glossary != extra_fields["glossary"]:
                    extra_fields = {**extra_fields, "glossary": glossary}
            if definition != item.definition or extra_fields is not item.extra_fields:
                word_data_list[index] = replace(item, definition=definition, extra_fields=extra_fields)

    def upload_dict_media_srcs(self, html_fields: Iterable[str]) -> dict[str, str]:
        """Upload the dict-media files the HTML references; return the confirmed names.

        The engine behind :meth:`upload_dict_media`, for callers that hold field
        HTML rather than ``CardPayload`` objects (Card Backfill). A file Anki's
        media folder already holds is not sent again: AnkiConnect lists that
        whole folder for every file it stores. Returns
        ``{logical src: name Anki confirmed}`` for every src stored this store's
        lifetime; a referenced src absent from it was not stored (missing on
        disk or rejected) and must not be written as-is.
        """
        # Collect un-uploaded srcs across the whole batch (ordered, deduped).
        seen: set[str] = set()
        all_srcs: list[str] = []
        for html_field in html_fields:
            for src in _extract_dict_media_srcs(html_field):
                if src not in self._dict_media_uploaded and src not in seen:
                    seen.add(src)
                    all_srcs.append(src)

        # Resolve each src; cache missing ones now so we don't retry.
        items: list[tuple[str, dict]] = []
        for src in all_srcs:
            file_path = _resolve_dict_media_path(src, self.config.dicts_root)
            if file_path is None:
                # The dicts_root is half the diagnosis: a src that resolves
                # nowhere is usually a slot indexed under a different home
                # (a profile switch, a moved ANKI_MINER_HOME), not a lost file.
                log_summary(
                    logger,
                    "Dict media file missing on disk",
                    level=logging.WARNING,
                    src=src,
                    dicts_root=self.config.dicts_root,
                )
                # Cache anyway so we don't retry every card.
                self._dict_media_uploaded.add(src)
                continue
            action = _build_store_media_action(src, file_path)
            if action is not None:
                # Anki's default is destructive. Preserve an existing
                # different-bytes collection file and adopt the returned name.
                action["params"]["deleteExisting"] = False
                if self._already_in_anki(self._ask_local_media_dir(), src, action):
                    self._dict_media_uploaded.add(src)
                    self._dict_media_names[src] = src
                    continue
                items.append((src, action))

        # Shared with the screenshot/audio path: chunks bounded by action count
        # AND base64 byte budget, per-file fallback when a multi POST trips the
        # oversized-body connection reset. _store_media_chunk returns only the
        # srcs confirmed stored, so failures stay uncached and retry next batch.
        # Cache the full logical-to-actual map: a later payload carrying the same
        # rendered src still needs its HTML rewritten even though no upload runs.
        for chunk in _chunk_media_actions(items):
            stored = self._store_media_chunk(chunk)
            self._dict_media_uploaded.update(stored)
            self._dict_media_names.update(stored)
        return dict(self._dict_media_names)

    def _store_media_chunk(self, chunk: list[tuple[str, dict]]) -> dict[str, str]:
        """Store one chunk via ``multi``; fall back to per-file POSTs on transport failure.

        Returns ``{sent_filename: stored_filename}`` for every file AnkiConnect
        confirmed. ``storeMediaFile`` returns the name it actually stored under; we
        adopt that when it differs from the sent name (AnkiConnect may sanitize)
        so callers reference the real media name (7.5). A ``multi`` sub-result can
        be a bare filename string, a ``{"result": name, "error": null}`` wrapper,
        or (older versions / test stubs) a bare ``None`` success — all three are
        handled; only a wrapper carrying a truthy ``error`` is treated as failure.
        """
        filenames = [f for f, _ in chunk]
        actions = [a for _, a in chunk]
        path_only = not any("data" in a["params"] for a in actions)
        timeout = (
            min(_MEDIA_PATH_TIMEOUT_CAP_S, _MEDIA_TIMEOUT_S + _MEDIA_PATH_TIMEOUT_PER_FILE_S * len(actions))
            if path_only
            else _MEDIA_TIMEOUT_S
        )
        try:
            sub_results = post_multi(self.config.ankiconnect_url, actions, timeout=timeout)
        except AnkiConnectionError as e:
            cause = e.__cause__
            exc_name = type(cause).__name__ if cause is not None else type(e).__name__
            if path_only:
                # Path-only bodies are tiny, so a per-file retry cannot help;
                # store_files uploads these files inline next.
                logger.warning("Media by-path multi POST failed (%s: %s); %d file(s)", exc_name, e, len(actions))
                return {}
            logger.warning(
                "Media batch multi POST failed (%s: %s); retrying %d file(s) individually",
                exc_name,
                e,
                len(actions),
            )
            return self._store_media_files_individually(chunk)

        if len(sub_results) != len(actions):
            logger.warning(
                "post_multi returned %d results for %d actions; some files may be silently skipped",
                len(sub_results),
                len(actions),
            )
        stored: dict[str, str] = {}
        for filename, sub_result in zip(filenames, sub_results, strict=False):
            if isinstance(sub_result, dict):
                if sub_result.get("error"):
                    continue
                returned = sub_result.get("result")
                actual = returned if isinstance(returned, str) and returned else filename
            elif isinstance(sub_result, str) and sub_result:
                # Bare-string form: the value IS the stored filename.
                actual = sub_result
            else:
                # None / other: a bare success under the name we sent.
                actual = filename
            stored[filename] = actual
        return stored

    def _store_media_files_individually(self, chunk: list[tuple[str, dict]]) -> dict[str, str]:
        """Per-file ``storeMediaFile`` fallback (tiny bodies) for a failed-multi chunk.

        This is the pre-batching upload path: each file goes in its own small POST,
        which avoids the oversized-body connection reset that breaks the ``multi``
        envelope. Files AnkiConnect still rejects are logged and excluded. Returns
        ``{sent_filename: stored_filename}``, adopting the name storeMediaFile
        returns when it differs from the sent name.
        """
        stored: dict[str, str] = {}
        for filename, action in chunk:
            try:
                result = post_action(
                    self.config.ankiconnect_url,
                    "storeMediaFile",
                    params=action["params"],
                    timeout=30,
                )
                stored[filename] = result if isinstance(result, str) and result else filename
            except AnkiConnectionError as e:
                logger.warning("Failed to store media file %s individually: %s", filename, e)
        return stored
