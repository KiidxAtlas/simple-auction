from dataclasses import replace

import pytest
from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QLabel, QMessageBox

from simple_auction.constants import TITLE_MAX_LENGTH
from simple_auction.models import Lot
from simple_auction.services import auction_spelling, catalogue
from simple_auction.services.title_layout import CustomField
from simple_auction.ui.auction_spellcheck_dialog import AuctionSpellcheckDialog


class Checker:
    def __init__(self):
        self.words = set()
        self.ignored = []

    def correct(self, word):
        return word != "wrng" or word in self.words

    def suggest(self, word):
        return ["wrong"]

    def add(self, word):
        self.words.add(word)

    def ignore(self, word):
        self.ignored.append(word)
        self.words.add(word)


def test_occurrence_offsets_skip_and_explicit_save():
    review = auction_spelling.Review(
        [
            Lot(2, title="wrng"),
            Lot(1, title="😀 wrng wrng", desc="wrng", serial="ZXABC"),
        ],
        Checker(),
    )
    assert review.current().number == 1
    calls = []

    def save(old, updated):
        calls.append((old, updated))
        return updated

    review.replace("wrong", save)
    assert len(calls) == 1
    assert calls[0][0].title == "😀 wrng wrng"
    assert review.current().start == 8
    review.skip()
    assert review.current().field == "desc"
    review.add()
    assert review.current() is None
    assert review.lots[1].title == "😀 wrong wrng"
    assert review.lots[1].serial == "ZXABC"
    assert review.lots[2].title == "wrng"


def test_failed_save_keeps_occurrence_and_baseline():
    review = auction_spelling.Review([Lot(1, title="wrng")], Checker())

    def fail(*args):
        raise OSError("locked")

    with pytest.raises(OSError, match="locked"):
        review.replace("wrong", fail)
    assert review.current().word == "wrng"
    assert review.lots[1].title == "wrng"
    assert review.saved == 0


@pytest.mark.parametrize("deleted", [False, True])
def test_local_stale_or_deleted_lot_rejected(tmp_path, deleted):
    workbook, details, photos = (
        tmp_path / "1.xlsx",
        tmp_path / "1.json",
        tmp_path / "photos",
    )
    catalogue.add(workbook, details, [Lot(1, title="wrng", serial="ABC123")])
    expected = auction_spelling.load_local(workbook, details, photos)[0]
    if deleted:
        catalogue.delete(workbook, details, photos, {1})
    else:
        catalogue.save(
            workbook, details, photos, replace(expected, owner="Other editor")
        )
    with pytest.raises(ValueError, match="changed or was deleted"):
        auction_spelling.save_local(
            workbook, details, photos, expected, replace(expected, title="wrong")
        )
    remaining = catalogue.load(workbook, details)
    assert remaining == [] if deleted else remaining[0].owner == "Other editor"


def test_local_replacement_preserves_other_fields_and_sidecar(tmp_path):
    workbook, details, photos = (
        tmp_path / "1.xlsx",
        tmp_path / "1.json",
        tmp_path / "photos",
    )
    original = Lot(1, title="wrng", serial="ABC123", custom={"finish": "blue"})
    catalogue.add(workbook, details, [original, Lot(2, title="untouched")])
    expected = auction_spelling.load_local(workbook, details, photos)[0]
    updated, removed = auction_spelling.save_local(
        workbook, details, photos, expected, replace(expected, title="wrong")
    )
    assert removed == {}
    assert updated.title == "wrong"
    loaded = catalogue.load(workbook, details)
    assert loaded[0] == replace(original, title="wrong")
    assert loaded[1].title == "untouched"


