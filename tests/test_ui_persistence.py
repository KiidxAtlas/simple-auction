import threading
import time

import pytest
from PIL import Image, UnidentifiedImageError
from PySide6.QtCore import QTimer
from PySide6.QtTest import QTest
from PySide6.QtWidgets import (
    QApplication,
    QFileDialog,
    QLineEdit,
    QMessageBox,
    QVBoxLayout,
    QWidget,
)

from simple_auction.models import Lot
from simple_auction.services import catalogue, excel, storage
from simple_auction.services.config import Config
from simple_auction.ui import main_page, strings
from simple_auction.ui.background import run_io


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def window(app, tmp_path, monkeypatch):
    monkeypatch.setattr(main_page.source_update, "repo_root", lambda: None)
    monkeypatch.setattr(main_page, "is_frozen", lambda: False)
    config = Config(base_dir=tmp_path / "catalogue", photos_dir=tmp_path / "photos")
    page = main_page.MainPage(config)
    yield page
    page._autosave.stop()
    page.form.mark_saved()
    page.close()
    page.deleteLater()
    app.processEvents()


def test_text_only_save_preserves_photos_that_were_unavailable_on_lot_open(
    window, tmp_path
):
    window.create_auction()
    auction, number = window.auction_no, window.lot_no
    folder = window._images_dir(auction)
    folder.mkdir(parents=True, exist_ok=True)
    photo = folder / f"{number}.jpg"
    Image.new("RGB", (100, 100), "blue").save(photo)
    original = photo.read_bytes()
    unplugged = tmp_path / "unplugged"
    folder.rename(unplugged)
    window._clear()
    window.open_lot(auction, number)
    assert window.form.collect().photos == []

    unplugged.rename(folder)
    window.form.title.setText("Edited title")
    assert window.flush()
    assert photo.read_bytes() == original
    assert window.form.collect().photos == [photo]


@pytest.mark.parametrize("other_auction", [False, True])
def test_export_does_not_overwrite_a_managed_workbook(
    window, monkeypatch, other_auction
):
    window.create_auction()
    source = window.auction_no
    window.form.serial.setText("keep me")
    assert window.flush()
    if other_auction:
        window.form.owner.setText("J. Smith")
        window.create_auction()
    destination = window._path(window.auction_no)
    original = destination.read_bytes()
    errors = []
    monkeypatch.setattr(
        QFileDialog, "getSaveFileName", lambda *_: (str(destination), "")
    )
    monkeypatch.setattr(QMessageBox, "critical", lambda *args: errors.append(args))

    window.export_auction(source)

    assert len(errors) == 1
    assert destination.read_bytes() == original


def test_locked_export_reports_failure_without_overwriting(
    window, tmp_path, monkeypatch
):
    window.create_auction()
    destination = tmp_path / "export.xlsx"
    destination.write_bytes(b"previous export")

    def locked(*_args, **_kwargs):
        raise PermissionError("destination is locked")

    errors = []
    monkeypatch.setattr(storage, "atomic_write", locked)
    monkeypatch.setattr(
        QFileDialog, "getSaveFileName", lambda *_: (str(destination), "")
    )
    monkeypatch.setattr(QMessageBox, "critical", lambda *args: errors.append(args))

    window.export_auction(window.auction_no)

    assert len(errors) == 1
    assert destination.read_bytes() == b"previous export"


def test_bad_journal_reports_one_auction_without_hiding_healthy_lots(
    window, monkeypatch
):
    window.create_auction()
    healthy, number = window.auction_no, window.lot_no
    bad = window._path(healthy + 1000)
    excel.create_auction(bad)
    journal = storage.journal_path(bad)
    journal.mkdir()
    manifest = journal / "manifest.json"
    manifest.write_text("{")
    warnings = []
    monkeypatch.setattr(QMessageBox, "warning", lambda *args: warnings.append(args))

    window.refresh()

    assert [lot.lot_number for lot in window._catalogue_lots[healthy]] == [number]
    assert len(warnings) == 1
    assert str(healthy + 1000) in warnings[0][2]
    assert manifest.read_text() == "{"


