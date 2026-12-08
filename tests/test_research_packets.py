"""Research answers, sources and reviewed identification, without external AI calls."""

from pathlib import Path
from threading import Event

import pytest
from PySide6.QtCore import Qt, QTimer, QUrl
from PySide6.QtGui import QImage
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QLabel, QMessageBox, QPushButton

from simple_auction.models import Lot
from simple_auction.services.research import (
    COMPARABLES_REQUEST,
    comparable_lot,
    describe_lot,
    safe_source_url,
)
from simple_auction.ui import strings
from simple_auction.ui.autofill_dialog import AutofillDialog
from simple_auction.ui.background import run_io
from simple_auction.ui.components import research_panel as panel_module
from simple_auction.ui.components.lot_form import LotForm
from simple_auction.ui.components.research_panel import ResearchPanel


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def panel(app, monkeypatch):
    lot = Lot(
        12,
        serial="SECRET-SERIAL",
        make="Colt",
        model="Python",
        title="private title",
        desc="private notes",
        owner="private owner",
    )
    panel = ResearchPanel(lambda: lot)
    panel.reset(12)
    monkeypatch.setattr(panel_module._Job, "start", lambda self: None)
    yield panel
    panel.reset(None)
    panel.deleteLater()
    app.processEvents()


def complete(panel, app, answer="A documented answer"):
    job = panel._job
    job.text.emit(answer)
    job.done.emit(
        [("Reference", "https://example.com/result"), ("Unsafe", "file:///etc/passwd")]
    )
    job.finished.emit()
    app.processEvents()


def test_completed_answer_stays_visible_with_its_sources(panel, app):
    panel.research_lot()
    complete(panel, app)
    assert "A documented answer" in panel.transcript.toPlainText()
    assert "Reference" not in panel.transcript.toPlainText()
    panel.sources_btn.click()
    document = panel.transcript.document().toHtml()
    assert 'href="https://example.com/result"' in document
    assert "file:///etc/passwd" not in document
    assert not hasattr(panel, "packet_saved")
    buttons = panel.findChildren(QPushButton)
    assert not [b.text() for b in buttons if "packet" in b.text().lower()]


def test_stopped_answer_stays_visible_and_is_marked_stopped(panel, app):
    panel.research_lot()
    panel._job.text.emit("Partial answer")
    app.processEvents()
    panel._ask_or_stop()
    panel._job.finished.emit()
    app.processEvents()
    visible = panel.transcript.toPlainText()
    assert "Partial answer" in visible
    assert strings.RESEARCH_STOPPED in visible


def test_failed_answer_shows_its_notice_and_reset_ignores_old_job(panel, app):
    panel.research_lot()
    old_job = panel._job
    old_job.text.emit("Partial")
    old_job.failed.emit("Service failed")
    old_job.finished.emit()
    app.processEvents()
    assert "Service failed" in panel.transcript.toPlainText()
    panel.research_lot()
    old_job = panel._job
    panel.reset(13)
    old_job.done.emit([])
    old_job.finished.emit()
    app.processEvents()
    assert panel._turns == []


def test_comparables_uses_fresh_chat_and_allowlisted_lot(panel):
    panel._chat._previous_id = "conversation-with-private-serial"
    panel.comparables_btn.click()
    job = panel._job
    assert job._chat is not panel._chat
    assert not job._chat.include_photos
    _, request = job._chat._request(job._question, job._lot)
    assert "previous_interaction_id" not in request
    assert "SECRET-SERIAL" not in str(request)
    assert "private" not in str(request)
    assert "Sold" in job._question and "Asking" in job._question
    assert job._question == COMPARABLES_REQUEST
    assert job._lot.serial == "" and job._lot.photos == []


def test_sanitized_context_excludes_custom_free_text_and_photos():
    lot = Lot(
        2,
        serial="secret",
        desc="secret",
        title="secret",
        photos=[Path("secret")],
        custom={"private": "secret"},
        make="Colt",
    )
    sanitized = comparable_lot(lot)
    assert "secret" not in describe_lot(sanitized)
    assert sanitized.make == "Colt"
    assert not sanitized.custom and not sanitized.photos


@pytest.mark.parametrize(
    "url",
    [
        "file:///tmp/a",
        "javascript:alert(1)",
        "https://user:password@example.com",
        "https://example.com/\nfoo",
        "https://[bad",
        "https://example.com:bad",
    ],
)
def test_unsafe_source_urls_rejected(url):
    assert not safe_source_url(url)


def test_source_opening_rechecks_links(panel, monkeypatch):
    opened = []
    monkeypatch.setattr(panel_module.QDesktopServices, "openUrl", opened.append)
    panel._open_source(QUrl("file:///tmp/private"))
    panel._open_source(QUrl("https://example.com/source"))
    assert [u.toString() for u in opened] == ["https://example.com/source"]


