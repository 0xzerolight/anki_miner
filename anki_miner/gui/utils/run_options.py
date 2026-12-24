"""Persist a workflow screen's inline run options into the saved config.

An inline run option is a control the user sets on the screen that runs the
work -- "Review words before mining", Card Backfill's field groups --
rather than in Settings. They are ordinary preferences, so they belong in
``AnkiMinerConfig`` and travel with a settings profile or an export, exactly
as the Condense and Download tabs' options already do.

The screen declares ``run_options_changed`` itself and mixes this in for the
behaviour. The signal cannot live here: a ``pyqtSignal`` on a mixin that is
not a ``QObject`` never binds, and making the mixin a ``QObject`` reintroduces
the metaclass conflict documented in ``gui/presenters/gui_presenter.py``.
``TaskPublisherMixin`` is the same shape for the same reason.

Two guards, both load-bearing:

* :meth:`RunOptionsMixin.seeding` suppresses the persist path while widgets are
  being written to programmatically. Saving fires ``config_refreshed``, which
  re-enters every screen's ``update_config``, which re-seeds -- without this the
  first toggle loops. It is re-entrant because a re-seed legitimately nests
  (Card Backfill re-gates its checkboxes from inside its own seed).
* :meth:`RunOptionsMixin.persist_run_options` returns early when nothing
  actually moved, so an unrelated save (a theme toggle, a settings commit)
  cannot chain into another.

A number box steps through values on the way to the one the user wants, and a
save rewrites the settings file and refreshes every screen, so its option goes
through :meth:`RunOptionsMixin.persist_run_options_soon` instead: ``config``
follows every step and the save waits for a pause.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import replace
from typing import Any, cast

from PyQt6.QtCore import QObject, QTimer, pyqtBoundSignal

from anki_miner.config import AnkiMinerConfig

#: How long a stepping number rests before it is saved.
_SETTLE_MS = 500


class RunOptionsMixin:
    """Seed-guarded persistence for a screen's inline run options.

    The host must own a ``config: AnkiMinerConfig`` attribute and declare
    ``run_options_changed = pyqtSignal(object)``.
    """

    # What the host provides. Bare annotations only -- no runtime class
    # attribute, so the host's real pyqtSignal is untouched. Same convention as
    # ``MiningTabBase.config``.
    config: AnkiMinerConfig
    run_options_changed: pyqtBoundSignal

    #: Depth of the active seed guard. An int, not a bool: a re-seed nests.
    _seed_depth: int = 0

    #: Options already in ``config`` whose save is still waiting.
    _unsaved_run_options: dict[str, Any] | None = None
    _settle_timer: QTimer | None = None

    @property
    def _seeding(self) -> bool:
        """Whether a programmatic seed is in progress."""
        return self._seed_depth > 0

    @contextmanager
    def seeding(self) -> Iterator[None]:
        """Suppress persistence while widgets are written to programmatically."""
        self._seed_depth += 1
        try:
            yield
        finally:
            self._seed_depth -= 1

    def persist_run_options(self, **fields: Any) -> bool:
        """Fold edited options into the config and emit; report whether it did.

        Returns ``False`` without emitting while seeding, and when every value
        already matches -- so a slot wired to several widgets can be connected
        once per widget without multiplying saves.

        ``fields`` is ``Any`` rather than ``object`` because the config's fields
        are heterogeneous: a ``**dict[str, object]`` splat fails every one of
        ``replace``'s per-field overloads.
        """
        if self._seeding:
            return False
        config = self.config
        new_config = replace(config, **fields)
        if new_config == config:
            return False
        self.config = new_config
        self._emit_run_options()
        return True

    def persist_run_options_soon(self, **fields: Any) -> None:
        """Fold edited options into the config now, and emit once they settle."""
        if self._seeding:
            return
        changed = {name: value for name, value in fields.items() if getattr(self.config, name) != value}
        if not changed:
            return
        self.config = replace(self.config, **changed)
        self._unsaved_run_options = {**(self._unsaved_run_options or {}), **changed}
        if self._settle_timer is None:
            self._settle_timer = QTimer(cast(QObject, self))
            self._settle_timer.setSingleShot(True)
            self._settle_timer.setInterval(_SETTLE_MS)
            self._settle_timer.timeout.connect(self.flush_run_options)
        self._settle_timer.start()

    def flush_run_options(self) -> None:
        """Emit options still waiting to settle; a no-op when none are."""
        if self._unsaved_run_options:
            self._emit_run_options()

    def with_unsaved_run_options(self, config: AnkiMinerConfig) -> AnkiMinerConfig:
        """An incoming config carrying the options still waiting, so it cannot put old values back."""
        return replace(config, **self._unsaved_run_options) if self._unsaved_run_options else config

    def _emit_run_options(self) -> None:
        self._unsaved_run_options = None
        if self._settle_timer is not None:
            self._settle_timer.stop()
        self.run_options_changed.emit(self.config)