def test_worker_keeps_gui_events_alive_and_blocks_edits(app):
    parent = QWidget()
    edit = QLineEdit(parent)
    QVBoxLayout(parent).addWidget(edit)
    parent.show()
    parent.activateWindow()
    edit.setFocus()
    app.processEvents()
    gui_thread = threading.get_ident()
    ticks = []
    timer = QTimer()
    timer.setInterval(5)

    def tick():
        QTest.keyClicks(edit, "x")
        ticks.append((parent.isEnabled(), edit.hasFocus()))

    timer.timeout.connect(tick)
    timer.start()
    finished = []
    edit.editingFinished.connect(lambda: finished.append(True))

    def operation():
        time.sleep(0.08)
        return threading.get_ident()

    try:
        worker_thread = run_io(parent, "Saving…", operation)
        assert worker_thread != gui_thread
        assert len(ticks) >= 2
        # Typing is blocked, but the window isn't greyed out and the field
        # being typed in keeps focus (so it doesn't "finish" editing).
        assert edit.text() == ""
        assert all(enabled and focused for enabled, focused in ticks)
        assert not finished
        timer.stop()
        QTest.keyClicks(edit, "y")
        assert edit.text() == "y"
    finally:
        timer.stop()
        parent.close()
        parent.deleteLater()
        app.processEvents()


def test_worker_propagates_error_and_restores_ui(app):
    parent = QWidget()

    def fail():
        raise OSError("disk full")

    with pytest.raises(OSError, match="disk full"):
        run_io(parent, "Saving…", fail)
    assert parent.isEnabled()
    parent.deleteLater()
    app.processEvents()


@pytest.mark.parametrize(
    "suffix",
    [
        " Includes case and two magazines.",
        "\nIncludes case.",
        "\n\nIncludes case.\nProvenance added by staff.",
    ],
)
def test_description_after_condition_survives_edit_save_and_reopen(window, suffix):
    window.create_auction()
    auction, number = window.auction_no, window.lot_no
    form = window.form
    from simple_auction.services.conditions import ConditionOption

    form.set_conditions([ConditionOption("Good", "Configured note.")])
    form.title.setText("First lot")
    form.condition.setCurrentText("Good")
    form._apply_condition()
    expected = form.desc.toPlainText() + suffix
    form.desc.setPlainText(expected)
    form.title.editingFinished.emit()
    assert form.desc.toPlainText() == expected
    assert window.flush()
    form.owner.setText("J. Smith")
    window.create_lot(auction)
    window.open_lot(auction, number)
    assert form.desc.toPlainText() == expected
    assert (
        catalogue.load(window._path(auction), window._details(auction))[0].desc
        == expected
    )


def test_custom_condition_rewording_preserves_inline_and_following_user_notes(window):
    from simple_auction.services.conditions import ConditionOption

    window.create_auction()
    form = window.form
    form.set_conditions([ConditionOption("Custom", "Original condition sentence.")])
    form.condition.setCurrentText("Custom")
    form._apply_condition()
    form.desc.setPlainText(
        form.desc.toPlainText() + " Includes case.\n\nKeep my notes."
    )
    form.set_conditions([ConditionOption("Custom", "Updated condition sentence.")])
    assert (
        form.desc.toPlainText()
        == "Condition: Custom. Updated condition sentence. Includes case.\n\nKeep my notes."
    )
    form.condition.setCurrentIndex(-1)
    form._apply_condition()
    assert form.desc.toPlainText() == "Includes case.\n\nKeep my notes."


def test_manually_edited_condition_sentence_is_not_rebuilt_on_reopen(window):
    window.create_auction()
    auction, number = window.auction_no, window.lot_no
    form = window.form
    form.condition.setCurrentText("Good")
    form._apply_condition()
    expected = (
        "Condition: Good. Personally inspected, with additional details at the end."
    )
    form.desc.setPlainText(expected)
    form.title.editingFinished.emit()
    assert form.desc.toPlainText() == expected
    assert window.flush()
    form.owner.setText("J. Smith")
    window.create_lot(auction)
    window.open_lot(auction, number)
    assert form.desc.toPlainText() == expected


def test_create_edit_flush_navigate_and_delete_work_end_to_end(window, monkeypatch):
    window.create_auction()
    auction_no, lot_no = window.auction_no, window.lot_no
    assert auction_no is not None and lot_no is not None
    window.form.title.setText("First lot")
    assert window.form.is_dirty()
    assert window.flush()
    assert not window.form.is_dirty()
    assert excel.load_auction(window._path(auction_no))[0].title == "First Lot"
    window.form.owner.setText("J. Smith")
    window.create_lot(auction_no)
    assert window.lot_no != lot_no
    window.open_lot(auction_no, lot_no)
    assert window.form.title.text() == "First Lot"
    monkeypatch.setattr(window, "_confirm_delete", lambda what: True)
    window.delete_items([(auction_no, lot_no)])
    assert window.auction_no is None
    assert lot_no not in {
        lot.lot_number for lot in excel.load_auction(window._path(auction_no))
    }


