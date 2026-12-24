"""What survived the last session, and the one question the app asks about it.

D16-C. On the next launch the app takes stock of two things it deliberately kept:
partial downloads under ``runtime_state/downloads`` and queue contents under
``runtime_state/queues``. If there is anything to offer it asks once —
*"JMdict — 312 MB already saved"*, *"200 queued items from your last session"*
— with **Restore** and **Discard**, and then gets out of the way.

Three things this controller deliberately does not do:

* it never restores automatically, and it never *runs* anything it restored. A
  row that was mid-run comes back as "Interrupted when Anki Miner closed" and
  waits for the user;
* it never re-validates a partial download itself. Whether those bytes may be
  appended to is decided at the moment of the request by
  :mod:`anki_miner.services.download_resume`, against the server's own
  validators. Restore here means "keep the file"; the resume leg still has to
  prove the artifact is unchanged and silently restarts clean if it cannot;
* on Discard it removes only resolved paths beneath the two runtime-state roots.

The prompt is a **choice**, not an error report: there is no failure to recover
from and no answer the app could pick on the user's behalf. It is classified as
such in ``tests/unit/test_message_box_policy.py``.
"""

from __future__ import annotations

import contextlib
import logging
import os
from dataclasses import dataclass, field
from pathlib import Path

from PyQt6.QtCore import QCoreApplication
from PyQt6.QtWidgets import QMessageBox, QWidget

from anki_miner.gui.utils import queue_state_store
from anki_miner.gui.utils.queue_state_store import QueueSnapshot
from anki_miner.gui.utils.runtime_state import download_resume_root, is_within
from anki_miner.services.download_resume import APP_UPDATE_KEY_PREFIX, ResumeState
from anki_miner.utils.i18n import tr_format
from anki_miner.utils.logging_ext import log_summary

logger = logging.getLogger(__name__)

#: Below this a partial is not worth a question — finishing it costs less than
#: reading the sentence that offers it.
MIN_OFFERED_BYTES = 1024 * 1024


@dataclass(frozen=True)
class PartialDownload:
    """One kept partial transfer, described only by what is on disk."""

    key: str
    saved_bytes: int
    total_bytes: int
    url: str


@dataclass(frozen=True)
class RecoveryInventory:
    """Everything the previous session left behind, and nothing derived."""

    downloads: tuple[PartialDownload, ...] = field(default_factory=tuple)
    queues: tuple[QueueSnapshot, ...] = field(default_factory=tuple)

    @property
    def queued_items(self) -> int:
        """Rows across every restorable queue that still need something done."""
        return sum(
            item.status != queue_state_store.STATUS_COMPLETED for snapshot in self.queues for item in snapshot.items
        )

    def __bool__(self) -> bool:
        """Whether there is anything worth asking about."""
        return bool(self.downloads or self.queued_items)


def take_inventory() -> RecoveryInventory:
    """Report what is recoverable. Never raises, never mutates anything."""
    partials, dropped = _partial_downloads()
    inventory = RecoveryInventory(downloads=partials, queues=_queue_snapshots())
    # Two lines, because they answer different questions. The inventory is what
    # the user is about to be offered; the scan is what was on disk before the
    # offer was assembled, and it is the only record of a partial that existed
    # and was not offered ("it said it kept my download, and then it didn't").
    log_summary(
        logger,
        "Recovery scan",
        partials=len(partials),
        dropped=dropped,
        queues=len(inventory.queues),
    )
    log_summary(
        logger,
        "Recovery inventory",
        snapshots=len(inventory.queues),
        downloads=len(inventory.downloads),
        queued_items=inventory.queued_items,
    )
    return inventory


def _partial_downloads() -> tuple[tuple[PartialDownload, ...], int]:
    """Every offerable partial, plus how many candidates were passed over.

    Each skip arm is a different fact about the same file — a key the resume
    root refuses, a manifest that no longer parses, a ``.part`` that is gone,
    a transfer too short to be worth a question — and all four leave exactly
    the same empty prompt. DEBUG, because none of them is a failure: a swept
    downloads folder produces a handful on every launch.
    """
    root = download_resume_root()
    found: list[PartialDownload] = []
    dropped = 0
    try:
        with os.scandir(root) as entries:
            names = sorted(entry.name for entry in entries if entry.is_file() and entry.name.endswith(".json"))
    except OSError as error:
        logger.debug("Recovery partial skipped: key=- reason=root_unreadable error=%s: %s", type(error).__name__, error)
        return (), 0
    for name in names:
        key = name[: -len(".json")]
        if key.startswith(APP_UPDATE_KEY_PREFIX):
            # The update banner offers this one, and only while it is current.
            continue
        try:
            state = ResumeState(root, key)
        except ValueError as error:
            dropped += 1
            logger.debug("Recovery partial skipped: key=%s reason=invalid_key error=%s", key, error)
            continue
        manifest = state.load()
        if manifest is None:
            dropped += 1
            logger.debug("Recovery partial skipped: key=%s reason=no_manifest", key)
            continue
        try:
            saved = state.part_path.stat().st_size
        except OSError as error:
            dropped += 1
            logger.debug("Recovery partial skipped: key=%s reason=part_missing error=%s", key, error)
            continue
        # The manifest is the authority on how many bytes are DURABLE; anything
        # past it was never fsynced and is truncated away on resume.
        saved = min(saved, manifest.length)
        if saved < MIN_OFFERED_BYTES:
            dropped += 1
            logger.debug("Recovery partial skipped: key=%s reason=below_offer_floor saved=%d", key, saved)
            continue
        found.append(PartialDownload(key=key, saved_bytes=saved, total_bytes=manifest.total, url=manifest.url))
    return tuple(found), dropped


