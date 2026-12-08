"""Choose customers for a partial Pirate Ship export."""

from collections import Counter

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QDialog,
    QDialogButtonBox,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QVBoxLayout,
)

from simple_auction.services import shipping


class ShippingExportDialog(QDialog):
    def __init__(self, batch: shipping.Batch, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Export selected customers")
        self.resize(560, 440)
        layout = QVBoxLayout(self)
        note = QLabel(
            "Check the customers to export now. Only their ready, not-yet-exported "
            "boxes will be included. Other customers and unfinished boxes stay for later. "
            "Customers without ready boxes are not listed."
        )
        note.setWordWrap(True)
        layout.addWidget(note)
        self.customers = QListWidget()
        self.customers.setAccessibleName("Customers to export")
        self.counts = Counter(b.id for b, _ in shipping.ready_packages(batch))
        for buyer in batch.buyers:
            count = self.counts[buyer.id]
            if not count:
                continue
            remaining = sum(not p.exported_at for p in buyer.packages)
            item = QListWidgetItem(
                f"{buyer.name} · Bidder {buyer.id} · {count} ready / {remaining} remaining boxes"
            )
            item.setData(Qt.ItemDataRole.UserRole, buyer.id)
            item.setFlags(item.flags() | Qt.ItemFlag.ItemIsUserCheckable)
            item.setCheckState(Qt.CheckState.Unchecked)
            self.customers.addItem(item)
        layout.addWidget(self.customers, 1)
        self.summary = QLabel()
        layout.addWidget(self.summary)
        self.buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
        )
        self.buttons.button(QDialogButtonBox.StandardButton.Ok).setText(
            "Choose CSV destination…"
        )
        self.buttons.accepted.connect(self.accept)
        self.buttons.rejected.connect(self.reject)
        layout.addWidget(self.buttons)
        self.customers.itemChanged.connect(self._refresh)
        self._refresh()

    def buyer_ids(self) -> list[str]:
        return [
            self.customers.item(i).data(Qt.ItemDataRole.UserRole)
            for i in range(self.customers.count())
            if self.customers.item(i).checkState() == Qt.CheckState.Checked
        ]

    def _refresh(self):
        ids = self.buyer_ids()
        boxes = sum(self.counts[i] for i in ids)
        self.summary.setText(f"{len(ids)} customers selected · {boxes} boxes to export")
        self.buttons.button(QDialogButtonBox.StandardButton.Ok).setEnabled(bool(ids))

    def accept(self):
        if self.buyer_ids():
            super().accept()
