"""Pre-run metadata editor for condensed audio outputs (Issue #113)."""

from __future__ import annotations

from pathlib import Path

from PyQt6.QtCore import Qt
from PyQt6.QtGui import QPixmap
from PyQt6.QtWidgets import (
    QDialog,
    QDialogButtonBox,
    QGridLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from anki_miner.gui.resources.styles import SPACING
from anki_miner.gui.utils.keyboard_shortcuts import disown_default_buttons, primary_action_shortcut
from anki_miner.gui.utils.qt_helpers import add_min_max_buttons, configure_data_view
from anki_miner.gui.widgets.enhanced.file_selector import FileSelector
from anki_miner.gui.widgets.enhanced.modern_button import ModernButton
from anki_miner.services.audio_tagger import TrackMetadata

_PREVIEW_EDGE = 96
_IMAGE_FILTER = "Images (*.jpg *.jpeg *.png *.webp)"


class CondenseMetadataDialog(QDialog):
    """Editable per-file tag table + global genre/artist/artwork fields.

    Dumb view: the caller computes the pre-fill (``prefill_track_metadata``)
    and applies the result; Cancel aborts the condense run at the call site.
    ``metadata()`` is meaningful only after ``exec()`` returned Accepted.
    """

    COL_FILE, COL_TRACK, COL_TITLE, COL_ALBUM, COL_ARTIST = range(5)

    def __init__(
        self,
        filenames: list[str],
        prefill: list[TrackMetadata],
        *,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle(self.tr("Condensed Audio Metadata"))
        add_min_max_buttons(self)
        # Wide enough for all five columns; Qt keeps it inside the screen.
        self.resize(860, 560)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(SPACING.lg, SPACING.lg, SPACING.lg, SPACING.lg)
        layout.setSpacing(SPACING.md)

        # --- global fields -------------------------------------------------
        # One grid, so the three labels and the three fields share their edges.
        fields = QGridLayout()
        fields.setHorizontalSpacing(SPACING.sm)
        fields.setVerticalSpacing(SPACING.sm)
        fields.setColumnStretch(1, 1)
        fields.addWidget(QLabel(self.tr("Artist:")), 0, 0)
        self.artist_edit = QLineEdit()
        fields.addWidget(self.artist_edit, 0, 1)
        self.apply_artist_button = ModernButton(self.tr("Apply to all rows"), variant="secondary")
        self.apply_artist_button.clicked.connect(self._apply_artist_to_all)
        fields.addWidget(self.apply_artist_button, 0, 2)

        fields.addWidget(QLabel(self.tr("Genre:")), 1, 0)
        self.genre_edit = QLineEdit(self.tr("Condensed Audio"))
        fields.addWidget(self.genre_edit, 1, 1)

        artwork_label = QLabel(self.tr("Artwork:"))
        fields.addWidget(artwork_label, 2, 0)
        self.artwork_selector = FileSelector(
            label="",
            file_mode=True,
            file_filter=_IMAGE_FILTER,
            optional=True,
        )
        self.artwork_selector.path_changed.connect(self._update_artwork_preview)
        self.artwork_selector.input.setAccessibleName(artwork_label.text())
        fields.addWidget(self.artwork_selector, 2, 1, 1, 2)
        self.artwork_preview = QLabel()
        self.artwork_preview.setFixedSize(_PREVIEW_EDGE, _PREVIEW_EDGE)
        self.artwork_preview.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.artwork_preview.hide()  # until there is a picture to show
        fields.addWidget(self.artwork_preview, 0, 3, 3, 1)
        layout.addLayout(fields)

        # --- per-file table ------------------------------------------------
        self.table = QTableWidget(len(filenames), 5, self)
        self.table.setHorizontalHeaderLabels(
            [self.tr("File"), self.tr("Track #"), self.tr("Title"), self.tr("Album"), self.tr("Artist")]
        )
        vertical_header = self.table.verticalHeader()
        if vertical_header is not None:
            vertical_header.setVisible(False)
        for row, (name, meta) in enumerate(zip(filenames, prefill, strict=True)):
            file_item = QTableWidgetItem(name)
            file_item.setFlags(Qt.ItemFlag.ItemIsEnabled)  # read-only
            self.table.setItem(row, self.COL_FILE, file_item)
            track_text = "" if meta.track is None else str(meta.track)
            self.table.setItem(row, self.COL_TRACK, QTableWidgetItem(track_text))
            self.table.setItem(row, self.COL_TITLE, QTableWidgetItem(meta.title))
            self.table.setItem(row, self.COL_ALBUM, QTableWidgetItem(meta.album))
            self.table.setItem(row, self.COL_ARTIST, QTableWidgetItem(meta.artist))
        header = self.table.horizontalHeader()
        if header is not None:
            header.setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
            for column in (self.COL_FILE, self.COL_TRACK):
                header.setSectionResizeMode(column, QHeaderView.ResizeMode.ResizeToContents)
        configure_data_view(self.table)
        layout.addWidget(self.table, 1)

        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        ok_button = buttons.button(QDialogButtonBox.StandardButton.Ok)
        if ok_button is not None:
            # No default button here (below), so the accent has to be asked for.
            ok_button.setObjectName("primary")
        layout.addWidget(buttons)
        # Return commits kana in the Artist and Genre fields; it must not start
        # the run (D49). Ctrl+Enter confirms, as everywhere else.
        disown_default_buttons(self)
        primary_action_shortcut(self, self.accept)

    def metadata(self) -> list[TrackMetadata]:
        """Fold table rows + global genre/artwork into per-file metadata."""
        genre = self.genre_edit.text().strip()
        artwork = self._artwork_path()
        result: list[TrackMetadata] = []
        for row in range(self.table.rowCount()):
            result.append(
                TrackMetadata(
                    title=self._cell(row, self.COL_TITLE),
                    album=self._cell(row, self.COL_ALBUM),
                    artist=self._cell(row, self.COL_ARTIST),
                    track=self._parse_track(self._cell(row, self.COL_TRACK)),
                    genre=genre,
                    artwork_path=artwork,
                )
            )
        return result

    def _cell(self, row: int, col: int) -> str:
        item = self.table.item(row, col)
        return item.text().strip() if item is not None else ""

    @staticmethod
    def _parse_track(text: str) -> int | None:
        try:
            return int(text)
        except ValueError:
            return None

    def _apply_artist_to_all(self) -> None:
        artist = self.artist_edit.text().strip()
        for row in range(self.table.rowCount()):
            item = self.table.item(row, self.COL_ARTIST)
            if item is not None:
                item.setText(artist)

    def _artwork_path(self) -> Path | None:
        raw = self.artwork_selector.get_path()
        if not raw:
            return None
        path = Path(raw)
        return path if path.is_file() else None

    def _update_artwork_preview(self, raw: str) -> None:
        pixmap = QPixmap(raw) if raw else QPixmap()
        if pixmap.isNull():
            self.artwork_preview.clear()
            self.artwork_preview.hide()
            return
        self.artwork_preview.show()
        self.artwork_preview.setPixmap(
            pixmap.scaled(
                _PREVIEW_EDGE,
                _PREVIEW_EDGE,
                Qt.AspectRatioMode.KeepAspectRatio,
                Qt.TransformationMode.SmoothTransformation,
            )
        )
