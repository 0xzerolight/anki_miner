"""About dialog for Anki Miner.

Replaces the old ``QMessageBox.about`` HTML blob with a themed
:class:`EnhancedDialog`: logo + name + version, a short blurb, the
keyboard-shortcut list it is handed, and a GitHub link.

Bundled-FFmpeg (GPLv3) attribution lives in ``licenses/ffmpeg/`` in the repo,
not in this dialog.
"""

from __future__ import annotations

from collections.abc import Sequence

from PyQt6.QtCore import QT_TRANSLATE_NOOP, Qt, QUrl
from PyQt6.QtGui import QDesktopServices, QIcon, QShowEvent
from PyQt6.QtWidgets import QGridLayout, QHBoxLayout, QLabel, QVBoxLayout, QWidget

from anki_miner.gui.resources import get_resource_dir
from anki_miner.gui.resources.styles import FONT_SIZES, SPACING
from anki_miner.gui.widgets.base import EnhancedDialog
from anki_miner.utils.i18n import tr_format

GITHUB_URL = "https://github.com/0xzerolight/anki_miner"

ABOUT_BLURB = QT_TRANSLATE_NOOP(
    "AboutDialog",
    "Mine vocabulary cards from video, audio and books into Anki.",
)


class AboutDialog(EnhancedDialog):
    """Compact, themed About card built on :class:`EnhancedDialog`."""

    def __init__(self, version: str, shortcuts: Sequence[tuple[str, str]], parent=None):
        """Build the dialog for ``version``.

        Args:
            version: The version string shown under the name.
            shortcuts: The keyboard table as (key, translated description) rows,
                from ``key_bindings.about_rows`` over the live bindings -- never
                a copy of them, which is how About once kept advertising F1 for
                itself after F1 had become Help.
            parent: The owning window.
        """
        super().__init__(parent, title=self.tr("About Anki Miner"))
        self.setMinimumWidth(440)
        self._shortcuts = tuple(shortcuts)
        self._build(version)

    def _build(self, version: str) -> None:
        self.add_content(self._header_row(version))
        self.add_content(self._blurb_label())
        self.add_content(self._shortcuts_section())

        self.add_button(self.tr("GitHub"), "secondary", self._open_github)
        self.add_close_button(self.tr("Close"))

    def _header_row(self, version: str) -> QWidget:
        row = QWidget()
        layout = QHBoxLayout(row)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(SPACING.md)

        logo = QLabel()
        icon_path = get_resource_dir() / "icons" / "anki_miner.svg"
        if icon_path.exists():
            logo.setPixmap(QIcon(str(icon_path)).pixmap(64, 64))
        logo.setAlignment(Qt.AlignmentFlag.AlignTop)
        layout.addWidget(logo)

        text = QWidget()
        text_layout = QVBoxLayout(text)
        text_layout.setContentsMargins(0, 0, 0, 0)
        text_layout.setSpacing(SPACING.xxs)

        name = QLabel("Anki Miner")
        name.setObjectName("heading1")

        ver = QLabel(tr_format(self.tr("Version %1"), version))
        ver.setObjectName("row-meta")

        text_layout.addWidget(name)
        text_layout.addWidget(ver)
        layout.addWidget(text, 1)

        return row

    def _blurb_label(self) -> QLabel:
        blurb = QLabel(self.tr(ABOUT_BLURB))
        blurb.setWordWrap(True)
        return blurb

    def _shortcuts_section(self) -> QWidget:
        section = QWidget()
        layout = QVBoxLayout(section)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(SPACING.xs)

        heading = QLabel(self.tr("Keyboard Shortcuts"))
        heading.setObjectName("heading3")
        layout.addWidget(heading)

        grid = QGridLayout()
        grid.setContentsMargins(0, 0, 0, 0)
        grid.setHorizontalSpacing(SPACING.md)
        grid.setVerticalSpacing(SPACING.xxs)
        for r, (key, desc) in enumerate(self._shortcuts):
            key_label = QLabel(key)
            key_font = key_label.font()
            key_font.setBold(True)
            key_font.setPixelSize(FONT_SIZES.body_sm)
            key_label.setFont(key_font)
            grid.addWidget(key_label, r, 0, Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop)
            grid.addWidget(QLabel(desc), r, 1)
        grid.setColumnStretch(1, 1)
        layout.addLayout(grid)

        return section

    def showEvent(self, event: QShowEvent | None) -> None:  # noqa: N802 - Qt override
        """Floor the height at what the content needs at the minimum width.

        A window's layout minimum ignores height-for-width, and the blurb wraps:
        at the minimum width it takes a line the minimum never counted, so
        shrinking the dialog squeezed the shortcut rows and cut their descenders
        (Z.5). Measured here, after polish, so the stylesheet's fonts and the
        text scale are in it.
        """
        self.setMinimumHeight(max(self.minimumHeight(), self.heightForWidth(self.minimumWidth())))
        super().showEvent(event)

    def _open_github(self) -> None:
        QDesktopServices.openUrl(QUrl(GITHUB_URL))
