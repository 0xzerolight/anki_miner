"""A vertical scroller that asks for its content's full width."""

from __future__ import annotations

from PyQt6.QtCore import QEvent, QObject, QSize
from PyQt6.QtWidgets import QScrollArea


class VerticalScrollArea(QScrollArea):
    """A vertical scroller that asks for its content's full width.

    A plain ``QScrollArea`` asks for almost nothing, so the layout around it
    never learns how wide the content is: in German, System Health's reserved
    state, time and Fix columns outgrew the 600px window and every row scrolled
    sideways, cutting off the Install button and the diagnostics (Z.5). Asking
    for the content's minimum width plus the vertical bar lets the enclosing
    layout, or splitter, size the column, while the height stays free to scroll.
    """

    def minimumSizeHint(self) -> QSize:  # noqa: N802
        hint = super().minimumSizeHint()
        content = self.widget()
        if content is None:
            return hint
        bar = self.verticalScrollBar()
        bar_width = bar.sizeHint().width() if bar is not None else 0
        width = content.minimumSizeHint().width() + bar_width + 2 * self.frameWidth()
        return QSize(max(hint.width(), width), hint.height())

    def eventFilter(self, watched: QObject | None, event: QEvent | None) -> bool:  # noqa: N802
        """Ask for the width again when the content's own minimum changes.

        A button that appears inside the content widens it, but Qt reports that
        to the content only, so the layout around this area kept the old width
        and the right end of every row was cut off.
        """
        if event is not None and event.type() == QEvent.Type.LayoutRequest and watched is self.widget():
            self.updateGeometry()
        return super().eventFilter(watched, event)
