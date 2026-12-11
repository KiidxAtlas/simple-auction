"""Which lot fields are written into the title and the description, in order.

The title is built around the user's own wording ("title"); the description
starts with one "Label: value" line per chosen field. Besides the built-in
lot fields, layouts may use custom fields defined in Settings; their keys are
"custom:<id>" and their values live in Lot.custom.
"""

import re
import uuid
from dataclasses import dataclass

from simple_auction.constants import TITLE_MAX_LENGTH
from simple_auction.models import Lot

FIELD_LABELS = {
    "make": "Make",
    "model": "Model",
    "caliber": "Caliber",
    "gun_type": "Type",
    "serial": "Serial number",
    "title": "Custom title text",
    "condition": "Condition",
    "ca_legality": "CA legality",
    "c_and_r": "C&R eligible",
    "year": "Year",
    "barrel_length": "Barrel length",
    "choke_size": "Choke size",
    "choke_type": "Choke type",
    "owner": "Owner",
    "book_no": "Book number",
}
# e.g. "Arsenal SAM7SF 7.62x39 Rifle SN: BE 53 1936 Excellent Condition LEGAL FOR CA"
DEFAULT_FIELDS = (
    "make",
    "model",
    "caliber",
    "gun_type",
    "title",
    "serial",
    "condition",
    "ca_legality",
    "c_and_r",
)
# Earlier built-in defaults; a saved layout that's exactly one of these is
# upgraded to DEFAULT_FIELDS (see Config).
LEGACY_DEFAULT_FIELDS = ("make", "model", "serial", "title", "condition")
PREVIOUS_DEFAULT_FIELDS = DEFAULT_FIELDS[:-1]  # before C&R was added
# Optional configured condition notes are added at the end separately
# (see listing.condition_desc), so condition isn't one of these fields.
# Earlier built-in defaults; a saved description layout that's exactly one of
# these is upgraded to DEFAULT_DESC_FIELDS (see Config), unless it was saved
# by a version that writes the desc_fields_configurable marker.
PREVIOUS_DEFAULT_DESC_FIELDS = ("make", "model", "caliber", "gun_type")
PRE_CHOKE_DEFAULT_DESC_FIELDS = ("caliber", "gun_type", "barrel_length")
DEFAULT_DESC_FIELDS = (
    "caliber",
    "gun_type",
    "barrel_length",
    "choke_size",
    "choke_type",
)
# Shotgun-only fields; blank for other Types so hidden values stay out of text.
SHOTGUN_ONLY_FIELDS = frozenset({"choke_size", "choke_type"})
DESC_EXCLUDED = frozenset({"title", "condition"})
CA_LEGALITY = ("N/A", "Legal for CA", "Not CA legal")
GUN_TYPES = ("Rifle", "Shotgun", "Handgun")


def is_shotgun_type(gun_type: str) -> bool:
    """Whether a Type names a shotgun, typed variants included ("Pump Shotgun").
    Only the Type decides, so a gauge in Caliber alone doesn't mark one."""
    return "shotgun" in gun_type.casefold()


CUSTOM_PREFIX = "custom:"
_CUSTOM_ID = re.compile(r"[a-z0-9]{1,32}")
MAX_CUSTOM_TEXT = 200


@dataclass(frozen=True)
class CustomField:
    """A field the user added in Settings: shown in the lot editor and
    usable in the title, written as "<prefix> <value>" (prefix optional)."""

    id: str
    label: str
    prefix: str = ""

    @property
    def key(self) -> str:
        return CUSTOM_PREFIX + self.id


def new_custom_id() -> str:
    return uuid.uuid4().hex[:12]


def is_custom_id(value: object) -> bool:
    return isinstance(value, str) and _CUSTOM_ID.fullmatch(value) is not None


def is_custom_key(key: object) -> bool:
    return (
        isinstance(key, str)
        and key.startswith(CUSTOM_PREFIX)
        and is_custom_id(key[len(CUSTOM_PREFIX) :])
    )


