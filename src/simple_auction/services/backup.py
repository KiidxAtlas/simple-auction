"""Portable, consistent backups and non-destructive, staged restores.

Callers must save drafts and stop local catalogue editing during create_backup.
A running host must supply its Database (Host.db); lock order matches migration:
Database.lock, then storage.lock. Remote client caches are never full backups.
"""

import hashlib
import json
import os
import shutil
import sqlite3
import stat
import tempfile
import zipfile
import zlib
from contextlib import closing, nullcontext
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from uuid import uuid4

from simple_auction.services import image, lot_details, photo_state, storage
from simple_auction.services.config import CONFIG_PATH, Config
from simple_auction.services.network import Database, Sharing

STATUS_PATH = CONFIG_PATH.with_name("last-backup.json")
AUTO_ROOT = CONFIG_PATH.with_name("automatic-backups")
MAX_FILES = 100_000
MAX_FILE_BYTES = 8 * 1024**3
MAX_TOTAL_BYTES = 50 * 1024**3
MAX_MANIFEST_BYTES = 8 * 1024**2
MAX_COMPRESSION_RATIO = 2000
_SKIP_DIRS = {"scratch", ".scratch", "__pycache__", ".cache", ".git"}


class BackupError(ValueError):
    """The operation cannot safely proceed; existing data is untouched."""


@dataclass(frozen=True)
class BackupResult:
    path: Path
    created_at: str
    file_count: int
    status_warning: str = ""


@dataclass(frozen=True)
class RestoreResult:
    destination: Path
    config_path: Path
    config: Config


def last_backup_status(path: Path | None = None) -> dict | None:
    path = path if path is not None else STATUS_PATH
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
        return value if isinstance(value, dict) else None
    except OSError, ValueError:
        return None


def _settings(config: Config) -> bytes:
    # Pairing codes are credentials too. Never read keyring or the environment.
    return replace(config, sharing=Sharing())._encode()


def _excluded(path: Path) -> bool:
    name = path.name.lower()
    return (
        name in _SKIP_DIRS
        or name == ".env"
        or name.startswith((".env.", "~$", ".removed-"))
        or name.endswith((".tmp", ".part", "~"))
    )


def _require_folder(root: Path) -> None:
    try:
        mode = root.lstat().st_mode
    except OSError as e:
        raise BackupError(f"Configured data folder is unavailable: {root}: {e}") from e
    if not stat.S_ISDIR(mode):
        raise BackupError(f"Data folder must be a real directory: {root}")


def _raise_walk_error(error: OSError) -> None:
    raise BackupError(f"Cannot read backup folder: {error}") from error


def _files(root: Path, other: Path | None, excluded: set[Path]):
    for folder, dirs, files in os.walk(
        root, followlinks=False, onerror=_raise_walk_error
    ):
        folder = Path(folder)
        kept = []
        for name in sorted(dirs):
            child = folder / name
            if _excluded(child) or child in excluded or child == other:
                continue
            if child.is_symlink():
                raise BackupError(f"Backups do not follow symbolic links: {child}")
            if name.startswith(".") and name.endswith(".transaction"):
                raise BackupError(
                    "Pending save recovery found. Reopen the catalogue before backing up."
                )
            kept.append(name)
        dirs[:] = kept
        for name in sorted(files):
            child = folder / name
            if _excluded(child) or child in excluded:
                continue
            if child.is_symlink() or not child.is_file():
                raise BackupError(f"Backups require regular files: {child}")
            yield child


def _copy_stream(source, target) -> tuple[int, str]:
    digest = hashlib.sha256()
    size = 0
    while chunk := source.read(1024 * 1024):
        size += len(chunk)
        if size > MAX_FILE_BYTES:
            raise BackupError("A file exceeds the backup size limit.")
        digest.update(chunk)
        target.write(chunk)
    return size, digest.hexdigest()


def _photos_archive_path(base: Path, photos: Path) -> Path:
    return (
        Path("base") / photos.relative_to(base)
        if photos.is_relative_to(base)
        else Path("photos")
    )


