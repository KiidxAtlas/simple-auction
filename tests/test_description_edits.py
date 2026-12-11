"""Manual descriptions own their text; name formatting does not restore deletions."""

import pytest
from PySide6.QtCore import QCoreApplication, QEvent, QSettings, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from simple_auction.services import catalogue
from simple_auction.services.config import Config
from simple_auction.services.listing import title_case_name
from simple_auction.ui import main_page, theme


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def window(app, tmp_path, monkeypatch):
    monkeypatch.setattr(main_page.source_update, "repo_root", lambda: None)
    monkeypatch.setattr(main_page, "is_frozen", lambda: False)
    page = main_page.MainPage(
        Config(base_dir=tmp_path / "catalogue", photos_dir=tmp_path / "photos")
    )
    page._ui_state = QSettings(str(tmp_path / "window.ini"), QSettings.Format.IniFormat)
    page.create_auction()
    page.form.set_desc_fields(["make", "model", "caliber"])
    yield page
    page._autosave.stop()
    page.form.mark_saved()
    page.close()
    page.deleteLater()
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    app.processEvents()


@pytest.mark.parametrize(
    "edited",
    [
        "",
        "Only my own description.",
        "Make: Rem\nModel: Wing\nCaliber: 12\n\nCondition: Good. Personally inspected.",
    ],
)
def test_deleted_and_partially_edited_description_text_stays_saved(window, edited):
    form = window.form
    auction, number = window.auction_no, window.lot_no
    form.make.setText("remington")
    form.model.setText("870 wingmaster")
    form.caliber.setText("12 GA")
    form.condition.setCurrentText("Good")
    form._apply_title_fields()
    assert "Make: Remington" in form.desc.toPlainText()
    form.desc.setPlainText(edited)
    # Changes to source fields must not restore text the user removed or edited.
    form.make.setText("sig sauer")
    form.model.setText("p320")
    form.caliber.setText(".45 ACP")
    form.condition.setCurrentText("Excellent")
    form.make.editingFinished.emit()
    form.model.editingFinished.emit()
    assert form.desc.toPlainText() == edited
    assert window.flush()
    form.owner.setText("J. Smith")
    window.create_lot(auction)
    window.open_lot(auction, number)
    assert form.desc.toPlainText() == edited
    form.model.setText("P365")
    form.model.editingFinished.emit()
    assert form.desc.toPlainText() == edited
    assert window.flush()
    saved = catalogue.load(window._path(auction), window._details(auction))[0]
    assert saved.desc == edited
    assert saved.make == "Sig Sauer"
    assert saved.model == "P365"


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("remington", "Remington"),
        ("sig sauer", "Sig Sauer"),
        ("870 wingmaster", "870 Wingmaster"),
        ("smith & wesson", "Smith & Wesson"),
        ("p320", "P320"),
        ("AR-15", "AR-15"),
        ("M&P", "M&P"),
        ("McMillan", "McMillan"),
        ("  sig sauer  ", "Sig Sauer"),
        ("", ""),
    ],
)
def test_name_capitalization_keeps_model_codes(value, expected):
    assert title_case_name(value) == expected


def test_names_capitalize_on_finish_and_autosave_before_focus_changes(window):
    form = window.form
    form.make.setText("sig sauer")
    form.model.setText("p320 xfive")
    form.serial.setText("abc-001x")
    # Autosave while still typing normalizes the saved names and generated title.
    assert window.flush()
    saved = catalogue.load(
        window._path(window.auction_no), window._details(window.auction_no)
    )[0]
    assert (saved.make, saved.model) == ("Sig Sauer", "P320 Xfive")
    assert "Sig Sauer P320 Xfive" in saved.title
    assert saved.serial == "abc-001x"
    form.make.editingFinished.emit()
    form.model.editingFinished.emit()
    assert form.make.text() == "Sig Sauer"
    assert form.model.text() == "P320 Xfive"
    assert form.title.text().count("Sig Sauer") == 1


