"""Persistent deletion history. Archives are committed before destructive file writes.

Local history lives beside the lot sidecars; shared history uses the host's own
transaction. No archived absolute paths are ever used as restore destinations.
"""

import base64
import json
import re
import shutil
import sqlite3
from contextlib import closing, contextmanager
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

from simple_auction.services import storage


def initialize(db):
    db.execute(
        "CREATE TABLE IF NOT EXISTS recovery (id TEXT PRIMARY KEY, created TEXT NOT NULL, kind TEXT NOT NULL, auction INTEGER NOT NULL, payload TEXT NOT NULL)"
    )


@contextmanager
def connect(folder):
    folder.mkdir(parents=True, exist_ok=True)
    try:
        with closing(sqlite3.connect(folder / "recovery.sqlite3")) as db, db:
            db.execute("PRAGMA synchronous=FULL")
            initialize(db)
            yield db
    except sqlite3.Error as e:
        raise ValueError(f"Recovery archive unavailable; operation stopped: {e}") from e


def archive(db, kind, auction, payload):
    identity = uuid4().hex
    db.execute(
        "INSERT INTO recovery VALUES (?,?,?,?,?)",
        (
            identity,
            datetime.now(UTC).isoformat(),
            kind,
            auction,
            json.dumps(payload, allow_nan=False),
        ),
    )
    return identity


def entries(db):
    return [
        dict(zip(("id", "created", "kind", "auction"), row, strict=True))
        for row in db.execute(
            "SELECT id,created,kind,auction FROM recovery ORDER BY created DESC"
        )
    ]


def get(db, identity):
    row = db.execute(
        "SELECT kind,auction,payload FROM recovery WHERE id=?", (identity,)
    ).fetchone()
    if row is None:
        raise ValueError("Recovery entry is missing")
    return row[0], row[1], json.loads(row[2])


def photo_data(photos):
    return {
        p.name: base64.b64encode(data).decode("ascii") for p, data in photos.items()
    }


def decode_photos(payload):
    result = {}
    for name, raw in payload.get("photos", {}).items():
        if not isinstance(name, str) or not re.fullmatch(
            r"[0-9]+(?:-[0-9]+)?\.jpe?g", name, re.IGNORECASE
        ):
            raise ValueError("Unsafe archived photo name")
        result[name] = base64.b64decode(raw, validate=True)
    return result


def archive_local(details, kind, lots, photos, *, workbook=None):
    candidate = details.stem.split(" ")[0]
    if not candidate.isdigit() and workbook is not None:
        candidate = workbook.stem
    # Nonstandard service callers can still export history, but cannot restore
    # without an unambiguous auction identity.
    auction = int(candidate) if candidate.isdigit() else 0
    records = []
    for lot in lots:
        data = asdict(lot)
        data.pop("photos")
        records.append(data)
    with connect(details.parent) as db:
        return archive(
            db, kind, auction, {"lots": records, "photos": photo_data(photos)}
        )


def list_local(config):
    with storage.lock, connect(config.data_dir) as db:
        return entries(db)


def restore_local(config, identity):
    from simple_auction.services import catalogue, excel, lot_details, network

    with storage.lock, connect(config.data_dir) as db:
        kind, auction, payload = get(db, identity)
        network.number(auction)
        if kind not in {"lots", "auction"}:
            raise ValueError(
                "Export previous revisions instead of replacing current work."
            )
        workbook = excel.auction_path(config.auctions_dir, auction)
        details = lot_details.details_path(config.data_dir, auction)
        storage.recover(storage.journal_path(workbook))
        if kind == "auction" and (workbook.exists() or details.exists()):
            raise ValueError(
                "Auction number is already in use; nothing was overwritten."
            )
        if kind == "lots" and not workbook.exists():
            raise ValueError("Restore the deleted auction first.")
        lots = [network.validated_lot(v) for v in payload["lots"]]
        numbers = {v.lot_number for v in lots}
        photos = decode_photos(payload)
        if kind == "lots" and any(
            int(name.split(".")[0].split("-")[0]) not in numbers for name in photos
        ):
            raise ValueError("Archived photo does not belong to the deleted lots")
        targets = {
            config.auction_photos_dir(auction) / name: raw
            for name, raw in photos.items()
        }
        catalogue.restore(workbook, details, lots, targets)
        return auction


def photo_copy_path(details: Path, number: int) -> Path:
    return details.with_suffix(".photo-copies") / f"{number}.json"


def photo_copy(photos: dict[Path, bytes]) -> bytes:
    return json.dumps({"photos": photo_data(photos)}).encode()


def _previous_photos(config, auction, number, names):
    from simple_auction.services import backup

    with connect(config.data_dir) as db:
        rows = db.execute(
            "SELECT kind,payload FROM recovery WHERE auction=? ORDER BY created DESC",
            (auction,),
        )
        for kind, encoded in rows:
            payload = json.loads(encoded)
            if not any(lot.get("lot_number") == number for lot in payload["lots"]):
                continue
            if kind != "revision":
                # The number may have been reused since a deletion.
                return {}
            if set(payload.get("photos", {})) == names:
                return decode_photos(payload)
    return backup.automatic_photo_copy(config, auction, number, names)


