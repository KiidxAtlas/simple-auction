"""Choke size and choke type: shown for a shotgun Type, each flagged while blank,
kept when hidden, persisted in the lot details file and shared records, and
reachable from review. The two fields are independent of each other."""

import pytest
from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from simple_auction.models import Lot
from simple_auction.services import dossier, importer, lot_details, network
from simple_auction.services.title_layout import is_shotgun_type
from simple_auction.ui.components.lot_form import LotForm

CHOKE_FIELDS = ("choke_size", "choke_type")
ISSUE_LABELS = {"choke_size": "Missing choke size", "choke_type": "Missing choke type"}


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


def _approved_packet() -> dict:
    return dossier.empty() | {"review_approved": True, "status": "Documented"}


def _form_with(lot: Lot) -> LotForm:
    form = LotForm()
    form.load(lot, 1000)
    return form


def _box(form: LotForm, field: str):
    return form.choke_box if field == "choke_size" else form.choke_type_box


def _hint(form: LotForm, field: str):
    return form.choke_hint if field == "choke_size" else form.choke_type_hint


def _edit(form: LotForm, field: str):
    return form.choke_size if field == "choke_size" else form.choke_type


@pytest.mark.parametrize(
    ("gun_type", "expected"),
    [
        ("Shotgun", True),
        ("shotgun", True),
        ("  SHOTGUN ", True),
        ("Pump Shotgun", True),
        ("Rifle", False),
        ("Handgun", False),
        ("", False),
    ],
)
def test_choke_fields_follow_the_shotgun_type(app, gun_type, expected):
    form = _form_with(Lot(1, gun_type=gun_type))
    try:
        for field in CHOKE_FIELDS:
            assert _box(form, field).isHidden() is not expected
            assert _hint(form, field).isHidden() is not expected  # blank: flagged
    finally:
        form.deleteLater()


def test_gauge_in_caliber_alone_does_not_reveal_the_choke_fields(app):
    form = _form_with(Lot(1, caliber="12 GA", gun_type=""))
    try:
        assert form.choke_box.isHidden()
        assert form.choke_type_box.isHidden()
    finally:
        form.deleteLater()


@pytest.mark.parametrize("field", CHOKE_FIELDS)
def test_blank_or_whitespace_choke_is_flagged_inline_until_filled(app, field):
    form = _form_with(Lot(1, gun_type="Shotgun"))
    try:
        hint = _hint(form, field)
        assert not hint.isHidden()
        assert "choke" in hint.text().lower()
        _edit(form, field).setText("   ")
        assert not hint.isHidden()
        _edit(form, field).setText("Full")
        assert hint.isHidden()
        assert getattr(form.collect(), field) == "Full"
    finally:
        form.deleteLater()


@pytest.mark.parametrize(
    ("size", "kind", "missing"),
    [
        ("", "", {"choke_size", "choke_type"}),
        ("Full", "", {"choke_type"}),
        ("", "Fixed", {"choke_size"}),
        ("Full", "Fixed", set()),
        ("  ", "\t", {"choke_size", "choke_type"}),
    ],
)
def test_each_choke_field_is_flagged_independently(app, size, kind, missing):
    form = _form_with(Lot(1, gun_type="Shotgun"))
    try:
        form.choke_size.setText(size)
        form.choke_type.setText(kind)
        for field in CHOKE_FIELDS:
            assert _hint(form, field).isHidden() is (field not in missing)
    finally:
        form.deleteLater()


def test_switching_type_hides_but_keeps_both_choke_values(app):
    form = _form_with(
        Lot(1, gun_type="Shotgun", choke_size="Modified", choke_type="Fixed")
    )
    try:
        form.gun_type.setCurrentText("Rifle")
        for field in CHOKE_FIELDS:
            assert _box(form, field).isHidden()
            assert _hint(form, field).isHidden()
        assert form.collect().choke_size == "Modified"
        assert form.collect().choke_type == "Fixed"
        form.gun_type.setCurrentText("Shotgun")
        for field in CHOKE_FIELDS:
            assert not _box(form, field).isHidden()
        assert form.choke_size.text() == "Modified"
        assert form.choke_type.text() == "Fixed"
    finally:
        form.deleteLater()


def test_loading_another_lot_resets_both_choke_values(app):
    form = _form_with(Lot(1, gun_type="Shotgun", choke_size="Full", choke_type="Fixed"))
    try:
        form.load(Lot(2, gun_type="Shotgun", choke_size="Cylinder"), 1000)
        assert form.choke_size.text() == "Cylinder"
        assert form.choke_type.text() == ""
        assert not form.choke_type_hint.isHidden()
        form.load(Lot(3, gun_type="Rifle", choke_type="Stale"), 1000)
        assert form.choke_size.text() == ""
        assert form.choke_type.text() == "Stale"
        assert form.choke_type_box.isHidden()
    finally:
        form.deleteLater()