def test_dialog_context_suggestions_skip_add_and_failure(monkeypatch):
    app = QApplication.instance() or QApplication([])
    review = auction_spelling.Review(
        [Lot(1, title="😀 wrng wrng", desc="wrng")], Checker()
    )
    calls = []
    dialog = AuctionSpellcheckDialog(
        3, review, lambda old, new: calls.append(new) or new
    )
    assert dialog.context.textCursor().selectedText() == "wrng"
    assert dialog.suggestions.currentText() == "wrong"
    dialog.replace_button.click()
    assert len(calls) == 1
    assert dialog.context.textCursor().selectedText() == "wrng"
    dialog.skip_button.click()
    assert "Description" in dialog.progress.text()
    dialog.add_button.click()
    assert "complete" in dialog.progress.text()
    assert not dialog.replace_button.isEnabled()
    dialog.close()
    app.processEvents()

    def fail(*args):
        raise OSError("locked")

    review = auction_spelling.Review([Lot(1, title="wrng")], Checker())
    dialog = AuctionSpellcheckDialog(3, review, fail)
    warnings = []
    monkeypatch.setattr(QMessageBox, "warning", lambda *args: warnings.append(args))
    dialog.replace_button.click()
    assert warnings and review.saved == 0
    assert dialog.context.toPlainText() == "wrng"
    dialog.close()


def test_over_limit_title_replacement_keeps_issue_and_never_saves():
    title = "a" * (TITLE_MAX_LENGTH - 5) + " wrng"
    review = auction_spelling.Review([Lot(1, title=title)], Checker())
    issue = review.current()
    calls = []
    with pytest.raises(ValueError, match="title limit"):
        review.replace("wrong", lambda *args: calls.append(args))
    assert calls == []
    assert review.current() == issue
    assert review.lots[1].title == title
    assert review.saved == 0
    review.replace("bad", lambda old, updated: updated)
    assert review.lots[1].title.endswith(" bad")


def test_title_limit_counts_qt_utf16_units_but_description_is_not_limited():
    title = "😀" + "a" * (TITLE_MAX_LENGTH - 7) + " wrng"
    review = auction_spelling.Review([Lot(1, title=title, desc="wrng")], Checker())
    with pytest.raises(ValueError, match="title limit"):
        review.replace("wrong", lambda old, updated: updated)
    review.skip()
    review.replace("x" * (TITLE_MAX_LENGTH + 1), lambda old, updated: updated)
    assert len(review.lots[1].desc) == TITLE_MAX_LENGTH + 1


@pytest.mark.parametrize("serial", ["wrng", "WRNG", "wrng ABC", "wrng-ABC"])
def test_alphabetic_serial_tokens_are_excluded_without_hiding_substrings(serial):
    class Unknown:
        def correct(self, word):
            return False

    review = auction_spelling.Review(
        [Lot(1, title="wrng notwrng", desc="WRNG", serial=serial)], Unknown()
    )
    assert [issue.word for issue in review.pending] == ["notwrng"]
    assert review.lots[1].serial == serial


def test_ignore_all_is_session_only_and_skips_every_occurrence():
    checker = Checker()
    review = auction_spelling.Review(
        [Lot(1, title="wrng wrng"), Lot(2, desc="wrng")], checker
    )
    assert review.total == 3
    review.ignore_all()
    assert review.current() is None
    assert review.checked == 3
    assert checker.ignored == ["wrng"]
    assert review.lots[1].title == "wrng wrng"
    assert review.saved == 0


def test_dialog_enter_replaces_and_invalid_entries_disable_replace():
    app = QApplication.instance() or QApplication([])
    review = auction_spelling.Review([Lot(1, title="wrng")], Checker())
    calls = []
    dialog = AuctionSpellcheckDialog(
        3, review, lambda old, new: calls.append(new) or new
    )
    assert dialog.replace_button.isEnabled()
    assert dialog.replace_button.isDefault()
    dialog.suggestions.setEditText("")
    assert not dialog.replace_button.isEnabled()
    dialog.suggestions.setEditText("wrng")
    assert not dialog.replace_button.isEnabled()
    dialog.suggestions.setEditText("wrong")
    assert dialog.replace_button.isEnabled()
    QTest.keyClick(dialog.suggestions.lineEdit(), Qt.Key.Key_Return)
    app.processEvents()
    assert len(calls) == 1
    assert "complete" in dialog.progress.text()
    dialog.close()


