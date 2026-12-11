"""Ctrl+K: type to find any command or lot, Enter to run it."""

from collections.abc import Callable
from dataclasses import dataclass

from PySide6.QtCore import QEvent, Qt
from PySide6.QtWidgets import (
    QDialog,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QVBoxLayout,
    QWidget,
)

from simple_auction.ui import strings, theme

MAX_RESULTS = 60


@dataclass(frozen=True)
class Command:
    label: str
    run: Callable[[], None]
    hint: str = ""  # shortcut or context, shown at the right
    group: str = ""  # "Lots" for lots; empty for commands


def matches(command: Command, query: str) -> bool:
    """Every typed word appears in the label, hint or group (any order)."""
    text = f"{command.label} {command.hint} {command.group}".casefold()
    return all(word in text for word in query.casefold().split())


class CommandPalette(QDialog):
    def __init__(self, commands: list[Command], parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("commandPalette")
        self.setWindowTitle(strings.COMMAND_PALETTE)
        self.setMinimumWidth(520)
        self._commands = commands
        self.chosen: Command | None = None

        self.search = QLineEdit()
        self.search.setObjectName("paletteSearch")
        self.search.setPlaceholderText(strings.COMMAND_PALETTE_PLACEHOLDER)
        self.search.setAccessibleName(strings.COMMAND_PALETTE)
        theme.set_icon(self.search, "search")
        self.results = QListWidget()
        self.results.setObjectName("paletteResults")
        self.results.setUniformItemSizes(True)
        self.results.itemActivated.connect(self._run)
        self.empty = QLabel(strings.COMMAND_PALETTE_EMPTY)
        self.empty.setObjectName("fieldHint")
        self.empty.hide()

        layout = QVBoxLayout(self)
        layout.setContentsMargins(
            theme.SPACE_MD, theme.SPACE_MD, theme.SPACE_MD, theme.SPACE_MD
        )
        layout.setSpacing(theme.SPACE_SM)
        layout.addWidget(self.search)
        layout.addWidget(self.results, 1)
        layout.addWidget(self.empty)

        self.search.textChanged.connect(self._filter)
        self.search.installEventFilter(self)
        self._filter("")

    def _filter(self, query: str) -> None:
        self.results.clear()
        shown = [c for c in self._commands if matches(c, query)]
        # Without a query, only commands: lots appear once you type.
        if not query.strip():
            shown = [c for c in shown if not c.group]
        for command in shown[:MAX_RESULTS]:
            text = command.label + (f"    {command.hint}" if command.hint else "")
            item = QListWidgetItem(text)
            item.setData(Qt.ItemDataRole.UserRole, command)
            if command.hint:
                item.setToolTip(command.hint)
            self.results.addItem(item)
        if self.results.count():
            self.results.setCurrentRow(0)
        self.empty.setVisible(not self.results.count())

    def eventFilter(self, watched, event) -> bool:
        """Arrow keys move through the results while typing."""
        if watched is self.search and event.type() == QEvent.Type.KeyPress:
            key = event.key()
            if key in (Qt.Key.Key_Down, Qt.Key.Key_Up):
                row = self.results.currentRow() + (1 if key == Qt.Key.Key_Down else -1)
                if 0 <= row < self.results.count():
                    self.results.setCurrentRow(row)
                return True
            if key in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
                if item := self.results.currentItem():
                    self._run(item)
                return True
        return super().eventFilter(watched, event)

    def _run(self, item: QListWidgetItem) -> None:
        self.chosen = item.data(Qt.ItemDataRole.UserRole)
        self.accept()
