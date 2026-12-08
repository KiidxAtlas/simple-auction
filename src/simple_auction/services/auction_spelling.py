"""Spell check of a whole auction: titles, descriptions and detail fields.

Correcting a detail field (make, model, ...) also brings that field's generated
title and description text up to date, in the same single save, using the rules
the lot form uses. Pending occurrences are carried through those changes, so a
typo repeated in generated text is asked about once, not again.
"""

from copy import deepcopy
from dataclasses import dataclass, replace
from difflib import SequenceMatcher
from pathlib import Path

from simple_auction.constants import TITLE_MAX_LENGTH
from simple_auction.models import Lot
from simple_auction.services import catalogue, storage
from simple_auction.services.image import lot_photo_files
from simple_auction.services.spelling import word_spans
from simple_auction.services.title_layout import (
    CUSTOM_PREFIX,
    DEFAULT_DESC_FIELDS,
    DEFAULT_FIELDS,
    desc_line_map,
    field_text,
    is_custom_key,
    labels,
    prefixes,
    update_desc_fields,
    update_title,
)

# Built-in detail fields whose words are checked. Shotgun choke fields count only
# on a shotgun (field_text), so hidden values are never checked. Serial numbers,
# owner, book number and other identifiers are never checked.
DETAIL_FIELDS = (
    "make",
    "model",
    "caliber",
    "gun_type",
    "barrel_length",
    "choke_size",
    "choke_type",
)
_NAMES = {"title": "Title", "desc": "Description"}
_NO_LIMIT = 10**9


@dataclass(frozen=True)
class Issue:
    number: int
    field: str
    start: int
    end: int
    word: str


def _stored(lot: Lot, field: str) -> str:
    """A field's stored text, offsets into which are used for replacements."""
    if is_custom_key(field):
        return lot.custom.get(field[len(CUSTOM_PREFIX) :], "")
    return getattr(lot, field) or ""


def _with(lot: Lot, field: str, text: str) -> Lot:
    if is_custom_key(field):
        custom = dict(lot.custom)
        custom[field[len(CUSTOM_PREFIX) :]] = text
        return replace(lot, custom=custom)
    return replace(lot, **{field: text})


def _units(text: str) -> int:
    # QLineEdit's maximum length counts UTF-16 code units, not Python code points.
    return len(text.encode("utf-16-le")) // 2


def _relocate(item: Issue, old: Lot, new: Lot, edit) -> Issue | None:
    """Where a still-pending occurrence sits in `new`, or None if its text was
    rewritten. `edit` is (field, start, end, length) for the one replacement made
    in this lot; anything else that changed (generated title and description
    text) is matched through the unchanged blocks around it."""
    before, after = _stored(old, item.field), _stored(new, item.field)
    if before == after:
        return item
    if edit is not None and edit[0] == item.field:
        _, start, end, length = edit
        if item.end <= start:
            moved = item
        elif item.start >= end:
            delta = length - (end - start)
            moved = replace(item, start=item.start + delta, end=item.end + delta)
        else:
            return None
    else:
        moved = None
        opcodes = SequenceMatcher(None, before, after, autojunk=False).get_opcodes()
        for tag, i1, i2, j1, _ in opcodes:
            if tag == "equal" and i1 <= item.start and item.end <= i2:
                shift = j1 - i1
                moved = replace(item, start=item.start + shift, end=item.end + shift)
                break
        if moved is None:
            return None
    return moved if after[moved.start : moved.end] == item.word else None


