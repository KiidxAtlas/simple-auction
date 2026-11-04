import json

import pytest

from simple_auction.models import Lot
from simple_auction.services import check_findings
from simple_auction.services.check_findings import (
    ACCEPTED,
    DISMISSED,
    OPEN,
    Finding,
    FindingsFileError,
    LotFindings,
)
from simple_auction.services.lot_check import Issue
from simple_auction.services.title_layout import (
    DEFAULT_DESC_FIELDS,
    DEFAULT_FIELDS,
    CustomField,
)

FIELDS = list(DEFAULT_FIELDS)
DESC_FIELDS = list(DEFAULT_DESC_FIELDS)


def test_findings_round_trip_beside_the_details_file(tmp_path):
    path = check_findings.findings_path(tmp_path, 41)
    assert path == tmp_path / "41 ai check.json"
    assert check_findings.load(path) == {}
    results = {
        3: LotFindings(
            "abc",
            [
                Finding(Issue("Caliber", "Not a caliber", "9mm")),
                Finding(Issue("Legality", "Possible SBR", "Confirm NFA"), DISMISSED),
            ],
        ),
        4: LotFindings("def", []),
    }
    check_findings.save(path, results)
    assert check_findings.load(path) == results
    assert json.loads(path.read_text())["lots"]["3"]["findings"][1] == {
        "field": "Legality",
        "problem": "Possible SBR",
        "suggestion": "Confirm NFA",
        "status": "dismissed",
    }


@pytest.mark.parametrize(
    "text",
    [
        "not json",
        "[]",
        '{"lots": []}',
        '{"lots": {"x": {"fingerprint": "a", "findings": []}}}',
        '{"lots": {"1": {"fingerprint": 1, "findings": []}}}',
        '{"lots": {"1": {"fingerprint": "a", "findings": [{"field": "F"}]}}}',
        (
            '{"lots": {"1": {"fingerprint": "a", "findings": [{"field": "F", '
            '"problem": "P", "suggestion": "", "status": "maybe"}]}}}'
        ),
    ],
)
def test_invalid_findings_file_is_reported_not_overwritten(tmp_path, text):
    path = tmp_path / "1 ai check.json"
    path.write_text(text)
    with pytest.raises(FindingsFileError, match="not overwritten"):
        check_findings.load(path)
    assert path.read_text() == text


def test_rechecked_unchanged_lot_keeps_dismissed_and_accepted_findings():
    same = Issue("Caliber", "Odd", "9mm")
    accepted = Issue("Make", "Typo", "Colt")
    previous = LotFindings(
        "fp", [Finding(same, DISMISSED), Finding(accepted, ACCEPTED)]
    )
    new = Issue("Year", "Future", "")
    kept = check_findings.checked([same, new, accepted], "fp", previous)
    assert [f.status for f in kept.findings] == [DISMISSED, OPEN, ACCEPTED]
    assert kept.open() == [Finding(new)]
    # The lot changed since: every finding is new again.
    fresh = check_findings.checked([same], "other", previous)
    assert fresh.findings == [Finding(same)]


CUSTOM = [CustomField("finish", "Finish")]


@pytest.mark.parametrize(
    ("field", "suggestion", "key"),
    [
        ("Caliber", "9mm", "caliber"),
        ("caliber", " .30-06 ", "caliber"),
        ("Make", "Colt", "make"),
        ("Model", "1911", "model"),
        ("Type", "Handgun", "gun_type"),
        ("Serial number", "12345", "serial"),
        ("Year", "1958", "year"),
        ("Barrel length", '26"', "barrel_length"),
        ("Finish", "Blued", "custom:finish"),
        # Informational: no single field value to write.
        ("Caliber", "", None),
        ("Description", "Choke: Fixed, Full", None),
        ("Title", "Colt 1911", None),
        ("Condition", "Good", None),
        ("Legality", "Verify CA roster status", None),
        ("Description", "Choke: Fixed, [choke name]", None),
        ("Caliber", "[correct caliber]", None),
        ("Year", "195x", None),
        ("Year", "Unknown", None),
        ("Make", "x" * 201, None),
    ],
)
def test_only_single_field_values_can_be_accepted(field, suggestion, key):
    issue = Issue(field, "Problem", suggestion)
    assert check_findings.fix_key(issue, CUSTOM) == key


def test_accepted_fix_updates_field_title_and_generated_description_lines():
    lot = Lot(
        1,
        make="Colt",
        model="1911",
        caliber="9mn",
        gun_type="Handgun",
        title="Colt 1911 9mn Handgun Nice",
        title_fields=FIELDS,
        desc="Caliber: 9mn\nType: Handgun\n\nA nice 9mn pistol.",
        owner="Owner",
        photos=[],
    )
    fixed = check_findings.apply_fix(
        lot, Issue("Caliber", "Misspelt", "9mm"), FIELDS, DESC_FIELDS
    )
    assert fixed.caliber == "9mm"
    assert fixed.title == "Colt 1911 9mm Handgun Nice"
    # The generated line changes; the user's own prose is left alone.
    assert fixed.desc == "Caliber: 9mm\nType: Handgun\n\nA nice 9mn pistol."
    assert (fixed.owner, fixed.make, fixed.model) == ("Owner", "Colt", "1911")
    assert lot.caliber == "9mn"  # the given lot isn't modified


def test_accepted_fix_keeps_edited_description_lines_and_sets_other_fields():
    lot = Lot(
        1,
        caliber="9mm",
        desc="Caliber: 9mm Luger (marked)\n\nText.",
        custom={"finish": "Blue"},
    )
    year = check_findings.apply_fix(lot, Issue("Year", "x", "1958"), FIELDS, [])
    assert year.year == 1958
    custom = check_findings.apply_fix(
        lot, Issue("Finish", "x", "Blued"), FIELDS, ["custom:finish"], CUSTOM
    )
    assert custom.custom == {"finish": "Blued"}
    caliber = check_findings.apply_fix(
        lot, Issue("Caliber", "x", ".38 Super"), FIELDS, DESC_FIELDS
    )
    assert caliber.desc == lot.desc  # an edited line is the user's text


def test_fix_without_a_field_value_or_with_the_same_value_is_refused():
    lot = Lot(1, caliber="9mm")
    with pytest.raises(ValueError, match="no field value"):
        check_findings.apply_fix(lot, Issue("Legality", "x", "Verify"), FIELDS, [])
    with pytest.raises(ValueError, match="already has"):
        check_findings.apply_fix(lot, Issue("Caliber", "x", "9mm"), FIELDS, [])