@pytest.mark.parametrize("condition", ["Good", "Excellent"])
def test_explicit_condition_selection_restores_deleted_wording(window, condition):
    form = window.form
    from simple_auction.services.conditions import ConditionOption

    form.set_conditions(
        [ConditionOption(name, "Configured note.") for name in ("Good", "Excellent")]
    )
    form.make.setText("Remington")
    form.condition.setCurrentText("Good")
    form._apply_title_fields()
    form.title.setText("Remington My own title")
    form.desc.setPlainText("Only my own description.")
    form.title.editingFinished.emit()
    assert form.title.text() == "Remington My Own Title"
    assert form.desc.toPlainText() == "Only my own description."
    index = form.condition.findText(condition)
    form.condition.setCurrentIndex(index)
    form.condition.activated.emit(index)
    expected_title = f"{condition} Condition"
    expected_desc = f"Condition: {condition}."
    assert expected_title in form.title.text()
    assert expected_desc in form.desc.toPlainText()
    assert "My Own Title" in form.title.text()
    assert "Only my own description." in form.desc.toPlainText()
    form.condition.activated.emit(index)
    assert form.title.text().count(expected_title) == 1
    assert form.desc.toPlainText().count(expected_desc) == 1
    assert window.flush()
    auction, number = window.auction_no, window.lot_no
    form.owner.setText("J. Smith")
    window.create_lot(auction)
    window.open_lot(auction, number)
    assert expected_title in form.title.text()
    assert expected_desc in form.desc.toPlainText()


def test_typing_previews_listing_before_save_without_changing_input(window):
    form = window.form
    form.set_desc_fields(["make", "model", "serial"])
    for field, text, expected in (
        (form.make, "sig sauer", "Sig Sauer"),
        (form.model, "p320", "P320"),
        (form.serial, "abc-001x", "abc-001x"),
    ):
        QTest.keyClicks(field, text)
        assert field.text() == text
        assert field.cursorPosition() == len(text)
        assert expected in form.title.text()
        assert expected in form.desc.toPlainText()
    assert form.is_dirty()
    assert window._autosave.isActive()
    assert window.flush()
    saved = catalogue.load(
        window._path(window.auction_no), window._details(window.auction_no)
    )[0]
    assert saved.title == form.title.text()
    assert saved.desc == form.desc.toPlainText()


def test_live_preview_preserves_manual_description(window):
    form = window.form
    QTest.keyClicks(form.make, "colt")
    QTest.keyClicks(form.model, "anaconda")
    form.desc.setPlainText("My own notes.")
    form.title.setText(form.title.text() + " Custom wording")
    form.model.selectAll()
    QTest.keyClicks(form.model, "python")
    assert "Colt Python" in form.title.text()
    assert "Custom wording" in form.title.text()
    assert form.desc.toPlainText() == "My own notes."


def test_serial_text_follows_the_theme_instead_of_a_fixed_red(window):
    from PySide6.QtCore import QPoint
    from PySide6.QtGui import QColor, QPalette

    window.show()
    QApplication.processEvents()
    form = window.form
    title_y = form.title.mapTo(form, QPoint()).y()
    assert title_y < form.condition.mapTo(form, QPoint()).y()
    assert title_y < form.ca_legality.mapTo(form, QPoint()).y()
    app = QApplication.instance()
    try:
        for dark in (False, True):
            theme.apply(app, dark_mode=dark)
            QApplication.processEvents()
            text = form.serial.palette().color(QPalette.ColorRole.Text)
            assert text != QColor("#ff0000")
            assert text == QColor(theme.colors().text)
    finally:
        theme.apply(app, dark_mode=False)


def test_live_field_clearing_preserves_handwritten_text_through_reopen(window):
    form = window.form
    QTest.keyClicks(form.make, "colt")
    QTest.keyClicks(form.model, "python")
    form.title.setText(form.title.text() + " Hand inspected")
    form.desc.setPlainText(
        "Make: Colt (verified by owner)\nModel: Python\n\nKeep these inspection notes."
    )
    form.make.selectAll()
    QTest.keyClick(form.make, Qt.Key.Key_Backspace)
    assert "Hand inspected" in form.title.text()
    assert "Make: Colt (verified by owner)" in form.desc.toPlainText()
    assert "Keep these inspection notes." in form.desc.toPlainText()
    assert window.flush()
    auction, number = window.auction_no, window.lot_no
    form.owner.setText("J. Smith")
    window.create_lot(auction)
    window.open_lot(auction, number)
    assert "Hand Inspected" in form.title.text()
    assert "Make: Colt (verified by owner)" in form.desc.toPlainText()
    assert "Keep these inspection notes." in form.desc.toPlainText()