def test_hidden_fields_leave_the_grid_without_a_hole(app):
    form = _form_with(Lot(1, gun_type="Rifle"))
    try:
        grid = form.id_grid.grid
        assert grid.indexOf(form.choke_row) == -1
        form.gun_type.setCurrentText("Shotgun")
        assert grid.indexOf(form.choke_row) != -1
        form.gun_type.setCurrentText("Handgun")
        assert grid.indexOf(form.choke_row) == -1
    finally:
        form.deleteLater()


@pytest.mark.parametrize("width", [480, 720, 1280])
def test_choke_inputs_stay_on_the_same_row(app, width):
    form = _form_with(Lot(1, gun_type="Shotgun"))
    form.resize(width, 900)
    form.show()
    try:
        app.processEvents()
        size_top = form.choke_size.mapTo(form, form.choke_size.rect().topLeft())
        type_top = form.choke_type.mapTo(form, form.choke_type.rect().topLeft())
        assert size_top.y() == type_top.y()
        assert size_top.x() < type_top.x()
        barrel_top = form.barrel_length.mapTo(form, form.barrel_length.rect().topLeft())
        year_top = form.year.mapTo(form, form.year.rect().topLeft())
        assert barrel_top.y() == year_top.y()
        assert barrel_top.x() < year_top.x()
        assert year_top.y() < size_top.y()
        assert form.choke_size.isVisible() and form.choke_type.isVisible()
        assert form.scroll.horizontalScrollBar().maximum() == 0
    finally:
        form.close()
        form.deleteLater()


@pytest.mark.parametrize("field", CHOKE_FIELDS)
def test_choke_change_invalidates_approval_like_other_identification(app, field):
    form = _form_with(
        Lot(1, gun_type="Shotgun", make="Remington", dossier=_approved_packet())
    )
    try:
        _edit(form, field).setText("Full")
        packet = form.current_lot().dossier
        assert packet["review_approved"] is False
        assert packet["status"] == "Unverified"
    finally:
        form.deleteLater()


@pytest.mark.parametrize("field", CHOKE_FIELDS)
def test_focus_issue_routes_to_each_choke_field(app, field):
    form = _form_with(Lot(1, gun_type="Shotgun"))
    form.show()
    try:
        form.focus_issue(field)
        assert form.focusWidget() is _edit(form, field)
    finally:
        form.close()
        form.deleteLater()


def test_copy_details_carries_both_chokes_of_the_source(app):
    form = _form_with(Lot(1, gun_type="Rifle"))
    try:
        form.copy_details(
            Lot(
                2,
                gun_type="Shotgun",
                choke_size="Improved Cylinder",
                choke_type="Fixed",
            )
        )
        assert form.gun_type.currentText() == "Shotgun"
        assert form.choke_size.text() == "Improved Cylinder"
        assert form.choke_type.text() == "Fixed"
    finally:
        form.deleteLater()


@pytest.mark.parametrize(
    ("gun_type", "size", "kind", "missing"),
    [
        ("Shotgun", "", "", {"choke_size", "choke_type"}),
        ("Shotgun", "   ", "   ", {"choke_size", "choke_type"}),
        ("Pump Shotgun", "", "Fixed", {"choke_size"}),
        ("Shotgun", "Full", "", {"choke_type"}),
        ("Shotgun", "Full", "Fixed", set()),
        ("Rifle", "", "", set()),
        ("", "", "", set()),
    ],
)
def test_review_reports_missing_choke_fields_for_shotguns_only(
    gun_type, size, kind, missing
):
    lot = Lot(1, gun_type=gun_type, choke_size=size, choke_type=kind)
    found = dossier.issues(lot)
    for field in CHOKE_FIELDS:
        assert ((ISSUE_LABELS[field], field) in found) is (field in missing)


def test_shotgun_type_helper_matches_typed_variants_only():
    assert is_shotgun_type("Pump Shotgun")
    assert not is_shotgun_type("Rifle")
    assert not is_shotgun_type("")


def test_chokes_persist_in_details_and_default_for_legacy_sidecars(tmp_path):
    path = lot_details.details_path(tmp_path, 1000)
    path.write_text('{"1": {"gun_type": "Shotgun"}}', encoding="utf-8")
    lots = [
        Lot(1),
        Lot(2, gun_type="Shotgun", choke_size=" Full ", choke_type=" Fixed "),
    ]
    lot_details.fill(path, lots)
    assert [(lot.choke_size, lot.choke_type) for lot in lots] == [("", ""), ("", "")]

    lot_details.save_many(
        path, [Lot(2, gun_type="Shotgun", choke_size="Full", choke_type="Fixed")]
    )
    filled = [Lot(2)]
    lot_details.fill(path, filled)
    assert (filled[0].choke_size, filled[0].choke_type) == ("Full", "Fixed")
    lot_details.save_many(path, [Lot(2)])
    saved = path.read_text(encoding="utf-8")
    assert "choke_size" not in saved
    assert "choke_type" not in saved


def test_shared_record_without_chokes_gets_defaults_and_keeps_values():
    record = network.lot_data(
        Lot(3, gun_type="Shotgun", choke_size="Modified", choke_type="Removable")
    )
    lot = network.validated_lot(record)
    assert (lot.choke_size, lot.choke_type) == ("Modified", "Removable")
    del record["choke_size"]
    del record["choke_type"]
    lot = network.validated_lot(record)
    assert (lot.choke_size, lot.choke_type) == ("", "")