def test_photo_identification_requires_disclosure_consent(panel, monkeypatch, tmp_path):
    lot = panel._lot_provider()
    lot.photos = [tmp_path / "markings.png"]
    prompts = []

    def cancel(*args):
        prompts.append(args[2])
        return QMessageBox.StandardButton.Cancel

    monkeypatch.setattr(QMessageBox, "question", cancel)
    panel.identify_btn.click()
    assert panel._job is None
    assert "Google Gemini" in prompts[0] and "O/0" in prompts[0]
    monkeypatch.setattr(
        QMessageBox, "question", lambda *args: QMessageBox.StandardButton.Yes
    )
    panel.photos_toggle.setChecked(False)
    panel.identify_btn.click()
    assert panel._job._autofill
    assert panel._chat.include_photos


def test_review_shows_photo_current_value_and_requires_overwrite_opt_in(app, tmp_path):
    path = tmp_path / "markings.png"
    image = QImage(40, 40, QImage.Format.Format_RGB32)
    image.fill(0)
    assert image.save(str(path))
    lot = Lot(2, make="Existing", serial="O123", photos=[path])
    dialog = AutofillDialog({"make": "Suggested", "serial": "0123"}, lot, [])
    assert dialog.selected() == {}
    labels = dialog.findChildren(QLabel)
    assert any("Existing" in label.text() for label in labels)
    assert any("O/0" in label.text() for label in labels)
    assert any(
        label.accessibleName().startswith("Reference photo:")
        and not label.pixmap().isNull()
        for label in labels
    )
    dialog.rows["make"][0].setChecked(True)
    assert dialog.selected() == {"make": "Suggested"}
    dialog.reject()
    assert lot.make == "Existing" and lot.serial == "O123"
    dialog.deleteLater()


@pytest.mark.parametrize(
    ("edited_year", "expected"),
    [
        ("197", 1965),
        ("about 1970", 1965),
        ("²²²²", 1965),
        ("19700", 1965),
        (" 1970 ", 1970),
    ],
)
def test_reviewed_year_cannot_replace_existing_year_with_invalid_text(
    app, edited_year, expected
):
    lot = Lot(2, year=1965)
    dialog = AutofillDialog({"year": "1971", "make": "Example"}, lot, [])
    form = LotForm()
    form.load(lot, 1000)
    try:
        check, edit = dialog.rows["year"]
        check.setChecked(True)
        edit.setText(edited_year)
        valid = expected != lot.year
        assert dialog.fill_button.isEnabled() == valid
        if valid:
            assert dialog.selected()["year"] == "1970"
        else:
            assert "year" not in dialog.selected()
            check.setChecked(False)
            assert dialog.fill_button.isEnabled()
            assert dialog.selected() == {"make": "Example"}
        # The form also protects against unvalidated signal payloads.
        form.apply_autofill({"year": edited_year, "make": "Example"})
        assert form.collect().year == expected
        assert form.collect().make == "Example"
    finally:
        dialog.deleteLater()
        form.deleteLater()


@pytest.mark.parametrize("switch_lots", [False, True])
def test_autofill_review_does_not_block_catalogue_io(panel, switch_lots):
    panel.show()
    panel.autofill()
    applied = []
    panel.apply_requested.connect(applied.append)
    job = panel._job
    release_worker = Event()

    def deliver_reply():
        job.filled.emit({"caliber": ".357"})
        job.finished.emit()
        release_worker.set()

    def close_stuck_review():
        if dialog := panel.findChild(AutofillDialog):
            dialog.reject()

    # Escape from a nested modal loop on regression instead of hanging pytest.
    watchdog = QTimer(panel)
    watchdog.setSingleShot(True)
    watchdog.timeout.connect(close_stuck_review)
    watchdog.start(1500)
    QTimer.singleShot(0, deliver_reply)
    try:
        assert run_io(panel, "Saving…", lambda: release_worker.wait(2))
        dialog = panel.findChild(AutofillDialog)
        assert dialog is not None and dialog.isVisible()
        assert applied == []
        if switch_lots:
            panel.reset(13)
            assert not dialog.isVisible()
            assert applied == []
        else:
            QTest.mouseClick(dialog.fill_button, Qt.MouseButton.LeftButton)
            assert applied == [{"caliber": ".357"}]
    finally:
        watchdog.stop()
        panel.close()