def custom_fields_from_json(data: object) -> list[CustomField]:
    """Validate the custom field definitions saved in config.json."""
    if data is None:
        return []
    if not isinstance(data, list):
        raise TypeError("custom_fields must be a list")
    fields = []
    for entry in data:
        if (
            not isinstance(entry, dict)
            or set(entry) - {"id", "label", "prefix"}
            or not is_custom_id(entry.get("id"))
            or not isinstance(entry.get("label"), str)
            or not entry["label"].strip()
            or len(entry["label"]) > MAX_CUSTOM_TEXT
            or not isinstance(entry.get("prefix", ""), str)
            or len(entry.get("prefix", "")) > MAX_CUSTOM_TEXT
        ):
            raise ValueError("custom_fields entries need an id and a label")
        fields.append(
            CustomField(entry["id"], entry["label"].strip(), entry.get("prefix", ""))
        )
    if len({f.id for f in fields}) != len(fields):
        raise ValueError("custom_fields ids must be unique")
    return fields


def custom_fields_to_json(fields: list[CustomField]) -> list[dict]:
    return [{"id": f.id, "label": f.label, "prefix": f.prefix} for f in fields]


def validate_values(values: object) -> dict[str, str]:
    """A lot's custom field values: {custom id: text}."""
    if not isinstance(values, dict) or any(
        not is_custom_id(k) or not isinstance(v, str) or len(v) > 100_000
        for k, v in values.items()
    ):
        raise ValueError("custom values must map field ids to text")
    return dict(values)


def validate(fields: object, custom: list[CustomField] | None = None) -> list[str]:
    """Check a layout. With `custom`, custom keys must also be defined there."""
    defined = None if custom is None else {f.key for f in custom}
    if (
        not isinstance(fields, list)
        or any(
            not isinstance(key, str)
            or not (
                key in FIELD_LABELS
                or (is_custom_key(key) and (defined is None or key in defined))
            )
            for key in fields
        )
        or len(set(fields)) != len(fields)
        or fields.count("title") != 1
    ):
        raise ValueError(
            "title_fields must contain unique known fields and Custom title text"
        )
    return list(fields)


def validate_desc(fields: object, custom: list[CustomField] | None = None) -> list[str]:
    """Check the description fields (unique, known, no title/condition)."""
    defined = None if custom is None else {f.key for f in custom}
    if (
        not isinstance(fields, list)
        or any(
            not isinstance(key, str)
            or key in DESC_EXCLUDED
            or not (
                key in FIELD_LABELS
                or (is_custom_key(key) and (defined is None or key in defined))
            )
            for key in fields
        )
        or len(set(fields)) != len(fields)
    ):
        raise ValueError("desc_fields must contain unique known fields")
    return list(fields)


def labels(custom: list[CustomField] = ()) -> dict[str, str]:
    """{field key: label} for every field, built-in and custom."""
    return dict(FIELD_LABELS) | {f.key: f.label for f in custom}


def prefixes(custom: list[CustomField]) -> dict[str, str]:
    """{title key: text written before the value} for custom fields."""
    return {f.key: f.prefix.strip() for f in custom}


def field_text(lot: Lot, key: str) -> str:
    """A field's plain value (empty for N/A CA legality, a lot that isn't
    C&R eligible, shotgun-only fields on a non-shotgun Type, or unknown fields)."""
    if is_custom_key(key):
        return lot.custom.get(key[len(CUSTOM_PREFIX) :], "").strip()
    if key in SHOTGUN_ONLY_FIELDS and not is_shotgun_type(lot.gun_type or ""):
        return ""
    value = getattr(lot, key, None)
    if key == "c_and_r":
        return "Yes" if value is True else ""
    text = "" if value is None else str(value).strip()
    return "" if key == "ca_legality" and text == "N/A" else text


def _single_line(value: str) -> str:
    return " ".join(value.split())


def _label(value: str) -> str:
    return _single_line(value).rstrip(": ")


def desc_line_map(
    lot: Lot, fields: list[str], label_for: dict[str, str]
) -> dict[str, str]:
    """{field key: "Make: Colt"} for each filled field, in layout order."""
    return {
        key: f"{_label(label_for.get(key, key))}: {_single_line(text)}"
        for key in fields
        if (text := field_text(lot, key))
    }


