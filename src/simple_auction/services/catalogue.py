"""Coordinate the workbook, sidecar and photos as one recoverable save."""

import logging
from copy import deepcopy
from pathlib import Path

from simple_auction.models import Lot
from simple_auction.services import (
    excel,
    image,
    lot_details,
    photo_state,
    recovery,
    storage,
)

log = logging.getLogger(__name__)


class CatalogueReadError(ValueError):
    """A catalogue cannot safely be opened for editing."""


def _recover_for_read(workbook: Path) -> None:
    try:
        storage.recover(storage.journal_path(workbook))
    except (storage.RecoveryError, OSError) as e:
        log.exception("Cannot recover catalogue %s", workbook)
        raise CatalogueReadError(str(e)) from e


def load(workbook: Path, details: Path) -> list[Lot]:
    with storage.lock:
        _recover_for_read(workbook)
        if not workbook.exists():
            return []
        try:
            lots = excel.load_auction(workbook)
            lot_details.fill(details, lots)
            return lots
        except Exception as e:
            log.exception("Cannot read catalogue %s", workbook)
            raise CatalogueReadError(str(e)) from e


def _commit(workbook: Path, changes: dict[Path, bytes | None]) -> None:
    try:
        storage.commit(changes, storage.journal_path(workbook))
    except PermissionError as e:
        # Only a workbook permission failure is plausibly an Excel lock. Other
        # destinations keep their actual error/path for the UI.
        failed_path = e.filename2 or e.filename
        if failed_path and Path(failed_path).resolve() == workbook.resolve():
            raise excel.ExcelLockedError(workbook) from e
        raise


def save(
    workbook: Path,
    details: Path,
    photos_dir: Path,
    lot: Lot,
    *,
    photos_changed: bool = True,
    expected_photos: photo_state.PhotoState | None = None,
) -> tuple[list[Path], dict[Path, bytes]]:
    """Commit a lot; a text-only save never replaces the stored photo list."""
    with storage.lock:
        storage.recover(storage.journal_path(workbook))
        # Validate sidecar before doing expensive image work or touching files.
        details_data = lot_details.prepare(details, [lot])
        workbook_data = excel.prepare_lot(workbook, lot)
        manifest = photo_state.manifest_path(details)
        expectations = photo_state.read_expectations(manifest)
        number = lot.lot_number
        current = photo_state.inspect(photos_dir, number, expectations.get(number, []))
        if photos_changed:
            if expected_photos is not None and (
                current.files != expected_photos.files
                or current.signature != expected_photos.signature
                or (expected_photos.available and not current.available)
            ):
                raise photo_state.PhotoConflict(
                    "Photos changed on disk. Reload saved photos before editing them again."
                )
            if current.missing:
                raise photo_state.PhotoConflict(current.warning(photos_dir.parent))
            changes, photos = image.prepare_photos(number, lot.photos, photos_dir)
        else:
            changes = {}
            photos = list(current.files)
        photo_files_changed = bool(changes)
        removed = {p: p.read_bytes() for p, data in changes.items() if data is None}
        if photos_changed and (photo_files_changed or number not in expectations):
            # First saves have no previous photo bytes in Version History.
            saved = {p: changes.get(p) or p.read_bytes() for p in photos}
            changes[recovery.photo_copy_path(details, number)] = (
                recovery.photo_copy(saved) if saved else None
            )
        if photos_changed or (number not in expectations and photos):
            names = [p.name for p in photos]
            if expectations.get(number) != names:
                expectations[number] = names
                changes[manifest] = photo_state.encode(expectations)
        previous = load(workbook, details)
        old = next((v for v in previous if v.lot_number == lot.lot_number), None)
        if old is not None and (
            photo_files_changed
            or any(
                getattr(old, k) != getattr(lot, k) for k in vars(old) if k != "photos"
            )
        ):
            old_photos = {p: p.read_bytes() for p in current.files}
            recovery.archive_local(
                details, "revision", [old], old_photos, workbook=workbook
            )
        changes[workbook] = workbook_data
        changes[details] = details_data
        _commit(workbook, changes)
        return photos, removed


def add(workbook: Path, details: Path, lots: list[Lot]) -> list[Lot]:
    with storage.lock:
        storage.recover(storage.journal_path(workbook))
        workbook_data, added = excel.prepare_add(workbook, lots)
        details_data = lot_details.prepare(details, added)
        if added:
            _commit(workbook, {workbook: workbook_data, details: details_data})
        return added