def test_failed_save_preserves_dirty_form_and_reports_actual_error(window, monkeypatch):
    window.create_auction()
    window.form.title.setText("Unsaved changes")
    before = window._path(window.auction_no).read_bytes()

    def fail(*args, **kwargs):
        raise UnidentifiedImageError("bad-photo.jpg is not an image")

    monkeypatch.setattr(catalogue, "save", fail)
    messages = []
    monkeypatch.setattr(QMessageBox, "warning", lambda *args: messages.append(args[1:]))
    assert not window._leave_lot()
    assert window.form.is_dirty()
    assert window.form.title.text() == "Unsaved Changes"
    assert window._path(window.auction_no).read_bytes() == before
    assert not window._io_busy and window.isEnabled()
    assert messages[-1][0] == strings.ERROR_TITLE
    assert "bad-photo.jpg" in messages[-1][1]
    assert "Excel" not in messages[-1][1]


def test_save_while_typing_in_a_field_does_not_duplicate_title_text(window):
    window.show()
    window.create_auction()
    auction_no, lot_no = window.auction_no, window.lot_no
    form = window.form
    form.make.setText("Colt")
    form.title.setText("Nice gun")
    form._apply_title_fields()
    assert window.flush()
    assert form.title.text() == "Colt Nice Gun"
    window.activateWindow()
    form.model.setFocus()
    QApplication.processEvents()
    QTest.keyClicks(form.model, "Python")
    assert window.flush()  # autosave while Model still has focus
    saved = excel.load_auction(window._path(auction_no))[0]
    assert saved.title == "Colt Python Nice Gun"
    window._autosave.stop()
    form.owner.setText("J. Smith")
    window.create_lot(auction_no)
    window._autosave.stop()
    window.open_lot(auction_no, lot_no)
    assert form.title.text() == "Colt Python Nice Gun"


def test_edits_made_while_saving_stay_unsaved(window, monkeypatch):
    window.create_auction()
    window.form.title.setText("First")
    save = catalogue.save

    def slow_save(*args, **kwargs):
        time.sleep(0.15)
        return save(*args, **kwargs)

    monkeypatch.setattr(catalogue, "save", slow_save)
    # e.g. a serial lookup result arriving while the save runs
    QTimer.singleShot(20, lambda: window.form.title.setText("Second"))
    assert window.flush()
    assert excel.load_auction(window._path(window.auction_no))[0].title == "First"
    assert window.form.title.text() == "Second"
    assert window.form.is_dirty()
    assert window._autosave.isActive()


def test_photo_arriving_during_save_is_not_replaced_by_saved_paths(
    window, tmp_path, monkeypatch
):
    window.create_auction()
    first, incoming = tmp_path / "first.png", tmp_path / "incoming.png"
    Image.new("RGB", (100, 100), "red").save(first)
    Image.new("RGB", (100, 100), "blue").save(incoming)
    window.form.set_photos([first])
    window.form._mark_dirty()
    save = catalogue.save

    def slow_save(*args, **kwargs):
        time.sleep(0.15)
        return save(*args, **kwargs)

    monkeypatch.setattr(catalogue, "save", slow_save)

    def incoming_photo():
        window.form.set_photos([first, incoming])
        window.form._mark_dirty()

    QTimer.singleShot(20, incoming_photo)
    assert window.flush()
    assert window.form.collect().photos == [first, incoming]
    assert window.form.is_dirty()
    assert window.flush()
    assert len(window.form.collect().photos) == 2


def test_workbook_write_failure_uses_workbook_warning_and_retries(window, monkeypatch):
    window.create_auction()
    window.form.title.setText("Unsaved")

    def fail(*args, **kwargs):
        raise excel.ExcelLockedError(window._path(window.auction_no))

    monkeypatch.setattr(catalogue, "save", fail)
    messages = []
    monkeypatch.setattr(QMessageBox, "warning", lambda *args: messages.append(args[1:]))
    assert not window._leave_lot()
    assert window._autosave.isActive()
    assert window.form.is_dirty()
    assert messages[-1][0] == strings.EXCEL_LOCKED_TITLE


def test_photo_paths_are_not_changed_after_failed_commit_and_retry_succeeds(
    window, tmp_path, monkeypatch
):
    window.create_auction()
    lot = window.form.collect()
    images = window._images_dir(window.auction_no)
    images.mkdir(parents=True)
    first, second = images / f"{lot.lot_number}.jpg", images / f"{lot.lot_number}-1.jpg"
    Image.new("RGB", (100, 100), "red").save(first)
    Image.new("RGB", (100, 100), "blue").save(second)
    lot.photos = [first, second]
    window._show(window.auction_no, lot)
    window.form.set_photos([second])
    window.form.title.setText("Changed")
    original = {p: p.read_bytes() for p in (first, second)}
    path = window._path(window.auction_no)
    real_write = storage.atomic_write

    def fail(path_, data):
        if path_ == path:
            raise PermissionError(13, "denied", str(path))
        real_write(path_, data)

    monkeypatch.setattr(storage, "atomic_write", fail)
    assert not window.flush()
    assert window.form.collect().photos == [second]
    assert {p: p.read_bytes() for p in (first, second)} == original
    monkeypatch.setattr(storage, "atomic_write", real_write)
    # Keep recycle-bin operations isolated from the user's real Trash.
    monkeypatch.setattr(window, "_trash", lambda path: True)
    assert window.flush()
    assert window.form.collect().photos == [first]
    assert first.read_bytes() == original[second]
    assert not second.exists()


