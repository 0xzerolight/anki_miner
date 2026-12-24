"""Form panel base class for consistent settings panels."""

from __future__ import annotations

from typing import ClassVar

from PyQt6.QtCore import QEvent, Qt
from PyQt6.QtWidgets import (
    QAbstractButton,
    QAbstractSpinBox,
    QComboBox,
    QFormLayout,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from anki_miner.gui.resources.styles import SPACING
from anki_miner.gui.utils.focus_ring import KEYBOARD_FOCUS_PROPERTY
from anki_miner.gui.widgets.base.setting_anchor import SettingAnchorHost, SettingTextProvider
from anki_miner.gui.widgets.base.sizing import configure_card_layout, form_row_cap, make_label_fit_text

#: Longest status line a status label renders before the rest
#: moves to its tooltip. The label shares a row with its action button inside a
#: settings card, so a longer line is cut by the card edge anyway.
STATUS_LINE_MAX_CHARS = 140


class FormPanel(SettingAnchorHost, QFrame):
    """Base class for settings panels with consistent card styling.

    Provides:
    - Card-style container with border and padding
    - Header with icon and title
    - Form layout for labeled fields
    - Helper text support
    - Section dividers
    - Setting anchors, so search can address each field (D11)

    Usage:
        panel = FormPanel("Anki Settings", icon="anki")
        panel.add_field("Deck Name", deck_input, "Select target deck")
        panel.add_section("Advanced")
        panel.add_field("Port", port_input)
    """

    def __init__(self, title: str, parent=None):
        """Initialize the form panel.

        Args:
            title: Panel title
            parent: Parent widget
        """
        super().__init__(parent)
        self._title = title

        self._setup_ui()

    def _setup_ui(self) -> None:
        """Set up the panel UI."""
        self.setObjectName("card")
        self.setFrameShape(QFrame.Shape.StyledPanel)

        # Main layout
        self._main_layout = QVBoxLayout()
        configure_card_layout(self._main_layout)

        # Header
        header_layout = QHBoxLayout()
        header_layout.setSpacing(SPACING.xs)

        self._title_label = QLabel(self._title)
        # Top of the Settings type ladder: page title 20, section heading 16,
        # body 14. Sized by the stylesheet alone: its QWidget font rule beats
        # setFont().
        self._title_label.setObjectName("heading2")

        header_layout.addWidget(self._title_label)
        header_layout.addStretch()

        self._main_layout.addLayout(header_layout)

        # Initial form layout for fields added before any section.
        # add_section() opens a new form layout so subsequent fields render
        # under their section heading instead of all stacking in one form.
        self._form_layout = self._new_form_layout()
        self._active_form_layout: QFormLayout = self._form_layout
        # Heading of the section fields are currently landing in, read lazily by
        # the anchor text providers so search matches the section name too.
        self._active_section_label: QLabel | None = None
        self._active_section_synonyms: tuple[str, ...] = ()
        # Every labelled row this panel owns, across all its form layouts, so
        # the field cap can be recomputed as one column when the text scale
        # changes. Sections open new form layouts but share the label column.
        self._form_rows: list[tuple[QLabel | None, QWidget]] = []

        self._main_layout.addLayout(self._form_layout)

        self.setLayout(self._main_layout)

        # Size policy - expand width, fit content height
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Minimum)

    def _new_form_layout(self) -> QFormLayout:
        """Build a QFormLayout configured to match panel conventions."""
        layout = QFormLayout()
        # Rows inside one card are more closely related to each other than the
        # cards are, so their gap is the smaller of the two (D40).
        layout.setSpacing(SPACING.xxs)
        layout.setHorizontalSpacing(SPACING.md)
        layout.setLabelAlignment(Qt.AlignmentFlag.AlignLeft)
        layout.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.ExpandingFieldsGrow)
        # Qt's default form alignment is platform-dependent, and the capped rows
        # below are narrower than the card, so an unset alignment would let some
        # styles centre the form inside a page-wide card.
        layout.setFormAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop)
        return layout

    def _open_form_after_block(self) -> None:
        """Start a fresh form below whatever was just appended to the card (C01).

        ``add_widget`` and ``add_layout`` append to the card's main column, but
        the fields around them live in form layouts that were added earlier. So
        without a new form, every field added after a status line or a button
        row still rendered ABOVE it, and statuses floated under the whole
        section. Opening a form here makes render order equal call order. An
        unused (empty) form layout takes no space: ``QBoxLayout`` skips empty
        items.
        """
        self._active_form_layout = self._new_form_layout()
        self._main_layout.addLayout(self._active_form_layout)

    #: Width of every labelled text box and dropdown, in characters, or 0 to let
    #: each run to the shared row measure. For a page of short names.
    FIELD_CH: ClassVar[int] = 0

    def _apply_field_cap(self) -> None:
        """Stop the fields growing with the card (D5).

        The page is one column wide for every screen, which is much wider than a
        labelled row can spend -- ``ExpandingFieldsGrow`` would otherwise hand a
        text box the whole of it. Every field is capped to the same width so the
        column of inputs keeps a straight right edge: the cap is the row measure
        minus the widest label, because ``QFormLayout`` aligns every field at
        the widest label's x.

        Runs on show and again on a font change, not once at construction: the
        UI text scale is applied live from Settings, and a width frozen at build
        time is stale the moment the user moves that slider.

        It also gives every row label the width of the widest visible label, so
        the forms that sections and T3.01's blocks open all share one input
        column (C02). Labels hidden by a language gate do not count, and a label
        shown or hidden while the page is on screen re-measures at once
        (:meth:`eventFilter`).
        """
        if not self._form_rows:
            return
        widest = max(
            (label.sizeHint().width() for label, _ in self._form_rows if label is not None and label.isVisibleTo(self)),
            default=0,
        )
        for label, field in self._form_rows:
            if label is not None:
                label.setMinimumWidth(widest)
            spacing = self._form_layout.horizontalSpacing() if label is not None else 0
            cap = form_row_cap(field) - (widest + max(spacing, 0) if label is not None else 0)
            if self.FIELD_CH and label is not None and isinstance(field, QLineEdit | QComboBox):
                cap = min(cap, self.FIELD_CH * field.fontMetrics().horizontalAdvance("0"))
                if isinstance(field, QComboBox):
                    field.setMinimumWidth(cap)
            # Never below what the field itself needs: Qt applies a maximum
            # after a minimum, so a smaller cap clips rather than shrinks.
            field.setMaximumWidth(max(cap, field.minimumSizeHint().width()))
        # Dropdowns and number boxes size to their own longest value, which gave
        # every row a different right edge. They share the widest one's width
        # (on a FIELD_CH page the dropdowns already share the text boxes').
        short = [
            field
            for label, field in self._form_rows
            if label is not None
            and label.isVisibleTo(self)
            and isinstance(field, QAbstractSpinBox if self.FIELD_CH else QComboBox | QAbstractSpinBox)
        ]
        shared = max((field.sizeHint().width() for field in short), default=0)
        for field in short:
            field.setMinimumWidth(min(shared, field.maximumWidth()))

    def showEvent(self, event) -> None:  # noqa: N802 - Qt override
        super().showEvent(event)
        self._apply_field_cap()
        # Qt activated this layout before the show event, so the label widths
        # set just now would only land on a later, posted relayout; the first
        # frame (and a search jump measuring positions) would see each form's
        # own label column. Lay out again now.
        self._main_layout.activate()

    def changeEvent(self, event) -> None:  # noqa: N802 - Qt override
        super().changeEvent(event)
        if event is not None and event.type() == QEvent.Type.FontChange:
            self._apply_field_cap()

    def eventFilter(self, obj, event) -> bool:  # noqa: N802 - Qt override
        """Re-measure the label column when a row label is shown or hidden on a visible page.

        The language gate and the probes toggle rows while their page is on
        screen. ShowToParent/HideToParent arrive only for an explicit
        ``setVisible`` on the label, never because the page itself was shown,
        so a page show is not measured twice; a hidden page waits for
        :meth:`showEvent`.
        """
        if (
            event is not None
            and event.type() in (QEvent.Type.ShowToParent, QEvent.Type.HideToParent)
            and self.isVisible()
        ):
            self._apply_field_cap()
        return super().eventFilter(obj, event)

    def _create_field_label(self, text: str) -> QLabel | None:
        """Create a label for a form field with proper sizing.

        Args:
            text: Label text

        Returns:
            Configured QLabel that fits its text content, or None if text is empty
        """
        if not text:
            return None
        label = QLabel(f"{text}:")
        label.setObjectName("field-label")
        label.setIndent(0)
        make_label_fit_text(label)
        # On the page's leading edge, the one its headings, checkboxes and helper
        # lines start at; `column` drops the label's own inset so the text really
        # starts there. Absolute, because QLabel mirrors alignment by its TEXT's
        # direction, and a label can be Latin-only ("Anki:") in a right-to-left UI.
        label.setProperty("column", True)
        leading = Qt.AlignmentFlag.AlignRight if label.isRightToLeft() else Qt.AlignmentFlag.AlignLeft
        label.setAlignment(leading | Qt.AlignmentFlag.AlignAbsolute | Qt.AlignmentFlag.AlignVCenter)
        return label

    def add_field(
        self,
        label: str,
        widget: QWidget,
        helper: str = "",
        *,
        anchor: str = "",
        anchor_focus: QWidget | None = None,
        anchor_text: SettingTextProvider | None = None,
        anchor_ignore: str = "",
    ) -> QWidget:
        """Add a labeled field to the form.

        Args:
            label: Field label text
            widget: Input widget
            helper: Optional tooltip text shown on hover over the field
            anchor: Stable anchor name. Defaults to the panel attribute
                ``widget`` is bound to; pass it explicitly for containers and
                loop-built widgets, which have no attribute to derive from.
            anchor_focus: Control inside ``widget`` that should take focus after
                a search jump. Defaults to ``widget`` itself.
            anchor_text: Extra searchable strings, resolved lazily. Use it so a
                composite row names the controls nested inside it.
            anchor_ignore: Reason this row is infrastructure rather than a
                setting. Registers no anchor.

        Returns:
            The widget that was added (for chaining)
        """
        # Create label with proper sizing (fits text, doesn't expand)
        field_label = self._create_field_label(label)

        if helper:
            widget.setToolTip(helper)

        if field_label is None and widget.objectName() == "helper-text":
            # A note about the field above it: under that field, not under its label.
            form = self._active_form_layout
            form.setWidget(form.rowCount(), QFormLayout.ItemRole.FieldRole, widget)
        elif field_label is None:
            self._active_form_layout.addRow(widget)
        else:
            field_label.setBuddy(widget)
            self._active_form_layout.addRow(field_label, widget)
            field_label.installEventFilter(self)
        self._form_rows.append((field_label, widget))

        self._register_setting_anchor(
            widget,
            field_label=field_label,
            anchor=anchor,
            anchor_focus=anchor_focus,
            anchor_text=anchor_text,
            anchor_ignore=anchor_ignore,
            required=True,
        )
        return widget

    def add_widget(
        self,
        widget: QWidget,
        stretch: int = 0,
        *,
        anchor: str = "",
        anchor_focus: QWidget | None = None,
        anchor_text: SettingTextProvider | None = None,
        anchor_ignore: str = "",
    ) -> QWidget:
        """Add a widget directly to the main layout (not in form).

        Unlike :meth:`add_field`, anchoring here is opt-in: this path carries
        status readouts, helper prose and action buttons as often as it carries
        settings. Pass ``anchor`` for the ones that are settings.

        Args:
            widget: Widget to add
            stretch: Layout stretch factor
            anchor: Stable anchor name; omit to register no anchor
            anchor_focus: Control inside ``widget`` that should take focus
            anchor_text: Extra searchable strings, resolved lazily
            anchor_ignore: Reason this widget is infrastructure, not a setting

        Returns:
            The widget that was added
        """
        self._main_layout.addWidget(widget, stretch)
        self._open_form_after_block()
        self._register_setting_anchor(
            widget,
            field_label=None,
            anchor=anchor,
            anchor_focus=anchor_focus,
            anchor_text=anchor_text,
            anchor_ignore=anchor_ignore,
            required=False,
        )
        return widget

    def add_field_hint(self, hint: QLabel) -> None:
        """Put a helper line under the field added last, on the field's own left edge."""
        # A wrapping label asks for a narrow, tall box; it takes the field column.
        policy = hint.sizePolicy()
        policy.setHorizontalPolicy(QSizePolicy.Policy.Expanding)
        hint.setSizePolicy(policy)
        self._active_form_layout.addRow(QLabel(), hint)

    def add_layout(self, layout) -> None:
        """Add a layout directly to the main layout.

        Args:
            layout: Layout to add
        """
        self._main_layout.addLayout(layout)
        self._open_form_after_block()

    def add_section(
        self,
        title: str,
        *,
        trailing: QWidget | None = None,
        synonyms: tuple[str, ...] = (),
    ) -> None:
        """Add a section heading and open a fresh form under it.

        Args:
            title: Section title.
            trailing: Optional control shown at the right end of the heading
                row, for an action that belongs to the whole section (D13's
                "Fill in automatically").
            synonyms: Untranslated old names of this section. Every row added
                under it answers to them in settings search, so a renamed
                heading keeps the vocabulary users learned (C16).
        """
        # A heading sits clearly closer to its own rows than to the section above.
        # The gap is the heading's own margin, so a section the language gate
        # hides takes its gap with it.
        above = SPACING.xxs if self._active_section_label is None and not self._form_rows else SPACING.md

        section_label = QLabel(title)
        # One step above body text, at body weight (QLabel#settings-subheading).
        section_label.setObjectName("settings-subheading")

        if trailing is None:
            section_label.setContentsMargins(0, above, 0, 0)
            self._main_layout.addWidget(section_label)
        else:
            heading_row = QHBoxLayout()
            heading_row.setContentsMargins(0, above, 0, 0)
            heading_row.addWidget(section_label)
            heading_row.addStretch()
            heading_row.addWidget(trailing)
            self._main_layout.addLayout(heading_row)
        self._active_section_label = section_label
        self._active_section_synonyms = tuple(synonyms)

        # Open a fresh form layout so fields added next render under this
        # section heading. Without this, every field would land in the
        # initial form layout and all section labels would stack below.
        self._active_form_layout = self._new_form_layout()
        self._main_layout.addLayout(self._active_form_layout)

    def add_stretch(self, factor: int = 1) -> None:
        """Add stretch to push content.

        Args:
            factor: Stretch factor
        """
        self._main_layout.addStretch(factor)

    @staticmethod
    def set_status_text(label: QLabel, text: str, *, status: str | None = None) -> None:
        """Put *text* on the one-line status label beside an action, hover-readable.

        Every in-app installer routes its outcome here as ``str(exc)`` on failure
        (``InstallWorker.report_failure`` -> ``result_ready(False, msg)``), and an
        exception is not a status line. A macOS dyld failure is three lines of
        ``dlopen(…)`` / ``Referenced from:`` / ``Expected in:``, and a QLabel
        renders them as three rows that overflow the settings card and are cut at
        its edge: unreadable on screen, and unquotable in a bug report. So
        whitespace runs (newlines included) collapse to single spaces, the line is
        capped, and the tooltip carries the original exactly as it arrived. The
        full text is in ``anki_miner.log`` either way.

        Deliberately not ``ElidingLabel``: its displayed text depends on the
        widget's pixel width, and roughly sixty tests assert these labels'
        ``text()`` verbatim. Capping by characters keeps the rendered string a
        function of the message alone.

        ``status``, when given, becomes the label's ``status`` property
        (``success``, ``error``, ``checking`` or ``info``) and the label is
        repolished so the stylesheet colour follows (C04). ``info`` has no colour
        rule, so it reads in the neutral text colour.
        """
        one_line = " ".join(text.split())
        if len(one_line) > STATUS_LINE_MAX_CHARS:
            label.setText(one_line[: STATUS_LINE_MAX_CHARS - 1].rstrip() + "…")
            label.setToolTip(text)
        else:
            label.setText(one_line)
            # A tooltip only where the label is not already showing everything; an
            # unconditional one would repeat the visible line on every hover.
            label.setToolTip(text if one_line != text else "")
        if status is not None:
            label.setProperty("status", status)
            if style := label.style():
                style.unpolish(label)
                style.polish(label)

    @staticmethod
    def hand_off_focus(leaving: QWidget, target: QWidget) -> None:
        """Move focus from ``leaving`` to ``target`` when the caller is about to hide or disable ``leaving``.

        Hiding or disabling the focus widget makes Qt focus the next control in
        the tab chain, often in another row or section, so a Reset or Remove
        that goes away once pressed threw a keyboard user out of the place they
        were working. A keyboard press keeps its ring on ``target``; a mouse
        click does not earn one (the chain panels' arrow hand-off does the same).
        """
        if not leaving.hasFocus():
            return
        by_keyboard = bool(leaving.property(KEYBOARD_FOCUS_PROPERTY))
        target.setFocus(Qt.FocusReason.TabFocusReason if by_keyboard else Qt.FocusReason.OtherFocusReason)

    @property
    def main_layout(self) -> QVBoxLayout:
        """Get the main layout for direct manipulation."""
        return self._main_layout

    # ------------------------------------------------------------------
    # Setting anchors (D11)
    # ------------------------------------------------------------------

    def _register_setting_anchor(
        self,
        widget: QWidget,
        *,
        field_label: QLabel | None,
        anchor: str,
        anchor_focus: QWidget | None,
        anchor_text: SettingTextProvider | None,
        anchor_ignore: str,
        required: bool,
    ) -> None:
        """Register (or deliberately skip) the anchor for one added widget."""
        if not self.ANCHOR_NAMESPACE:
            # Not a settings surface — plain FormPanel use, e.g. in tests.
            return
        if anchor_ignore:
            self.ignore_setting_widget(widget, anchor_ignore)
            return
        if isinstance(widget, QLabel):
            # A bare label row is prose (guidance, warnings), not a control.
            return
        name = anchor or self._panel_attribute_name(widget)
        if not name:
            if not required:
                return
            raise ValueError(
                f"{type(self).__name__}: {type(widget).__name__} is not bound to a panel "
                "attribute, so its anchor id cannot be derived — pass anchor= or anchor_ignore="
            )
        self.register_setting(
            name,
            widget,
            self._field_text_provider(widget, field_label, anchor_text),
            focus=anchor_focus,
        )

    def _panel_attribute_name(self, widget: QWidget) -> str:
        """Return the attribute ``widget`` is bound to on this panel, if any.

        Code-derived, so the resulting id survives reordering, restyling and
        translation. Loop-built and container widgets have no attribute; those
        call sites pass ``anchor=`` instead.
        """
        for name, value in vars(self).items():
            if value is widget:
                return name.lstrip("_")
        return ""

    def _field_text_provider(
        self,
        widget: QWidget,
        field_label: QLabel | None,
        extra: SettingTextProvider | None,
    ) -> SettingTextProvider:
        """Build the lazy searchable-text provider for one field.

        Everything is read at call time from widgets that already hold the
        translated strings, so the index tracks whatever translator is installed
        — see ``setting_anchor``'s module docstring.
        """
        section_label = self._active_section_label
        section_synonyms = self._active_section_synonyms
        title_label = self._title_label

        def provider() -> tuple[str, ...]:
            parts: list[str] = []
            if field_label is not None:
                parts.append(field_label.text())
            if isinstance(widget, QAbstractButton):
                # A label-less checkbox carries its own caption; a QLineEdit's
                # text() is the user's value, not a name, so it is never read.
                parts.append(widget.text())
            parts.append(widget.toolTip())
            if extra is not None:
                parts.extend(extra())
            if section_label is not None:
                parts.append(section_label.text())
                parts.extend(section_synonyms)
            parts.append(title_label.text())
            return tuple(parts)

        return provider
