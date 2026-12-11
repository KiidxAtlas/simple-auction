"""Standalone photo expectations, stored independently of the Photos folder."""

import hashlib
import json
from dataclasses import dataclass
from pathlib import Path

from simple_auction.services import image, storage


class PhotoConflict(ValueError):
    """Saving these edits could discard photos not present in the editor."""


def manifest_path(details: Path) -> Path:
    return details.with_suffix(".photos.json")


def read_expectations(path: Path) -> dict[int, list[str]]:
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        if path.is_symlink():
            raise ValueError(f"Photo records link is broken: {path}") from None
        return {}
    try:
        data = json.loads(raw)
        if not isinstance(data, dict):
            raise TypeError
        records = {}
        for key, names in data.items():
            number = int(key)
            if (
                str(number) != key
                or number <= 0
                or not isinstance(names, list)
                or any(
                    not isinstance(name, str)
                    or image.lot_photo_index(number, name) is None
                    for name in names
                )
                or len(set(names)) != len(names)
            ):
                raise ValueError
            records[number] = names
        return records
    except (ValueError, TypeError) as error:
        raise ValueError(f"Invalid saved photo records: {path}") from error


def encode(records: dict[int, list[str]]) -> bytes:
    return json.dumps(records, sort_keys=True, indent=2).encode("utf-8")


@dataclass(frozen=True)
class PhotoState:
    files: tuple[Path, ...]
    signature: tuple[str, ...]
    missing: tuple[str, ...]
    available: bool

    def warning(self, root: Path) -> str:
        notes = []
        if not self.available:
            notes.append(
                f"Photos folder unavailable: {root}. Check Settings or reconnect the drive."
            )
        if self.missing:
            count = len(self.missing)
            subject = "1 saved photo is" if count == 1 else f"{count} saved photos are"
            notes.append(
                f"{subject} missing. Restore from a saved copy or check the Photos folder."
            )
        return "\n".join(notes)


def inspect(folder: Path, number: int, expected: list[str]) -> PhotoState:
    files = tuple(image.lot_photo_files(number, folder))
    names = {path.name for path in files}
    # Content, rather than timestamps/inodes, lets a failed transaction restore
    # exact bytes and retry without falsely reporting an external edit.
    hashes = tuple(hashlib.sha256(path.read_bytes()).hexdigest() for path in files)
    return PhotoState(
        files,
        hashes,
        tuple(name for name in expected if name not in names),
        folder.parent.is_dir(),
    )


def load(
    details: Path, folder: Path, number: int, *, learn: bool = False
) -> PhotoState:
    """Learn observed legacy files once; never learn an empty legacy photo set."""
    path = manifest_path(details)
    with storage.lock:
        records = read_expectations(path)
        state = inspect(folder, number, records.get(number, []))
        if learn and state.available and state.files and number not in records:
            records[number] = [photo.name for photo in state.files]
            storage.atomic_write(path, encode(records))
        return state