def _values(review, number):
    lot = review.lots[number]
    return {
        "title": lot.title,
        "desc": lot.desc,
        "make": lot.make,
        "custom": lot.custom,
    }


def _pending_fields(review):
    """Each pending occurrence's field and its exact text in the stored value:
    positions must stay valid after any save."""
    fields = []
    for item in review.pending:
        assert review.value(item.number, item.field)[item.start : item.end] == item.word
        fields.append(item.field)
    return fields


DETAIL_CASES = [
    pytest.param(
        {
            "make": "wrng",
            "title": "wrng Model Engraved wrng",
            "desc": "Make: wrng\n\nManual wrng stays.",
        },
        {"title_fields": ["make", "model", "title"], "desc_fields": ["make"]},
        {
            "make": "wrong",
            "title": "wrong Model Engraved wrng",
            "desc": "Make: wrong\n\nManual wrng stays.",
            "pending": ["title", "desc"],
        },
        id="generated repeats follow the fix, manual wording stays",
    ),
    pytest.param(
        {
            "make": "wrng",
            "title": "Custom wrng",
            "desc": "Make: wrng (edited)\n\nNote.",
        },
        {"title_fields": ["make", "title"], "desc_fields": ["make"]},
        {
            "make": "wrong",
            "title": "wrong Custom wrng",
            "desc": "Make: wrng (edited)\n\nNote.",
            "pending": ["title", "desc"],
        },
        id="edited generated line is left alone",
    ),
    pytest.param(
        {"make": "wrng", "title": "Marked wrng and wrng", "desc": "wrng here"},
        {"title_fields": ["make", "title"], "desc_fields": []},
        {
            "make": "wrong",
            "title": "wrong Marked wrng and wrng",
            "desc": "wrng here",
            "pending": ["title", "title", "desc"],
        },
        id="occurrences after a prepended title part keep valid offsets",
    ),
    pytest.param(
        {"custom": {"finish": "wrng"}, "title": "Plain title", "desc": "Finish: wrng"},
        {
            "title_fields": ["title"],
            "desc_fields": ["custom:finish"],
            "custom_fields": [CustomField("finish", "Finish")],
        },
        {
            "custom": {"finish": "wrong"},
            "title": "Plain title",
            "desc": "Finish: wrong",
            "pending": [],
        },
        id="custom field fix updates its generated description line",
    ),
]


def _fix_first(review, text):
    calls = []

    def save(old, updated):
        calls.append((old, updated))
        return updated

    review.replace(text, save)
    return calls


@pytest.mark.parametrize(("lot", "layout", "expected"), DETAIL_CASES)
def test_detail_fix_syncs_generated_text_and_keeps_pending_valid(lot, layout, expected):
    review = auction_spelling.Review([Lot(1, **lot)], Checker(), **layout)
    assert review.current().field in {"make", "custom:finish"}
    calls = _fix_first(review, "wrong")
    assert len(calls) == 1
    stored = review.lots[1]
    assert stored.make == expected.get("make", stored.make)
    assert stored.custom == expected.get("custom", stored.custom)
    assert stored.title == expected["title"]
    assert stored.desc == expected["desc"]
    assert _pending_fields(review) == expected["pending"]