@pytest.mark.parametrize("font_size", ["medium", "large"])
def test_narrow_lot_header_wraps_instead_of_forcing_horizontal_scroll(
    window, font_size
):
    from simple_auction.ui import theme as ui_theme

    app = QApplication.instance()
    ui_theme.apply(app, dark_mode=False, font_size=font_size)
    try:
        window.resize(420, 760)
        window.show()
        QApplication.processEvents()
        form = window.form
        # The header must not require a width wider than the narrow window.
        assert form.save_state.isVisibleTo(form)
        assert form.minimumSizeHint().width() <= window.width()
    finally:
        ui_theme.apply(app, dark_mode=False)


def _choose_condition(window, name):
    form = window.form
    index = form.condition.findText(name)
    form.condition.setCurrentIndex(index)
    form.condition.activated.emit(index)
    assert window.flush()
    auction, number = window.auction_no, window.lot_no
    form.owner.setText("J. Smith")
    window.create_lot(auction)
    window.open_lot(auction, number)
    assert form.condition.currentText() == name


def test_switching_to_an_empty_note_condition_removes_only_the_generated_line(window):
    from simple_auction.services.conditions import ConditionOption

    form = window.form
    form.set_conditions(
        [ConditionOption("Good", "Working, light wear."), ConditionOption("As Is", "")]
    )
    form.make.setText("Remington")
    form.condition.setCurrentText("Good")
    form._apply_title_fields()
    manual = "Condition: Good. Personally inspected by owner."
    form.desc.setPlainText(form.desc.toPlainText() + "\n\n" + manual)
    assert window.flush()
    auction = window.auction_no

    for _ in range(3):
        _choose_condition(window, "As Is")
        desc = form.desc.toPlainText()
        assert "Working, light wear." not in desc
        assert "Condition: As Is" not in desc
        assert desc.count(manual) == 1
        assert form.title.text().count("Good Condition") == 0

    saved = catalogue.load(window._path(auction), window._details(auction))[0]
    assert saved.desc.count(manual) == 1
    assert "Working, light wear." not in saved.desc
    assert "Good Condition" not in saved.title


def test_switching_back_after_empty_note_does_not_merge_manual_condition_line(window):
    from simple_auction.services.conditions import ConditionOption

    form = window.form
    form.set_conditions(
        [ConditionOption("Good", "Working, light wear."), ConditionOption("As Is", "")]
    )
    form.make.setText("Remington")
    form.condition.setCurrentText("Good")
    form._apply_title_fields()
    manual = "Condition: Good. Personally inspected by owner."
    form.desc.setPlainText(form.desc.toPlainText() + "\n\n" + manual)
    assert window.flush()
    _choose_condition(window, "As Is")
    _choose_condition(window, "Good")
    assert form.desc.toPlainText().count(manual) == 1


def test_repeated_good_as_is_cycles_keep_manual_and_generated_text_once(window):
    from simple_auction.services.conditions import ConditionOption

    form = window.form
    good_note = "Working, light wear."
    form.set_conditions(
        [ConditionOption("Good", good_note), ConditionOption("As Is", "")]
    )
    form.make.setText("Remington")
    form.condition.setCurrentText("Good")
    form._apply_title_fields()
    manual = "Condition: Good. Personally inspected by owner."
    form.desc.setPlainText(form.desc.toPlainText() + "\n\n" + manual)
    assert window.flush()
    for name in ["As Is", "Good", "As Is", "Good", "As Is", "Good"]:
        _choose_condition(window, name)
        desc = form.desc.toPlainText()
        assert desc.count(manual) == 1
        assert desc.count(good_note) == (1 if name == "Good" else 0)
        assert "Make: Remington" in desc
        assert desc.count("Condition:") == (2 if name == "Good" else 1)

    saved = catalogue.load(
        window._path(window.auction_no), window._details(window.auction_no)
    )[0]
    assert saved.desc.count(manual) == 1
    assert saved.desc.count(good_note) == 1


