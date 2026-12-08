import csv
from copy import deepcopy

import pytest
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication, QDialog, QDialogButtonBox, QFileDialog

from simple_auction.services import shipping
from simple_auction.ui.shipping_export_dialog import ShippingExportDialog
from simple_auction.ui.shipping_page import ShippingPage


@pytest.fixture
def batch():
    buyers = []
    for i in range(4):
        package = shipping.Package(
            lots=[str(i)], weight_oz=16, length=6, width=5, height=5, packed=True
        )
        buyers.append(
            shipping.Buyer(
                id=str(i),
                name=f"Customer {i}",
                address1="12 Example St",
                city="Boston",
                state="MA",
                zip="02108",
                country="US",
                lots={str(i): "Example lot"},
                packages=[package],
                pickup=i == 3,
            )
        )
    buyers[0].lots["extra"] = "Unpacked lot"
    buyers[0].packages.append(shipping.Package(lots=["extra"]))
    buyers[2].packages[0].packed = False
    return shipping.Batch("Selection test", "example.csv", buyers)


def test_selected_export_and_later_export_preserve_other_progress(batch, tmp_path):
    progress = tmp_path / "batch.json"
    shipping.save_batch(progress, batch)
    original = deepcopy(batch)
    output = tmp_path / "first.csv"
    updated = shipping.export_batch(batch, progress, output, buyer_ids=["0"])
    with output.open(encoding="utf-8-sig", newline="") as stream:
        rows = list(csv.DictReader(stream))
    assert len(rows) == 1
    assert rows[0]["Name"] == "Customer 0"
    assert updated.buyers[0].packages[0].exported_at
    assert updated.buyers[0].packages[1] == original.buyers[0].packages[1]
    assert updated.buyers[1:] == original.buyers[1:]
    assert batch == original
    assert shipping.load_batch(progress) == updated
    second = tmp_path / "second.csv"
    later = shipping.export_batch(updated, progress, second, buyer_ids=["1"])
    assert later.buyers[0] == updated.buyers[0]
    assert later.buyers[1].packages[0].exported_at
    assert not later.buyers[2].packages[0].exported_at


@pytest.mark.parametrize("selection", [[], ["missing"], "0", [None], ["2"], ["3"]])
def test_invalid_or_not_ready_selection_does_not_export(batch, tmp_path, selection):
    progress = tmp_path / "batch.json"
    shipping.save_batch(progress, batch)
    before = progress.read_bytes()
    output = tmp_path / "export.csv"
    with pytest.raises(shipping.ShippingError):
        shipping.export_batch(batch, progress, output, buyer_ids=selection)
    assert not output.exists()
    assert progress.read_bytes() == before


def test_customer_chooser_and_page_export(batch, tmp_path, monkeypatch):
    app = QApplication.instance() or QApplication([])
    path = shipping.batch_path(tmp_path, batch.auction)
    shipping.save_batch(path, batch)
    page = ShippingPage(tmp_path)
    page.activate()
    output = tmp_path / "chosen.csv"

    def select(dialog):
        assert dialog.customers.count() == 2
        ok = dialog.buttons.button(QDialogButtonBox.StandardButton.Ok)
        assert not ok.isEnabled()
        item = dialog.customers.item(0)
        assert "1 ready / 2 remaining" in item.text()
        item.setCheckState(Qt.CheckState.Checked)
        assert ok.isEnabled()
        assert dialog.buyer_ids() == ["0"]
        return QDialog.DialogCode.Accepted

    monkeypatch.setattr(ShippingExportDialog, "exec", select)
    monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *args: (str(output), ""))
    try:
        assert page.export_selected_button.isEnabled()
        page.export_selected_button.click()
        assert output.exists()
        assert page.batch.buyers[0].packages[0].exported_at
        assert not page.batch.buyers[1].packages[0].exported_at
        assert page.export_selected_button.isEnabled()
        saved = path.read_bytes()
        monkeypatch.setattr(
            ShippingExportDialog, "exec", lambda self: QDialog.DialogCode.Rejected
        )
        page.export_selected_button.click()
        assert path.read_bytes() == saved

        def choose_remaining(dialog):
            dialog.customers.item(0).setCheckState(Qt.CheckState.Checked)
            return QDialog.DialogCode.Accepted

        monkeypatch.setattr(ShippingExportDialog, "exec", choose_remaining)
        monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *args: ("", ""))
        page.export_selected_button.click()
        assert path.read_bytes() == saved
    finally:
        page._save_timer.stop()
        page.close()
        page.deleteLater()
        app.processEvents()