def test_detail_fix_saves_once_and_reopens_in_sync(tmp_path):
    workbook, details, photos = (
        tmp_path / "1.xlsx",
        tmp_path / "1.json",
        tmp_path / "photos",
    )
    lot = Lot(
        1,
        make="wrng",
        title="wrng Model Engraved wrng",
        desc="Make: wrng\n\nManual wrng stays.",
        title_fields=["make", "model", "title"],
    )
    catalogue.add(workbook, details, [lot])
    lots = auction_spelling.load_local(workbook, details, photos)
    review = auction_spelling.Review(
        lots, Checker(), title_fields=["make", "model", "title"], desc_fields=["make"]
    )
    saves = []

    def save(expected, updated):
        saves.append(updated)
        return auction_spelling.save_local(
            workbook, details, photos, expected, updated
        )[0]

    review.replace("wrong", save)
    assert len(saves) == 1
    assert review.saved == 1
    reopened = catalogue.load(workbook, details)[0]
    assert reopened.make == "wrong"
    assert reopened.title == "wrong Model Engraved wrng"
    assert reopened.desc == "Make: wrong\n\nManual wrng stays."
    again = auction_spelling.Review(
        auction_spelling.load_local(workbook, details, photos),
        Checker(),
        title_fields=["make", "model", "title"],
        desc_fields=["make"],
    )
    assert _pending_fields(again) == ["title", "desc"]


def test_failed_detail_save_keeps_every_occurrence_for_retry():
    lot = Lot(
        1,
        make="wrng",
        title="wrng Model Engraved wrng",
        desc="Make: wrng",
        title_fields=["make", "model", "title"],
    )
    review = auction_spelling.Review(
        [lot], Checker(), title_fields=["make", "model", "title"], desc_fields=["make"]
    )
    before = list(review.pending)

    def fail(*args):
        raise OSError("locked")

    with pytest.raises(OSError, match="locked"):
        review.replace("wrong", fail)
    assert review.pending == before
    assert review.lots[1] == lot
    assert review.saved == 0
    _fix_first(review, "wrong")
    assert review.lots[1].make == "wrong"
    assert review.lots[1].title == "wrong Model Engraved wrng"
    assert review.lots[1].desc == "Make: wrong"
    assert review.saved == 1


def test_detail_fix_that_grows_the_title_past_the_limit_is_refused():
    title = "wrng Model " + "a" * (TITLE_MAX_LENGTH - len("wrng Model "))
    review = auction_spelling.Review(
        [Lot(1, make="wrng", title=title)],
        Checker(),
        title_fields=["make", "title"],
        desc_fields=[],
    )
    calls = []
    with pytest.raises(ValueError, match="title limit"):
        review.replace("wrongggggggggg", lambda *args: calls.append(args))
    assert calls == []
    assert review.lots[1].title == title
    assert review.saved == 0


@pytest.mark.parametrize(
    ("gun_type", "fields"),
    [
        pytest.param("Rifle", ["make"], id="rifle hides choke"),
        pytest.param("Pump Shotgun", ["make", "choke_type"], id="shotgun checks choke"),
    ],
)
def test_detail_scan_checks_descriptive_fields_never_identifiers(gun_type, fields):
    lot = Lot(
        1,
        make="wrng",
        gun_type=gun_type,
        choke_type="wrng",
        owner="wrng",
        book_no="wrng",
        serial="Q1",
    )
    review = auction_spelling.Review([lot], Checker())
    assert _pending_fields(review) == fields


def test_dialog_names_only_checked_fields_including_custom_labels():
    app = QApplication.instance() or QApplication([])
    review = auction_spelling.Review(
        [Lot(1, make="wrng", custom={"finish": "wrng"}, desc="Finish: wrng")],
        Checker(),
        desc_fields=["custom:finish"],
        custom_fields=[CustomField("finish", "Finish")],
    )
    dialog = AuctionSpellcheckDialog(3, review, lambda old, new: new)
    intro = dialog.findChildren(QLabel)[0]
    assert "Finish" in intro.toolTip()
    assert "Choke type (shotgun only)" in intro.toolTip()
    assert "never checked" in intro.toolTip()
    assert intro.accessibleDescription() == intro.toolTip()
    assert "saved immediately" in intro.text()
    assert "Make" in dialog.progress.text()
    dialog.skip_button.click()
    assert "Finish" in dialog.progress.text()
    dialog.close()
    app.processEvents()
