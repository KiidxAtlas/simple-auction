"""Editor clarity: saving, field guidance, rebuild-from-details and lot actions."""

import pytest
from PySide6.QtCore import QCoreApplication, QEvent, QSettings
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QMessageBox

from simple_auction.constants import TITLE_MAX_LENGTH
from simple_auction.models import Lot
from simple_auction.services import catalogue, dossier
from simple_auction.services.config import Config
from simple_auction.ui import main_page, strings, theme
from simple_auction.ui.components import lot_form
from simple_auction.ui.components.lot_form import LotForm


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def form(app):
    theme.apply(app)
    form = LotForm()
    form.load(Lot(41001), 41)
    yield form
    form.mark_saved()
    form.close()
    form.deleteLater()
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    theme.apply(app)
    app.processEvents()


def _menu_actions(form) -> dict[str, object]:
    return {a.text(): a for a in form.more_btn.menu().actions() if a.text()}


def test_serial_is_not_styled_red(form):
    assert form.serial.styleSheet() == ""


@pytest.mark.parametrize(
    ("total", "expected"),
    [
        (95, f"95/{TITLE_MAX_LENGTH}"),
        (TITLE_MAX_LENGTH + 1, "1 character over limit"),
        (TITLE_MAX_LENGTH + 7, "7 characters over limit"),
    ],
)
def test_title_count_reports_overflow_in_characters(form, monkeypatch, total, expected):
    # The count measures the title with its generated parts, not the typed text.
    monkeypatch.setattr(lot_form, "update_title", lambda *a, **k: "x" * total)
    form._update_title_count()
    assert form.title_count.text() == expected


def test_typing_shows_unsaved_changes_not_saving(form):
    QTest.keyClicks(form.make, "colt")
    assert form.save_state.text() == strings.UNSAVED_TITLE


def test_retry_and_details_only_appear_for_errors(form):
    form.set_save_state("error", "Couldn't save: disk full")
    assert not form.save_retry_btn.isHidden()
    assert not form.save_details_btn.isHidden()
    form.set_save_state("pending", strings.UNSAVED_TITLE)
    assert form.save_retry_btn.isHidden()
    assert form.save_details_btn.isHidden()


def test_retry_reuses_save_now_and_details_requests_details(form):
    saves, details = [], []
    form.save_now.connect(lambda: saves.append(True))
    form.save_details_requested.connect(lambda: details.append(True))
    form.set_save_state("error", "Couldn't save")
    form.save_retry_btn.click()
    form.save_details_btn.click()
    assert saves == [True]
    assert details == [True]


def test_lot_menu_has_history_and_no_auction_export(form):
    history = []
    form.history_requested.connect(lambda: history.append(True))
    actions = _menu_actions(form)
    assert not any("Export auction" in text for text in actions)
    # The attribute stays for callers; it is not offered in the lot menu.
    assert "41" in form.export_action.text()
    actions["Version history…"].trigger()
    assert history == [True]


def test_publication_review_does_not_clutter_the_lot_editor(form):
    from PySide6.QtWidgets import QLabel

    assert not hasattr(form, "review")
    assert all("Evidence" not in name for name in _menu_actions(form))
    assert all("publication" not in name.lower() for name in _menu_actions(form))
    assert not any(
        label.text() == "Publication review" for label in form.findChildren(QLabel)
    )


def test_rebuild_asks_then_keeps_manual_wording(form, monkeypatch):
    form.title.setText("Lovely Old Gun")
    # Details changed without the generated title being rewritten yet.
    form.make.setText("Colt")
    form.model.setText("Python")
    asked = []

    def yes(*args, **kwargs):
        asked.append(args[2])
        return QMessageBox.StandardButton.Yes

    monkeypatch.setattr(QMessageBox, "question", yes)
    form._rebuild_from_details()
    assert asked, "rebuild must ask before changing text"
    assert "Lovely Old Gun" in form.title.text()
    assert "Colt" in form.title.text()


def test_rebuild_cancelled_changes_nothing(form, monkeypatch):
    form.title.setText("Lovely Old Gun")
    form.make.setText("Colt")
    before = (form.title.text(), form.desc.toPlainText())
    monkeypatch.setattr(
        QMessageBox, "question", lambda *a, **k: QMessageBox.StandardButton.No
    )
    form._rebuild_from_details()
    assert (form.title.text(), form.desc.toPlainText()) == before


def test_rebuild_when_already_current_does_not_ask(form, monkeypatch):
    form.title.setText("Lovely Old Gun")

    def fail(*args, **kwargs):
        raise AssertionError("nothing to rebuild, so nothing to confirm")

    monkeypatch.setattr(QMessageBox, "question", fail)
    monkeypatch.setattr(QMessageBox, "information", lambda *a, **k: None)
    form._rebuild_from_details()
    assert form.title.text() == "Lovely Old Gun"


# Review highlights: the flagged fields are the form's own inputs, keyed by the
# same targets dossier.issues reports.
REVIEW_FIELDS = (
    "title",
    "condition",
    "make",
    "model",
    "choke_size",
    "choke_type",
    "photos",
)


def _review_widgets(form) -> dict[str, object]:
    return {
        "title": form.title,
        "condition": form.condition,
        "make": form.make,
        "model": form.model,
        "choke_size": form.choke_size,
        "choke_type": form.choke_type,
        "photos": form.photo_drop,
    }


