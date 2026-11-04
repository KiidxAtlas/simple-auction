"""Explicit duplicate/relisting review."""

from PySide6.QtWidgets import (
    QDialog,
    QDialogButtonBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QMessageBox,
    QPushButton,
    QVBoxLayout,
)


class DuplicateDialog(QDialog):
    def __init__(self, matches, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Possible duplicate / relisting")
        self.resize(650, 420)
        self.matches = matches
        self.choice = None
        self.target = None
        self.explanation = ""
        layout = QVBoxLayout(self)
        hint = QLabel(
            "Matching make and serial are a warning, not proof of a duplicate. "
            "Serial numbers are not globally unique. Reusing research never "
            "replaces identification, photos, or listing text; check copied "
            "research before using it."
        )
        hint.setWordWrap(True)
        layout.addWidget(hint)
        self.list = QListWidget()
        for auction, lot in matches:
            self.list.addItem(f"Auction {auction} · Lot {lot.lot_number} — {lot.title}")
        if matches:
            self.list.setCurrentRow(0)
        layout.addWidget(self.list)
        self.notes = QLineEdit()
        self.notes.setPlaceholderText("Explanation for keeping separate / relisting…")
        layout.addWidget(self.notes)
        actions = QHBoxLayout()
        for label, choice in (
            ("Open earlier lot", "open"),
            ("Mark as relisting & reuse research", "reuse"),
            ("Keep separate", "separate"),
        ):
            button = QPushButton(label)
            button.clicked.connect(
                lambda _checked=False, choice=choice: self._choose(choice)
            )
            actions.addWidget(button)
        layout.addLayout(actions)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Cancel)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def _choose(self, choice):
        row = self.list.currentRow()
        if row < 0:
            return
        if choice == "separate" and not self.notes.text().strip():
            QMessageBox.warning(
                self,
                "Duplicate review",
                "Record why these entries should remain separate.",
            )
            return
        self.choice = choice
        self.target = self.matches[row]
        self.explanation = self.notes.text().strip()
        self.accept()