def desc_lines(lot: Lot, fields: list[str], label_for: dict[str, str]) -> list[str]:
    """The generated start of the description: "Make: Colt", one per filled field."""
    return list(dict.fromkeys(desc_line_map(lot, fields, label_for).values()))


def has_desc_line(desc: str, label: str) -> bool:
    """Whether the description has a "<label>: ..." line."""
    label = _label(label)
    return (
        bool(label)
        and re.search(
            rf"^[ \t]*{re.escape(label)}[ \t]*:", desc, re.MULTILINE | re.IGNORECASE
        )
        is not None
    )


def repair_description(
    text: str, generated_lines: dict[str, str], condition: str = "", note: str = ""
) -> str:
    """Repair only complete generated lines, in place, never restoring deletions.

    Compare label spacing and case flexibly, but require the entire value,
    including its case, so edited lines and appended notes remain manual.
    """

    def identity(line: str) -> tuple[str, str]:
        label, _, value = line.partition(":")
        return _label(label).casefold(), _single_line(value.lstrip(":"))

    owned = {identity(line): line for line in generated_lines.values()}
    if condition and note.strip():
        sentence = f"Condition: {condition}. {note.strip()}"
        owned[identity(sentence)] = sentence
    if not owned:
        return text

    result = []
    seen = set()
    for line in text.replace("\r\n", "\n").split("\n"):
        canonical = owned.get(identity(line)) if ":" in line else None
        if canonical is None:
            result.append(line)
        elif canonical not in seen:
            result.append(canonical)
            seen.add(canonical)
        elif result and not result[-1].strip():
            # Drop the separator belonging to the extra copy, not the prose.
            result.pop()
    return "\n".join(result)


def update_desc(
    desc: str,
    replace_labels: list[str],
    lines: list[str],
    *,
    replace_exact: list[str] | None = None,
) -> str:
    """Put generated lines above user prose.

    Editors can supply the exact lines they own, so partially edited or deleted
    lines are never mistaken for replaceable generated text.
    """
    rest = desc
    if replace_exact is not None:
        owned = set(replace_exact)
        rest = "\n".join(line for line in desc.split("\n") if line not in owned)
    else:
        unique = sorted({x for x in replace_labels if x}, key=len, reverse=True)
        if unique:
            alts = "|".join(re.escape(x) for x in unique)
            rest = re.sub(rf"^(?:{alts}):.*(?:\n|$)", "", rest, flags=re.MULTILINE)
    rest = re.sub(r"\n{3,}", "\n\n", rest).strip()
    head = "\n".join(dict.fromkeys(lines))
    return "\n\n".join(part for part in (head, rest) if part)


def update_desc_fields(
    text: str,
    old_lines: dict[str, str],
    new_lines: dict[str, str],
    new_labels: dict[str, str],
) -> str:
    """`text` with its intact generated field lines brought up to `new_lines`.

    `old_lines` maps field keys to the line last generated for them ("Make: Colt");
    `new_lines` is what they should be now, and `new_labels` the label of each
    key in `new_lines`. A line the user has edited or removed is left alone, and
    a field with no line yet gets one unless the label already appears.
    """
    text = repair_description(text, old_lines)
    present = set(text.splitlines())
    lines = [
        line
        for key, line in new_lines.items()
        if old_lines.get(key) in present
        or (key not in old_lines and not has_desc_line(text, new_labels[key]))
    ]
    updated = update_desc(text, [], lines, replace_exact=list(old_lines.values()))
    return repair_description(updated, new_lines)


# How titles are written, matching auction listings like
# "Arsenal SAM7SF 7.62x39 Rifle SN: BE 53 1936 Excellent Condition LEGAL FOR CA".
CA_TITLE_TEXT = {"Legal for CA": "LEGAL FOR CA", "Not CA legal": "NOT LEGAL FOR CA"}
PREVIOUS_CA_TITLE_TEXT = {"Legal for CA": "OK FOR CA", "Not CA legal": "NOT CA LEGAL"}
C_AND_R_TITLE_TEXT = "C&R"
# Fields that alone don't make a title (a lot with just a condition stays
# untitled until something describes the item).
_QUALIFIERS = frozenset({"condition", "ca_legality", "c_and_r"})


