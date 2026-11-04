"""Auto-generated listing text: make/model at the start, condition at the end."""

import re
from collections.abc import Iterable
from dataclasses import replace

from simple_auction.constants import TITLE_MAX_LENGTH
from simple_auction.models import Lot
from simple_auction.services.conditions import (
    LEGACY_DEFAULT_CONDITIONS,
    PREVIOUS_DEFAULT_CONDITIONS,
    ConditionOption,
)


def _any_of(names: Iterable[str]) -> str | None:
    """Regex alternation for condition names (longest first), or None."""
    unique = sorted({n for n in names if n}, key=len, reverse=True)
    return "|".join(re.escape(n) for n in unique) or None


def title_case_name(
    value: str, *, preserve: Iterable[str] = (), strip: bool = True
) -> str:
    """Capitalize word initials without damaging mixed-case codes or identifiers.

    Apostrophes inside words are not word starts (Owner's, not Owner'S).
    Existing capitals are intentional: ACP, AR-15 and McMillan stay intact.
    """
    value = value.strip() if strip else value
    protected = sorted({text for text in preserve if text}, key=len, reverse=True)
    initials = r"(?<![\w'’])[^\W\d_]"
    if protected:
        tokens = "|".join(re.escape(text) for text in protected)
        pattern = rf"(?P<keep>(?<!\w)(?:{tokens})(?!\w))|{initials}"
        return re.sub(
            pattern,
            lambda match: (
                match.group() if match.group("keep") else match.group().upper()
            ),
            value,
        )
    return re.sub(initials, lambda match: match.group().upper(), value)


def _strip_suffix(title: str, known: Iterable[str]) -> str:
    alts = _any_of(known)
    if alts:
        title = re.sub(rf"\s+-\s+(?:{alts})\s*$", "", title, flags=re.IGNORECASE)
    return title.strip()


def condition_title(title: str, condition: str, known: Iterable[str] = ()) -> str:
    """Append the condition (Colt 1911 -> Colt 1911 - Excellent), replacing any
    earlier one from `known`. The result is at most TITLE_MAX_LENGTH; the
    title text is trimmed to make room for the suffix if needed."""
    base = _strip_suffix(title, [*known, condition])
    if not base:
        return ""
    suffix = f" - {condition}" if condition else ""
    return base[: TITLE_MAX_LENGTH - len(suffix)].rstrip() + suffix


def untrimmed_title_length(
    title: str, condition: str, known: Iterable[str] = ()
) -> int:
    """How long the title would be with its suffix, before any trimming."""
    base = _strip_suffix(title, [*known, condition])
    if not base:
        return 0
    return len(base) + (len(f" - {condition}") if condition else 0)


def condition_desc(
    desc: str,
    condition: str,
    note: str,
    known: Iterable[str] = (),
    *,
    known_notes: Iterable[str] = (),
    claim_unmatched: bool = True,
) -> str:
    """Update generated condition wording without deleting surrounding prose.

    Only recognised note prefixes are replaceable. Unfamiliar wording may be a
    user's edit, so retain it rather than guessing where generated text ends.
    Existing condition lines stay in place, including text written after them.
    Only the first "Condition:" line is ours to replace; later lines are kept
    as written unless they repeat a recognised generated note.

    `claim_unmatched=False` says the previous condition wrote no generated
    sentence, so unfamiliar "Condition:" lines are the user's own. An
    unfamiliar first line is also never claimed while a recognised generated
    line exists elsewhere in the description. Callers that don't know this keep
    the default, which claims the first unfamiliar line.
    """
    # An empty configured note opts out of writing a sentence. Generated text
    # from a previous note is still removed; anything else is left untouched.
    opt_out = bool(condition) and not note.strip()
    alts = _any_of([*known, condition])
    line = "" if opt_out or not condition else f"Condition: {condition}. {note}".strip()
    notes = sorted(
        {
            text.strip()
            for text in [
                note,
                *known_notes,
                *(
                    option.note
                    for option in [
                        *PREVIOUS_DEFAULT_CONDITIONS,
                        *LEGACY_DEFAULT_CONDITIONS,
                    ]
                ),
            ]
            if text.strip()
        },
        key=len,
        reverse=True,
    )

    def generated_note(content: str) -> str | None:
        return next(
            (p for p in notes if content.casefold().startswith(p.casefold())), None
        )

    condition_re = rf"^Condition:[ \t]*(?:{alts})\.(?P<tail>[^\n]*)"
    found = False
    stripped = False
    claimable = claim_unmatched and not any(
        generated_note(m.group("tail").lstrip(" \t"))
        for m in re.finditer(condition_re, desc, flags=re.MULTILINE | re.IGNORECASE)
    )

    def replace_line(match: re.Match) -> str:
        nonlocal found, stripped
        tail = match.group("tail")
        content = tail.lstrip(" \t")
        generated = generated_note(content)
        if generated is not None:
            tail = content[len(generated) :]
            stripped = True
        elif found or opt_out or not claimable:
            return match.group(0)  # manual wording: leave exactly as written
        first = not found
        found = True
        if not first or not line:
            return tail.lstrip(" \t")
        separator = " " if tail and not tail[0].isspace() else ""
        return line + separator + tail

    if alts:
        desc = re.sub(
            condition_re,
            replace_line,
            desc,
            flags=re.MULTILINE | re.IGNORECASE,
        )
    if opt_out and not stripped:
        return desc  # nothing generated to remove: keep the saved text exactly
    base = re.sub(r"\n{3,}", "\n\n", desc).strip()
    if found or not line:
        return base
    return f"{base}\n\n{line}" if base else line