def test_refresh_reuses_unchanged_auctions_and_reads_off_gui_thread(
    window, monkeypatch
):
    window.create_auction()
    real = excel.load_auction
    reads = []
    gui_thread = threading.get_ident()

    def record(path):
        reads.append(threading.get_ident())
        return real(path)

    monkeypatch.setattr(excel, "load_auction", record)
    window.refresh()
    assert reads == []
    excel.save_lot(
        window._path(window.auction_no), Lot(lot_number=window.lot_no, title="External")
    )
    window.refresh()
    assert len(reads) == 1 and reads[0] != gui_thread


def test_settings_recovery_cancel_leaves_damaged_file_alone(app, tmp_path, monkeypatch):
    from simple_auction.__main__ import _load_config

    path = tmp_path / "config.json"
    path.write_bytes(b"damaged")

    def cancel(box):
        box.button(QMessageBox.StandardButton.Cancel).click()
        return 0

    monkeypatch.setattr(QMessageBox, "exec", cancel)
    assert _load_config(path) is None
    assert path.read_bytes() == b"damaged"
    assert list(tmp_path.iterdir()) == [path]


def test_settings_recovery_dialog_restores_backup(app, tmp_path, monkeypatch):
    from simple_auction.__main__ import _load_config

    path = tmp_path / "config.json"
    original = Config(base_dir=tmp_path / "catalogue", photos_dir=tmp_path / "pictures")
    original.save(path)
    original.save(path)
    path.write_bytes(b"damaged")

    def restore(box):
        next(
            button
            for button in box.buttons()
            if button.text() == strings.CONFIG_RESTORE
        ).click()
        return 0

    monkeypatch.setattr(QMessageBox, "exec", restore)
    recovered = _load_config(path)
    assert recovered.base_dir == original.base_dir
    assert recovered.photos_dir == original.photos_dir
    assert next(tmp_path.glob("config.json.invalid-*")).read_bytes() == b"damaged"


def test_condition_yaml_replacement_reloads_percentage_choices(window):
    from PySide6.QtTest import QTest

    page = window
    path = page.config.conditions_path
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("Good: 80% original finish\n")
    page._reload_conditions()
    assert page.form.condition.findText("Good") >= 0

    path.unlink()
    QTest.qWait(600)
    assert not path.exists()  # don't recreate an editor's temporarily absent file
    assert page.form.condition.findText("Good") >= 0

    path.write_text("Custom: % finish remaining\nFair: Some wear.\n")
    QTest.qWait(800)
    assert [option.name for option in page.config.conditions] == ["Custom", "Fair"]
    assert page.config.conditions[0].note == "% finish remaining"
    assert page.form.condition.findText("Custom") >= 0
    assert page.form.condition.findText("Fair") >= 0
    assert page.form.condition.findText("Good") == -1


def test_opening_a_saved_lot_repairs_generated_duplicates_and_persists_them(window):
    window.create_auction()
    auction_no, lot_no = window.auction_no, window.lot_no
    assert window.flush()
    lot = Lot(
        lot_no,
        title="Echo echo SN: A1 SN: A1 LEGAL FOR CA LEGAL FOR CA",
        serial="A1",
        ca_legality="Legal for CA",
        title_fields=list(window.config.title_fields),
        owner="J. Smith",
    )
    catalogue.save(
        window._path(auction_no),
        window._details(auction_no),
        window._images_dir(auction_no),
        lot,
    )
    window.form.owner.setText(lot.owner)
    window.form.mark_saved()
    window.create_lot(auction_no)
    window.open_lot(auction_no, lot_no)
    assert window.form.title.text() == "Echo echo SN: A1 LEGAL FOR CA"
    assert window.form.is_dirty()
    assert window.flush()
    saved = catalogue.load(window._path(auction_no), window._details(auction_no))[0]
    assert saved.title == "Echo Echo SN: A1 LEGAL FOR CA"
    assert (saved.serial, saved.ca_legality) == ("A1", "Legal for CA")
    window.create_lot(auction_no)
    window.open_lot(auction_no, lot_no)
    assert window.form.title.text() == saved.title
    assert not window.form.is_dirty()