_SERIAL_LABELS = r"(?:S/?N\s*:\s*)+"


def _value(lot: Lot, key: str, prefix_for: dict[str, str], legacy: bool) -> str:
    """A field as written in the title. `legacy` is the older style
    ("S/N: X", plain condition and CA legality), recognised when replacing
    the generated parts of titles written before."""
    text = _single_line(field_text(lot, key))
    if not text:
        return ""
    if is_custom_key(key):
        prefix = _single_line(prefix_for.get(key, ""))
        return f"{prefix} {text}" if prefix else text
    if key == "serial":
        # A pasted identifier may already include the generated label.
        text = re.sub(rf"^{_SERIAL_LABELS}", "", text, flags=re.IGNORECASE) or text
        return f"S/N: {text}" if legacy else f"SN: {text}"
    if key == "barrel_length":
        return f"Barrel length: {text}"
    if key == "c_and_r":
        return C_AND_R_TITLE_TEXT
    if legacy:
        return text
    if key == "condition":
        return text if text.casefold().endswith("condition") else f"{text} Condition"
    if key == "ca_legality":
        return CA_TITLE_TEXT.get(text, text)
    return text


def _edge_pattern(key: str, part: str, end: bool) -> re.Pattern:
    """Match generated words across pasted whitespace, not inside other words."""
    pattern = r"\s+".join(map(re.escape, part.split()))
    if key == "serial":
        # Accept older labels, repeated labels and missing spaces after a colon.
        value = part.partition(":")[2]
        pattern = _SERIAL_LABELS + r"\s+".join(map(re.escape, value.split()))
    edge = rf"(?<!\S){pattern}\Z" if end else rf"\A{pattern}(?!\S)"
    return re.compile(edge, re.IGNORECASE)


def _strip(
    rest: str,
    lot: Lot,
    layout: list[str],
    prefix_for: dict[str, str],
    legacy: bool,
) -> tuple[str, set[str]]:
    """`rest` without the generated parts written for `lot` in `layout`, and
    the keys whose text was found. Parts are matched one at a time, so a
    part the user deleted doesn't stop the others being recognised."""
    pivot = layout.index("title")
    found = set()

    def parts(key: str) -> tuple[str, ...]:
        current = _value(lot, key, prefix_for, legacy)
        if not current:
            return ()
        if key == "c_and_r":
            return "C&R ELIGIBLE", current
        if not legacy:
            # Serial variants are handled by _edge_pattern.
            if key == "condition":
                return current, f"- {field_text(lot, key)}"
            if key == "ca_legality":
                return current, PREVIOUS_CA_TITLE_TEXT.get(lot.ca_legality, "")
        return (current,)

    def strip_side(text: str, keys: list[str], *, end: bool = False) -> str:
        """Read generated edges, never search through the user's middle text.

        Repeated labelled parts and multi-field blocks are recognisable copies.
        A lone repeated bare value is ambiguous (e.g. Make=Colt, 'Colt collection'
        as manual text), so leave it alone. Different fields may share a value.
        """
        variants = {key: parts(key) for key in keys}
        marked = {
            key
            for key in keys
            if key in {"serial", "condition", "ca_legality", "c_and_r", "barrel_length"}
            or (is_custom_key(key) and prefix_for.get(key, ""))
        }
        patterns = {
            key: [(p, _edge_pattern(key, p, end)) for p in values if p]
            for key, values in variants.items()
        }

        def take(value: str, match: re.Match) -> str:
            return (value[: match.start()] if end else value[match.end() :]).strip()

        first = True
        while text:
            candidate = text
            seen = set()
            for key in keys:
                for part, pattern in patterns[key]:
                    if match := pattern.search(candidate):
                        candidate = take(candidate, match)
                        seen.add(key)
                        # Do not swallow another field with the same wording.
                        shared = any(
                            part.casefold() == other.casefold()
                            for other_key in keys
                            if other_key != key
                            for other in variants[other_key]
                        )
                        if key in marked and not shared:
                            while True:
                                duplicate = next(
                                    (
                                        m
                                        for _, p in patterns[key]
                                        if (m := p.search(candidate))
                                    ),
                                    None,
                                )
                                if duplicate is None:
                                    break
                                candidate = take(candidate, duplicate)
                        break
            if not seen or (not first and len(seen) == 1 and not seen & marked):
                break
            text = candidate
            found.update(seen)
            first = False
        return text

    rest = strip_side(rest, layout[:pivot])
    tail = layout[pivot + 1 :]
    if legacy:
        # Older titles ended " - <suffix>", written as a whole.
        values = {k: v for k in tail if (v := _value(lot, k, prefix_for, True))}
        suffix = " ".join(values.values())
        if suffix and rest.casefold() == suffix.casefold():
            rest = ""
            found |= set(values)
        elif suffix and rest.casefold().endswith(f" - {suffix}".casefold()):
            rest = rest[: -len(suffix) - 3].strip()
            found |= set(values)
        return rest, found
    rest = strip_side(rest, list(reversed(tail)), end=True)
    return rest, found


