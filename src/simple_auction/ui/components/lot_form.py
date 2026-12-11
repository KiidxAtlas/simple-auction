import math
import tempfile
from copy import deepcopy
from dataclasses import replace
from functools import partial
from pathlib import Path

from PySide6.QtCore import QSize, Qt, QUrl, Signal
from PySide6.QtGui import (
    QAction,
    QColor,
    QDesktopServices,
    QIcon,
    QIntValidator,
    QKeySequence,
    QPalette,
    QShortcut,
)
from PySide6.QtWidgets import (
    QApplication,
    QBoxLayout,
    QCheckBox,
    QComboBox,
    QFileDialog,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLayout,
    QLineEdit,
    QListView,
    QListWidget,
    QListWidgetItem,
    QMenu,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QStackedWidget,
    QStyledItemDelegate,
    QVBoxLayout,
    QWidget,
)

from simple_auction.constants import TITLE_MAX_LENGTH
from simple_auction.models import Lot
from simple_auction.services import check_findings, dossier, image
from simple_auction.services.conditions import DEFAULT_CONDITIONS, ConditionOption
from simple_auction.services.listing import (
    condition_desc,
    find_option,
    title_case_name,
)
from simple_auction.services.lookup import LookupResult
from simple_auction.services.research import valid_suggested_year
from simple_auction.services.serial_links import (
    SerialLink,
    build_url,
)
from simple_auction.services.title_layout import (
    CA_LEGALITY,
    CA_TITLE_TEXT,
    CUSTOM_PREFIX,
    DEFAULT_DESC_FIELDS,
    DEFAULT_FIELDS,
    GUN_TYPES,
    PREVIOUS_DEFAULT_DESC_FIELDS,
    CustomField,
    desc_line_map,
    is_custom_key,
    is_shotgun_type,
    labels,
    prefixes,
    repair_description,
    update_desc_fields,
    update_title,
    validate,
    validate_desc,
)
from simple_auction.ui import strings, theme
from simple_auction.ui.components.lot_findings import LotFindingsCard
from simple_auction.ui.components.scrollable_line_edit import ScrollableLineEdit
from simple_auction.ui.flow_layout import FlowLayout
from simple_auction.ui.photo_preview import PhotoPreview

PHOTO_SUFFIXES = (".jpg", ".jpeg", ".png", ".heic", ".webp")
PHOTO_GRID = QSize(theme.THUMB_SIZE + 16, theme.THUMB_SIZE + 44)
PHOTO_MAX_ROWS = 3


def _field(
    label: str,
    widget: QWidget,
    aside: QWidget | None = None,
    *,
    buddy: QWidget | None = None,
    auto_tip: str = "",
) -> QWidget:
    """A small label stacked above its input, with an optional note at the right.

    `auto_tip` adds an "Auto-filled" badge explaining what the app writes there.
    """
    box = QWidget()
    layout = QVBoxLayout(box)
    layout.setContentsMargins(0, 0, 0, 0)
    layout.setSpacing(5)
    text = QLabel(label)
    text.setObjectName("fieldLabel")
    text.setBuddy(buddy or widget)
    label_row = QHBoxLayout()
    label_row.setSpacing(8)
    label_row.addWidget(text)
    if auto_tip:
        badge = QLabel(strings.AUTO_BADGE)
        badge.setObjectName("autoBadge")
        badge.setToolTip(auto_tip)
        label_row.addWidget(badge)
    label_row.addStretch(1)
    if aside is not None:
        label_row.addWidget(aside)
    layout.addLayout(label_row)
    # Any extra height goes to the input (e.g. a growing description).
    layout.addWidget(widget, 1)
    return box


def _card(title: str) -> tuple[QFrame, QVBoxLayout]:
    card = QFrame()
    card.setObjectName("card")
    layout = QVBoxLayout(card)
    layout.setContentsMargins(18, 16, 18, 18)
    layout.setSpacing(12)
    heading = QLabel(title)
    heading.setObjectName("cardTitle")
    layout.addWidget(heading)
    return card, layout


class _Disclosure(QFrame):
    """Optional fields stay keyboard-accessible without dominating the editor."""

    def __init__(self, title: str) -> None:
        super().__init__()
        self.setObjectName("card")
        self._title = title
        layout = QVBoxLayout(self)
        layout.setContentsMargins(18, 12, 18, 12)
        layout.setSpacing(10)
        self.toggle = QPushButton()
        self.toggle.setObjectName("disclosure")
        self.toggle.setCheckable(True)
        self.toggle.setAccessibleName(title)
        self.content = QWidget()
        self.body = QVBoxLayout(self.content)
        self.body.setContentsMargins(0, 0, 0, 0)
        self.body.setSpacing(10)
        layout.addWidget(self.toggle)
        layout.addWidget(self.content)
        self.toggle.toggled.connect(self.set_expanded)
        self.set_expanded(False)

    def set_expanded(self, expanded: bool) -> None:
        self.toggle.setChecked(expanded)
        self.toggle.setText(f"{'▾' if expanded else '▸'} {self._title}")
        self.content.setVisible(expanded)


class _FieldGrid(QWidget):
    """Fields in as many equal columns as fit (up to `max_columns`), so short
    fields sit side by side instead of each taking a row, and inputs are
    never squeezed below a readable width."""

    def __init__(self, items: list[tuple[QWidget, bool]], max_columns: int = 2) -> None:
        """items: (widget, full_width) in reading order."""
        super().__init__()
        self._items = items
        self._max_columns = max_columns
        self._columns = 0
        self.grid = QGridLayout(self)
        self.grid.setContentsMargins(0, 0, 0, 0)
        self.grid.setHorizontalSpacing(theme.SPACING + 2)
        self.grid.setVerticalSpacing(12)
        # Our minimum is the one-column width (see minimumSizeHint), so the
        # grid can be narrowed below several columns' width and then reflow.
        self.grid.setSizeConstraint(QLayout.SizeConstraint.SetNoConstraint)
        # Items the user has switched off (see set_item_shown).
        self._off: set[QWidget] = set()
        self._place(max_columns)

    def set_item_shown(self, widget: QWidget, shown: bool) -> None:
        """Show or hide one item, reflowing so a hidden one leaves no gap."""
        widget.setVisible(shown)
        if shown:
            self._off.discard(widget)
        else:
            self._off.add(widget)
        self.relayout()

    def is_item_shown(self, widget: QWidget) -> bool:
        return widget not in self._off

    def minimumSizeHint(self) -> QSize:
        width = max(
            (
                w.minimumSizeHint().width()
                for w, _full in self._items
                if not w.isHidden() and w not in self._off
            ),
            default=0,
        )
        return QSize(width, self.grid.minimumSize().height())

    def relayout(self) -> None:
        """Re-place the items after one was shown or hidden."""
        columns, self._columns = self._columns, 0
        self._place(columns)

    def _place(self, columns: int) -> None:
        if columns == self._columns:
            return
        self._columns = columns
        for widget, _full in self._items:
            self.grid.removeWidget(widget)
        row = col = 0
        # Switched-off items take no cell.
        for widget, full in ((w, f) for w, f in self._items if w not in self._off):
            if full or columns == 1:
                if col:
                    row, col = row + 1, 0
                self.grid.addWidget(
                    widget, row, 0, 1, columns, Qt.AlignmentFlag.AlignTop
                )
                row += 1
            else:
                self.grid.addWidget(widget, row, col, Qt.AlignmentFlag.AlignTop)
                col += 1
                if col == columns:
                    row, col = row + 1, 0
        for c in range(self._max_columns):
            self.grid.setColumnStretch(c, int(c < columns))
        self.updateGeometry()

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        spacing = self.grid.horizontalSpacing()
        fit = (self.width() + spacing) // (theme.FIELD_MIN_WIDTH + spacing)
        self._place(max(1, min(self._max_columns, fit)))


def _icon_button(name: str, tip: str) -> QPushButton:
    button = QPushButton()
    button.setObjectName("iconButton")
    button.setToolTip(tip)
    button.setAccessibleName(tip)
    theme.set_icon(button, name)
    return button


class _BlankAsNone(QStyledItemDelegate):
    """Shows an empty dropdown choice as a muted "None" in the open list; the
    choice itself (and so the field once picked) stays empty."""

    def initStyleOption(self, option, index) -> None:
        super().initStyleOption(option, index)
        if not option.text:
            option.text = strings.NONE_CHOICE
            option.palette.setColor(
                QPalette.ColorRole.Text, QColor(theme.colors().muted)
            )


class _PhotoDrop(QFrame):
    """The photos area: accepts image files dragged from Explorer/Finder."""

    dropped = Signal(list)  # list[Path]

    def __init__(self) -> None:
        super().__init__()
        self.setObjectName("photoDrop")
        self.setAcceptDrops(True)

    @staticmethod
    def _images(event) -> list[Path]:
        return [
            Path(url.toLocalFile())
            for url in event.mimeData().urls()
            if url.isLocalFile() and url.toLocalFile().lower().endswith(PHOTO_SUFFIXES)
        ]

    def dragEnterEvent(self, event) -> None:
        if self.isEnabled() and self._images(event):
            event.acceptProposedAction()
            theme.repolish(self, state="dragging")
        else:
            event.ignore()

    def dragMoveEvent(self, event) -> None:
        event.acceptProposedAction()

    def dragLeaveEvent(self, event) -> None:
        theme.repolish(self, state=None)
        super().dragLeaveEvent(event)

    def dropEvent(self, event) -> None:
        theme.repolish(self, state=None)
        if images := self._images(event):
            event.acceptProposedAction()
            self.dropped.emit(images)
        else:
            event.ignore()