def _validate_shared_photos(db, entries, photos_archive_path):
    try:
        expected = Database.photo_expectations(db)
    except (sqlite3.Error, ValueError, TypeError, KeyError) as e:
        raise BackupError(f"Cannot verify shared photo references: {e}") from e
    for relative_path, digest in expected.items():
        entry = entries.get((photos_archive_path / relative_path).as_posix())
        if entry is None or entry["sha256"] != digest:
            problem = "missing" if entry is None else "corrupt"
            raise BackupError(
                f"Shared photo is {problem}: {relative_path.as_posix()}. "
                "Check the host’s Photos folder before backing up."
            )


def _validate_standalone_photos(archive, entries, config, photos_archive_path, scratch):
    data_root = Path("base/data")
    for name in entries:
        if not name.startswith("base/data/") or not name.endswith(".photos.json"):
            continue
        auction = Path(name).name.partition(" ")[0]
        if not auction.isascii() or not auction.isdecimal():
            continue
        auction = int(auction)
        expected_path = photo_state.manifest_path(
            lot_details.details_path(data_root, auction)
        )
        if name != expected_path.as_posix():
            continue
        # Decode the exact metadata we copied, not a second version from disk.
        staged = scratch / expected_path.name
        with archive.open(name) as source, staged.open("wb") as target:
            shutil.copyfileobj(source, target)
        try:
            expectations = photo_state.read_expectations(staged)
        except (OSError, ValueError) as e:
            raise BackupError(
                f"Cannot verify photo records for auction {auction}."
            ) from e
        finally:
            staged.unlink()
        folder = config.auction_photos_dir(auction).name
        for lot, filenames in expectations.items():
            for filename in filenames:
                if (photos_archive_path / folder / filename).as_posix() not in entries:
                    raise BackupError(
                        f"Saved photo is missing for auction {auction}, lot {lot}: {filename}. "
                        "Check the Photos folder before backing up."
                    )


