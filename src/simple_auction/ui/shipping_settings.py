"""Shipping markup rules and a manual invoice-charge calculator."""

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QLabel, QLineEdit, QVBoxLayout, QWidget

from simple_auction.services.shipping_pricing import quote, validate_rules
from simple_auction.ui.list_editor import Field, ListEditor


class ShippingSettings(QWidget):
    def __init__(self, rules):
        super().__init__()
        layout = QVBoxLayout(self)
        hint = QLabel(
            "Add a percentage to the Pirate Ship postage cost. Lower price is included; "
            "upper price is excluded. For example, 0–10 and 10–20: $10 uses the second rule. "
            "Ranges cannot overlap. Unmatched prices keep the original postage cost."
        )
        hint.setWordWrap(True)
        layout.addWidget(hint)
        self.editor = ListEditor(
            [
                Field("minimum", "From price ($), inclusive", "0.00"),
                Field("maximum", "To price ($), exclusive", "10.00"),
                Field("percent", "Markup (%)", "25"),
            ],
            noun="shipping rule",
            add_label="Add condition",
            empty_text="Add a price range and markup percentage.",
        )
        for row in rules:
            self.editor.add_row(row)
        self.editor.select_first()
        layout.addWidget(self.editor, 1)
        layout.addWidget(QLabel("Pirate Ship postage ($)"))
        self.cost = QLineEdit()
        self.cost.setAccessibleName("Pirate Ship postage")
        self.cost.setPlaceholderText(
            "Enter a quote to calculate the invoice shipping charge"
        )
        layout.addWidget(self.cost)
        self.result = QLabel()
        self.result.setWordWrap(True)
        self.result.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse
        )
        layout.addWidget(self.result)
        note = QLabel(
            "Copy the calculated charge into the Proxibid invoice. This does not change postage or send invoices."
        )
        note.setWordWrap(True)
        layout.addWidget(note)
        self.editor.changed.connect(self.refresh)
        self.cost.textChanged.connect(self.refresh)
        self.refresh()

    def value(self):
        return validate_rules(self.editor.rows())

    def refresh(self):
        try:
            rules = self.value()
            if not self.cost.text().strip():
                self.result.setText("Enter postage to preview the customer charge.")
                return
            total, percent = quote(self.cost.text().strip(), rules)
            detail = (
                "No matching rule; no markup"
                if percent is None
                else f"{percent}% markup"
            )
            self.result.setText(f"Customer shipping charge: ${total:.2f} · {detail}")
        except ValueError as error:
            self.result.setText(str(error))