def has_condition_line(desc: str, names: Iterable[str]) -> bool:
    """Whether the description has the "Condition: <name>." sentence for
    any of `names`."""
    alts = _any_of(names)
    if not alts:
        return False
    line_re = rf"^Condition:\s*(?:{alts})\."
    return re.search(line_re, desc, re.MULTILINE | re.IGNORECASE) is not None


def find_option(options: list[ConditionOption], name: str) -> ConditionOption | None:
    return next((o for o in options if o.name.lower() == name.lower()), None)


_MAKE_MODEL_LINE = re.compile(r"^(?:Make|Model):.*(?:\n|$)", re.MULTILINE)


def title_prefix(make: str, model: str, serial: str) -> str:
    """The start of a title, in this order:
    "Remington" "870 Wingmaster" "A123456M" -> "Remington 870 Wingmaster S/N: A123456M"."""
    parts = [make.strip(), model.strip()]
    if serial.strip():
        parts.append(f"S/N: {serial.strip()}")
    return " ".join(part for part in parts if part)


def prefixed_title(
    title: str, old_prefix: str, make: str, model: str, serial: str
) -> str:
    """Start the title with make, model and serial, replacing the previous
    start (old_prefix) so editing them later doesn't stack up. Words typed
    after it, and the condition at the end, are kept."""
    new = title_prefix(make, model, serial)
    rest = title.strip()
    for prefix in sorted({old_prefix, new}, key=len, reverse=True):
        if prefix and rest.lower().startswith(prefix.lower()):
            rest = rest[len(prefix) :].strip()
            break
    return f"{new} {rest}".strip()


def make_model_desc(desc: str, make: str, model: str) -> str:
    """Put "Make: ..." and "Model: ..." lines at the top, replacing old ones."""
    rest = re.sub(r"\n{3,}", "\n\n", _MAKE_MODEL_LINE.sub("", desc)).strip()
    lines = [
        f"{label}: {value.strip()}"
        for label, value in (("Make", make), ("Model", model))
        if value.strip()
    ]
    head = "\n".join(lines)
    return "\n\n".join(part for part in (head, rest) if part)


def apply_condition(
    lot: Lot, options: list[ConditionOption], *, include_title: bool = True
) -> Lot:
    """Condition suffix on the title and sentence in the description.

    With no condition picked, the lot is left exactly as it is.
    A condition that's no longer in the list (renamed or removed in Settings)
    keeps its title suffix, and its description text is left alone.
    """
    if not lot.condition:
        return lot  # nothing picked yet: leave title and description alone
    known = [o.name for o in options]
    option = find_option(options, lot.condition)
    desc = lot.desc
    if option is not None:
        desc = condition_desc(
            lot.desc,
            option.name,
            option.note,
            known,
            known_notes=[o.note for o in options],
        )
    return replace(
        lot,
        title=condition_title(lot.title, lot.condition, known)
        if include_title
        else lot.title,
        desc=desc,
    )
