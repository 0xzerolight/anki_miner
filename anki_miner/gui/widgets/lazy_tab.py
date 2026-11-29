"""A main-window tab that is built the first time it is needed (perf, R4-05).

Settings and Utilities together cost about a second of every start, most of it
before the window can paint, and most sessions never open either. The window
registers each as a :class:`LazyTabPlaceholder` instead and swaps the real tab
in (``MainWindow._materialize``) when the user selects it, when navigation
opens it, or when the window needs something only it holds.
"""

from __future__ import annotations

from collections.abc import Callable

from PyQt6.QtWidgets import QWidget


class LazyTabPlaceholder(QWidget):
    """Stands at a main tab's index until the real tab is built.

    Deliberately bare: no layout, no text and no attribute beyond these. The
    window finds its tabs by duck typing (``getattr(widget, "anki_panel",
    None)`` and the like), and every such lookup must find nothing here, the
    same answer a window without that tab gives today.

    The one hook it does answer is the sub-tab route: a restored route lands
    here before the tab exists, is applied when it is built, and is what the
    session saves if the tab is never opened.
    """

    def __init__(self, main_tab_key: str, build: Callable[[], QWidget]) -> None:
        super().__init__()
        self.main_tab_key = main_tab_key
        self.build = build
        self._pending_subtab: str | None = None

    def open_subtab(self, key: str) -> None:
        """Remember the sub-tab to open once the real tab is built."""
        self._pending_subtab = key

    def current_subtab_key(self) -> str | None:
        """The remembered sub-tab, or ``None``."""
        return self._pending_subtab