def _flagged(form) -> set[str]:
    return {
        name
        for name, widget in _review_widgets(form).items()
        if widget.property("reviewIssue") is True
    }


@pytest.mark.parametrize("target", REVIEW_FIELDS)
def test_issue_flags_only_its_own_field_in_red(form, target):
    form.set_field_issues([(f"Missing {target}", target)])
    assert _flagged(form) == {target}


def test_resolved_issues_restore_their_fields_one_by_one(form):
    form.set_field_issues([("Missing make", "make"), ("Missing model", "model")])
    assert _flagged(form) == {"make", "model"}
    form.set_field_issues([("Missing model", "model")])
    assert _flagged(form) == {"model"}
    form.set_field_issues([])
    assert _flagged(form) == set()


def test_duplicate_targets_flag_the_field_once(form):
    form.set_field_issues([("Missing make", "make"), ("Make not on list", "make")])
    assert _flagged(form) == {"make"}


@pytest.mark.parametrize("target", ["evidence", "duplicates", "serial", "not_a_field"])
def test_non_field_targets_flag_no_input(form, target):
    form.set_field_issues([("Some check", target)])
    assert _flagged(form) == set()


def test_evidence_issue_does_not_mark_unrelated_fields(form):
    form.set_field_issues(
        [("Research unfinished", "evidence"), ("Missing make", "make")]
    )
    assert _flagged(form) == {"make"}


def test_loading_another_lot_clears_highlights(form):
    form.set_field_issues([("Missing make", "make"), ("Missing photos", "photos")])
    assert _flagged(form) == {"make", "photos"}
    form.load(Lot(41002), 41)
    assert _flagged(form) == set()


@pytest.mark.parametrize(
    ("gun_type", "choke_size"),
    [("Shotgun", ""), ("Shotgun", "Full"), ("Rifle", "")],
)
def test_flags_match_dossier_issues_for_choke_fields(form, gun_type, choke_size):
    lot = Lot(41003, gun_type=gun_type, choke_size=choke_size)
    form.load(lot, 41)
    issues = dossier.listing_issues(lot)
    form.set_field_issues(issues)
    expected = {target for _label, target in issues if target in REVIEW_FIELDS}
    assert _flagged(form) == expected
    assert ("choke_size" in _flagged(form)) == (
        gun_type == "Shotgun" and not choke_size
    )


@pytest.fixture
def window(app, tmp_path, monkeypatch):
    monkeypatch.setattr(main_page.source_update, "repo_root", lambda: None)
    monkeypatch.setattr(main_page, "is_frozen", lambda: False)
    page = main_page.MainPage(
        Config(base_dir=tmp_path / "catalogue", photos_dir=tmp_path / "photos")
    )
    page._ui_state = QSettings(str(tmp_path / "window.ini"), QSettings.Format.IniFormat)
    yield page
    page._autosave.stop()
    page.form.mark_saved()
    page.close()
    page.deleteLater()
    app.processEvents()


def _expected_flags(form) -> set[str]:
    lot = form.collect()
    return {
        target
        for _label, target in dossier.listing_issues(lot)
        if target in REVIEW_FIELDS
    }


def test_live_edits_refresh_highlights_and_new_lot_does_not_inherit_them(window):
    window.create_auction()
    auction = window.auction_no
    form = window.form
    form.make.setText("Colt")
    assert "make" not in _flagged(form)
    assert "model" in _flagged(form)
    assert _flagged(form) == _expected_flags(form)
    form.model.setText("Python")
    assert "model" not in _flagged(form)
    assert _flagged(form) == _expected_flags(form)
    form.owner.setText("J. Smith")
    window.create_lot(auction)
    assert "make" in _flagged(form)
    assert _flagged(form) == _expected_flags(form)


def test_research_dossier_survives_a_normal_save(window):
    window.create_auction()
    auction, number = window.auction_no, window.lot_no
    record = {
        "question": "Identify markings",
        "answer": "Unconfirmed variant",
        "checked_on": "2026-01-02",
        "sources": [{"title": "Record", "url": "https://example.org"}],
    }
    window.form.set_dossier(dossier.empty() | {"research": [record]})
    window.form.make.setText("colt")
    window.form.make.editingFinished.emit()
    assert window.flush()
    loaded = catalogue.load(window._path(auction), window._details(auction))[0]
    assert loaded.make == "Colt"
    assert loaded.dossier["research"] == [record]
    window.form.owner.setText("J. Smith")
    window.create_lot(auction)
    window.open_lot(auction, number)
    assert window.form.collect().dossier["research"] == [record]


def test_toolbar_and_lot_menus_drop_publication_and_keep_checks(window):
    import re

    from PySide6.QtGui import QAction
    from PySide6.QtWidgets import QPushButton

    labels = [b.text() for b in window.findChildren(QPushButton)]
    labels += [a.text() for a in window.findChildren(QAction)]
    assert not [
        t for t in labels if re.search(r"publication|evidence", t, re.IGNORECASE)
    ]
    assert window.spellcheck_button.text() == "Spell check…"
    assert window.ai_check_button.text() == "AI check…"
    assert window.form.research_btn.text() == strings.RESEARCH
    assert "Version history…" in _menu_actions(window.form)