@pytest.mark.parametrize("field", CHOKE_FIELDS)
def test_shared_record_rejects_a_non_text_choke(field):
    record = network.lot_data(Lot(3, gun_type="Shotgun"))
    record[field] = 12
    with pytest.raises(ValueError, match="Invalid lot text"):
        network.validated_lot(record)


def test_choke_type_edit_updates_listing_text_when_configured(app):
    form = _form_with(Lot(1, gun_type="Shotgun"))
    try:
        form.set_desc_fields(["choke_type"])
        form.choke_type.setText("Fixed")
        form.choke_type.editingFinished.emit()
        assert "Choke type: Fixed" in form.desc.toPlainText()
    finally:
        form.deleteLater()


def test_importer_maps_both_choke_headers_to_the_lot():
    sheet = importer.Sheet(
        headers=["Lot", "Type", "Choke size", "Choke type"],
        rows=[[1000, "Shotgun", "Full", "Fixed"], [1001, "Rifle", "", ""]],
    )
    mapping = importer.guess_mapping(sheet.headers)
    assert mapping["choke_size"] == 2
    assert mapping["choke_type"] == 3
    lots = importer.build_lots(sheet, mapping, 1000, renumber=False)
    assert [(lot.choke_size, lot.choke_type) for lot in lots] == [
        ("Full", "Fixed"),
        ("", ""),
    ]


def test_import_dialog_carries_both_choke_columns_and_can_skip_them(app, tmp_path):
    from simple_auction.ui.import_dialog import ImportDialog

    sheet = importer.Sheet(
        headers=["Lot", "Type", "Choke size", "Choke type"],
        rows=[[1000, "Shotgun", "Full", "Fixed"]],
    )
    dialog = ImportDialog(tmp_path / "old.xlsx", sheet, [], lambda n: set(), 1000, 1000)
    try:
        assert dialog.columns["choke_size"].currentIndex() == 3
        assert dialog.columns["choke_type"].currentIndex() == 4
        lot = dialog.lots()[0]
        assert (lot.choke_size, lot.choke_type) == ("Full", "Fixed")

        dialog.columns["choke_type"].setCurrentIndex(0)
        lot = dialog.lots()[0]
        assert (lot.choke_size, lot.choke_type) == ("Full", "")
    finally:
        dialog.deleteLater()


def test_choke_values_populate_default_description_as_you_type(app):
    form = _form_with(Lot(1, gun_type="Shotgun"))
    try:
        form.desc.setPlainText("Staff note: verify markings.")
        QTest.keyClicks(form.choke_size, "Modified")
        QTest.keyClicks(form.choke_type, "Fixed")
        text = form.desc.toPlainText()
        assert "Choke size: Modified" in text
        assert "Choke type: Fixed" in text
        assert "Staff note: verify markings." in text
        form.choke_size.selectAll()
        QTest.keyClicks(form.choke_size, "Full")
        text = form.desc.toPlainText()
        assert text.count("Choke size:") == 1
        assert "Choke size: Full" in text
        form.gun_type.setCurrentText("Rifle")
        form.gun_type.activated.emit(form.gun_type.currentIndex())
        assert "Choke size:" not in form.desc.toPlainText()
        assert "Choke type:" not in form.desc.toPlainText()
        assert "Staff note: verify markings." in form.desc.toPlainText()
        assert form.collect().choke_size == "Full"
    finally:
        form.deleteLater()


def test_existing_listing_settings_control_each_choke_description_field(app, tmp_path):
    from simple_auction.services.config import Config
    from simple_auction.ui.settings import SettingsDialog

    dialog = SettingsDialog(Config(base_dir=tmp_path), [], None)
    form = _form_with(Lot(1, gun_type="Shotgun"))
    try:
        assert set(CHOKE_FIELDS).issubset(dialog.desc_fields())
        dialog.desc_order.item("choke_size").setCheckState(Qt.CheckState.Unchecked)
        form.set_desc_fields(dialog.desc_fields())
        QTest.keyClicks(form.choke_size, "Full")
        QTest.keyClicks(form.choke_type, "Fixed")
        assert "Choke size:" not in form.desc.toPlainText()
        assert "Choke type: Fixed" in form.desc.toPlainText()
    finally:
        dialog.close()
        dialog.deleteLater()
        form.deleteLater()


def test_choke_autofill_preserves_manually_edited_description_line(app):
    form = _form_with(Lot(1, gun_type="Shotgun"))
    try:
        QTest.keyClicks(form.choke_size, "Full")
        form.desc.setPlainText(
            form.desc.toPlainText().replace(
                "Choke size: Full", "Choke size: Staff wording"
            )
        )
        form.choke_size.selectAll()
        QTest.keyClicks(form.choke_size, "Modified")
        assert "Choke size: Staff wording" in form.desc.toPlainText()
        assert "Choke size: Modified" not in form.desc.toPlainText()
    finally:
        form.deleteLater()