def delete(
    workbook: Path,
    details: Path,
    photos_dir: Path,
    numbers: set[int],
) -> dict[Path, bytes]:
    with storage.lock:
        storage.recover(storage.journal_path(workbook))
        details_data = lot_details.prepare_delete(details, numbers)
        workbook_data = excel.prepare_delete(workbook, numbers)
        manifest = photo_state.manifest_path(details)
        expectations = photo_state.read_expectations(manifest)
        for number in numbers:
            state = photo_state.inspect(
                photos_dir, number, expectations.get(number, [])
            )
            if state.missing:
                raise photo_state.PhotoConflict(state.warning(photos_dir.parent))
        removed = {
            p: p.read_bytes()
            for number in numbers
            for p in image.lot_photo_files(number, photos_dir)
        }
        saved = [v for v in load(workbook, details) if v.lot_number in numbers]
        recovery.archive_local(details, "lots", saved, removed, workbook=workbook)
        changes = dict.fromkeys(removed)
        for number in numbers:
            changes[recovery.photo_copy_path(details, number)] = None
        if numbers.intersection(expectations):
            changes[manifest] = photo_state.encode(
                {n: names for n, names in expectations.items() if n not in numbers}
            )
        changes[workbook] = workbook_data
        changes[details] = details_data
        _commit(workbook, changes)
        return removed


def restore(
    workbook: Path,
    details: Path,
    lots: list[Lot],
    photos: dict[Path, bytes],
) -> None:
    """Put deleted lots (and their photo files) back, as delete() undone."""
    with storage.lock:
        storage.recover(storage.journal_path(workbook))
        workbook_data, added = excel.prepare_add(workbook, lots)
        if len(added) != len(lots):
            raise ValueError("A lot with that number has been added since.")
        details_data = lot_details.prepare(details, added)
        if any(p.exists() for p in photos):
            raise ValueError(
                "A photo with that name already exists; nothing was overwritten."
            )
        changes: dict[Path, bytes | None] = dict(photos)
        manifest = photo_state.manifest_path(details)
        expectations = photo_state.read_expectations(manifest)
        for lot in added:
            number = lot.lot_number
            expectations[number] = [
                p.name
                for p in photos
                if image.lot_photo_index(number, p.name) is not None
            ]
            if expectations[number]:
                changes[recovery.photo_copy_path(details, number)] = (
                    recovery.photo_copy(
                        {
                            p: raw
                            for p, raw in photos.items()
                            if p.name in expectations[number]
                        }
                    )
                )
        changes[manifest] = photo_state.encode(expectations)
        changes[workbook] = workbook_data
        changes[details] = details_data
        _commit(workbook, changes)


def delete_auction(workbook: Path, details: Path, photos_dir: Path) -> None:
    """Archive all lots/photos durably before the transactional removal."""
    with storage.lock:
        lots = load(workbook, details)
        manifest = photo_state.manifest_path(details)
        expectations = photo_state.read_expectations(manifest)
        for lot in lots:
            number = lot.lot_number
            state = photo_state.inspect(
                photos_dir, number, expectations.get(number, [])
            )
            if state.missing:
                raise photo_state.PhotoConflict(state.warning(photos_dir.parent))
        photos = {
            p: p.read_bytes()
            for lot in lots
            for p in image.lot_photo_files(lot.lot_number, photos_dir)
        }
        recovery.archive_local(details, "auction", lots, photos, workbook=workbook)
        changes = dict.fromkeys(photos)
        for lot in lots:
            changes[recovery.photo_copy_path(details, lot.lot_number)] = None
        changes[workbook] = None
        changes[details] = None
        if manifest.exists():
            changes[manifest] = None
        _commit(workbook, changes)
        # Empty directories are not transaction data. Leave unknown files alone.
        if photos_dir.exists() and not any(photos_dir.iterdir()):
            photos_dir.rmdir()


class Cache:
    """Reuse unchanged auctions; file metadata invalidates external edits too."""

    def __init__(self) -> None:
        self._entries: dict[tuple[Path, Path], tuple[tuple, list[Lot]]] = {}

    def load(self, workbook: Path, details: Path) -> list[Lot]:
        with storage.lock:
            _recover_for_read(workbook)
            key = (workbook.resolve(), details.resolve())
            stamp = tuple(
                (p.stat().st_mtime_ns, p.stat().st_ctime_ns, p.stat().st_size)
                if p.exists()
                else None
                for p in key
            )
            entry = self._entries.get(key)
            if entry is None or entry[0] != stamp:
                entry = (stamp, load(workbook, details))
                self._entries[key] = entry
            return deepcopy(entry[1])