SAVE_RETRY = "Retry save"
SAVE_DETAILS = "Details…"
CHOKE_SIZE = strings.CHOKE_SIZE
CHOKE_SIZE_PLACEHOLDER = strings.CHOKE_SIZE_PLACEHOLDER
CHOKE_SIZE_MISSING = strings.CHOKE_SIZE_MISSING
LISTING_HINT = "Auto-filled parts follow the fields; words you type are kept."
REBUILD = "Rebuild from details…"
REBUILD_TIP = (
    "Rewrite the auto-filled title and description from the fields above. "
    "You'll confirm first; your own wording is kept."
)
REBUILD_TITLE = "Rebuild listing text"
REBUILD_CURRENT = "The title and description already match the details."
REBUILD_KEEPS = "Your own wording is kept. Rebuild now?"
LISTING_UPDATED = "Listing text updated from the fields above."
LISTING_REBUILT = "Listing text rebuilt from the details."
OVER_LIMIT = "{n} {word} over limit"
REVIEW_HISTORY = "Version history…"


class LotForm(QWidget):
    changed = Signal()  # the user edited something; autosave soon
    save_now = Signal()  # Cmd/Ctrl+S: save without waiting
    export_requested = Signal()
    new_auction_requested = Signal()
    new_lot_requested = Signal()  # add a lot to the open lot's auction
    import_requested = Signal()
    delete_requested = Signal()  # delete the open lot
    step_requested = Signal(int)  # -1 previous lot, +1 next lot
    serial_lookup_requested = Signal(str)
    research_toggled = Signal(bool)
    phone_requested = Signal()
    duplicates_requested = Signal()
    duplicate_requested = Signal()
    history_requested = Signal()  # Version history for the open lot
    save_details_requested = Signal()  # the failed save's details

    def __init__(self) -> None:
        super().__init__()
        self._lot: Lot | None = None
        self._looked_up = ""  # last serial sent for lookup
        self._auction_no: int | None = None
        self._photos: list[Path] = []
        self._saved_photos: list[Path] = []
        self._scratch: tempfile.TemporaryDirectory | None = None
        self._dirty = False
        self._loading = False
        self._review_identity: tuple = ()
        self._link_buttons: list[tuple[QPushButton, SerialLink]] = []
        self._title_fields = list(DEFAULT_FIELDS)
        self._applied_title_lot = Lot(0)
        # Condition choices from Settings, and the condition whose text is
        # currently in the title/description (so changing it replaces that).
        self._conditions: list[ConditionOption] = list(DEFAULT_CONDITIONS)
        self._applied_condition = ""
        self._applied_condition_note = ""
        # Custom fields from Settings, their line edits by field id, and the
        # text written before each one's value in the title (now and as last
        # applied to the title, so a changed prefix replaces the old one).
        self._custom_fields: list[CustomField] = []
        self._custom_inputs: dict[str, QLineEdit] = {}
        self._prefixes: dict[str, str] = {}
        self._applied_prefixes: dict[str, str] = {}
        # Fields written as "Label: value" lines at the top of the description,
        # and the lines/labels last written (so changes replace them).
        self._desc_fields = list(DEFAULT_DESC_FIELDS)
        self._applied_desc_lines: dict[str, str] = {}
        self._applied_desc_labels: dict[str, str] = {}

        self.stack = QStackedWidget()
        self.stack.addWidget(self._build_empty())
        self.stack.addWidget(self._build_editor())
        # Below this the editor would have to squeeze its fields; the
        # window's panels give way instead.
        self.setMinimumWidth(theme.EDITOR_MIN_WIDTH)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(self.stack)

        for field in (
            self.serial,
            self.year,
            self.make,
            self.model,
            self.caliber,
            self.barrel_length,
            self.title,
            self.owner,
            self.book_no,
        ):
            field.textChanged.connect(self._mark_dirty)
        self.choke_size.textChanged.connect(self._mark_dirty)
        self.choke_type.textChanged.connect(self._mark_dirty)
        self.gun_type.currentTextChanged.connect(self._mark_dirty)
        self.desc.textChanged.connect(self._mark_dirty)
        self.condition.currentIndexChanged.connect(self._mark_dirty)
        self.ca_legality.currentIndexChanged.connect(self._mark_dirty)
        self.c_and_r.toggled.connect(self._mark_dirty)
        # The counter also reflects condition, CA legality and C&R in the title.
        self.ca_legality.currentIndexChanged.connect(self._update_title_count)
        self.c_and_r.toggled.connect(self._update_title_count)

        save = QShortcut(QKeySequence(QKeySequence.StandardKey.Save), self)
        save.activated.connect(self.save_now)
        for keys, step in (("Ctrl+PgUp", -1), ("Ctrl+PgDown", 1)):
            shortcut = QShortcut(QKeySequence(keys), self)
            shortcut.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
            shortcut.activated.connect(lambda step=step: self._step(step))
        new_lot = QShortcut(QKeySequence(QKeySequence.StandardKey.New), self)
        new_lot.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
        new_lot.activated.connect(self._new_lot)
        duplicate = QShortcut(QKeySequence("Ctrl+D"), self)
        duplicate.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
        duplicate.activated.connect(self._duplicate_lot)

    # -- building -----------------------------------------------------------

    def _build_empty(self) -> QWidget:
        page = QWidget()
        page.setObjectName("content")
        badge = QFrame()
        badge.setObjectName("emptyIcon")
        badge.setFixedSize(56, 56)
        badge_icon = QLabel()
        badge_icon.setAlignment(Qt.AlignmentFlag.AlignCenter)
        theme.set_icon(badge_icon, "book", "accent", QSize(26, 26))
        QVBoxLayout(badge).addWidget(badge_icon)
        title = QLabel(strings.EMPTY_TITLE)
        title.setObjectName("emptyTitle")
        body = QLabel(strings.EMPTY_BODY)
        body.setObjectName("hint")
        create = QPushButton(strings.CREATE_NEW)
        create.setObjectName("primary")
        theme.set_icon(create, "plus", "accent_text")
        create.clicked.connect(self.new_auction_requested)
        import_btn = QPushButton(strings.EMPTY_IMPORT)
        theme.set_icon(import_btn, "import")
        import_btn.clicked.connect(self.import_requested)
        buttons = QHBoxLayout()
        buttons.setSpacing(8)
        buttons.addStretch(1)
        buttons.addWidget(create)
        buttons.addWidget(import_btn)
        buttons.addStretch(1)

        layout = QVBoxLayout(page)
        layout.addStretch(1)
        layout.addWidget(badge, 0, Qt.AlignmentFlag.AlignHCenter)
        layout.addSpacing(12)
        for w in (title, body):
            layout.addWidget(w, 0, Qt.AlignmentFlag.AlignHCenter)
        layout.addSpacing(14)
        layout.addLayout(buttons)
        layout.addStretch(1)
        return page

    def _build_header(self) -> QBoxLayout:
        """Breadcrumb, save state and lot title; lot actions at the right
        (or on their own row below the title when the editor is narrow)."""
        self.subtitle = QLabel()
        self.subtitle.setObjectName("breadcrumb")
        self.save_state = QLabel()
        self.save_state.setObjectName("saveState")
        self.save_retry_btn = QPushButton(SAVE_RETRY)
        self.save_retry_btn.setObjectName("primary")
        self.save_retry_btn.clicked.connect(self.save_now)
        self.save_retry_btn.hide()
        self.save_details_btn = QPushButton(SAVE_DETAILS)
        self.save_details_btn.clicked.connect(self.save_details_requested)
        self.save_details_btn.hide()
        # Long save errors wrap (see set_save_state); normal states stay one line.
        self.save_state.setWordWrap(False)
        self._crumbs = FlowLayout(spacing=8)
        self._crumbs.setSpacing(12)
        self._crumbs.addWidget(self.subtitle)
        self._crumbs.addWidget(self.save_state)
        self._crumbs.addWidget(self.save_retry_btn)
        self._crumbs.addWidget(self.save_details_btn)
        self.heading = QLabel()
        self.heading.setObjectName("lotTitle")
        self.heading.setWordWrap(True)
        self.heading.setTextFormat(Qt.TextFormat.PlainText)
        # A long unbroken title must not force the entire page wider.
        self.heading.setSizePolicy(
            QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred
        )
        titles = QVBoxLayout()
        titles.setSpacing(4)
        titles.addLayout(self._crumbs)
        titles.addWidget(self.heading)

        self.prev_btn = _icon_button("prev", strings.PREV_LOT_TIP)
        self.prev_btn.clicked.connect(lambda: self._step(-1))
        self.next_btn = _icon_button("next", strings.NEXT_LOT_TIP)
        self.next_btn.clicked.connect(lambda: self._step(1))
        self.new_lot_btn = QPushButton(strings.NEW_LOT)
        self.new_lot_btn.setToolTip(strings.NEW_LOT_TIP)
        theme.set_icon(self.new_lot_btn, "plus")
        self.new_lot_btn.clicked.connect(self._new_lot)
        self.research_btn = QPushButton(strings.RESEARCH)
        self.research_btn.setCheckable(True)
        self.research_btn.setToolTip(strings.RESEARCH_TIP)
        theme.set_icon(self.research_btn, "sparkle")
        self.research_btn.toggled.connect(self.research_toggled)
        self.more_btn = _icon_button("more", strings.MORE_TIP)
        more = QMenu(self.more_btn)
        self.export_action = QAction(strings.EXPORT_AUCTION_N.format(n=""), self)
        self.export_action.setToolTip(strings.EXPORT_TIP)
        theme.set_icon(self.export_action, "export")
        self.export_action.triggered.connect(self.export_requested)
        more.addAction(REVIEW_HISTORY, self.history_requested.emit)
        more.addSeparator()
        more.addAction("Phone photo intake…", self.phone_requested.emit)
        more.addAction(strings.DUPLICATE_LOT, self._duplicate_lot)
        more.addAction(strings.SHORTCUTS_MENU, self._show_shortcuts)
        more.addSeparator()
        delete = more.addAction(strings.DELETE_LOT)
        theme.set_icon(delete, "trash")
        delete.triggered.connect(self.delete_requested)
        self.more_btn.setMenu(more)

        self.header_actions = QWidget()
        actions = QHBoxLayout(self.header_actions)
        actions.setContentsMargins(0, 0, 0, 0)
        actions.setSpacing(8)
        actions.addWidget(self.prev_btn)
        actions.addWidget(self.next_btn)
        actions.addSpacing(4)
        for widget in (self.new_lot_btn, self.research_btn, self.more_btn):
            actions.addWidget(widget)

        self.header = QBoxLayout(QBoxLayout.Direction.LeftToRight)
        self.header.setSpacing(theme.SPACING)
        self.header.addLayout(titles, 1)
        self.header.addWidget(self.header_actions, 0, Qt.AlignmentFlag.AlignBottom)
        return self.header

    def _build_editor(self) -> QWidget:
        header = self._build_header()

        # Identification: what the item is.
        self.make = QLineEdit()
        self.make.setPlaceholderText(strings.MAKE_PLACEHOLDER)
        self.make.editingFinished.connect(self._apply_title_fields)
        self.model = QLineEdit()
        self.model.setPlaceholderText(strings.MODEL_PLACEHOLDER)
        self.model.editingFinished.connect(self._apply_title_fields)
        self.serial = QLineEdit()
        self.serial.setPlaceholderText(strings.SERIAL_PLACEHOLDER)
        self.serial.editingFinished.connect(self._on_serial_done)
        self.serial.textChanged.connect(self._update_lookup_row)
        self.year = QLineEdit()
        self.year.setPlaceholderText(strings.YEAR_PLACEHOLDER)
        self.year.setValidator(QIntValidator(0, 9999, self.year))
        self.year.setMaxLength(4)
        self.year.editingFinished.connect(self._apply_title_fields)
        # The serial lookup sites sit right under the serial they look up, so
        # the serial field keeps its full width however many sites there are.
        serial_box = QWidget()
        serial_layout = QVBoxLayout(serial_box)
        serial_layout.setContentsMargins(0, 0, 0, 0)
        serial_layout.setSpacing(6)
        serial_layout.addWidget(self.serial)
        self.serial_tools = QWidget()
        serial_tools_layout = QVBoxLayout(self.serial_tools)
        serial_tools_layout.setContentsMargins(0, 0, 0, 0)
        serial_tools_layout.setSpacing(6)
        self.lookup_links = QWidget()
        self._links_layout = FlowLayout(self.lookup_links)
        look_up = QLabel(strings.LOOK_UP_ON)
        look_up.setObjectName("fieldHint")
        self._links_layout.addWidget(look_up)
        self.lookup_links.hide()
        serial_tools_layout.addWidget(self.lookup_links)
        serial_layout.addWidget(self.serial_tools)
        self.make.textChanged.connect(self._update_lookup_row)
        self.lookup_hint = QLabel()
        self.lookup_hint.setObjectName("fieldHint")
        self.lookup_hint.setWordWrap(True)
        self.lookup_hint.hide()

        # Caliber and type, e.g. "7.62x39" and "Rifle" in
        # "Arsenal SAM7SF 7.62x39 Rifle SN: ...".
        self.caliber = QLineEdit()
        self.caliber.setPlaceholderText(strings.CALIBER_PLACEHOLDER)
        self.caliber.editingFinished.connect(self._apply_title_fields)
        self.gun_type = QComboBox()
        self.gun_type.setEditable(True)
        self.gun_type.setInsertPolicy(QComboBox.InsertPolicy.NoInsert)
        self.gun_type.addItems(["", *GUN_TYPES])
        # The blank choice reads "None" in the list but still clears the field.
        self.gun_type.setItemDelegate(_BlankAsNone(self.gun_type))
        self.gun_type.lineEdit().setPlaceholderText(strings.GUN_TYPE_PLACEHOLDER)
        self.gun_type.setAccessibleName(strings.GUN_TYPE)
        self.gun_type.activated.connect(self._apply_title_fields)
        self.gun_type.lineEdit().editingFinished.connect(self._apply_title_fields)

        # Barrel length sits with the other short facts about the gun.
        self.barrel_length = QLineEdit()
        self.barrel_length.setPlaceholderText(strings.BARREL_PLACEHOLDER)
        self.barrel_length.editingFinished.connect(self._apply_title_fields)
        # Shown only for a shotgun Type (see _refresh_choke). Hidden, its value is kept.
        self.choke_size = QLineEdit()
        self.choke_size.setPlaceholderText(CHOKE_SIZE_PLACEHOLDER)
        self.choke_size.setAccessibleName(CHOKE_SIZE)
        self.choke_size.editingFinished.connect(self._apply_title_fields)
        self.choke_hint = QLabel(CHOKE_SIZE_MISSING)
        self.choke_hint.setObjectName("fieldHint")
        self.choke_hint.setWordWrap(True)
        self.choke_hint.setProperty("state", "error")
        self.choke_hint.hide()
        choke_box = QWidget()
        choke_layout = QVBoxLayout(choke_box)
        choke_layout.setContentsMargins(0, 0, 0, 0)
        choke_layout.setSpacing(4)
        choke_layout.addWidget(_field(CHOKE_SIZE, self.choke_size))
        choke_layout.addWidget(self.choke_hint)
        self.choke_box = choke_box
        self.choke_type = QLineEdit()
        self.choke_type.setPlaceholderText(strings.CHOKE_TYPE_PLACEHOLDER)
        self.choke_type.setAccessibleName(strings.CHOKE_TYPE)
        self.choke_type.editingFinished.connect(self._apply_title_fields)
        self.choke_type_hint = QLabel(strings.CHOKE_TYPE_MISSING)
        self.choke_type_hint.setObjectName("fieldHint")
        self.choke_type_hint.setWordWrap(True)
        self.choke_type_hint.setProperty("state", "error")
        self.choke_type_hint.hide()
        self.choke_type_box = QWidget()
        choke_type_layout = QVBoxLayout(self.choke_type_box)
        choke_type_layout.setContentsMargins(0, 0, 0, 0)
        choke_type_layout.setSpacing(4)
        choke_type_layout.addWidget(_field(strings.CHOKE_TYPE, self.choke_type))
        choke_type_layout.addWidget(self.choke_type_hint)
        # Keep the related choke fields together regardless of outer grid columns.
        self.choke_row = QWidget()
        choke_row_layout = QHBoxLayout(self.choke_row)
        choke_row_layout.setContentsMargins(0, 0, 0, 0)
        choke_row_layout.setSpacing(theme.SPACING + 2)
        choke_row_layout.addWidget(self.choke_box, 1, Qt.AlignmentFlag.AlignTop)
        choke_row_layout.addWidget(self.choke_type_box, 1, Qt.AlignmentFlag.AlignTop)
        self.c_and_r = QCheckBox(strings.C_AND_R_CHECK)
        self.c_and_r.setObjectName("fieldCheck")
        self.c_and_r.setToolTip(strings.C_AND_R_TIP)
        # clicked, not toggled: only the user's choice rewrites the title.
        self.c_and_r.clicked.connect(self._apply_title_fields)

        # One card for what the item is, three short fields to a row when
        # there's room. Serial comes first: its lookup can fill make, model
        # and year below it.
        self.c_and_r.setAccessibleName(strings.C_AND_R_TIP)
        self.identification_card, id_layout = _card(strings.IDENTIFICATION_CARD)
        self.id_grid = _FieldGrid(
            [
                (_field(strings.SERIAL, serial_box, buddy=self.serial), True),
                (self.lookup_hint, True),
                (_field(strings.MAKE, self.make), False),
                (_field(strings.MODEL, self.model), False),
                (_field(strings.CALIBER, self.caliber), False),
                (_field(strings.GUN_TYPE, self.gun_type), False),
                (_field(strings.BARREL_LENGTH, self.barrel_length), False),
                (_field(strings.YEAR, self.year), False),
                (self.choke_row, True),
                (self.c_and_r, True),
            ],
            max_columns=3,
        )
        id_layout.addWidget(self.id_grid)
        # The card matches Listing's height; spare room goes below the fields.
        id_layout.addStretch(1)
        self.id_grid.set_item_shown(self.choke_row, False)
        self.choke_box.hide()
        self.choke_type_box.hide()
        self.gun_type.currentTextChanged.connect(self._refresh_choke)
        self.choke_size.textChanged.connect(self._refresh_choke)
        self.choke_type.textChanged.connect(self._refresh_choke)

        # Fields added in Settings → Listing fields (see set_custom_fields).
        self.custom_card, self._custom_layout = _card(strings.CUSTOM_FIELDS_CARD)
        self._custom_grid: _FieldGrid | None = None
        self.custom_card.hide()

        # Listing: title first, then condition and CA legality side by side.
        self.condition = QComboBox()
        self.condition.setItemDelegate(_BlankAsNone(self.condition))
        self.condition.activated.connect(
            lambda _index: self._apply_condition(restore=True)
        )
        self.ca_legality = QComboBox()
        for value in CA_LEGALITY:
            self.ca_legality.addItem(CA_TITLE_TEXT.get(value, value), value)
        self.ca_legality.activated.connect(self._apply_title_fields)
        self.title = QLineEdit()
        self.title.setPlaceholderText(strings.TITLE_PLACEHOLDER)
        self.title.setMaxLength(TITLE_MAX_LENGTH)
        self.title_scroll = ScrollableLineEdit(self.title)
        self.title.editingFinished.connect(self._apply_title_fields)
        self.title.textChanged.connect(self._update_heading)
        self.title_count = QLabel()
        self.title_count.setObjectName("charCount")
        self.title.textChanged.connect(self._update_title_count)
        self.condition.currentIndexChanged.connect(self._update_title_count)
        self.desc = QPlainTextEdit()
        self.desc.setPlaceholderText(strings.DESC_PLACEHOLDER)
        self.desc.setMinimumHeight(140)
        # Height comes from the room left in the window (from 140px up), not
        # from the text box's own preferred size, so it never forces a scroll.
        self.desc.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Ignored
        )
        self.desc.setTabChangesFocus(True)
        self.listing_card, listing_layout = _card(strings.LISTING_CARD)
        listing_layout.addWidget(
            _FieldGrid(
                [
                    (
                        _field(
                            strings.TITLE,
                            self.title_scroll,
                            self.title_count,
                            buddy=self.title,
                            auto_tip=strings.TITLE_AUTO_TIP,
                        ),
                        True,
                    ),
                    (_field(strings.CONDITION, self.condition), False),
                    (_field(strings.CA_LEGALITY, self.ca_legality), False),
                ],
                max_columns=2,
            )
        )
        # The description takes whatever height is left, so a tall window
        # shows more of it rather than empty space below the card.
        listing_layout.addWidget(
            _field(strings.DESC, self.desc, auto_tip=strings.DESC_AUTO_TIP), 1
        )
        hint_row = QHBoxLayout()
        hint_row.setSpacing(8)
        # The guidance lives in the badges' and button's tooltips, keeping
        # the card quiet; the label stays for screen readers.
        self.listing_hint = QLabel(LISTING_HINT)
        self.listing_hint.setObjectName("fieldHint")
        self.listing_hint.setWordWrap(True)
        self.listing_hint.hide()
        self.rebuild_btn = QPushButton(REBUILD)
        self.rebuild_btn.setToolTip(f"{REBUILD_TIP}\n{LISTING_HINT}")
        self.rebuild_btn.setAccessibleDescription(LISTING_HINT)
        self.rebuild_btn.clicked.connect(self._rebuild_from_details)
        hint_row.addStretch(1)
        hint_row.addWidget(self.rebuild_btn)
        listing_layout.addLayout(hint_row)
        self.listing_note = QLabel()
        self.listing_note.setObjectName("fieldHint")
        self.listing_note.setWordWrap(True)
        self.listing_note.hide()
        listing_layout.addWidget(self.listing_note)

        # Photos: a drop area with thumbnails.
        self.photos_card, photos_layout = _card(strings.PHOTOS_CARD)
        add_photos = QPushButton(strings.ADD_PHOTOS)
        theme.set_icon(add_photos, "plus")
        add_photos.clicked.connect(self._pick_photos)
        photos_title_row = photos_layout.itemAt(0).widget()
        photos_layout.removeWidget(photos_title_row)
        photo_actions = QWidget()
        photo_bar = FlowLayout(photo_actions)
        photo_bar.setSpacing(8)
        photo_bar.addWidget(photos_title_row)
        photo_bar.addWidget(add_photos)
        photo_tools = QPushButton("Photo tools")
        theme.set_icon(photo_tools, "image")
        photo_menu = QMenu(photo_tools)
        photo_menu.addAction(strings.PHOTO_PREVIEW, self._preview_photo)
        photo_menu.addAction(
            strings.PHOTO_ROTATE_LEFT, lambda: self._rotate_selected(-90)
        )
        photo_menu.addAction(
            strings.PHOTO_ROTATE_RIGHT, lambda: self._rotate_selected(90)
        )
        photo_menu.addSeparator()
        photo_menu.addAction("Phone photo intake…", self.phone_requested.emit)
        photo_tools.setMenu(photo_menu)
        photo_bar.addWidget(photo_tools)
        self.restore_photos = QPushButton("Restore missing photos")
        self.restore_photos.setObjectName("primary")
        self.restore_photos.hide()
        photo_bar.addWidget(self.restore_photos)
        photos_layout.insertWidget(0, photo_actions)
        self.photo_warning = QLabel()
        self.photo_warning.setObjectName("chip")
        self.photo_warning.setProperty("state", "warning")
        self.photo_warning.setWordWrap(True)
        self.photo_warning.hide()
        photos_layout.insertWidget(1, self.photo_warning)
        self.reload_photos = QPushButton("Reload saved photos…")
        self.reload_photos.hide()
        photos_layout.insertWidget(2, self.reload_photos)
        self.photo_drop = _PhotoDrop()
        self.photo_drop.dropped.connect(self._add_photos)
        drop_layout = QVBoxLayout(self.photo_drop)
        drop_layout.setContentsMargins(8, 8, 8, 8)
        self.photo_empty = QWidget()
        empty_layout = QVBoxLayout(self.photo_empty)
        empty_layout.setContentsMargins(0, 18, 0, 18)
        empty_layout.setSpacing(6)
        empty_icon = QLabel()
        empty_icon.setAlignment(Qt.AlignmentFlag.AlignCenter)
        theme.set_icon(empty_icon, "image", "muted", QSize(28, 28))
        empty_layout.addWidget(empty_icon)
        self.photos_hint = QLabel()
        self.photos_hint.setObjectName("hint")
        self.photos_hint.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.photos_hint.setWordWrap(True)
        empty_layout.addWidget(self.photos_hint)
        formats = QLabel(strings.PHOTOS_DROP_HINT)
        formats.setObjectName("fieldHint")
        formats.setAlignment(Qt.AlignmentFlag.AlignCenter)
        empty_layout.addWidget(formats)
        drop_layout.addWidget(self.photo_empty)
        self.photo_list = QListWidget()
        self.photo_list.setObjectName("photos")
        self.photo_list.setViewMode(QListView.ViewMode.IconMode)
        self.photo_list.setFlow(QListView.Flow.LeftToRight)
        self.photo_list.setWrapping(True)
        self.photo_list.setResizeMode(QListView.ResizeMode.Adjust)
        self.photo_list.setMovement(QListView.Movement.Snap)
        self.photo_list.setDragDropMode(QListWidget.DragDropMode.InternalMove)
        self.photo_list.setDefaultDropAction(Qt.DropAction.MoveAction)
        self.photo_list.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.photo_list.customContextMenuRequested.connect(self._photo_menu)
        self.photo_list.itemDoubleClicked.connect(
            lambda item: self._preview_photo(self.photo_list.row(item))
        )
        self.photo_list.model().rowsMoved.connect(self._photos_reordered)
        self.photo_list.setGridSize(PHOTO_GRID)
        self.photo_list.setIconSize(QSize(theme.THUMB_SIZE, theme.THUMB_SIZE))
        self.photo_list.setHorizontalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAlwaysOff
        )
        self.photo_list.setSelectionMode(QListWidget.SelectionMode.ExtendedSelection)
        for key in (Qt.Key.Key_Delete, Qt.Key.Key_Backspace):
            remove = QShortcut(QKeySequence(key), self.photo_list)
            remove.setContext(Qt.ShortcutContext.WidgetShortcut)
            remove.activated.connect(self._remove_selected_photo)
        drop_layout.addWidget(self.photo_list)
        self.photos_more_hint = QLabel(strings.PHOTOS_HINT)
        self.photos_more_hint.setObjectName("fieldHint")
        self.photos_more_hint.setWordWrap(True)
        photos_layout.addWidget(self.photo_drop)
        photos_layout.addWidget(self.photos_more_hint)

        # Consignment.
        self.owner = QLineEdit()
        self.owner.setPlaceholderText(strings.OWNER_PLACEHOLDER)
        self.book_no = QLineEdit()
        self.book_no.setPlaceholderText(strings.BOOK_PLACEHOLDER)
        self.owner.editingFinished.connect(self._apply_title_fields)
        self.book_no.editingFinished.connect(self._apply_title_fields)
        self.consignment = _Disclosure(strings.CONSIGNMENT_CARD)
        self.consignment.set_expanded(True)
        self.consignment.body.addWidget(
            _FieldGrid(
                [
                    (_field(strings.OWNER, self.owner), False),
                    (_field(strings.BOOK_NO, self.book_no), False),
                ]
            )
        )
        self.owner_required_hint = QLabel(strings.OWNER_REQUIRED_FOR_NEW_LOT)
        self.owner_required_hint.setObjectName("fieldHint")
        self.owner_required_hint.setWordWrap(True)
        self.owner_required_hint.hide()
        self.consignment.body.addWidget(self.owner_required_hint)
        self.owner.textChanged.connect(self._clear_owner_required)

        # Identification and Listing share a row and equal dimensions. Photos
        # sit below Identification; both rows stack in narrow windows.
        self.top_cards = QBoxLayout(QBoxLayout.Direction.LeftToRight)
        self.top_cards.setSpacing(14)
        self.top_cards.addWidget(self.identification_card, 1)
        self.top_cards.addWidget(self.listing_card, 1)
        details = QVBoxLayout()
        details.setSpacing(14)
        details.addWidget(self.photos_card, 1)
        details.addWidget(self.custom_card)
        aside = QVBoxLayout()
        aside.setSpacing(14)
        aside.addWidget(self.consignment)
        self.duplicate_button = QPushButton()
        self.duplicate_button.clicked.connect(self.duplicates_requested)
        self.duplicate_button.hide()
        aside.addWidget(self.duplicate_button)
        aside.addStretch(1)
        self.columns = QBoxLayout(QBoxLayout.Direction.LeftToRight)
        self.columns.setSpacing(14)
        self.columns.addLayout(details, 1)
        self.columns.addLayout(aside, 1)

        column = QWidget()
        column.setMaximumWidth(theme.CONTENT_MAX_WIDTH)
        col_layout = QVBoxLayout(column)
        col_layout.setContentsMargins(0, 0, 0, 0)
        col_layout.setSpacing(16)
        col_layout.addLayout(header)
        # The open lot's AI check findings, above the fields they are about.
        self.findings = LotFindingsCard()
        self.findings.field_requested.connect(self.focus_field)
        col_layout.addWidget(self.findings)
        col_layout.addLayout(self.top_cards, 1)
        col_layout.addLayout(self.columns)

        body = QWidget()
        body.setObjectName("scrollBody")
        self._body_layout = QHBoxLayout(body)
        self._body_layout.setContentsMargins(24, 18, 24, 20)
        self._body_layout.addWidget(column, 1)

        # Content reflows to fit; a horizontal scrollbar is only a last resort
        # so nothing is ever cut off at the right edge.
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setWidget(body)
        self.scroll = scroll
        # Use the same formatting on commit and inside a spelling correction,
        # so correcting a word remains one undoable edit.
        self._capitalized_edits = dict.fromkeys(
            (
                self.make,
                self.model,
                self.caliber,
                self.gun_type.lineEdit(),
                self.choke_size,
                self.choke_type,
                self.owner,
            ),
            partial(title_case_name, strip=False),
        )
        self._capitalized_edits[self.title] = self._capitalized_title
        for edit, formatter in self._capitalized_edits.items():
            edit.setProperty("spellcheckFormatter", formatter)
        # Preview generated text on each keystroke, without normalizing the
        # active input or waiting for autosave / editingFinished.
        for edit in (
            self.make,
            self.model,
            self.serial,
            self.year,
            self.caliber,
            self.gun_type.lineEdit(),
            self.barrel_length,
            self.choke_size,
            self.choke_type,
            self.owner,
            self.book_no,
        ):
            edit.textEdited.connect(self._preview_listing)
        return scroll

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._update_layout()

    def _update_layout(self) -> None:
        """Reflow the editor for its current width."""
        width = self.width()
        self.columns.setDirection(
            QBoxLayout.Direction.LeftToRight
            if width >= theme.TWO_COLUMN_WIDTH
            else QBoxLayout.Direction.TopToBottom
        )
        self.top_cards.setDirection(self.columns.direction())
        # Small editor: less padding around the cards.
        side = 14 if width < 600 else 24
        self._body_layout.setContentsMargins(side, 16 if side == 14 else 18, side, 20)
        # The lot actions get their own row under the title once the
        # breadcrumb and the actions no longer fit side by side.
        need = (
            max(self.subtitle.sizeHint().width() + 160, 300)
            + theme.SPACING
            + self.header_actions.sizeHint().width()
            + 2 * side
        )
        narrow = width < need
        self.header.setDirection(
            QBoxLayout.Direction.TopToBottom
            if narrow
            else QBoxLayout.Direction.LeftToRight
        )
        self.header.setAlignment(
            self.header_actions,
            Qt.AlignmentFlag.AlignLeft if narrow else Qt.AlignmentFlag.AlignBottom,
        )
        self._fit_photos()

    # -- public -------------------------------------------------------------

    def clear(self) -> None:
        """Back to the empty state."""
        self._lot = None
        self._auction_no = None
        self._photos = []
        self._saved_photos = []
        self._dirty = False
        self.stack.setCurrentIndex(0)
        self.findings.set_findings([])

    def load(self, lot: Lot, auction_no: int) -> None:
        """Lot -> widgets."""
        self._loading = True
        self.set_field_issues([])
        self._lot = lot
        self._auction_no = auction_no
        self._photos = list(lot.photos)
        self.mark_photos_saved(self._photos)
        self.subtitle.setText(
            strings.LOT_BREADCRUMB.format(auction=auction_no, lot=lot.lot_number)
        )
        self.export_action.setText(strings.EXPORT_AUCTION_N.format(n=auction_no))
        self._update_layout()
        self.serial.setText(lot.serial)
        self._fill_conditions(lot.condition)
        self._applied_condition = lot.condition
        option = find_option(self._conditions, lot.condition)
        self._applied_condition_note = option.note if option else ""
        self.title.setText(lot.title)
        self.desc.setPlainText(lot.desc)
        self.owner_required_hint.hide()
        self.owner.setText(lot.owner)
        self.book_no.setText(lot.book_no)
        self.year.setText("" if lot.year is None else str(lot.year))
        self.make.setText(lot.make)
        self.model.setText(lot.model)
        self.caliber.setText(lot.caliber)
        self.gun_type.setCurrentText(lot.gun_type)
        self.barrel_length.setText(lot.barrel_length)
        self.choke_size.setText(lot.choke_size)
        self.choke_type.setText(lot.choke_type)
        # Show long values from their start, not scrolled to the end.
        for field in (
            self.serial,
            self.title,
            self.owner,
            self.book_no,
            self.make,
            self.model,
            self.caliber,
            self.gun_type.lineEdit(),
            self.barrel_length,
            self.choke_size,
            self.choke_type,
        ):
            field.setCursorPosition(0)
        self.ca_legality.setCurrentIndex(self.ca_legality.findData(lot.ca_legality))
        self.c_and_r.setChecked(lot.c_and_r)
        self.consignment.set_expanded(True)
        for key, edit in self._custom_inputs.items():
            edit.setText(lot.custom.get(key, ""))
            edit.setCursorPosition(0)
        self._applied_prefixes = dict(self._prefixes)
        label_for = labels(self._custom_fields)
        self._applied_desc_lines = desc_line_map(lot, self._desc_fields, label_for)
        self._applied_desc_labels = {k: label_for[k] for k in self._desc_fields}
        # None (a lot from before title layouts) is kept so the title can be
        # recognised as written in the old default layout.
        self._applied_title_lot = lot
        self._looked_up = lot.serial
        self.lookup_hint.clear()
        self._update_lookup_row()
        self._refresh_choke()
        self._update_title_count()
        self._refresh_photos()
        self._update_heading()
        self.stack.setCurrentIndex(1)
        self._review_identity = self._identification_key()
        self._loading = False
        self._dirty = False
        self.set_save_state("saved", strings.ALL_SAVED)
        self.listing_note.hide()
        # Rewrites an older-style title in the current style. Generated text
        # the user deleted isn't put back: it's only written when its value
        # changes.
        self._apply_condition()
        self._repair_description()

    def renumber(self, lot_number: int, auction_no: int) -> None:
        """Show the number the host gave a lot created offline, keeping edits."""
        assert self._lot is not None
        self._lot = replace(self._lot, lot_number=lot_number)
        self._auction_no = auction_no
        self.subtitle.setText(
            strings.LOT_BREADCRUMB.format(auction=auction_no, lot=lot_number)
        )
        self.export_action.setText(strings.EXPORT_AUCTION_N.format(n=auction_no))

    def current_lot(self) -> Lot | None:
        """The lot as currently shown in the fields, or None if none is open."""
        return self.collect() if self._lot is not None else None

    def set_research_checked(self, checked: bool) -> None:
        self.research_btn.blockSignals(True)
        self.research_btn.setChecked(checked)
        self.research_btn.blockSignals(False)

    def set_navigation(self, has_previous: bool, has_next: bool) -> None:
        """Enable the previous/next lot buttons."""
        self.prev_btn.setEnabled(has_previous)
        self.next_btn.setEnabled(has_next)

    def is_dirty(self) -> bool:
        return self._dirty and self._lot is not None

    def mark_saved(self) -> None:
        self.mark_photos_saved(self._photos)
        self._dirty = False
        self.set_save_state("saved", strings.ALL_SAVED)

    def saved_photos(self) -> list[Path]:
        """A copy of the saved baseline for preserving an unsaved draft."""
        return list(self._saved_photos)

    def photos_changed(self) -> bool:
        """Whether photo membership or order differs from the saved baseline."""
        return self._photos != self._saved_photos

    def mark_photos_saved(self, photos: list[Path]) -> None:
        """Advance the photo baseline without overriding newer edits."""
        self._saved_photos = list(photos)

    def set_photo_warning(
        self, message: str, *, can_reload: bool = False, can_restore: bool = False
    ) -> None:
        self.restore_photos.setVisible(can_restore)
        self.photo_warning.setText(message)
        self.photo_warning.setVisible(bool(message))
        self.reload_photos.setVisible(can_reload)
        self.photo_empty.setVisible(not self._photos and not message)
        self.photo_drop.setVisible(bool(self._photos) or not message)

    def set_photos(self, photos: list[Path]) -> None:
        """Swap in the saved photo paths without counting it as an edit."""
        self._photos = list(photos)
        self._refresh_photos()

    def set_save_state(self, state: str, text: str) -> None:
        """state is "saved", "pending" or "error" (styled in styles.qss).
        Retry and Details appear only when a save has failed."""
        self.save_state.setText(text)
        self.save_state.setWordWrap(state == "error")
        self.save_state.setProperty("state", state)
        self.save_state.style().unpolish(self.save_state)
        self.save_state.style().polish(self.save_state)
        failed = state == "error"
        self.save_retry_btn.setVisible(failed)
        self.save_details_btn.setVisible(failed)

    def set_field_issues(self, issues: list[tuple[str, str]]) -> None:
        """Highlight actionable listing fields without a publication workflow."""
        targets = {target for _label, target in issues}
        for target, widget in self._issue_widgets().items():
            flagged = target in targets
            if widget.property("reviewIssue") != flagged:
                theme.repolish(widget, reviewIssue=flagged)

    def show_lookup(self, results: list[LookupResult] | None) -> None:
        """Show a serial lookup result; fill year (and title if empty) on one match.

        None means there's no serial table to check, so only the link shows.
        """
        if results is None:
            text = ""
        elif len(results) == 1:
            hit = results[0]
            self.year.setText(str(hit.year))
            if not self.make.text().strip() and hit.maker:
                self.make.setText(hit.maker)
            if not self.model.text().strip() and hit.model:
                self.model.setText(hit.model)
            self._apply_title_fields()
            text = strings.LOOKUP_FOUND.format(title=hit.title, year=hit.year)
        elif results:
            matches = ", ".join(f"{r.title} ({r.year})" for r in results)
            text = strings.LOOKUP_SEVERAL.format(matches=matches)
        else:
            text = strings.LOOKUP_NONE
        self.lookup_hint.setText(text)
        self._update_lookup_row()

    def set_conditions(self, options: list[ConditionOption]) -> None:
        """The condition choices (from Settings). An open lot keeps its
        condition and picks up any new wording for it."""
        self._conditions = list(options)
        self._fill_conditions(self._condition() if self._lot else "")
        if self._lot is not None:
            self._apply_condition()

    def set_title_fields(self, fields: list[str]) -> None:
        fields = validate(fields)
        if self._lot is not None:
            current = self.collect()
            self.title.setText(
                update_title(
                    self.title.text(),
                    self._applied_title_lot,
                    self._title_fields,
                    current,
                    fields,
                    self._prefixes,
                    self._applied_prefixes,
                )
            )
            self._applied_title_lot = replace(current, title_fields=list(fields))
            self._applied_prefixes = dict(self._prefixes)
        self._title_fields = fields
        self._update_title_count()

    def set_serial_links(self, links: list[SerialLink]) -> None:
        """The lookup sites shown under Serial # (from Settings)."""
        for button, _link in self._link_buttons:
            self._links_layout.removeWidget(button)
            button.deleteLater()
        self._link_buttons = []
        for link in links:
            button = QPushButton(strings.SERIAL_LINK.format(name=link.name))
            button.setObjectName("lookupLink")
            theme.set_icon(button, "external", size=QSize(13, 13))
            button.setLayoutDirection(Qt.LayoutDirection.RightToLeft)  # icon after
            button.clicked.connect(lambda _=False, link=link: self._open_link(link))
            self._links_layout.addWidget(button)
            self._link_buttons.append((button, link))
        self.lookup_links.setVisible(bool(links))
        self._update_lookup_row()

    def collect(self) -> Lot:
        """Widgets -> Lot."""
        assert self._lot is not None
        year = self.year.text().strip()
        return Lot(
            lot_number=self._lot.lot_number,
            serial=self.serial.text().strip(),
            condition=self._condition(),
            title=self.title.text().strip(),
            desc=self.desc.toPlainText().strip(),
            owner=self.owner.text().strip(),
            book_no=self.book_no.text().strip(),
            year=int(year) if year.isdigit() else None,
            photos=list(self._photos),
            make=title_case_name(self.make.text()),
            model=title_case_name(self.model.text()),
            barrel_length=self.barrel_length.text().strip(),
            caliber=self.caliber.text().strip(),
            gun_type=self.gun_type.currentText().strip(),
            choke_size=self.choke_size.text().strip(),
            choke_type=self.choke_type.text().strip(),
            ca_legality=self.ca_legality.currentData() or "N/A",
            c_and_r=self.c_and_r.isChecked(),
            title_fields=list(self._title_fields),
            custom=self._collect_custom(),
            dossier=deepcopy(self._lot.dossier),
        )

    def collect_for_save(self) -> Lot:
        """Collect with generated title parts matching the saved fields,
        including programmatic changes that did not emit textEdited."""
        self._apply_title_fields()
        self._repair_description()
        return self.collect()

    def set_custom_fields(self, fields: list[CustomField]) -> None:
        """The extra fields defined in Settings → Listing fields. An open lot
        keeps the values it has; call set_title_fields afterwards."""
        values = {}
        if self._lot is not None:
            values = self._collect_custom()
            # Typed values of removed fields stay with the lot.
            self._lot = replace(self._lot, custom=values)
        self._custom_fields = list(fields)
        self._prefixes = prefixes(fields)
        self._desc_fields = [
            k
            for k in self._desc_fields
            if not is_custom_key(k) or k in {f.key for f in fields}
        ]
        if self._custom_grid is not None:
            self._custom_layout.removeWidget(self._custom_grid)
            self._custom_grid.deleteLater()
            self._custom_grid = None
        self._custom_inputs = {}
        items = []
        for custom in fields:
            edit = QLineEdit(values.get(custom.id, ""))
            edit.setAccessibleName(custom.label)
            edit.textChanged.connect(self._mark_dirty)
            edit.editingFinished.connect(self._apply_title_fields)
            edit.textEdited.connect(self._preview_listing)
            self._custom_inputs[custom.id] = edit
            items.append((_field(custom.label, edit), False))
        if items:
            self._custom_grid = _FieldGrid(items)
            self._custom_layout.addWidget(self._custom_grid)
        self.custom_card.setVisible(bool(items))

    def _collect_custom(self) -> dict[str, str]:
        """Values typed in the custom fields, plus any the lot has for
        fields no longer defined (so removing a field loses nothing)."""
        assert self._lot is not None
        values = {
            key: value
            for key, value in self._lot.custom.items()
            if key not in self._custom_inputs
        }
        for key, edit in self._custom_inputs.items():
            if text := edit.text().strip():
                values[key] = text
        return values

    # -- internals ----------------------------------------------------------

    def _condition(self) -> str:
        return self.condition.currentText().strip()

    def _known_conditions(self) -> list[str]:
        """Names whose suffix/sentence may be in the text and can be replaced."""
        return [o.name for o in self._conditions] + [self._applied_condition]

    def _fill_conditions(self, current: str) -> None:
        """Keep a blank default and preserve saved conditions, including old names."""
        names = ["", *(o.name for o in self._conditions)]
        self.condition.blockSignals(True)
        self.condition.clear()
        self.condition.addItems(names)
        match = next((n for n in names if n.lower() == current.lower()), None)
        if current and match is None:
            self.condition.addItem(current)
            match = current
        self.condition.setCurrentIndex(self.condition.findText(match or ""))
        self.condition.blockSignals(False)

    def _mark_dirty(self, *, invalidate_review: bool = True) -> None:
        if self._loading or self._lot is None:
            return
        identity = self._identification_key()
        if invalidate_review and self._lot.dossier:
            packet = deepcopy(self._lot.dossier)
            packet["review_approved"] = False
            if identity != self._review_identity:
                packet["status"] = "Unverified"
                packet["research_complete"] = False
            self._lot = replace(self._lot, dossier=packet)
        self._review_identity = identity
        self._dirty = True
        self.set_save_state("pending", strings.UNSAVED_TITLE)
        self.changed.emit()

    def _identification_key(self) -> tuple:
        return tuple(
            edit.text()
            for edit in (
                self.make,
                self.model,
                self.serial,
                self.year,
                self.caliber,
                self.barrel_length,
                self.choke_size,
                self.choke_type,
                self.gun_type.lineEdit(),
            )
        )

    def _refresh_choke(self, *_args) -> None:
        """Show both choke fields for a shotgun Type; flag each blank value."""
        if not hasattr(self, "id_grid"):
            return
        shown = is_shotgun_type(self.gun_type.currentText())
        for edit, hint, box in (
            (self.choke_size, self.choke_hint, self.choke_box),
            (self.choke_type, self.choke_type_hint, self.choke_type_box),
        ):
            hint.setVisible(shown and not edit.text().strip())
            box.setVisible(shown)
        if self.id_grid.is_item_shown(self.choke_row) != shown:
            self.id_grid.set_item_shown(self.choke_row, shown)

    def _photos_changed(self) -> None:
        if self._lot is not None and self._lot.dossier:
            packet = deepcopy(self._lot.dossier)
            packet["required_shots"] = []
            self._lot = replace(self._lot, dossier=packet)
        self._mark_dirty()

    def _update_title_count(self) -> None:
        """e.g. "87/100", red when the generated parts would trim the title."""
        n = len(self.title.text())
        if self._lot is not None and not self._loading:
            current = self.collect()
            n = len(
                update_title(
                    self.title.text(),
                    current,
                    self._title_fields,
                    current,
                    self._title_fields,
                    self._prefixes,
                    max_length=10_000,
                )
            )
        over = n - TITLE_MAX_LENGTH
        if over > 0:
            word = "character" if over == 1 else "characters"
            self.title_count.setText(OVER_LIMIT.format(n=over, word=word))
        else:
            self.title_count.setText(f"{n}/{TITLE_MAX_LENGTH}")
        self.title_count.setToolTip(strings.TITLE_TRIMMED if over > 0 else "")
        if self.title_count.property("over") != (over > 0):
            self.title_count.setProperty("over", over > 0)
            self.title_count.style().unpolish(self.title_count)
            self.title_count.style().polish(self.title_count)

    def _apply_condition(self, *, restore: bool = False) -> None:
        """Keep the title's generated parts and the description's condition
        sentence in sync with the fields.

        Runs when a condition is picked, when the title is finished, and on load,
        so the text shows up immediately rather than on save. Explicitly picking
        a condition restores its wording; passive synchronization preserves edits.
        """
        if self._lot is None or self._loading:
            return
        condition = self._condition()
        known = self._known_conditions()
        current = self.collect()
        title = update_title(
            self.title.text(),
            self._applied_title_lot,
            self._title_fields,
            current,
            self._title_fields,
            self._prefixes,
            self._applied_prefixes,
            restore_fields=("condition",) if restore else (),
        )
        self._applied_title_lot = current
        self._applied_prefixes = dict(self._prefixes)
        # A pause in typing must not eat the separator before the next word.
        # Stored values are trimmed by collect(), not by the live editor.
        raw = self.title.text()
        trailing = raw[len(raw.rstrip()) :]
        if trailing:
            title = title.rstrip() + trailing
        if title != self.title.text():
            self.title.setText(title)
        option = find_option(self._conditions, condition)
        text = self.desc.toPlainText()
        # Passive updates preserve user edits; selecting a condition explicitly
        # opts back into its generated wording, even when the value is unchanged.
        note = option.note if option else ""
        previous = f"Condition: {self._applied_condition}. {self._applied_condition_note}".strip()
        owns_condition = bool(self._applied_condition) and any(
            line == previous or line.startswith(previous + " ")
            for line in text.splitlines()
        )
        if (option is not None or not condition) and (
            restore
            or (not self._applied_condition and condition)
            or (
                owns_condition
                and (
                    condition != self._applied_condition
                    or note != self._applied_condition_note
                )
            )
        ):
            desc = condition_desc(
                text,
                condition,
                note,
                known,
                known_notes=[
                    self._applied_condition_note,
                    *(o.note for o in self._conditions),
                ],
                claim_unmatched=self._previous_note_written(),
            )
            if desc != text:
                self.desc.setPlainText(desc)
        self._applied_condition = condition
        self._applied_condition_note = note

    def _previous_note_written(self) -> bool:
        """False only when the applied condition had an empty note, so no
        generated sentence exists for an unfamiliar Condition line to claim."""
        return not self._applied_condition or bool(self._applied_condition_note)

    def _capitalized_title(self, text: str | None = None) -> str:
        return title_case_name(
            self.title.text() if text is None else text,
            preserve=(self.serial.text().strip(), self._applied_title_lot.serial),
            strip=False,
        )

    def _apply_title_fields(self) -> None:
        """Synchronize the title fields and the description's field lines."""
        if self._lot is None or self._loading:
            return
        before = (self.title.text(), self.desc.toPlainText())
        for edit, formatter in self._capitalized_edits.items():
            value = formatter(edit.text())
            if value != edit.text():
                position = edit.cursorPosition()
                edit.setText(value)
                edit.setCursorPosition(min(position, len(value)))
        self._apply_desc_fields(self.collect())
        self._apply_condition()
        if (self.title.text(), self.desc.toPlainText()) != before:
            self.listing_note.setText(LISTING_UPDATED)
            self.listing_note.show()

    def _preview_listing(self) -> None:
        """Update generated text without altering the field being typed in."""
        if self._lot is None or self._loading:
            return
        self._apply_desc_fields(self.collect())
        self._apply_condition()

    def _repair_description(self) -> None:
        if self._lot is None:
            return
        fields = list(
            dict.fromkeys([*self._desc_fields, *PREVIOUS_DEFAULT_DESC_FIELDS])
        )
        lines = desc_line_map(self.collect(), fields, labels(self._custom_fields))
        text = self.desc.toPlainText()
        repaired = repair_description(
            text, lines, self._applied_condition, self._applied_condition_note
        )
        if repaired != text:
            cursor = self.desc.textCursor()
            position = cursor.position()
            cursor.select(cursor.SelectionType.Document)
            cursor.insertText(repaired)
            cursor.setPosition(min(position, self.desc.document().characterCount() - 1))
            self.desc.setTextCursor(cursor)
            self.listing_note.setText(LISTING_UPDATED)
            self.listing_note.show()

    def _desc_with_fields(
        self, text: str, new: dict[str, str], new_labels: dict[str, str]
    ) -> str:
        """`text` with its intact generated field lines brought up to `new`;
        lines the user has edited or removed are left alone."""
        return update_desc_fields(text, self._applied_desc_lines, new, new_labels)

    def _apply_desc_fields(self, current: Lot) -> None:
        """Update only intact generated lines; manual edits always take priority."""
        label_for = labels(self._custom_fields)
        new = desc_line_map(current, self._desc_fields, label_for)
        new_labels = {k: label_for[k] for k in self._desc_fields}
        if new == self._applied_desc_lines and new_labels == self._applied_desc_labels:
            return
        text = self.desc.toPlainText()
        desc = self._desc_with_fields(text, new, new_labels)
        if desc != text:
            self.desc.setPlainText(desc)
        self._applied_desc_lines = new
        self._applied_desc_labels = new_labels

    def _rebuilt_listing(self) -> tuple[str, str]:
        """The title and description a rebuild from the details would write.
        Pure: the fields are not changed."""
        current = self.collect()
        fields = self._title_fields
        title = update_title(
            self.title.text(),
            self._applied_title_lot,
            fields,
            current,
            fields,
            self._prefixes,
            self._applied_prefixes,
            restore_fields=tuple(fields),
        )
        label_for = labels(self._custom_fields)
        new = desc_line_map(current, self._desc_fields, label_for)
        new_labels = {k: label_for[k] for k in self._desc_fields}
        desc = self._desc_with_fields(self.desc.toPlainText(), new, new_labels)
        option = find_option(self._conditions, current.condition)
        if option is not None or not current.condition:
            desc = condition_desc(
                desc,
                current.condition,
                option.note if option else "",
                self._known_conditions(),
                known_notes=[
                    self._applied_condition_note,
                    *(o.note for o in self._conditions),
                ],
                claim_unmatched=self._previous_note_written(),
            )
        return title, desc

    def _rebuild_from_details(self) -> None:
        """Rewrite the generated title and description parts from the details,
        after showing the before and after and asking first."""
        if self._lot is None:
            return
        old_title, old_desc = self.title.text(), self.desc.toPlainText()
        title, desc = self._rebuilt_listing()
        if (title, desc) == (old_title, old_desc):
            QMessageBox.information(self, REBUILD_TITLE, REBUILD_CURRENT)
            return
        parts = [f"Title now:\n{old_title}", f"Title after rebuild:\n{title}"]
        if desc != old_desc:
            parts += [
                f"Description now:\n{old_desc}",
                f"Description after rebuild:\n{desc}",
            ]
        answer = QMessageBox.question(
            self,
            REBUILD_TITLE,
            "\n\n".join(parts) + "\n\n" + REBUILD_KEEPS,
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        self.title.setText(title)
        self.desc.setPlainText(desc)
        self._apply_desc_fields(self.collect())
        self._apply_condition()
        self._mark_dirty()
        self.listing_note.setText(LISTING_REBUILT)
        self.listing_note.show()

    def set_desc_fields(self, fields: list[str]) -> None:
        """Fields written as lines at the top of the description (Settings)."""
        self._desc_fields = validate_desc(fields)
        if self._lot is not None and not self._loading:
            self._apply_desc_fields(self.collect())

    def _on_serial_done(self) -> None:
        self._apply_title_fields()
        serial = self.serial.text().strip()
        if serial == self._looked_up:
            return
        self._looked_up = serial
        self.lookup_hint.clear()
        self._update_lookup_row()
        if serial:
            self.serial_lookup_requested.emit(serial)

    def _update_lookup_row(self, *_args) -> None:
        """Lookup buttons work once there's a serial; the hint shows results."""
        has_serial = bool(self.serial.text().strip())
        self.serial_tools.setVisible(has_serial)
        for button, link in self._link_buttons:
            button.setEnabled(has_serial)
            button.setToolTip(
                (
                    strings.SERIAL_LINK_TIP
                    if has_serial
                    else strings.SERIAL_LINK_NEEDS_SERIAL
                ).format(name=link.name)
            )
        self.lookup_hint.setVisible(has_serial and bool(self.lookup_hint.text()))

    def _update_heading(self, *_args) -> None:
        title = self.title.text().strip()
        self.heading.setText(title or strings.UNTITLED_LOT)
        self.heading.setToolTip(title)

    def _step(self, step: int) -> None:
        button = self.prev_btn if step < 0 else self.next_btn
        if self._lot is not None and button.isEnabled():
            self.step_requested.emit(step)

    def _new_lot(self) -> None:
        if self._lot is not None:
            self.new_lot_requested.emit()

    def _duplicate_lot(self) -> None:
        if self._lot is not None:
            self.duplicate_requested.emit()

    def _show_shortcuts(self) -> None:
        QMessageBox.information(self, strings.SHORTCUTS_TITLE, strings.SHORTCUTS_BODY)

    def copy_details(self, source: Lot) -> None:
        """Start this lot from another one's make, model, condition and owner.
        Serial, year, photos and the written text are left for this lot."""
        if self._lot is None:
            return
        for edit, value in (
            (self.make, source.make),
            (self.model, source.model),
            (self.caliber, source.caliber),
            (self.barrel_length, source.barrel_length),
            (self.choke_size, source.choke_size),
            (self.choke_type, source.choke_type),
            (self.owner, source.owner),
            (self.book_no, source.book_no),
        ):
            edit.setText(value)
            edit.setCursorPosition(0)
        self.gun_type.setCurrentText(source.gun_type)
        index = self.ca_legality.findData(source.ca_legality)
        if index >= 0:
            self.ca_legality.setCurrentIndex(index)
        self.c_and_r.setChecked(source.c_and_r)
        self._fill_conditions(source.condition)
        self._apply_condition(restore=True)
        self._apply_title_fields()
        self._mark_dirty()

    def apply_autofill(self, values: dict[str, str]) -> None:
        """Put reviewed research suggestions into the open lot's fields
        (keys: make, model, year, serial, barrel_length or "custom:<id>")."""
        if self._lot is None:
            return
        fields = {
            "make": self.make,
            "model": self.model,
            "caliber": self.caliber,
            "gun_type": self.gun_type.lineEdit(),
            "year": self.year,
            "serial": self.serial,
            "barrel_length": self.barrel_length,
        } | {CUSTOM_PREFIX + key: edit for key, edit in self._custom_inputs.items()}
        for key, value in values.items():
            if key == "year":
                value = value.strip()
                if not valid_suggested_year(value):
                    continue
            if (edit := fields.get(key)) is not None:
                edit.setText(value)
                edit.setCursorPosition(0)
        # Rebuild the title/description and look the new serial up.
        self._on_serial_done()

    def _open_link(self, link: SerialLink) -> None:
        if "{serial}" not in link.url:
            QApplication.clipboard().setText(self.serial.text().strip())
        url = build_url(
            link.url, self.serial.text(), self.title.text(), self.make.text()
        )
        QDesktopServices.openUrl(QUrl(url))

    def set_dossier(self, packet: dict) -> None:
        if self._lot is not None:
            self._lot = replace(self._lot, dossier=dossier.validate(packet))
            self._mark_dirty(invalidate_review=False)

    def add_photos(self, files: list[Path]) -> None:
        self._add_photos(files)

    def set_duplicates(self, count: int) -> None:
        self.duplicate_button.setText(
            f"Review {count} possible duplicate / relisting match(es)…"
        )
        self.duplicate_button.setVisible(count > 0)

    def show_owner_required(self) -> None:
        self.consignment.set_expanded(True)
        self.owner_required_hint.show()
        self.owner.setFocus()
        self.scroll.ensureWidgetVisible(self.owner_required_hint)

    def _clear_owner_required(self, text: str) -> None:
        if text.strip():
            self.owner_required_hint.hide()

    def focus_field(self, name: str) -> None:
        """Scroll to and focus the field an AI check finding names."""
        key = check_findings.field_key(name, self._custom_fields)
        widgets = {
            "make": self.make,
            "model": self.model,
            "caliber": self.caliber,
            "gun_type": self.gun_type,
            "serial": self.serial,
            "year": self.year,
            "barrel_length": self.barrel_length,
            "choke_size": self.choke_size,
            "choke_type": self.choke_type,
            "title": self.title,
            "desc": self.desc,
            "condition": self.condition,
            "ca_legality": self.ca_legality,
        }
        widget = widgets.get(key) if key else None
        if widget is None and key and is_custom_key(key):
            widget = self._custom_inputs.get(key[len(CUSTOM_PREFIX) :])
        if widget is not None:
            self.scroll.ensureWidgetVisible(widget)
            widget.setFocus()

    def focus_issue(self, target: str) -> None:
        if widget := self._issue_widgets().get(target):
            self.scroll.ensureWidgetVisible(widget)
            widget.setFocus()
        elif target == "duplicates":
            self.duplicates_requested.emit()
        elif target == "desc":
            self.focus_field(target)

    def _issue_widgets(self) -> dict[str, QWidget]:
        """Inputs shared by field highlighting and issue navigation."""
        return {
            "title": self.title,
            "condition": self.condition,
            "make": self.make,
            "model": self.model,
            "choke_size": self.choke_size,
            "choke_type": self.choke_type,
            "photos": self.photo_drop,
        }

    def _pick_photos(self) -> None:
        patterns = " ".join(f"*{suffix}" for suffix in PHOTO_SUFFIXES)
        files, _ = QFileDialog.getOpenFileNames(
            self, strings.PICK_PHOTOS, "", f"Images ({patterns})"
        )
        self._add_photos([Path(f) for f in files])

    def _add_photos(self, files: list[Path]) -> None:
        if files and self._lot is not None:
            self._photos.extend(files)
            self._refresh_photos()
            self._photos_changed()

    def _selected_rows(self) -> list[int]:
        return sorted(self.photo_list.row(i) for i in self.photo_list.selectedItems())

    def _remove_selected_photo(self) -> None:
        rows = self._selected_rows()
        for row in reversed(rows):
            del self._photos[row]
        if rows:
            self._refresh_photos()
            self._photos_changed()

    def _move_photo(self, row: int, new_row: int) -> None:
        """Move one photo; the first one is the lot's main photo (41001)."""
        new_row = min(max(new_row, 0), len(self._photos) - 1)
        if row == new_row or not 0 <= row < len(self._photos):
            return
        self._photos.insert(new_row, self._photos.pop(row))
        self._refresh_photos()
        self.photo_list.setCurrentRow(new_row)
        self._photos_changed()

    def _photos_reordered(self) -> None:
        """The list was rearranged by dragging; follow its new order."""
        order = [
            Path(self.photo_list.item(i).data(Qt.ItemDataRole.UserRole))
            for i in range(self.photo_list.count())
        ]
        if order != self._photos and len(order) == len(self._photos):
            self._photos = order
            self._photos_changed()

    def _scratch_folder(self) -> Path:
        """A private folder for turned copies, removed with the editor."""
        if self._scratch is None:
            self._scratch = tempfile.TemporaryDirectory(prefix="simple-auction-")
        return Path(self._scratch.name)

    def _rotate_photos(self, rows: list[int], clockwise_degrees: int) -> None:
        failed = []
        for row in rows:
            try:
                self._photos[row] = image.rotated_copy(
                    self._photos[row], self._scratch_folder(), clockwise_degrees
                )
            except OSError, ValueError:
                failed.append(self._photos[row].name)
        if len(failed) < len(rows):
            self._refresh_photos()
            self._photos_changed()
        if failed:
            QMessageBox.warning(
                self,
                strings.PHOTO_ROTATE_FAILED_TITLE,
                strings.PHOTO_ROTATE_FAILED.format(name=", ".join(failed)),
            )

    def _rotate_selected(self, clockwise_degrees: int) -> None:
        """Turn the selected photos, or all of them when none is selected."""
        rows = self._selected_rows() or list(range(len(self._photos)))
        self._rotate_photos(rows, clockwise_degrees)

    def _preview_photo(self, row: int | None = None) -> None:
        if not self._photos:
            return
        if row is None:
            row = (self._selected_rows() or [0])[0]
        PhotoPreview(self._photos, row, self).exec()

    def _photo_menu(self, pos) -> None:
        item = self.photo_list.itemAt(pos)
        if item is None:
            return
        if not item.isSelected():
            self.photo_list.clearSelection()
            item.setSelected(True)
        rows = self._selected_rows()
        row = rows[0]
        menu = QMenu(self.photo_list)
        if len(rows) == 1:
            menu.addAction(strings.PHOTO_PREVIEW, lambda: self._preview_photo(row))
        menu.addAction(
            strings.PHOTO_ROTATE_LEFT, lambda: self._rotate_photos(rows, -90)
        )
        menu.addAction(
            strings.PHOTO_ROTATE_RIGHT, lambda: self._rotate_photos(rows, 90)
        )
        if len(rows) == 1:
            menu.addSeparator()
            main = menu.addAction(
                strings.PHOTO_MAKE_MAIN, lambda: self._move_photo(row, 0)
            )
            main.setEnabled(row > 0)
            earlier = menu.addAction(
                strings.PHOTO_MOVE_EARLIER, lambda: self._move_photo(row, row - 1)
            )
            earlier.setEnabled(row > 0)
            later = menu.addAction(
                strings.PHOTO_MOVE_LATER, lambda: self._move_photo(row, row + 1)
            )
            later.setEnabled(row < len(self._photos) - 1)
        menu.addSeparator()
        menu.addAction(strings.PHOTO_REMOVE, self._remove_selected_photo)
        menu.exec(self.photo_list.viewport().mapToGlobal(pos))

    def _refresh_photos(self) -> None:
        self.photo_list.clear()
        warning = QColor(theme.colors().warning)
        for path in self._photos:
            item = QListWidgetItem(QIcon(str(path)), path.stem)
            item.setData(Qt.ItemDataRole.UserRole, str(path))
            info = image.photo_info(path)
            tip = [str(path)]
            if info is not None:
                width, height, size = info
                item.setText(
                    f"{path.stem}\n"
                    + strings.PHOTO_SIZE_BADGE.format(
                        width=width, height=height, size=max(1, round(size / 1000))
                    )
                )
                try:
                    compliant = image.meets_standard(path)
                except OSError, ValueError:
                    compliant = False
                if not compliant:
                    item.setForeground(warning)
                    tip.append(strings.PHOTO_WILL_RESIZE)
            item.setToolTip("\n".join(tip))
            self.photo_list.addItem(item)
        has_photos = bool(self._photos)
        self.photo_list.setVisible(has_photos)
        self.photo_empty.setVisible(not has_photos and not self.photo_warning.text())
        self.photo_drop.setVisible(has_photos or not self.photo_warning.text())
        self.photos_more_hint.setVisible(has_photos)
        self.photos_hint.setText(strings.NO_PHOTOS)
        self._fit_photos()

    def _fit_photos(self) -> None:
        """Grow the thumbnail grid with the photos, up to a few rows."""
        if not self._photos:
            return
        width = max(self.photo_list.viewport().width(), PHOTO_GRID.width())
        per_row = max(1, width // PHOTO_GRID.width())
        rows = min(PHOTO_MAX_ROWS, math.ceil(len(self._photos) / per_row))
        self.photo_list.setFixedHeight(rows * PHOTO_GRID.height() + 8)
