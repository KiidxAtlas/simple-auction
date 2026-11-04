"""The sidebar flags only missing basic fields and open AI findings."""

import copy

import pytest
from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QMenu

from simple_auction import models
from simple_auction.ui import strings
from simple_auction.ui.components import lot_sidebar
from simple_auction.ui.components.lot_sidebar import LotSidebar, missing_fields

LOT_ROLE = Qt.ItemDataRole.UserRole + 1
ACCESSIBLE_ROLE = Qt.ItemDataRole.AccessibleTextRole


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


def _complete(number: int, **fields) -> models.Lot:
    """Title and condition set; no make, model, photos or dossier."""
    return models.Lot(number, title="Colt", condition="Good", **fields)


def _visible_lots(sidebar: LotSidebar) -> list[int]:
    return [
        parent.child(j).data(0, LOT_ROLE)
        for parent in sidebar._auction_items()
        if not parent.isHidden()
        for j in range(parent.childCount())
        if not parent.child(j).isHidden()
    ]


@pytest.mark.parametrize(
    ("lot", "missing"),
    [
        (models.Lot(1), ["Title", "Condition"]),
        (models.Lot(1, title="Colt"), ["Condition"]),
        (models.Lot(1, condition="Good"), ["Title"]),
        (_complete(1), []),
    ],
)
def test_missing_fields_are_only_title_and_condition(app, lot, missing):
    assert missing_fields(lot) == missing


def test_complete_lot_without_dossier_is_not_flagged(app):
    sidebar = LotSidebar()
    lot = _complete(1000)
    sidebar.populate({1000: [lot]})
    item = sidebar._lot_item(1000, 1000)
    assert sidebar.attention.text() == "Needs attention (0)"
    spoken = item.data(0, ACCESSIBLE_ROLE)
    assert spoken == "Lot 1000: Colt"
    assert "approval" not in spoken.casefold()
    assert "ready" not in spoken.casefold()
    sidebar.deleteLater()


def test_missing_title_and_condition_are_flagged_and_filterable(app):
    sidebar = LotSidebar()
    sidebar.populate(
        {1000: [models.Lot(1000), _complete(1001), models.Lot(1002, title="Colt")]}
    )
    assert sidebar.attention.text() == "Needs attention (2)"
    assert "Still needs: Title, Condition" in sidebar._lot_item(1000, 1000).data(
        0, ACCESSIBLE_ROLE
    )
    assert "Still needs: Condition" in sidebar._lot_item(1000, 1002).data(
        0, ACCESSIBLE_ROLE
    )
    sidebar.attention.setChecked(True)
    assert _visible_lots(sidebar) == [1000, 1002]
    sidebar.deleteLater()


def test_ai_findings_flag_a_complete_lot_and_are_counted(app):
    sidebar = LotSidebar()
    sidebar.populate({1000: [_complete(1000)]})
    sidebar.set_findings(1000, {1000: ["Caliber: 9mn isn't a caliber"]})
    item = sidebar._lot_item(1000, 1000)
    assert sidebar.attention.text() == "Needs attention (1)"
    assert item.data(0, Qt.ItemDataRole.UserRole + 5) == [
        "Caliber: 9mn isn't a caliber"
    ]
    assert strings.AI_FINDINGS_TIP.format(n=1) in item.data(0, ACCESSIBLE_ROLE)
    sidebar.attention.setChecked(True)
    assert _visible_lots(sidebar) == [1000]
    sidebar.deleteLater()


def test_malformed_dossier_does_not_affect_sidebar(app):
    damaged = {"status": 7, "photos": "not a list", "required_shots": None}
    lot = _complete(1000, dossier=damaged)
    before = copy.deepcopy(lot.dossier)
    sidebar = LotSidebar()
    sidebar.populate({1000: [lot, models.Lot(1001)]})
    assert sidebar.attention.text() == "Needs attention (1)"
    assert lot.dossier == before == damaged
    sidebar.deleteLater()


def test_updating_a_lot_clears_its_attention_flag(app):
    sidebar = LotSidebar()
    sidebar.populate({1000: [models.Lot(1000)], 2000: [_complete(2000)]})
    assert sidebar.attention.text() == "Needs attention (1)"
    sidebar.update_lot(1000, _complete(1000))
    assert sidebar.attention.text() == "Needs attention (0)"
    assert sidebar._lot_item(1000, 1000).data(0, ACCESSIBLE_ROLE) == "Lot 1000: Colt"
    sidebar.deleteLater()


@pytest.mark.parametrize(
    ("key", "modifiers"),
    [
        (Qt.Key.Key_Menu, Qt.KeyboardModifier.NoModifier),
        (Qt.Key.Key_F10, Qt.KeyboardModifier.ShiftModifier),
    ],
)
def test_keyboard_context_key_offers_new_lot_for_current_auction(
    app, monkeypatch, key, modifiers
):
    offered = []

    class ChoosingMenu(QMenu):
        def exec(self, *_args):
            new_lot = [a for a in self.actions() if a.text() == strings.NEW_LOT]
            offered.append(len(new_lot))
            for action in new_lot:
                action.trigger()

    monkeypatch.setattr(lot_sidebar, "QMenu", ChoosingMenu)
    sidebar = LotSidebar()
    sidebar.populate({1000: [models.Lot(1000)], 2000: [models.Lot(2000)]})
    requested = []
    sidebar.new_lot.connect(requested.append)
    try:
        sidebar.tree.setFocus()
        sidebar.tree.setCurrentItem(sidebar._auction_items()[1])
        QTest.keyClick(sidebar.tree, key, modifiers)
        assert offered == [1]
        assert requested == [2000]
    finally:
        sidebar.deleteLater()