def restore_missing_photos(config, auction, number):
    """Fill recorded holes only. Never replace existing files or lot text."""
    from simple_auction.services import (
        catalogue,
        excel,
        image,
        lot_details,
        network,
        photo_state,
    )

    network.number(auction)
    network.number(number)
    if config.sharing.mode != "off" or (config.data_dir / "shared.sqlite3").exists():
        raise ValueError("Restore shared photos on the host from a backup.")
    workbook = excel.auction_path(config.auctions_dir, auction)
    details = lot_details.details_path(config.data_dir, auction)
    folder = config.auction_photos_dir(auction)
    with storage.lock:
        if not any(
            lot.lot_number == number for lot in catalogue.load(workbook, details)
        ):
            raise ValueError("This lot no longer exists.")
        expected = photo_state.read_expectations(
            photo_state.manifest_path(details)
        ).get(number, [])
        state = photo_state.inspect(folder, number, expected)
        if not state.available or folder.is_symlink():
            raise ValueError("Reconnect the original Photos folder before restoring.")
        if not state.missing:
            return state
        copy = photo_copy_path(details, number)
        if copy.exists():
            photos = decode_photos(json.loads(copy.read_bytes()))
        else:
            photos = _previous_photos(config, auction, number, set(expected))
            if any(photos.get(p.name) != p.read_bytes() for p in state.files):
                return state
        targets = {
            folder / name: photos[name] for name in state.missing if name in photos
        }
        if not targets:
            return state
        occupied = {image.lot_photo_index(number, p.name) for p in state.files}
        for path, raw in targets.items():
            index = image.lot_photo_index(number, path.name)
            if path.exists() or path.is_symlink() or index in occupied:
                raise ValueError("Photo filenames conflict; nothing was overwritten.")
            occupied.add(index)
            image.fit_saved(raw)
        storage.commit(targets, storage.journal_path(workbook))
        return photo_state.inspect(folder, number, expected)


def restore_lot_photos(config, identity, auction, number):
    """Copy a selected standalone revision's photos into an existing empty lot."""
    from simple_auction.services import (
        catalogue,
        excel,
        image,
        lot_details,
        network,
        photo_state,
    )

    network.number(auction)
    network.number(number)
    if config.sharing.mode != "off" or (config.data_dir / "shared.sqlite3").exists():
        raise ValueError(
            "For shared lots, export the snapshot and add its photos in the lot editor."
        )
    workbook = excel.auction_path(config.auctions_dir, auction)
    details = lot_details.details_path(config.data_dir, auction)
    folder = config.auction_photos_dir(auction)
    with storage.lock, connect(config.data_dir) as db:
        kind, saved_auction, payload = get(db, identity)
        if (
            kind != "revision"
            or auction != saved_auction
            or not any(lot.get("lot_number") == number for lot in payload["lots"])
        ):
            raise ValueError("Choose a saved revision of this lot.")
        if not any(
            lot.lot_number == number for lot in catalogue.load(workbook, details)
        ):
            raise ValueError("This lot no longer exists; nothing was restored.")
        if folder.is_symlink() or image.lot_photo_files(number, folder):
            raise ValueError(
                "The photo folder is linked or the lot already has photos; nothing was overwritten."
            )
        photos = {
            folder / name: raw
            for name, raw in decode_photos(payload).items()
            if image.lot_photo_index(number, name) is not None
        }
        if not photos:
            raise ValueError(
                "This revision has no photos for this lot. Try an older revision."
            )
        if len({p.name.casefold() for p in photos}) != len(photos) or any(
            p.exists() or p.is_symlink() for p in photos
        ):
            raise ValueError("Photo filenames conflict; nothing was overwritten.")
        for raw in photos.values():
            image.fit_saved(
                raw
            )  # Validate before writing; restore exact archived bytes.
        if not config.photos_dir.is_dir():
            raise ValueError(
                "The Photos folder is unavailable. Reconnect it before restoring."
            )
        manifest = photo_state.manifest_path(details)
        expectations = photo_state.read_expectations(manifest)
        # An older revision may contain fewer photos than the set that went
        # missing. Do not erase any surviving expectations in that case.
        expectations[number] = sorted(
            set(expectations.get(number, ())) | {p.name for p in photos}
        )
        storage.commit(
            {
                **photos,
                manifest: photo_state.encode(expectations),
                photo_copy_path(details, number): photo_copy(photos),
            },
            storage.journal_path(workbook),
        )
        return len(photos)


def export_snapshot(payload, destination):
    """Export text and photos into a new folder only, without overwriting work."""
    photos = decode_photos(payload)
    files = {Path(name): raw for name, raw in photos.items()}
    text = {k: v for k, v in payload.items() if k != "photos"}
    files[Path("snapshot.json")] = json.dumps(
        text, ensure_ascii=False, indent=2
    ).encode("utf-8")
    export_files(destination, files)
    return len(photos)


def export_local(config, identity, destination):
    with storage.lock, connect(config.data_dir) as db:
        _, _, payload = get(db, identity)
        return export_snapshot(payload, destination)


def export_files(destination: Path, files: dict[Path, bytes]) -> None:
    """Write copies into a folder that must not exist yet.

    Files are staged in a unique sibling folder and renamed into place only after
    the commit succeeds, so a failed copy leaves no folder behind and the export
    can be retried. An existing destination is never touched.
    """
    if destination.exists():
        raise FileExistsError(
            f"{destination.name} already exists; choose another parent folder"
        )
    staging = destination.with_name(f".{destination.name}.{uuid4().hex}.partial")
    staging.mkdir(parents=True)
    try:
        storage.commit(
            {staging / name: raw for name, raw in files.items()},
            staging / ".export.transaction",
        )
        if destination.exists():
            raise FileExistsError(
                f"{destination.name} already exists; choose another parent folder"
            )
        staging.rename(destination)
    except BaseException:
        shutil.rmtree(staging, ignore_errors=True)
        raise
