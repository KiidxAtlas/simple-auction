"""The open lot's AI check findings, shown above its fields in the editor.

Each open finding shows its field, problem and suggested fix, with its own
Accept and Dismiss buttons. The card only asks: the main page saves the fix
and the finding's new status (see main_page._resolve_finding).
"""

from dataclasses import dataclass

from PySide6.QtCore import QSize, Qt, Signal
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from simple_auction.services.lot_check import Issue
from simple_auction.ui import strings, theme


@dataclass(frozen=True)
class FindingRow:
    index: int  # into the lot's saved findings
    issue: Issue
    can_accept: bool


class _Row(QFrame):
    def __init__(self, row: FindingRow) -> None:
        super().__init__()
        self.setObjectName("findingRow")
        self.index = row.index
        issue = row.issue
        # The field name shows that field in the editor.
        self.field = QPushButton(issue.field)
        self.field.setObjectName("findingField")
        self.field.setFlat(True)
        self.field.setCursor(Qt.CursorShape.PointingHandCursor)
        self.field.setToolTip(strings.FINDING_FIELD_TIP)
        self.problem = QLabel(issue.problem)
        self.suggestion = QLabel(
            strings.FINDING_SUGGESTION.format(text=issue.suggestion)
            if issue.suggestion
            else ""
        )
        self.suggestion.setVisible(bool(issue.suggestion))
        for label in (self.problem, self.suggestion):
            label.setWordWrap(True)
            label.setTextFormat(Qt.TextFormat.PlainText)
            label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.suggestion.setObjectName("fieldHint")
        self.accept = QPushButton(strings.FINDING_ACCEPT)
        self.accept.setEnabled(row.can_accept)
        self.accept.setToolTip(
            strings.FINDING_ACCEPT_TIP if row.can_accept else strings.FINDING_NO_FIX_TIP
        )
        self.dismiss = QPushButton(strings.FINDING_DISMISS)
        self.dismiss.setToolTip(strings.FINDING_DISMISS_TIP)

        text = QVBoxLayout()
        text.setSpacing(2)
        text.addWidget(self.field, 0, Qt.AlignmentFlag.AlignLeft)
        text.addWidget(self.problem)
        text.addWidget(self.suggestion)
        buttons = QHBoxLayout()
        buttons.setSpacing(6)
        buttons.addWidget(self.accept)
        buttons.addWidget(self.dismiss)
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 8, 0, 0)
        layout.setSpacing(12)
        layout.addLayout(text, 1)
        layout.addLayout(buttons)
        layout.setAlignment(buttons, Qt.AlignmentFlag.AlignTop)


class LotFindingsCard(QFrame):
    """Hidden unless the open lot has open findings."""

    accept_requested = Signal(int)  # finding index
    dismiss_requested = Signal(int)
    field_requested = Signal(str)  # finding field name

    def __init__(self) -> None:
        super().__init__()
        self.setObjectName("card")
        self.setProperty("state", "attention")
        layout = QVBoxLayout(self)
        layout.setContentsMargins(18, 14, 18, 16)
        layout.setSpacing(6)
        heading = QHBoxLayout()
        heading.setSpacing(8)
        icon = QLabel()
        theme.set_icon(icon, "alert", "danger", QSize(18, 18))
        self.title = QLabel()
        self.title.setObjectName("cardTitle")
        heading.addWidget(icon)
        heading.addWidget(self.title)
        heading.addStretch(1)
        layout.addLayout(heading)
        self.note = QLabel()
        self.note.setObjectName("fieldHint")
        self.note.setWordWrap(True)
        layout.addWidget(self.note)
        self._list = QWidget()
        self._rows = QVBoxLayout(self._list)
        self._rows.setContentsMargins(0, 0, 0, 0)
        self._rows.setSpacing(0)
        layout.addWidget(self._list)
        self.hide()

    def rows(self) -> list[_Row]:
        return [
            self._rows.itemAt(i).widget()
            for i in range(self._rows.count())
            if isinstance(self._rows.itemAt(i).widget(), _Row)
        ]

    def set_findings(self, findings: list[FindingRow], note: str = "") -> None:
        while (item := self._rows.takeAt(0)) is not None:
            if item.widget() is not None:
                item.widget().deleteLater()
        for finding in findings:
            row = _Row(finding)
            row.accept.clicked.connect(
                lambda _=False, i=finding.index: self.accept_requested.emit(i)
            )
            row.dismiss.clicked.connect(
                lambda _=False, i=finding.index: self.dismiss_requested.emit(i)
            )
            row.field.clicked.connect(
                lambda _=False, f=finding.issue.field: self.field_requested.emit(f)
            )
            self._rows.addWidget(row)
        self.title.setText(strings.FINDINGS_CARD.format(n=len(findings)))
        self.note.setText(note)
        self.note.setVisible(bool(note))
        self.setVisible(bool(findings) or bool(note))