def create_backup(
    config: Config,
    destination: Path,
    *,
    database=None,
    remote_client: bool = False,
    status_path: Path = STATUS_PATH,
) -> BackupResult:
    """Create a new ZIP, never replacing an existing file, including shared DB assets."""
    if remote_client or config.sharing.mode == "join":
        raise BackupError(
            "Full backups must be made on the host, not from a remote client cache."
        )
    if config.sharing.mode == "host" and database is None:
        raise BackupError(
            "A running host must supply its database for a consistent backup."
        )
    destination = Path(destination).absolute()
    if destination.exists() or destination.is_symlink():
        raise BackupError(
            "Choose a new backup filename; existing backups are never replaced."
        )
    base = config.base_dir.absolute()
    photos = config.photos_dir.absolute()
    if base.is_symlink() or photos.is_symlink():
        raise BackupError("Configured folders cannot be symbolic links.")
    base, photos = base.resolve(), photos.resolve()
    _require_folder(base)
    _require_folder(photos)
    photos_archive_path = _photos_archive_path(base, photos)
    photos_subfolder = (
        photos.relative_to(base)
        if photos != base and photos.is_relative_to(base)
        else None
    )
    if photos_subfolder is not None and any(
        _excluded(Path(p)) for p in photos_subfolder.parts
    ):
        raise BackupError(
            f"The configured Photos folder is in an excluded backup location: {photos}"
        )
    db_path = base / "data" / "shared.sqlite3"
    if database is not None and Path(database.path).resolve() != db_path:
        raise BackupError("The supplied database does not belong to these settings.")
    destination.parent.mkdir(parents=True, exist_ok=True)
    created = datetime.now(UTC).isoformat()
    entries = {}
    total = 0
    with tempfile.TemporaryDirectory(prefix="simple-auction-backup-") as scratch:
        scratch = Path(scratch)
        archive = scratch / "backup.zip"
        with (
            database.lock if database is not None else nullcontext(),
            storage.lock,
            zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED, allowZip64=True) as out,
        ):
            excluded = {
                destination.resolve(),
                scratch.resolve(),
                status_path.resolve(),
            }
            db_related = {
                db_path,
                Path(str(db_path) + "-wal"),
                Path(str(db_path) + "-shm"),
                Path(str(db_path) + "-journal"),
            }
            for label, root, other in (
                ("base", base, None),
                ("photos", photos, base),
            ):
                # Equal or nested roots need one traversal, preserving all base paths.
                if label == "photos" and photos.is_relative_to(base):
                    continue
                for path in _files(root, other, excluded):
                    if path in db_related:
                        continue
                    name = f"{label}/{path.relative_to(root).as_posix()}"
                    with (
                        path.open("rb") as source,
                        out.open(name, "w", force_zip64=True) as target,
                    ):
                        size, digest = _copy_stream(source, target)
                    entries[name] = {"size": size, "sha256": digest}
                    total += size
                    if total > MAX_TOTAL_BYTES or len(entries) > MAX_FILES:
                        raise BackupError(
                            "Backup exceeds the archive size or file count limit."
                        )
            if db_path.exists():
                snapshot = scratch / "shared.sqlite3"
                with (
                    closing(
                        sqlite3.connect(db_path.as_uri() + "?mode=ro", uri=True)
                    ) as source,
                    closing(sqlite3.connect(snapshot)) as target,
                ):
                    source.backup(target)
                    if target.execute("PRAGMA integrity_check").fetchone() != ("ok",):
                        raise BackupError("Shared database failed its integrity check.")
                    _validate_shared_photos(target, entries, photos_archive_path)
                with (
                    snapshot.open("rb") as source,
                    out.open(
                        "base/data/shared.sqlite3", "w", force_zip64=True
                    ) as target,
                ):
                    size, digest = _copy_stream(source, target)
                entries["base/data/shared.sqlite3"] = {
                    "size": size,
                    "sha256": digest,
                }
                total += size
            else:
                _validate_standalone_photos(
                    out, entries, config, photos_archive_path, scratch
                )
            raw = _settings(config)
            out.writestr("settings.json", raw)
            entries["settings.json"] = {
                "size": len(raw),
                "sha256": hashlib.sha256(raw).hexdigest(),
            }
            if total + len(raw) > MAX_TOTAL_BYTES or len(entries) > MAX_FILES:
                raise BackupError(
                    "Backup exceeds the archive size or file count limit."
                )
            manifest = {
                "format": 1,
                "created_at": created,
                "photos_in_base": photos == base,
                "files": entries,
            }
            if photos_subfolder is not None:
                manifest["photos_subfolder"] = photos_subfolder.as_posix()
            manifest_raw = json.dumps(manifest).encode("utf-8")
            if len(manifest_raw) > MAX_MANIFEST_BYTES:
                raise BackupError("Backup manifest exceeds the size limit.")
            out.writestr("manifest.json", manifest_raw)
        # Exclusive create preserves any file created by another process meanwhile.
        try:
            with destination.open("xb") as target, archive.open("rb") as source:
                try:
                    shutil.copyfileobj(source, target)
                    target.flush()
                    os.fsync(target.fileno())
                except BaseException:
                    destination.unlink(missing_ok=True)
                    raise
        except FileExistsError as e:
            raise BackupError("The backup filename is already in use.") from e
    return _record_backup(destination, created, len(entries), status_path)


def _record_backup(path, created, file_count, status_path) -> BackupResult:
    warning = ""
    try:
        storage.atomic_write(
            status_path,
            json.dumps(
                {"path": str(path), "created_at": created, "file_count": file_count}
            ).encode("utf-8"),
        )
    except OSError as e:
        warning = (
            f"Backup created, but local last-backup status could not be saved: {e}"
        )
    return BackupResult(path, created, file_count, warning)


def automatic_folder(config: Config, root: Path) -> Path:
    paths = [config.base_dir.resolve(), config.photos_dir.resolve()]
    key = hashlib.sha256(json.dumps([os.path.normcase(str(p)) for p in paths]).encode())
    return root / key.hexdigest()[:24]