def test_reading_controls_keep_full_answers_and_show_collapsed_sources(panel, app):
    panel.research_lot()
    first_answer = "Earlier identification remains uncertain."
    complete(panel, app, first_answer)
    assert panel.history_btn.isHidden()
    assert not panel.sources_btn.isHidden()
    assert "Reference" not in panel.transcript.toPlainText()
    panel.sources_btn.click()
    assert "Reference" in panel.transcript.toPlainText()
    panel._ask("What should I check?")
    latest_answer = "Check the markings. " * 150 + "Date still unconfirmed."
    complete(panel, app, latest_answer)
    assert not panel.history_btn.isHidden()
    assert not panel.sources_btn.isChecked()
    visible = panel.transcript.toPlainText()
    assert first_answer not in visible
    assert latest_answer.strip() in visible
    panel.history_btn.click()
    assert first_answer in panel.transcript.toPlainText()
    panel.history_btn.click()
    assert first_answer not in panel.transcript.toPlainText()
    panel.sources_btn.click()
    document = panel.transcript.document().toHtml()
    assert 'href="https://example.com/result"' in document
    assert "file:///etc/passwd" not in document
    panel.sources_btn.click()


def test_research_tools_disclose_without_starting_requests_and_reset_closes_them(
    panel, app
):
    from PySide6.QtCore import Qt
    from PySide6.QtTest import QTest

    panel.show()
    app.processEvents()
    assert panel.extra_tools.isHidden()
    assert panel.photos_toggle.isVisible()
    panel.tools_btn.setFocus()
    QTest.keyClick(panel.tools_btn, Qt.Key.Key_Space)
    assert panel.extra_tools.isVisible()
    assert panel._job is None
    panel.photos_toggle.setChecked(False)
    panel.research_lot()
    assert not panel._job._chat.include_photos
    assert all(
        not button.isEnabled()
        for button in (panel.autofill_btn, panel.identify_btn, panel.comparables_btn)
    )
    complete(panel, app)
    assert panel.autofill_btn.isEnabled()
    panel.sources_btn.click()
    panel.reset(13)
    assert panel.extra_tools.isHidden()
    assert not panel.history_btn.isChecked()
    assert not panel.sources_btn.isChecked()
    assert panel.history_btn.isHidden() and panel.sources_btn.isHidden()
    assert panel.transcript.toPlainText() == ""
    assert not panel.photos_toggle.isChecked()
    panel.close()


@pytest.mark.parametrize("width", [300, 420])
def test_research_controls_fit_narrow_panel_with_history_and_tools(panel, app, width):
    from PySide6.QtCore import QPoint

    panel.research_lot()
    complete(panel, app)
    panel._ask("Tell me more")
    complete(panel, app)
    panel.resize(width, 800)
    panel.show()
    panel.tools_btn.click()
    for _ in range(5):
        app.processEvents()
    assert panel.width() == width
    for widget in (
        panel.history_btn,
        panel.sources_btn,
        panel.tools_btn,
        panel.autofill_btn,
        panel.identify_btn,
        panel.comparables_btn,
        panel.photos_toggle,
        panel.question,
        panel.ask_btn,
    ):
        assert widget.isVisible()
        point = widget.mapTo(panel, QPoint())
        assert point.x() >= 0
        assert point.x() + widget.width() <= width
        assert widget.height() >= widget.minimumSizeHint().height()
    assert panel.transcript.height() >= 140
    panel.close()


def test_research_photo_opt_in_defaults_off_for_every_lot(panel, app):
    assert panel.photos_toggle.text() == "Include photos in research"
    assert not panel.photos_toggle.isChecked()
    assert not panel._chat.include_photos
    panel.research_lot()
    assert not panel._job._chat.include_photos
    complete(panel, app)
    panel.photos_toggle.setChecked(True)
    panel.research_lot()
    assert panel._job._chat.include_photos
    complete(panel, app)
    panel.reset(13)
    assert not panel.photos_toggle.isChecked()
    assert not panel._chat.include_photos


def test_photo_control_above_tools_and_identification_to_the_right(panel, app):
    from PySide6.QtCore import QPoint

    panel.resize(500, 850)
    panel.show()
    app.processEvents()
    assert panel.extra_tools.isHidden()
    assert panel.identify_btn.isVisible()
    photos = panel.photos_toggle.mapTo(panel, QPoint())
    tools = panel.tools_btn.mapTo(panel, QPoint())
    identify = panel.identify_btn.mapTo(panel, QPoint())
    assert photos.y() + panel.photos_toggle.height() <= tools.y()
    assert (
        panel.layout().indexOf(panel.tools_row)
        == panel.layout().indexOf(panel.photos_toggle) + 1
    )
    assert identify.y() == tools.y()
    assert identify.x() >= tools.x() + panel.tools_btn.width()
