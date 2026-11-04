"""Saved AI check findings, in a side file per auction beside the lot details.

The latest check of an auction is kept until the next one replaces it, so
findings can be reopened without asking Gemini again. Each lot records a
fingerprint of the details Gemini judged (lot_check.fingerprint): findings
for a lot edited since are out of date, and those of deleted lots are
dropped. Accepting or dismissing only changes a finding's status here; an
accepted field fix is saved through the catalogue by the caller.
"""

import json
from dataclasses import dataclass, field, replace
from pathlib import Path

from simple_auction.models import Lot
from simple_auction.services import storage
from simple_auction.services.listing import title_case_name
from simple_auction.services.lot_check import Issue
from simple_auction.services.title_layout import (
    CUSTOM_PREFIX,
    MAX_CUSTOM_TEXT,
    CustomField,
    desc_line_map,
    field_text,
    has_desc_line,
    is_custom_key,
    labels,
    prefixes,
    update_desc,
    update_title,
)

OPEN, ACCEPTED, DISMISSED = "open", "accepted", "dismissed"
STATUSES = (OPEN, ACCEPTED, DISMISSED)

# Finding field names (as the prompt asks for them) that take a single value
# Accept can write. Title, Description, Condition and Legality findings are
# for staff to act on in the lot itself.
FIX_FIELDS = {
    "make": "make",
    "model": "model",
    "caliber": "caliber",
    "type": "gun_type",
    "serial number": "serial",
    "year": "year",
    "barrel length": "barrel_length",
}


@dataclass(frozen=True)
class Finding:
    issue: Issue
    status: str = OPEN


@dataclass
class LotFindings:
    fingerprint: str
    findings: list[Finding] = field(default_factory=list)

    def open(self) -> list[Finding]:
        return [f for f in self.findings if f.status == OPEN]


def findings_path(folder: Path, auction_no: int) -> Path:
    return folder / f"{auction_no} ai check.json"


class FindingsFileError(ValueError):
    """The findings file cannot safely be read or overwritten."""


def _finding(data: object) -> Finding:
    if not isinstance(data, dict) or set(data) != {
        "field",
        "problem",
        "suggestion",
        "status",
    }:
        raise ValueError("a finding needs field, problem, suggestion and status")
    if not all(isinstance(value, str) for value in data.values()):
        raise ValueError("finding values must be text")
    if data["status"] not in STATUSES or not data["problem"]:
        raise ValueError("unknown finding status or empty problem")
    issue = Issue(data["field"], data["problem"], data["suggestion"])
    return Finding(issue, data["status"])


def load(path: Path) -> dict[int, LotFindings]:
    """{lot number: findings} from the latest saved check (empty if none)."""
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        lots = data["lots"]
        if not isinstance(lots, dict):
            raise TypeError("lots must be an object")
        result = {}
        for key, entry in lots.items():
            if not key.isdigit() or not isinstance(entry, dict):
                raise ValueError(f"bad entry for lot {key!r}")
            fingerprint, findings = entry["fingerprint"], entry["findings"]
            if not isinstance(fingerprint, str) or not isinstance(findings, list):
                raise TypeError(f"bad entry for lot {key}")
            result[int(key)] = LotFindings(fingerprint, list(map(_finding, findings)))
    except (OSError, ValueError, TypeError, KeyError, AttributeError) as e:
        raise FindingsFileError(
            f"Cannot read {path}: {e}. The file was not overwritten."
        ) from e
    return result


def save(path: Path, results: dict[int, LotFindings]) -> None:
    lots = {
        str(number): {
            "fingerprint": entry.fingerprint,
            "findings": [
                {
                    "field": f.issue.field,
                    "problem": f.issue.problem,
                    "suggestion": f.issue.suggestion,
                    "status": f.status,
                }
                for f in entry.findings
            ],
        }
        for number, entry in results.items()
    }
    data = json.dumps({"lots": lots}, indent=2, sort_keys=True).encode("utf-8")
    storage.atomic_write(path, data)


def resolve(
    entry: LotFindings, index: int, status: str, fingerprint: str | None = None
) -> None:
    """Mark one finding accepted or dismissed. An accepted fix passes the
    saved lot's fingerprint: the lot's other findings still apply to it."""
    findings = list(entry.findings)
    findings[index] = Finding(findings[index].issue, status)
    entry.findings = findings
    if fingerprint is not None:
        entry.fingerprint = fingerprint


# Other finding fields, for showing the field in the lot editor.
SHOW_FIELDS = {
    "title": "title",
    "description": "desc",
    "condition": "condition",
    "legality": "ca_legality",
}


def field_key(name: str, custom_fields: list[CustomField] = ()) -> str | None:
    """The lot field a finding is about, if it names one."""
    name = name.strip().casefold()
    return (
        FIX_FIELDS.get(name)
        or SHOW_FIELDS.get(name)
        or next(
            (f.key for f in custom_fields if f.label.strip().casefold() == name), None
        )
    )


def checked(
    issues: list[Issue], fingerprint: str, previous: LotFindings | None
) -> LotFindings:
    """A lot's new findings. A finding dismissed or accepted before, for the
    same unchanged details, keeps that status rather than coming back."""
    kept = {}
    if previous is not None and previous.fingerprint == fingerprint:
        kept = {f.issue: f.status for f in previous.findings}
    return LotFindings(
        fingerprint, [Finding(issue, kept.get(issue, OPEN)) for issue in issues]
    )


def fix_key(issue: Issue, custom_fields: list[CustomField] = ()) -> str | None:
    """The lot field Accept writes the suggestion into, or None when the
    finding is informational (no single field value to apply)."""
    key = field_key(issue.field, custom_fields)
    if key in SHOW_FIELDS.values():
        key = None
    value = issue.suggestion.strip()
    if key is None or not value or len(value) > MAX_CUSTOM_TEXT:
        return None
    if "[" in value or "]" in value:  # a placeholder for staff to fill in
        return None
    if key == "year" and not (len(value) == 4 and value.isdigit()):
        return None
    return key


def apply_fix(
    lot: Lot,
    issue: Issue,
    title_fields: list[str],
    desc_fields: list[str],
    custom_fields: list[CustomField] = (),
) -> Lot:
    """The lot with the finding's suggestion in its field and the generated
    title parts and description lines rewritten as the lot form would."""
    key = fix_key(issue, custom_fields)
    if key is None:
        raise ValueError("This finding has no field value to apply.")
    value = issue.suggestion.strip()
    if key in ("make", "model"):
        value = title_case_name(value)
    if is_custom_key(key):
        new = replace(lot, custom={**lot.custom, key[len(CUSTOM_PREFIX) :]: value})
    elif key == "year":
        new = replace(lot, year=int(value))
    else:
        new = replace(lot, **{key: value})
    if field_text(new, key) == field_text(lot, key):
        raise ValueError(f"The lot already has {value!r} there.")
    title = update_title(
        lot.title, lot, title_fields, new, title_fields, prefixes(custom_fields)
    )
    desc = lot.desc
    label_for = labels(custom_fields)
    old_lines = desc_line_map(lot, desc_fields, label_for)
    new_lines = desc_line_map(new, desc_fields, label_for)
    if new_lines != old_lines:
        # As the form does: replace only intact generated lines; a line the
        # user edited stays as written.
        present = set(desc.splitlines())
        lines = [
            line
            for k, line in new_lines.items()
            if old_lines.get(k) in present
            or (k not in old_lines and not has_desc_line(desc, label_for[k]))
        ]
        desc = update_desc(desc, [], lines, replace_exact=list(old_lines.values()))
    return replace(new, title=title, desc=desc, title_fields=list(title_fields))