def automatic_due(config: Config, now: datetime, root: Path) -> bool:
    if config.sharing.mode == "join":
        return False
    folder = automatic_folder(config, root)
    day = now.astimezone(UTC).date().isoformat()
    return not any(p.is_file() for p in folder.glob(f"{day}-*.zip"))


def create_automatic_backup(
    config: Config,
    *,
    database=None,
    now: datetime | None = None,
    root: Path | None = None,
    status_path: Path | None = None,
) -> BackupResult | None:
    """Make at most one scheduled snapshot per UTC day per data-root pair."""
    now = now if now is not None else datetime.now(UTC)
    root = root if root is not None else AUTO_ROOT
    status_path = status_path if status_path is not None else STATUS_PATH
    if not automatic_due(config, now, root):
        return None
    folder = automatic_folder(config, root).resolve()
    if any(
        folder.is_relative_to(p.resolve()) for p in (config.base_dir, config.photos_dir)
    ):
        raise BackupError("Automatic backups must be outside both working folders.")
    folder.mkdir(parents=True, exist_ok=True)
    day = now.astimezone(UTC).date().isoformat()
    destination = folder / f"{day}-{uuid4().hex}.zip"
    # Publish only finished snapshots. An interrupted attempt cannot suppress retries.
    with tempfile.TemporaryDirectory(prefix=".pending-", dir=folder) as scratch:
        pending = Path(scratch) / "backup.zip"
        result = create_backup(
            config,
            pending,
            database=database,
            status_path=Path(scratch) / "status.json",
        )
        pending.rename(destination)
    return _record_backup(
        destination, result.created_at, result.file_count, status_path
    )


def _safe_relative_path(name: str) -> bool:
    return (
        bool(name)
        and not any(c in name for c in ("\\", ":", "\x00"))
        and not PurePosixPath(name).is_absolute()
        and not any(p in {".", "..", ""} for p in name.split("/"))
    )


def _validate_archive(archive: zipfile.ZipFile) -> dict:
    infos = archive.infolist()
    if len(infos) > MAX_FILES + 1:
        raise BackupError("Too many archive entries.")
    names = set()
    folded_names = set()
    total = 0
    for info in infos:
        name = info.filename
        mode = info.external_attr >> 16
        if (
            not _safe_relative_path(name)
            or name in names
            or info.is_dir()
            or (stat.S_IFMT(mode) not in {0, stat.S_IFREG})
        ):
            raise BackupError(f"Unsafe archive entry: {name!r}")
        # Case-fold collisions are unsafe on Windows and default macOS volumes.
        if name.casefold() in folded_names:
            raise BackupError("Archive contains conflicting filenames.")
        folded_names.add(name.casefold())
        names.add(name)
        total += info.file_size
        if (
            info.flag_bits & 1
            or info.file_size > MAX_FILE_BYTES
            or total > MAX_TOTAL_BYTES
            or info.file_size > max(1, info.compress_size) * MAX_COMPRESSION_RATIO
        ):
            raise BackupError("Encrypted or oversized archive entry.")
    if not {"manifest.json", "settings.json"} <= names:
        raise BackupError("Not a Simple Auction full backup.")
    if archive.getinfo("manifest.json").file_size > MAX_MANIFEST_BYTES:
        raise BackupError("Backup manifest is too large.")
    manifest = json.loads(archive.read("manifest.json"))
    if (
        not isinstance(manifest, dict)
        or manifest.get("format") != 1
        or type(manifest.get("photos_in_base")) is not bool
    ):
        raise BackupError("Unsupported backup format.")
    files = manifest.get("files")
    if not isinstance(files, dict) or set(files) != names - {"manifest.json"}:
        raise BackupError("Backup contents do not match the manifest.")
    if "photos_subfolder" in manifest:
        nested = manifest["photos_subfolder"]
        if (
            not isinstance(nested, str)
            or not _safe_relative_path(nested)
            or manifest["photos_in_base"]
            or any(name.startswith("photos/") for name in files)
        ):
            raise BackupError("Invalid nested Photos folder in backup.")
    for name, record in files.items():
        if name != "settings.json" and not name.startswith(("base/", "photos/")):
            raise BackupError("Unexpected backup content.")
        if (
            not isinstance(record, dict)
            or type(record.get("size")) is not int
            or record["size"] != archive.getinfo(name).file_size
            or not isinstance(record.get("sha256"), str)
            or len(record["sha256"]) != 64
        ):
            raise BackupError("Invalid backup file metadata.")
    return manifest