class Review:
    """One occurrence at a time; skipped occurrences do not alter the dictionary.

    Keyword arguments mirror the lot layout in Settings. With none given, the
    built-in layouts are used and only the built-in detail fields are checked.
    """

    def __init__(
        self,
        lots,
        checker,
        *,
        title_fields=None,
        desc_fields=None,
        custom_fields=None,
    ):
        self.checker = checker
        self.title_fields = list(
            DEFAULT_FIELDS if title_fields is None else title_fields
        )
        self.desc_fields = list(
            DEFAULT_DESC_FIELDS if desc_fields is None else desc_fields
        )
        self.custom_fields = list(custom_fields or [])
        self.labels = labels(self.custom_fields)
        self.prefix_for = prefixes(self.custom_fields)
        self.detail_fields = [
            *DETAIL_FIELDS,
            *(custom.key for custom in self.custom_fields),
        ]
        self.lots = {lot.lot_number: deepcopy(lot) for lot in lots}
        self.pending: list[Issue] = []
        for lot in sorted(lots, key=lambda lot: lot.lot_number):
            serial_words = {word.casefold() for _, _, word in word_spans(lot.serial)}
            for field in self.checked_fields:
                if not field_text(lot, field):
                    continue
                for start, end, word in word_spans(_stored(lot, field)):
                    if word.casefold() not in serial_words and not checker.correct(
                        word
                    ):
                        self.pending.append(
                            Issue(lot.lot_number, field, start, end, word)
                        )
        self.saved = 0
        self.total = len(self.pending)

    @property
    def checked_fields(self) -> list[str]:
        """Field keys checked, in the order they are reviewed for each lot."""
        return [*self.detail_fields, "title", "desc"]

    def label(self, field: str) -> str:
        return _NAMES.get(field) or self.labels[field]

    def value(self, number: int, field: str) -> str:
        return _stored(self.lots[number], field)

    @property
    def checked(self) -> int:
        """Occurrences already handled in this check, for the progress line."""
        return self.total - len(self.pending)

    def current(self):
        while self.pending and self.checker.correct(self.pending[0].word):
            self.pending.pop(0)
        return self.pending[0] if self.pending else None

    def skip(self):
        self.pending.pop(0)

    def ignore_all(self):
        """Ignore the current word for this session only: every occurrence in this
        check is skipped. Never changes text or the personal dictionary."""
        issue = self.current()
        if issue is None:
            return
        self.checker.ignore(issue.word)
        self.pending = [
            item for item in self.pending if not self.checker.correct(item.word)
        ]

    def add(self):
        issue = self.current()
        if self.checker.add(issue.word) is False:
            raise OSError("The dictionary could not be saved")

    def replace(self, text, save):
        issue = self.current()
        if issue is None:
            raise ValueError("No misspellings are left to replace")
        if not text.strip() or text == issue.word:
            raise ValueError("Choose or enter a different, nonempty replacement")
        old = self.lots[issue.number]
        source = _stored(old, issue.field)
        replacement = source[: issue.start] + text + source[issue.end :]
        if issue.field == "title" and _units(replacement) > TITLE_MAX_LENGTH:
            raise ValueError(
                f"The replacement would exceed the {TITLE_MAX_LENGTH}-character title limit. Choose a shorter replacement."
            )
        updated = _with(old, issue.field, replacement)
        if issue.field in self.detail_fields:
            updated = self._synced(old, updated)
        # Never advance or mutate the baseline until persistence succeeds.
        committed = save(deepcopy(old), updated)
        self._commit(
            issue, old, committed, (issue.field, issue.start, issue.end, len(text))
        )

    def _synced(self, old: Lot, new: Lot) -> Lot:
        """`new` with the generated title and description parts that depend on a
        changed detail field brought up to date, as the lot form does. Only
        parts that changed are rewritten, so manual wording is kept."""
        title = new.title
        if any(field_text(old, k) != field_text(new, k) for k in self.title_fields):
            title = update_title(
                old.title,
                old,
                self.title_fields,
                new,
                self.title_fields,
                self.prefix_for,
                max_length=_NO_LIMIT,
            )
            if _units(title) > TITLE_MAX_LENGTH and _units(title) > _units(old.title):
                raise ValueError(
                    f"Correcting this would make the generated title longer than the {TITLE_MAX_LENGTH}-character title limit. Shorten the title by hand first."
                )
        desc = new.desc
        old_lines = desc_line_map(old, self.desc_fields, self.labels)
        new_lines = desc_line_map(new, self.desc_fields, self.labels)
        if new_lines != old_lines:
            desc = update_desc_fields(
                old.desc,
                old_lines,
                new_lines,
                {k: self.labels[k] for k in self.desc_fields},
            )
        return replace(new, title=title, desc=desc)

    def _commit(self, issue: Issue, old: Lot, committed: Lot, edit) -> None:
        """Advance only after a successful save; carry the rest of the pending
        occurrences through the change, dropping any that were rewritten."""
        self.lots[issue.number] = committed
        self.saved += 1
        relocated = []
        for item in self.pending[1:]:
            if item.number != issue.number:
                relocated.append(item)
                continue
            moved = _relocate(item, old, committed, edit)
            if moved is not None:
                relocated.append(moved)
        self.pending = relocated


def load_local(workbook: Path, details: Path, photos: Path):
    lots = catalogue.load(workbook, details)
    for lot in lots:
        lot.photos = lot_photo_files(lot.lot_number, photos)
    return lots


def save_local(workbook, details, photos, expected, updated):
    """Reject changed/deleted lots; serialize comparison and existing safe save."""
    with storage.lock:
        current = next(
            (
                lot
                for lot in load_local(workbook, details, photos)
                if lot.lot_number == expected.lot_number
            ),
            None,
        )
        if current != expected:
            raise ValueError(
                "This lot changed or was deleted. Close this review and reopen it before saving."
            )
        paths, removed = catalogue.save(
            workbook, details, photos, updated, photos_changed=False
        )
        return replace(updated, photos=paths), removed
