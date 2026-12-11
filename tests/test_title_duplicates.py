"""Generated title edges are replaceable; repeated manual wording is not."""

from dataclasses import replace

import pytest

from simple_auction.models import Lot
from simple_auction.services.title_layout import (
    DEFAULT_FIELDS,
    desc_line_map,
    repair_description,
    update_desc_fields,
    update_title,
)
from simple_auction.ui.components.lot_form import LotForm


@pytest.mark.parametrize(
    ("words", "values", "expected"),
    [
        ("SN: A1 SN: A1", {"serial": "A1"}, "SN: A1"),
        ("SN: A1 S/N: A1", {"serial": "A1"}, "SN: A1"),
        ("SN: S/N: A1", {"serial": "S/N: A1"}, "SN: A1"),
        ("LEGAL FOR CA LEGAL FOR CA", {"ca_legality": "Legal for CA"}, "LEGAL FOR CA"),
        ("OK FOR CA LEGAL FOR CA", {"ca_legality": "Legal for CA"}, "LEGAL FOR CA"),
        (
            "NOT CA LEGAL NOT LEGAL FOR CA",
            {"ca_legality": "Not CA legal"},
            "NOT LEGAL FOR CA",
        ),
        ("Good Condition Good Condition", {"condition": "Good"}, "Good Condition"),
        ("C&R ELIGIBLE C&R", {"c_and_r": True}, "C&R"),
        (
            "Barrel length: 5 Barrel length: 5",
            {"barrel_length": "5"},
            "Barrel length: 5",
        ),
        ("Grade A Grade A", {"custom": {"grade": "A"}}, "Grade A"),
    ],
)
@pytest.mark.parametrize("before", [False, True])
def test_repair_repeated_generated_parts(words, values, expected, before):
    key = "custom:grade" if "custom" in values else next(iter(values))
    fields = [key, "title"] if before else ["title", key]
    title = f"{words} Specimen" if before else f"Specimen {words}"
    expected = f"{expected} Specimen" if before else f"Specimen {expected}"
    lot = Lot(1, title=title, title_fields=fields, **values)
    prefixes = {"custom:grade": "Grade"}
    repaired = update_title(title, lot, fields, lot, fields, prefixes)
    assert repaired == expected
    for _ in range(3):
        repaired = update_title(repaired, lot, fields, lot, fields, prefixes)
        assert repaired == expected


def test_repair_repeated_blocks_and_keep_manual_repetition():
    fields = ["make", "model", "title", "serial", "ca_legality"]
    lot = Lot(
        1,
        make="Colt",
        model="Python",
        serial="A1",
        ca_legality="Legal for CA",
        title_fields=fields,
    )
    title = "Colt Python Colt Python echo echo SN: A1 LEGAL FOR CA SN: A1 LEGAL FOR CA"
    expected = "Colt Python echo echo SN: A1 LEGAL FOR CA"
    assert update_title(title, lot, fields, lot, fields) == expected
    changed = replace(lot, serial="B2", ca_legality="Not CA legal")
    assert (
        update_title(title, lot, fields, changed, fields)
        == "Colt Python echo echo SN: B2 NOT LEGAL FOR CA"
    )
    assert update_title(title, lot, fields, changed, ["title"]) == "echo echo"


def test_mixed_legacy_suffix_does_not_leave_an_old_serial_behind():
    fields = list(DEFAULT_FIELDS)
    lot = Lot(
        1,
        serial="A1",
        condition="Good",
        ca_legality="Legal for CA",
        title_fields=fields,
    )
    title = "Specimen S/N: A1 - Good LEGAL FOR CA"
    changed = replace(lot, serial="B2", condition="Fair")
    assert (
        update_title(title, lot, fields, changed, fields)
        == "Specimen SN: B2 Fair Condition LEGAL FOR CA"
    )


@pytest.mark.parametrize(
    "key,value,words",
    [
        ("serial", "A1", "SN: A1"),
        ("ca_legality", "Legal for CA", "LEGAL FOR CA"),
        ("make", "Colt", "Colt"),
    ],
)
def test_new_field_already_at_generated_edge_is_not_added_again(key, value, words):
    fields = [key, "title"]
    old = Lot(1, title_fields=fields)
    new = replace(old, **{key: value})
    assert (
        update_title(f"{words} Specimen", old, fields, new, fields)
        == f"{words} Specimen"
    )


def test_preserve_manual_mentions_partial_matches_and_equal_field_values():
    fields = ["make", "model", "title", "serial", "ca_legality"]
    lot = Lot(
        1,
        make="Colt",
        model="Colt",
        serial="A1",
        ca_legality="Legal for CA",
        title_fields=fields,
    )
    title = "Colt Colt SN: A1 mentioned twice SN: A1 here LEGAL FOR CA"
    assert update_title(title, lot, fields, lot, fields) == title
    title = "Colt Colt Specimen SN: A10 LEGAL FOR CALIFORNIA"
    assert update_title(title, lot, fields, lot, fields) == title
    # A lone unlabelled word at the edge may be deliberate manual wording.
    fields = ["make", "title"]
    lot = Lot(1, make="Colt", title_fields=fields)
    assert (
        update_title("Colt Colt collection", lot, fields, lot, fields)
        == "Colt Colt collection"
    )