def automatic_photo_copy(
    config: Config, auction: int, number: int, names: set[str]
) -> dict[str, bytes]:
    """Read only the matching lot from this folder pair's automatic backups."""
    root = automatic_folder(config, AUTO_ROOT)
    folder = (
        _photos_archive_path(config.base_dir.resolve(), config.photos_dir.resolve())
        / config.auction_photos_dir(auction).name
    )
    for path in sorted(root.glob("*.zip"), reverse=True):
        try:
            with zipfile.ZipFile(path) as archive:
                records = _validate_archive(archive)["files"]
                saved = {
                    Path(k).name
                    for k in records
                    if Path(k).parent == folder
                    and image.lot_photo_index(number, Path(k).name) is not None
                }
                if saved != names:
                    continue
                result = {}
                for name in names:
                    key = (folder / name).as_posix()
                    raw = archive.read(key)
                    if hashlib.sha256(raw).hexdigest() != records[key]["sha256"]:
                        raise BackupError("Invalid photo checksum")
                    result[name] = raw
                return result
        except OSError, ValueError, zipfile.BadZipFile:
            continue
    return {}


def restore_backup(source: Path, destination: Path) -> RestoreResult:
    """Validate and restore to an empty folder. Never activate or change current data."""
    destination = Path(destination).absolute()
    if destination.is_symlink() or (
        destination.exists()
        and (not destination.is_dir() or any(destination.iterdir()))
    ):
        raise BackupError("Restore requires a new or empty destination folder.")
    destination.parent.mkdir(parents=True, exist_ok=True)
    scratch = Path(tempfile.mkdtemp(prefix=".auction-restore-", dir=destination.parent))
    try:
        with zipfile.ZipFile(source) as archive:
            manifest = _validate_archive(archive)
            for name, record in manifest["files"].items():
                target = scratch / name
                target.parent.mkdir(parents=True, exist_ok=True)
                with archive.open(name) as incoming, target.open("xb") as outgoing:
                    size, digest = _copy_stream(incoming, outgoing)
                if size != record["size"] or digest != record["sha256"]:
                    raise BackupError(f"Backup checksum mismatch: {name}")
        config, _ = Config._from_bytes((scratch / "settings.json").read_bytes())
        config.base_dir = destination / "base"
        if manifest["photos_in_base"]:
            photos_root = Path("base")
        elif "photos_subfolder" in manifest:
            photos_root = Path("base") / manifest["photos_subfolder"]
        else:
            photos_root = Path("photos")
        config.photos_dir = destination / photos_root
        config.sharing = (
            Sharing()
        )  # Never reconnect a restored copy to the original host.
        (scratch / "base").mkdir(exist_ok=True)
        (scratch / photos_root).mkdir(parents=True, exist_ok=True)
        config.save(scratch / "config.json")
        if destination.exists():
            destination.rmdir()  # Fails safely if it is no longer empty.
        scratch.rename(destination)
        return RestoreResult(destination, destination / "config.json", config)
    except (
        zipfile.BadZipFile,
        KeyError,
        TypeError,
        json.JSONDecodeError,
        RuntimeError,
        EOFError,
        zlib.error,
    ) as e:
        raise BackupError(f"Invalid backup: {e}") from e
    finally:
        if scratch.exists():
            shutil.rmtree(scratch)
