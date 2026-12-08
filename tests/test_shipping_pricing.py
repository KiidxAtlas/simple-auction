from decimal import Decimal

import pytest
from PySide6.QtWidgets import QApplication, QMessageBox

from simple_auction.services.config import Config
from simple_auction.services.shipping_pricing import quote, validate_rules
from simple_auction.ui.settings import SECTION_SHIPPING, SettingsDialog


def rule(low="0", high="10", percent="25"):
    return {"minimum": low, "maximum": high, "percent": percent}


def test_prices_boundaries_and_rounding():
    rules = [rule(), rule("10", "20", "50")]
    assert quote("8", rules) == (Decimal("10.00"), Decimal(25))
    assert quote("10", rules) == (Decimal("15.00"), Decimal(50))
    assert quote("20", rules) == (Decimal("20.00"), None)
    assert quote("0.02", rules)[0] == Decimal("0.03")
    assert quote("12", [rule("10", "20", "0")])[0] == Decimal("12.00")
    assert quote("12", [rule("10", "20", "150")])[0] == Decimal("30.00")


@pytest.mark.parametrize(
    "rows",
    [
        [rule("10", "10")],
        [rule("20", "10")],
        [rule(), rule("9", "20")],
        [rule(percent="nan")],
        [rule(percent="-1")],
        [rule(high="Infinity")],
        [rule(low="bad")],
        [rule(low="0.001")],
        {},
        [None],
    ],
)
def test_invalid_rules(rows):
    with pytest.raises((ValueError, TypeError)):
        validate_rules(rows)


def test_config_round_trip_and_old_default(tmp_path):
    path = tmp_path / "config.json"
    config = Config(base_dir=tmp_path, shipping_markup_rules=[rule()])
    config.save(path)
    assert Config.load(path).shipping_markup_rules == [rule()]
    assert Config._from_bytes(b"{}")[0].shipping_markup_rules == []
    config.shipping_markup_rules = [rule(percent="nan")]
    original = path.read_bytes()
    with pytest.raises(ValueError):
        config.save(path)
    assert path.read_bytes() == original


def test_settings_edit_calculate_validate_and_cancel(tmp_path, monkeypatch):
    app = QApplication.instance() or QApplication([])
    config = Config(base_dir=tmp_path, shipping_markup_rules=[rule()])
    dialog = SettingsDialog(config, [])
    dialog.show_section(SECTION_SHIPPING)
    panel = dialog.shipping_pricing
    panel.cost.setText("8")
    assert "$10.00" in panel.result.text()
    panel.editor.inputs["percent"].setText("50")
    assert "$12.00" in panel.result.text()
    assert dialog.shipping_markup_rules() == [rule(percent="50")]
    panel.editor.add_button.click()
    errors = []
    monkeypatch.setattr(QMessageBox, "warning", lambda *args: errors.append(args[-1]))
    dialog.accept()
    assert errors
    assert dialog.result() == 0
    panel.editor.remove_button.click()
    assert dialog.shipping_markup_rules() == [rule(percent="50")]
    dialog.reject()
    assert config.shipping_markup_rules == [rule()]
    dialog.close()
    app.processEvents()