def update_title(
    title: str,
    old: Lot,
    old_fields: list[str],
    new: Lot,
    fields: list[str],
    prefix_for: dict[str, str] | None = None,
    old_prefix_for: dict[str, str] | None = None,
    max_length: int = TITLE_MAX_LENGTH,
    restore_fields: tuple[str, ...] = (),
) -> str:
    """Replace only generated parts, retaining the user's words in between.

    `old` is the lot the title's generated parts were last written for. A
    part the user deleted from the title stays deleted until its value
    changes. `prefix_for` maps custom field keys to the text written before
    their value; `old_prefix_for` is what the current title was built with
    (defaults to `prefix_for`). Titles in the older style ("S/N:", a dash
    before the condition) are recognised and rewritten in the current one.
    `restore_fields` explicitly restores selected deleted parts without affecting
    the deletion-preserving behavior of other fields.
    """
    prefix_for = prefix_for or {}
    old_prefix_for = prefix_for if old_prefix_for is None else old_prefix_for
    rest = title.strip()
    layout = old.title_fields if old.title_fields is not None else old_fields
    attempts = [(layout, False), (layout, True)]
    if old.title_fields is None:
        attempts.append((list(LEGACY_DEFAULT_FIELDS), True))
    # The reading that removes the most generated text wins (the first on a
    # tie), so an older title isn't mistaken for a partial match.
    best = None
    for old_layout, legacy in attempts:
        stripped, found = _strip(rest, old, old_layout, old_prefix_for, legacy)
        if found and (best is None or len(stripped) < len(best[0])):
            best = (stripped, found, old_layout)
    rest, found, old_layout = best if best is not None else (rest, set(), layout)

    # A newly filled/enabled field may already be present at its generated edge
    # (for example after research or a pasted title). Adopt that copy instead of
    # inserting another one. Never reinterpret unchanged, deliberately deleted
    # fields, or consume manual wording after a recognised old value.
    adopt = [
        key
        for key in fields
        if key == "title"
        or (
            key not in found
            and (key not in old_layout or field_text(old, key) != field_text(new, key))
        )
    ]
    rest, _ = _strip(rest, new, adopt, prefix_for, False)

    def kept(key: str) -> str:
        """A part's new text, unless the user deleted it and it's unchanged."""
        text = _value(new, key, prefix_for, False)
        if (
            text
            and key not in found
            and key in old_layout
            and field_text(old, key) == field_text(new, key)
            and key not in restore_fields
        ):
            return ""
        return text

    pivot = fields.index("title")
    before = " ".join(filter(None, map(kept, fields[:pivot])))
    after_keys = fields[pivot + 1 :]
    after = " ".join(filter(None, map(kept, after_keys)))
    describes = any(kept(k) for k in after_keys if k not in _QUALIFIERS)
    base = " ".join(part for part in (before, rest) if part)
    # A condition alone should not create a title for an otherwise empty lot.
    if not base and not describes:
        return ""
    if not base:
        return after[:max_length]
    tail = f" {after}" if after else ""
    if len(tail) >= max_length:
        return (base + tail)[:max_length]
    return base[: max_length - len(tail)].rstrip() + tail
