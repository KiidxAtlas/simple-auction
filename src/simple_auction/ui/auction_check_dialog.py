"""Check every lot of one auction with Gemini and list what it finds.

Findings are saved (check_findings) as they arrive, so reopening the dialog
shows the latest check without asking Gemini again. Staff accept a finding's
field fix or dismiss it; only Accept changes a lot, through `apply_fix`.
"""

import asyncio
import logging
import threading
from collections.abc import Callable
from pathlib import Path

from PySide6.QtCore import QObject, Qt, Signal
from PySide6.QtGui import QColor, QFont, QPalette
from PySide6.QtWidgets import (
    QCheckBox,
    QDialog,
    QDialogButtonBox,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
)

from simple_auction.models import Lot
from simple_auction.services import check_findings, lot_check
from simple_auction.services.check_findings import OPEN, Finding, LotFindings
from simple_auction.services.excel import ExcelLockedError
from simple_auction.services.network import NetworkError
from simple_auction.services.title_layout import CustomField
from simple_auction.ui import strings, theme
from simple_auction.ui.components.research_panel import failure_message

log = logging.getLogger(__name__)

LOT_ROLE = Qt.ItemDataRole.UserRole
FINDING_ROLE = Qt.ItemDataRole.UserRole + 1  # index into the lot's findings
STATUS_TEXT = {
    check_findings.ACCEPTED: "Accepted",
    check_findings.DISMISSED: "Dismissed",
}


class _CheckJob(QObject):
    """Runs the check on a daemon thread; signals arrive on the UI thread."""

    batch = Signal(object)  # {lot number: [Issue]}; int keys don't fit a QVariantMap
    failed = Signal(str)
    finished = Signal()

    def __init__(self, lots: list[Lot], custom_fields: list[CustomField]) -> None:
        super().__init__()
        self._lots, self._custom_fields = lots, custom_fields
        self._stop = threading.Event()
        self._state_lock = threading.Lock()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._task: asyncio.Task | None = None

    def start(self) -> None:
        threading.Thread(target=self._run, daemon=True).start()

    def stop(self) -> None:
        with self._state_lock:
            if self._stop.is_set():
                return
            self._stop.set()
            if self._loop is not None and self._task is not None:
                self._loop.call_soon_threadsafe(self._task.cancel)

    def _run(self) -> None:
        try:
            asyncio.run(self._run_async())
        finally:
            self.finished.emit()

    async def _run_async(self) -> None:
        with self._state_lock:
            self._loop = asyncio.get_running_loop()
            self._task = asyncio.current_task()
            if self._stop.is_set():
                self._loop = self._task = None
                return
        results = lot_check.check_lots_async(self._lots, self._custom_fields)
        try:
            async for found in results:
                if self._stop.is_set():
                    break
                self.batch.emit(found)
        except asyncio.CancelledError:
            pass  # a deliberate Stop, not an API failure
        except Exception as e:
            if (message := failure_message(e)) is None:
                log.exception("AI auction check failed")
            self.failed.emit(message or strings.RESEARCH_FAILED)
        finally:
            try:
                await results.aclose()
            finally:
                with self._state_lock:
                    self._loop = self._task = None