def _queue_snapshots() -> tuple[QueueSnapshot, ...]:
    snapshots = []
    for key in queue_state_store.stored_keys():
        snapshot = queue_state_store.load(key)
        if snapshot is not None:
            snapshots.append(snapshot)
    return tuple(snapshots)


def discard_all() -> None:
    """Delete every kept partial and queue snapshot.

    Only resolved paths beneath the two runtime-state roots are ever unlinked,
    so a hand-edited key or a symlinked ``.part`` cannot redirect the deletion.
    """
    root = download_resume_root()
    try:
        with os.scandir(root) as entries:
            names = [entry.name for entry in entries]
    except OSError:
        names = []
    for name in names:
        path = root / name
        if not is_within(path, root):
            continue
        with contextlib.suppress(OSError):
            path.unlink(missing_ok=True)
    queue_state_store.discard_all()


def format_bytes(count: int) -> str:
    """Render a byte count the way the offer sentence reads it: ``312 MB``."""
    if count >= 1024**3:
        return f"{count / 1024**3:.1f} GB"
    if count >= 1024**2:
        return f"{count / 1024**2:.0f} MB"
    return f"{max(count // 1024, 1)} KB"


class RecoveryController:
    """Asks the one Restore/Discard question and reports the answer.

    Owns no widgets and no state beyond the inventory it was handed. The caller
    decides what "restore" means for each of its screens; all this does is make
    sure the user was asked exactly once, after the UI exists to receive the
    answer.
    """

    def __init__(self, parent: QWidget | None = None) -> None:
        """Bind the prompt to ``parent`` (used only as the dialog's owner)."""
        self._parent = parent
        self._asked = False

    @property
    def asked(self) -> bool:
        """Whether the question has already been put to the user this session."""
        return self._asked

    def offer(self, inventory: RecoveryInventory) -> bool:
        """Ask about ``inventory``; return True when the user chose Restore.

        An empty inventory asks nothing and answers False. Asking twice is a
        programming error the second call simply declines to make.
        """
        if self._asked or not inventory:
            return False
        self._asked = True

        box = QMessageBox(self._parent)
        box.setIcon(QMessageBox.Icon.Question)
        box.setWindowTitle(QCoreApplication.translate("RecoveryController", "Pick up where you left off?"))
        box.setText(describe(inventory))
        box.setInformativeText(
            QCoreApplication.translate("RecoveryController", "Nothing starts on its own — restored items wait for you.")
        )
        restore = box.addButton(
            QCoreApplication.translate("RecoveryController", "Restore"), QMessageBox.ButtonRole.AcceptRole
        )
        box.addButton(
            QCoreApplication.translate("RecoveryController", "Discard"), QMessageBox.ButtonRole.DestructiveRole
        )
        box.setDefaultButton(restore)
        box.exec()
        restored = box.clickedButton() is restore
        log_summary(
            logger,
            "Recovery choice",
            action="restore" if restored else "discard",
            snapshots=len(inventory.queues),
            queued_items=inventory.queued_items,
        )
        return restored


def describe(inventory: RecoveryInventory) -> str:
    """One line per partial download, plus one for every restorable queue.

    The queues get a single line on purpose. A snapshot carries only a machine
    key ("queue.youtube"), so per-snapshot lines were the same sentence repeated
    with a different number and nothing to tell them apart - and there is one
    Restore button for all of them, so the user cannot answer them separately.
    """
    lines: list[str] = []
    for download in inventory.downloads:
        lines.append(
            tr_format(
                QCoreApplication.translate("RecoveryController", "%1 — %2 already saved"),
                _download_label(download),
                format_bytes(download.saved_bytes),
            )
        )
    if inventory.queued_items:
        lines.append(
            QCoreApplication.translate(
                "RecoveryController",
                "%n queued item(s) from your last session",
                "",
                inventory.queued_items,
            )
        )
    return "\n".join(lines)


def _download_label(download: PartialDownload) -> str:
    """A human name for a partial: the artifact's filename, never the URL."""
    name = Path(download.url).name
    return name or download.key