@pytest.mark.parametrize(
    ("field", "typed", "expected"),
    [
        ("make", "smith & wesson", "Smith & Wesson"),
        ("owner", "john o'neil", "John O'neil"),
        ("caliber", "12 gauge magnum", "12 Gauge Magnum"),
        ("choke_size", "full", "Full"),
        ("choke_type", "improved cylinder", "Improved Cylinder"),
    ],
)
def test_lower_case_fields_capitalize_when_finished(window, field, typed, expected):
    widget = getattr(window.form, field)
    widget.setText(typed)
    widget.editingFinished.emit()
    assert widget.text() == expected


def test_autosave_capitalizes_names_and_title_without_focus_loss(window):
    form = window.form
    auction = window.auction_no
    form.make.setText("McMillan")
    form.model.setText("AR-15")
    form.caliber.setText(".45 ACP")
    form.owner.setText("lee's estate")
    form.serial.setText("ab12c")
    form.barrel_length.setText("18.5in")
    form.title.setText("nice old gun ab12c")
    paragraph = 'Barrel: 18" octagon.\n\nkeep this note as typed.'
    form.desc.setPlainText(paragraph)
    # No editingFinished here: autosave alone must normalize the saved values.
    assert window.flush()
    saved = catalogue.load(window._path(auction), window._details(auction))[0]
    assert (saved.make, saved.model, saved.caliber) == ("McMillan", "AR-15", ".45 ACP")
    assert saved.owner == "Lee's Estate"
    assert saved.serial == "ab12c"
    assert "Nice Old Gun ab12c" in saved.title
    assert saved.barrel_length == "18.5in"
    assert "keep this note as typed." in saved.desc
    assert 'Barrel: 18" octagon.' in saved.desc
    assert "Make: McMillan" in saved.desc
    # Visible widgets show the same values that were written.
    assert form.owner.text() == saved.owner
    assert form.title.text() == saved.title
    assert form.desc.toPlainText() == saved.desc
    assert not form.is_dirty()
    # A second save with no edits changes nothing.
    assert window.flush()
    assert catalogue.load(window._path(auction), window._details(auction))[0] == saved


@pytest.mark.parametrize(
    ("value", "expected"),
    [("sig sauer ", "Sig Sauer "), ("sig sauer", "Sig Sauer")],
)
def test_name_formatting_without_strip_keeps_trailing_space(value, expected):
    assert title_case_name(value, strip=False) == expected
    assert title_case_name(value) == expected.rstrip()


@pytest.mark.parametrize(
    ("field", "typed", "expected"),
    [
        ("make", "sig sauer", "Sig Sauer"),
        ("model", "p320", "P320"),
        ("owner", "lee's estate", "Lee's Estate"),
        ("title", "nice old gun", "Nice Old Gun"),
    ],
)
def test_trailing_space_typed_while_focused_survives_flush(
    window, field, typed, expected
):
    window.show()
    QApplication.processEvents()
    form = window.form
    widget = getattr(form, field)
    widget.setFocus()
    QApplication.processEvents()
    # Lowercase text plus a trailing space, then an autosave while still focused.
    QTest.keyClicks(widget, typed + " ")
    assert window.flush()
    assert widget.hasFocus()
    # The visible text keeps its trailing space and the word-initial casing.
    assert widget.text().endswith(" ")
    assert widget.text().strip() == expected
    # The next typed word must not join onto the previous one.
    QTest.keyClicks(widget, "extra")
    assert widget.text().strip() == expected + " extra"
    assert window.flush()
    saved = catalogue.load(
        window._path(window.auction_no), window._details(window.auction_no)
    )[0]
    if field != "title":
        assert getattr(saved, field) == f"{expected} Extra"
    assert saved.title == saved.title.strip()
    if field == "title":
        assert saved.title == expected + " Extra"
    assert window.flush()
    again = catalogue.load(
        window._path(window.auction_no), window._details(window.auction_no)
    )[0]
    assert again == saved