class AuctionCheckDialog(QDialog):
    """Lists each lot's problems; `target` is the lot number chosen to open.

    `findings` are those saved from the last check, written back to `store`
    whenever they change. `apply_fix(lot, issue)` saves an accepted fix and
    returns the saved lot; without it findings can only be dismissed."""

    def __init__(
        self,
        auction: int,
        lots: list[Lot],
        custom_fields: list[CustomField] = (),
        parent=None,
        *,
        findings: dict[int, LotFindings] | None = None,
        store: Path | None = None,
        apply_fix: Callable[[Lot, lot_check.Issue], Lot] | None = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle(f"AI check — Auction {auction}")
        self.resize(860, 600)
        self.target: int | None = None
        self.lots = sorted(lots, key=lambda lot: lot.lot_number)
        self.custom_fields = list(custom_fields)
        numbers = {lot.lot_number for lot in self.lots}
        # Findings of lots deleted since the check are dropped.
        self.results: dict[int, LotFindings] = {
            n: entry for n, entry in (findings or {}).items() if n in numbers
        }
        self._previous: dict[int, LotFindings] = {}
        self._store = store
        self._apply_fix = apply_fix
        self.error = ""
        self._job: _CheckJob | None = None
        self._stopped = False

        layout = QVBoxLayout(self)
        hint = QLabel(
            "Gemini looks for typos, wrong or contradictory details, caliber "
            "problems, missing essentials and possible CA or NFA legality "
            "concerns in every lot. Each lot's details go to Google Gemini "
            "without photos, owner or book #, "
            f"{lot_check.BATCH_SIZE} lots per request. Findings are kept until "
            "the next check. Nothing changes unless you accept a fix; "
            "double-click a lot to open it. Gemini can be wrong, so check "
            "each finding."
        )
        hint.setWordWrap(True)
        layout.addWidget(hint)
        controls = QHBoxLayout()
        self.start_button = QPushButton()
        self.start_button.setObjectName("primary")
        self.start_button.setAutoDefault(False)
        self.start_button.clicked.connect(self._start_or_stop)
        controls.addWidget(self.start_button)
        self.progress = QProgressBar()
        self.progress.setRange(0, max(len(self.lots), 1))
        self.progress.setValue(0)
        self.progress.setFormat("%v of %m lots checked")
        controls.addWidget(self.progress, 1)
        self.only_problems = QCheckBox("Only lots with problems")
        self.only_problems.toggled.connect(self._render)
        controls.addWidget(self.only_problems)
        self.show_resolved = QCheckBox("Show accepted and dismissed")
        self.show_resolved.toggled.connect(self._render)
        controls.addWidget(self.show_resolved)
        layout.addLayout(controls)
        self.summary = QLabel()
        self.summary.setWordWrap(True)
        self.summary.setTextFormat(Qt.TextFormat.PlainText)
        layout.addWidget(self.summary)
        self.tree = QTreeWidget()
        self.tree.setHeaderLabels(["Lot", "Field", "Problem", "Suggestion"])
        self.tree.setColumnWidth(0, 230)
        self.tree.setColumnWidth(1, 110)
        self.tree.setColumnWidth(2, 300)
        self.tree.setWordWrap(True)
        self.tree.itemDoubleClicked.connect(self._open)
        self.tree.currentItemChanged.connect(self._update_actions)
        layout.addWidget(self.tree, 1)
        # The selected finding in full: tree cells cut long text off.
        self.detail = QLabel()
        self.detail.setObjectName("checkDetail")
        self.detail.setWordWrap(True)
        self.detail.setTextFormat(Qt.TextFormat.PlainText)
        self.detail.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse
        )
        self.detail.setMinimumHeight(self.fontMetrics().lineSpacing() * 4)
        self.detail.setAlignment(Qt.AlignmentFlag.AlignTop | Qt.AlignmentFlag.AlignLeft)
        layout.addWidget(self.detail)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        self.accept_button = buttons.addButton(
            "Accept fix", QDialogButtonBox.ButtonRole.ActionRole
        )
        self.accept_button.clicked.connect(self.accept_current)
        self.dismiss_button = buttons.addButton(
            "Dismiss", QDialogButtonBox.ButtonRole.ActionRole
        )
        self.dismiss_button.clicked.connect(self.dismiss_current)
        self.open_button = buttons.addButton(
            "Open lot", QDialogButtonBox.ButtonRole.ActionRole
        )
        self.open_button.clicked.connect(lambda: self._open(self.tree.currentItem()))
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
        self._set_busy(False)
        self._render()

    # -- running ------------------------------------------------------------

    def _start_or_stop(self) -> None:
        if self._job is not None:
            self._stopped = True
            self._job.stop()
            self.start_button.setEnabled(False)
            self.summary.setText("Stopping…")
        else:
            self.start()

    def start(self) -> None:
        if self._job is not None or not self.lots:
            return
        # Statuses carry over to identical findings on unchanged lots.
        self._previous = dict(self.results)
        self.results.clear()
        self.error = ""
        self._stopped = False
        job = _CheckJob(self.lots, self.custom_fields)
        self._job = job
        mine = lambda: self._job is job
        queued = Qt.ConnectionType.QueuedConnection
        job.batch.connect(lambda found: mine() and self._on_batch(found), queued)
        job.failed.connect(lambda msg: mine() and setattr(self, "error", msg), queued)
        job.finished.connect(lambda: mine() and self._on_finished(), queued)
        job.finished.connect(job.deleteLater, queued)
        self._set_busy(True)
        self._save()
        self._render()
        job.start()

    def _on_batch(self, found: dict) -> None:
        lots = {lot.lot_number: lot for lot in self.lots}
        for number, issues in found.items():
            self.results[number] = check_findings.checked(
                issues,
                lot_check.fingerprint(lots[number], self.custom_fields),
                self._previous.get(number),
            )
        self._save()
        self._render()

    def _on_finished(self) -> None:
        self._job = None
        self._previous = {}
        self._set_busy(False)
        self._render()

    def _save(self) -> None:
        if self._store is None:
            return
        try:
            check_findings.save(self._store, self.results)
        except OSError as e:
            log.warning("Couldn't save AI check findings to %s: %s", self._store, e)
            self.error = f"The findings couldn't be saved: {e}"

    def _set_busy(self, busy: bool) -> None:
        self.start_button.setEnabled(bool(self.lots))
        if busy:
            self.start_button.setText("Stop")
        elif self.results or self.error or self._stopped:
            self.start_button.setText("Check again")
        else:
            self.start_button.setText(f"Check {len(self.lots)} lots")

    def done(self, result: int) -> None:
        if self._job is not None:  # closing (or opening a lot) stops the check
            self._job.stop()
            self._job = None
        super().done(result)

    # -- results ------------------------------------------------------------

    def _lot(self, number: int) -> Lot | None:
        return next((lot for lot in self.lots if lot.lot_number == number), None)

    def is_stale(self, number: int) -> bool:
        """Whether the lot was edited after it was checked."""
        entry, lot = self.results.get(number), self._lot(number)
        return (
            entry is not None
            and lot is not None
            and entry.fingerprint != lot_check.fingerprint(lot, self.custom_fields)
        )

    def _status(self, number: int) -> str:
        if number in self.results:
            entry = self.results[number]
            count, resolved = len(entry.open()), len(entry.findings) - len(entry.open())
            text = (
                f"{count} problem{'s' if count != 1 else ''}"
                if count
                else "No problems found"
            )
            if resolved:
                text += f" ({resolved} accepted or dismissed)"
            if self.is_stale(number):
                text += " · lot changed since the check"
            return text
        return "Checking…" if self._job is not None else "Not checked"

    def _render(self) -> None:
        current = self.tree.currentItem()
        selected = (
            (current.data(0, LOT_ROLE), current.data(0, FINDING_ROLE))
            if current
            else None
        )
        self.tree.clear()
        only_problems = self.only_problems.isChecked()
        show_resolved = self.show_resolved.isChecked()
        muted = self.palette().color(QPalette.ColorRole.PlaceholderText)
        danger = QColor(theme.colors().danger)
        tint = QColor(danger)
        tint.setAlpha(28)
        bold = QFont(self.tree.font())
        bold.setWeight(QFont.Weight.DemiBold)
        for lot in self.lots:
            entry = self.results.get(lot.lot_number)
            findings = entry.findings if entry else []
            flagged = bool(entry and entry.open())
            if only_problems and not flagged:
                continue
            stale = self.is_stale(lot.lot_number)
            parent = QTreeWidgetItem(
                self.tree,
                [
                    f"{lot.lot_number} · {lot.title or 'Untitled lot'}",
                    "",
                    self._status(lot.lot_number),
                    "",
                ],
            )
            parent.setToolTip(0, lot.title)
            parent.setData(0, LOT_ROLE, lot.lot_number)
            if flagged:
                # Lots with open findings stand out from those without.
                parent.setIcon(0, theme.icon("alert", "danger"))
                for column in range(4):
                    parent.setBackground(column, tint)
                    parent.setFont(column, bold)
                parent.setForeground(2, danger)
            if (lot.lot_number, None) == selected:
                self.tree.setCurrentItem(parent)
            shown = 0
            for index, finding in enumerate(findings):
                if finding.status != OPEN and not show_resolved:
                    continue
                issue = finding.issue
                suggestion = issue.suggestion
                if finding.status != OPEN:
                    label = STATUS_TEXT[finding.status]
                    suggestion = f"{label}: {suggestion}" if suggestion else label
                item = QTreeWidgetItem(
                    parent, ["", issue.field, issue.problem, suggestion]
                )
                item.setData(0, LOT_ROLE, lot.lot_number)
                item.setData(0, FINDING_ROLE, index)
                item.setToolTip(2, issue.problem)
                item.setToolTip(3, suggestion)
                if finding.status != OPEN or stale:
                    for column in range(4):
                        item.setForeground(column, muted)
                else:
                    item.setIcon(1, theme.icon("alert", "danger"))
                    item.setForeground(1, danger)
                if (lot.lot_number, index) == selected:
                    self.tree.setCurrentItem(item)
                shown += 1
            parent.setExpanded(bool(shown))
        self.progress.setValue(len(self.results))
        self.summary.setText(self._summary())
        self._update_actions()

    def _summary(self) -> str:
        if not self.lots:
            return "This auction has no lots to check."
        checked = len(self.results)
        flagged = sum(1 for entry in self.results.values() if entry.open())
        problems = sum(len(entry.open()) for entry in self.results.values())
        if self._job is not None:
            if self._stopped:
                return "Stopping…"
            return f"Checking… {flagged} lot(s) with problems so far."
        if not checked and not self.error and not self._stopped:
            return f"{len(self.lots)} lots ready to check."
        text = (
            f"{problems} open problem(s) in {flagged} of {checked} checked lot(s)."
            if flagged
            else f"No open problems in {checked} checked lot(s)."
        )
        stale = sum(1 for number in self.results if self.is_stale(number))
        if stale:
            text += f" {stale} lot(s) changed since the check; check again for them."
        missed = len(self.lots) - checked
        if missed:
            text += f" {missed} lot(s) not checked."
        if self.error:
            text += f" {self.error}"
        elif self._stopped and missed:
            text += " The check was stopped."
        elif missed:
            text += " Gemini gave no answer for them; check again to retry."
        return text

    # -- acting on findings -------------------------------------------------

    def _current_finding(self) -> tuple[int, int, Finding] | None:
        item = self.tree.currentItem()
        if item is None or (index := item.data(0, FINDING_ROLE)) is None:
            return None
        number = item.data(0, LOT_ROLE)
        return number, index, self.results[number].findings[index]

    def can_accept(self, number: int, finding: Finding) -> bool:
        return (
            self._apply_fix is not None
            and self._job is None
            and finding.status == OPEN
            and not self.is_stale(number)
            and check_findings.fix_key(finding.issue, self.custom_fields) is not None
        )

    def _detail_text(self) -> str:
        """The selected finding in full, or the selected lot's open findings."""
        item = self.tree.currentItem()
        if item is None:
            if any(entry.open() for entry in self.results.values()):
                return (
                    "Select a problem to read it in full, then click Accept fix "
                    "or Dismiss."
                )
            return ""
        number = item.data(0, LOT_ROLE)
        current = self._current_finding()
        if current is None:
            entry = self.results.get(number)
            if not entry or not entry.open():
                return f"Lot {number}: no open problems."
            lines = [f"Lot {number}: {len(entry.open())} open problem(s)."]
            lines += [f"• {f.issue.field}: {f.issue.problem}" for f in entry.open()]
            return "\n".join(lines)
        _number, _index, finding = current
        issue = finding.issue
        lines = [f"Lot {number} · {issue.field}", f"Problem: {issue.problem}"]
        if issue.suggestion:
            lines.append(f"Suggested fix: {issue.suggestion}")
        if finding.status != OPEN:
            lines.append(f"{STATUS_TEXT[finding.status]}.")
        elif self.can_accept(number, finding):
            lines.append(
                "Accept fix saves the suggestion into the lot; Dismiss hides it."
            )
        elif self.is_stale(number):
            lines.append("The lot changed since the check: Dismiss, or check again.")
        else:
            lines.append("No field value to apply: open the lot to fix it, or Dismiss.")
        return "\n".join(lines)

    def _update_actions(self, *_args) -> None:
        self.detail.setText(self._detail_text())
        current = self._current_finding()
        self.accept_button.setEnabled(
            current is not None and self.can_accept(current[0], current[2])
        )
        self.accept_button.setToolTip(
            ""
            if current is None or self.accept_button.isEnabled()
            else "Only an open finding with a field value, on a lot unchanged "
            "since the check, can be applied. Open the lot to fix the others."
        )
        self.dismiss_button.setEnabled(
            current is not None and current[2].status == OPEN
        )
        self.open_button.setEnabled(self.tree.currentItem() is not None)

    def _set_status(
        self, number: int, index: int, status: str, fingerprint: str | None = None
    ) -> None:
        check_findings.resolve(self.results[number], index, status, fingerprint)
        self._save()
        self._render()

    def accept_current(self) -> None:
        """Save the selected finding's suggestion into its lot field."""
        current = self._current_finding()
        if current is None or not self.can_accept(current[0], current[2]):
            return
        number, index, finding = current
        try:
            saved = self._apply_fix(self._lot(number), finding.issue)
        except (OSError, ValueError, RuntimeError, NetworkError, ExcelLockedError) as e:
            log.warning("Accepting a fix for lot %s failed: %s", number, e)
            QMessageBox.warning(self, "AI check", str(e) or type(e).__name__)
            return
        self.lots = [saved if lot.lot_number == number else lot for lot in self.lots]
        # The lot's other findings still apply to the details now saved.
        self._set_status(
            number,
            index,
            check_findings.ACCEPTED,
            lot_check.fingerprint(saved, self.custom_fields),
        )

    def dismiss_current(self) -> None:
        current = self._current_finding()
        if current is not None and current[2].status == OPEN:
            self._set_status(current[0], current[1], check_findings.DISMISSED)

    def _open(self, item, _column=0) -> None:
        if item is not None and (number := item.data(0, LOT_ROLE)) is not None:
            self.target = number
            self.accept()