def test_editor_repairs_on_load_and_keeps_repeated_updates_and_save_stable():
    fields = ["title", "serial", "ca_legality"]
    lot = Lot(
        1,
        title="Echo echo SN: A1 SN: A1 LEGAL FOR CA LEGAL FOR CA",
        serial="A1",
        ca_legality="Legal for CA",
        title_fields=fields,
    )
    form = LotForm()
    form.set_title_fields(fields)
    try:
        form.load(lot, 1000)
        assert form.title.text() == "Echo echo SN: A1 LEGAL FOR CA"
        assert form.is_dirty()  # the normal autosave path persists the repair
        for _ in range(3):
            form._apply_title_fields()
            assert form.collect_for_save().title == "Echo Echo SN: A1 LEGAL FOR CA"
        form.serial.setText("B2")
        form._apply_title_fields()
        saved = form.collect_for_save()
        assert saved.title == "Echo Echo SN: B2 LEGAL FOR CA"
        form.load(saved, 1000)
        assert form.title.text() == saved.title
        assert not form.is_dirty()
    finally:
        form.mark_saved()
        form.deleteLater()


@pytest.mark.parametrize(
    ("text", "new", "expected"),
    [
        ("Make: Colt\n\nNote", {"make": "Colt"}, "Make: Colt\n\nNote"),
        ("Make: Colt\n\nNote", {"make": "Colt Co"}, "Make: Colt Co\n\nNote"),
        (
            "Make: Colt (edited)\n\nNote",
            {"make": "Colt Co"},
            "Make: Colt (edited)\n\nNote",
        ),
        ("Make: Colt\n\nNote", {}, "Note"),
        ("Note", {"model": "Python"}, "Model: Python\n\nNote"),
        ("Make: Other\n\nNote", {"make": "Colt"}, "Make: Other\n\nNote"),
    ],
)
def test_update_desc_fields_moves_only_intact_generated_lines(text, new, expected):
    labels = {"make": "Make", "model": "Model"}
    old = {"make": "Make: Colt"} if text.startswith("Make: Colt") else {}
    lines = {key: f"{labels[key]}: {value}" for key, value in new.items()}
    assert update_desc_fields(text, old, lines, labels) == expected


def test_pasted_title_spacing_and_repeated_labels_survive_field_changes_once():
    fields = ["make", "model", "title", "serial"]
    old = Lot(1, make="Blue Moon", model="Pear", serial="A1", title_fields=fields)
    new = replace(old, serial="B2", make="Green Moon")
    title = "Blue  Moon Pear Blue\tMoon Pear echo  echo SN:A1 S/N: SN:  A1"
    expected = "Green Moon Pear echo  echo SN: B2"
    assert update_title(title, old, fields, new, fields) == expected
    assert update_title(expected, new, fields, new, fields) == expected


def test_repair_description_leaves_manual_lines_and_deleted_fields_alone():
    lines = {"make": "Make: Blue Moon", "model": "Model: Pear"}
    manual = "Make: Blue Moon (edited)\nEcho  echo\nEcho  echo\nCondition: Good. Fine. Notes."
    desc = f" make : Blue\tMoon \nMake: Blue Moon\n\n{manual}\n\nCondition: Good. Fine.\n\nCondition: Good. Fine."
    expected = f"Make: Blue Moon\n\n{manual}\n\nCondition: Good. Fine."
    for _ in range(3):
        desc = repair_description(desc, lines, "Good", "Fine.")
        assert desc == expected


def test_field_edit_adopts_generated_copies_but_respects_manual_label():
    text = "Make::  Blue Moon\r\nMake: Blue Moon\r\n\r\n model : My words"
    labels = {"make": "Make:", "model": "Model"}
    old = {"make": "Make: Blue Moon"}
    new = desc_line_map(Lot(1, make="Green\nMoon", model="Pear"), list(labels), labels)
    updated = update_desc_fields(text, old, new, labels)
    assert updated == "Make: Green Moon\n\nmodel : My words"
    assert update_desc_fields(updated, new, new, labels) == updated


def test_existing_and_pasted_duplicates_repaired_in_editor():
    form = LotForm()
    text = "Make: Atlas\nmake ::  Atlas\nHandwritten note.\nMake: Atlas (edited)"
    expected = "Make: Atlas\nHandwritten note.\nMake: Atlas (edited)"
    form.load(Lot(lot_number=41000, make="Atlas", desc=text), 41000)
    assert form.desc.toPlainText() == expected
    assert form.is_dirty()
    form.desc.setPlainText(text)
    assert form.collect_for_save().desc == expected
    assert form.collect_for_save().desc == expected
    form.deleteLater()
