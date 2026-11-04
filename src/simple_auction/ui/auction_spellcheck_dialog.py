"""Keyboard-first spell check of auction listing text and descriptive fields.

Nothing changes until the user chooses Replace; each Replace saves one change at once.
"""

from PySide6.QtCore import Qt
from PySide6.QtGui import QFont
from PySide6.QtWidgets import (
    QComboBox,
    QDialog,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QVBoxLayout,
)

from simple_auction.services.network import NetworkError
from simple_auction.services.title_layout import SHOTGUN_ONLY_FIELDS


def _checked_names(review) -> str:
    """Describe the checked fields without crowding the correction workflow."""
    return ", ".join(
        review.label(field)
        + (" (shotgun only)" if field in SHOTGUN_ONLY_FIELDS else "")
        for field in review.checked_fields
    )


class AuctionSpellcheckDialog(QDialog):
    def __init__(self, auction, review, save, parent=None):
        super().__init__(parent)
        self.review, self.save = review, save
        self.setWindowTitle(f"Spell check — Auction {auction}")
        self.resize(640, 440)
        layout = QVBoxLayout(self)
        intro = QLabel(
            "Checks listing text and item details for every lot. "
            "Each replacement is saved immediately."
        )
        intro.setWordWrap(True)
        scope = (
            "Checks: "
            + _checked_names(review)
            + ". Serial numbers, owner and book numbers are never checked."
        )
        intro.setToolTip(scope)
        intro.setAccessibleDescription(scope)
        layout.addWidget(intro)
        self.progress = QLabel()
        self.progress.setTextFormat(Qt.TextFormat.PlainText)
        self.progress.setWordWrap(True)
        bold = QFont(self.progress.font())
        bold.setBold(True)
        self.progress.setFont(bold)
        layout.addWidget(self.progress)
        self.context = QPlainTextEdit()
        self.context.setReadOnly(True)
        layout.addWidget(self.context)
        layout.addWidget(QLabel("Replace with (pick a suggestion or type your own):"))
        self.suggestions = QComboBox()
        self.suggestions.setEditable(True)
        self.suggestions.currentTextChanged.connect(self._update_buttons)
        self.suggestions.editTextChanged.connect(self._update_buttons)
        self.suggestions.lineEdit().returnPressed.connect(self._enter)
        layout.addWidget(self.suggestions)
        hint = QLabel(
            "Enter: replace · Skip: this occurrence · Ignore all: this check only"
        )
        hint.setWordWrap(True)
        layout.addWidget(hint)
        actions = QHBoxLayout()
        self.replace_button = QPushButton("&Replace")
        self.skip_button = QPushButton("S&kip")
        self.ignore_button = QPushButton("&Ignore all")
        self.add_button = QPushButton("Add to &dictionary")
        self.close_button = QPushButton("&Close")
        for button in (
            self.replace_button,
            self.skip_button,
            self.ignore_button,
            self.add_button,
            self.close_button,
        ):
            actions.addWidget(button)
        self.replace_button.setDefault(True)
        self.replace_button.clicked.connect(self._replace)
        self.skip_button.clicked.connect(self._skip)
        self.ignore_button.clicked.connect(self._ignore_all)
        self.add_button.clicked.connect(self._add)
        self.close_button.clicked.connect(self.accept)
        layout.addLayout(actions)
        self._refresh()

    def _refresh(self):
        issue = self.review.current()
        active = issue is not None
        for widget in (
            self.skip_button,
            self.ignore_button,
            self.add_button,
            self.suggestions,
        ):
            widget.setEnabled(active)
        self.suggestions.clear()
        if not active:
            self.progress.setText(self._finished_text())
            self.context.clear()
            self._update_buttons()
            self.close_button.setFocus()
            return
        self.progress.setText(
            f"Misspelling {self.review.checked + 1} of {self.review.total} · "
            f"Lot {issue.number} · {self.review.label(issue.field)} · “{issue.word}”"
        )
        self.context.setPlainText(self.review.value(issue.number, issue.field))
        # QTextCursor uses UTF-16; service offsets are Python character offsets.
        text = self.context.toPlainText()
        cursor = self.context.textCursor()
        cursor.setPosition(len(text[: issue.start].encode("utf-16-le")) // 2)
        cursor.setPosition(
            len(text[: issue.end].encode("utf-16-le")) // 2, cursor.MoveMode.KeepAnchor
        )
        self.context.setTextCursor(cursor)
        self.suggestions.addItems(self.review.checker.suggest(issue.word))
        self.suggestions.setFocus()
        self.suggestions.lineEdit().selectAll()
        self._update_buttons()

    def _finished_text(self) -> str:
        if self.review.total == 0:
            return "No misspellings found in the checked fields."
        return f"Spell check complete: {self.review.saved} replacement(s) saved."

    def _update_buttons(self, *_):
        """Replace stays disabled until the entry is a real, different correction."""
        issue = self.review.current()
        typed = self.suggestions.currentText().strip()
        valid = issue is not None and bool(typed) and typed != issue.word
        self.replace_button.setEnabled(valid)
        if issue is not None and not valid:
            self.replace_button.setToolTip("Choose or type a different word first.")
        else:
            self.replace_button.setToolTip("")

    def _enter(self):
        # Enter in the replacement box replaces, but only when Replace is enabled.
        if self.replace_button.isEnabled():
            self._replace()

    def _replace(self):
        try:
            self.review.replace(self.suggestions.currentText(), self.save)
        except (OSError, ValueError, NetworkError) as error:
            QMessageBox.warning(self, "Replacement not saved", str(error))
            return
        self._refresh()

    def _skip(self):
        self.review.skip()
        self._refresh()

    def _ignore_all(self):
        self.review.ignore_all()
        self._refresh()

    def _add(self):
        try:
            self.review.add()
        except (OSError, ValueError) as error:
            QMessageBox.warning(self, "Spelling dictionary", str(error))
            return
        self._refresh()
