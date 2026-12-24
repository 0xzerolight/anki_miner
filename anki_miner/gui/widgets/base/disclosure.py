"""A power-user disclosure: a checkbox row that shows extra settings under it."""

from __future__ import annotations

from PyQt6.QtCore import QRect
from PyQt6.QtWidgets import QCheckBox, QGroupBox, QStyle, QStyleOptionButton, QStylePainter, QVBoxLayout, QWidget

from anki_miner.gui.resources.styles import SPACING

#: The title row is as tall as its tick box: ``QGroupBox::indicator`` in
#: common.qss is 18 px plus a 2 px border on each side.
_TITLE_ROW = 22
#: The body starts where the title text does: the tick box, then the same
#: ``spacing-xs`` gap a QCheckBox leaves before its text.
_BODY_INDENT = _TITLE_ROW + SPACING.xs


class _Disclosure(QGroupBox):
    """A checkable group box whose title row also reads right to left.

    Qt's stylesheet style never mirrors a group box title: in a right-to-left UI
    the tick box lands on the far side of its text and the text is clipped. There
    the row is drawn as the checkbox it stands for.
    """

    def __init__(self, title: str) -> None:
        super().__init__(title)
        self._row = QCheckBox(self)  # style source only, never shown
        self._row.hide()

    def paintEvent(self, a0) -> None:  # noqa: N802 - Qt override
        if not self.isRightToLeft():
            super().paintEvent(a0)
            return
        self._row.ensurePolished()
        option = QStyleOptionButton()
        option.initFrom(self)
        option.rect = QRect(0, 0, self.width(), _TITLE_ROW)
        option.text = self.title()
        option.state |= QStyle.StateFlag.State_On if self.isChecked() else QStyle.StateFlag.State_Off
        QStylePainter(self, self._row).drawControl(QStyle.ControlElement.CE_CheckBox, option)


def make_disclosure(title: str, body: QWidget) -> QGroupBox:
    """Return a collapsed disclosure titled ``title`` that shows ``body`` when ticked.

    A checkable QGroupBox, for its tick, title and keyboard handling. Qt's own
    checkable group only disables its children, so the body is hidden and shown
    instead. common.qss draws ``QGroupBox[disclosure="true"]`` as body text with
    no frame, so it reads as one more checkbox row rather than a heading.
    """
    group = _Disclosure(title)
    group.setCheckable(True)
    group.setChecked(False)
    group.setProperty("disclosure", True)
    layout = QVBoxLayout(group)
    # The title is drawn over the group's top row. An empty layout still counts
    # its margins, so the top margin is exactly that row (a collapsed disclosure
    # stays one row tall) and the gap under the title rides on the body, which is
    # hidden with it.
    # Qt mirrors a layout's items, never its margins.
    left, right = (0, _BODY_INDENT) if group.isRightToLeft() else (_BODY_INDENT, 0)
    layout.setContentsMargins(left, _TITLE_ROW, right, 0)
    body.setContentsMargins(0, SPACING.xxs, 0, 0)
    layout.addWidget(body)
    body.setVisible(False)
    group.toggled.connect(body.setVisible)
    return group
