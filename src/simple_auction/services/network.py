"""Local sharing: one host owns a SQLite database and immutable photo files.

Clients never open the host's database directly. Every mutation checks the
record the editor originally opened, inside a serialized database transaction.
"""

import base64
import hashlib
import hmac
import io
import ipaddress
import json
import logging
import re
import secrets
import socket
import sqlite3
import threading
import time
from collections import deque
from contextlib import closing, contextmanager
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import ProxyHandler, Request, build_opener
from uuid import uuid4

from PIL import Image

from simple_auction.models import Lot
from simple_auction.services import (
    catalogue,
    excel,
    image,
    lot_details,
    numbering,
    offline,
    output,
    recovery,
    shipping,
    storage,
)

PORT = 8765
DISCOVERY_PORT = 8766
MAGIC = b"simple-auction-discover-v1"
MAX_BODY = 64 * 1024 * 1024
PHOTO_LIMIT = 40

log = logging.getLogger(__name__)

OFFLINE = "Not connected to the host. This needs the host computer; catalogue edits are kept on this computer and sync automatically once it is reachable."
NO_OFFLINE_COPY = "Not connected to the host yet. Connect once on the same network to keep a copy for working offline."


class NetworkError(shipping.ShippingError):
    """Sharing failed; the caller must keep its unsaved edits."""


class Unavailable(NetworkError):
    """The saved host is temporarily unreachable; rediscovery can help."""


class Conflict(NetworkError):
    """Another editor changed the same record."""


@dataclass
class Sharing:
    mode: str = "off"
    address: str = ""
    port: int = PORT
    code: str = ""
    share_id: str = ""

    def validate(self):
        if self.mode not in {"off", "host", "join"}:
            raise ValueError("Unknown sharing mode")
        if type(self.port) is not int or not 1024 <= self.port <= 65535:
            raise ValueError("Sharing port must be between 1024 and 65535")
        if any(
            not isinstance(v, str) for v in (self.address, self.code, self.share_id)
        ):
            raise ValueError("Invalid sharing settings")
        if self.mode != "off" and not valid_code(self.code):
            raise ValueError("Use the pairing code shown by the host")
        if self.mode == "join":
            endpoint(self.address, self.port)
        if self.share_id and not re.fullmatch(r"[a-f0-9]{32}", self.share_id):
            raise ValueError("Invalid host identity")


def new_code():
    return f"{secrets.randbelow(1_000_000):06d}"


def valid_code(code):
    # Keep already saved pairings valid when either computer updates first.
    return isinstance(code, str) and bool(
        re.fullmatch(r"(?:[0-9]{6}|[A-Za-z0-9_-]{16,64})", code)
    )


def pairing_code(code):
    """A stable six-digit display code, including for pre-update hosts."""
    if not valid_code(code):
        raise ValueError("Use the six-digit pairing code shown by the host")
    if re.fullmatch(r"[0-9]{6}", code):
        return code
    return f"{int(hashlib.sha256(code.encode()).hexdigest(), 16) % 1_000_000:06d}"


def private_address(address):
    try:
        ip = ipaddress.ip_address(address)
        return ip.version == 4 and (
            ip.is_loopback
            or any(
                ip in net
                for net in (
                    ipaddress.ip_network("10.0.0.0/8"),
                    ipaddress.ip_network("172.16.0.0/12"),
                    ipaddress.ip_network("192.168.0.0/16"),
                    ipaddress.ip_network("169.254.0.0/16"),
                )
            )
        )
    except ValueError:
        return False


def endpoint(address, port=PORT):
    address = address.strip()
    parsed = urlsplit(address if "://" in address else "http://" + address)
    if (
        parsed.scheme != "http"
        or parsed.username
        or parsed.password
        or parsed.path not in {"", "/"}
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError("Enter a local IPv4 address, such as 192.168.1.20")
    host = parsed.hostname
    if host == "localhost":
        host = "127.0.0.1"
    if not private_address(host):
        raise ValueError("Sharing connects only to local network IPv4 addresses")
    selected = parsed.port or port
    if not 1024 <= selected <= 65535:
        raise ValueError("Invalid host port")
    return f"http://{host}:{selected}"


def lot_data(lot):
    data = asdict(lot)
    data.pop("photos")
    return data


def validated_lot(data):
    if not isinstance(data, dict):
        raise TypeError("Invalid lot")
    # Older shared database records predate these optional fields.
    data = {
        "barrel_length": "",
        "caliber": "",
        "gun_type": "",
        "choke_size": "",
        "choke_type": "",
        "ca_legality": "N/A",
        "c_and_r": False,
        "title_fields": None,
        "custom": {},
        "dossier": {},
        **data,
    }
    fields = set(lot_data(Lot(1)))
    if (
        set(data) != fields
        or type(data["lot_number"]) is not int
        or data["lot_number"] < 1
    ):
        raise ValueError("Invalid lot fields")
    if data["year"] is not None and type(data["year"]) is not int:
        raise ValueError("Invalid lot year")
    if any(
        not isinstance(v, str) or len(v) > 100_000
        for k, v in data.items()
        if k
        not in {"year", "lot_number", "title_fields", "custom", "c_and_r", "dossier"}
    ):
        raise ValueError("Invalid lot text")
    if data["ca_legality"] not in {"N/A", "Legal for CA", "Not CA legal"}:
        raise ValueError("Invalid CA legality")
    if type(data["c_and_r"]) is not bool:
        raise ValueError("Invalid C&R flag")
    from simple_auction.services.title_layout import validate, validate_values

    if data["title_fields"] is not None:
        validate(data["title_fields"])
    data["custom"] = validate_values(data["custom"])
    from simple_auction.services import dossier

    dossier.validate(data["dossier"])
    return Lot(**data)


def batch_data(batch):
    return json.loads(shipping.encode(batch))


def as_batch(data):
    return shipping.decode(json.dumps(data, allow_nan=False).encode())


def shipping_key(auction):
    return shipping.batch_path(Path(), auction).stem


def number(value):
    if type(value) is not int or not 1 <= value <= 2_000_000_000:
        raise ValueError("Invalid auction or lot number")
    return value


def _shared_assets_path(identity):
    return Path(".shared") / identity


def _shared_photo_name(digest):
    if not isinstance(digest, str) or not re.fullmatch(r"[a-f0-9]{64}", digest):
        raise ValueError("Invalid photo identity")
    return digest + ".jpg"


class Database:
    def __init__(self, config):
        self.config = config
        self.path = config.data_dir / "shared.sqlite3"
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.lock = threading.RLock()
        try:
            self._initialize()
        except sqlite3.Error as e:
            raise NetworkError(
                f"Cannot open the shared database at {self.path}: {e}. Restore a backup; the app will not switch to stale spreadsheets."
            ) from e

    def _initialize(self):
        with self.connect() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS records (kind TEXT, key TEXT, data TEXT NOT NULL, PRIMARY KEY(kind,key));
                CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS exports (id TEXT PRIMARY KEY, batch TEXT NOT NULL, csv BLOB NOT NULL);
                CREATE TABLE IF NOT EXISTS photo_publications (
                    auction INTEGER, lot INTEGER, data TEXT NOT NULL,
                    PRIMARY KEY(auction, lot)
                );
            """)
            recovery.initialize(db)
            db.execute(
                "INSERT OR IGNORE INTO meta VALUES ('identity', ?)", (uuid4().hex,)
            )
            db.execute("INSERT OR IGNORE INTO meta VALUES ('revision', '0')")
            self.identity = db.execute(
                "SELECT value FROM meta WHERE key='identity'"
            ).fetchone()[0]
        self.assets = self.config.photos_dir / _shared_assets_path(self.identity)
        self._migrate()
        self._backfill_output()
        self._fix_photos()
        with self.connect() as db:
            for key, raw in db.execute("SELECT key,data FROM records WHERE kind='lot'"):
                self._queue_photos(db, int(key.split("/")[0]), json.loads(raw))
        self._publish_pending_photos()

    @contextmanager
    def connect(self):
        with closing(sqlite3.connect(self.path, timeout=10)) as db, db:
            yield db

    @contextmanager
    def transaction(self):
        with self.lock, self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            yield db

    @staticmethod
    def get(db, kind, key):
        row = db.execute(
            "SELECT data FROM records WHERE kind=? AND key=?", (kind, str(key))
        ).fetchone()
        return json.loads(row[0]) if row else None

    @staticmethod
    def put(db, kind, key, data):
        db.execute(
            "INSERT INTO records VALUES (?,?,?) ON CONFLICT(kind,key) DO UPDATE SET data=excluded.data",
            (kind, str(key), json.dumps(data, allow_nan=False)),
        )
        db.execute(
            "UPDATE meta SET value=CAST(value AS INTEGER)+1 WHERE key='revision'"
        )

    def _backfill_output(self):
        """Count lots saved before output tracking existed, once."""
        with self.transaction() as db:
            if db.execute("SELECT 1 FROM meta WHERE key='output'").fetchone():
                return
            for key, raw in db.execute(
                "SELECT key,data FROM records WHERE kind='lot'"
            ).fetchall():
                lot = Lot(**{k: v for k, v in json.loads(raw).items() if k != "photos"})
                self._set_output(db, int(key.split("/")[0]), lot)
            db.execute("INSERT INTO meta VALUES ('output','1')")

    def _fix_photos(self):
        """Bring shared photos up to the ProxiBid standard. Photos are stored
        under the hash of their bytes, so a fixed photo gets a new hash and
        the lots that use it are pointed at it."""
        with self.transaction() as db:
            fixed = {}
            for key, raw in db.execute(
                "SELECT key,data FROM records WHERE kind='lot'"
            ).fetchall():
                data = json.loads(raw)
                digests = data.get("photos", [])
                for digest in digests:
                    if digest not in fixed:
                        fixed[digest] = self._fit_asset(digest)
                updated = [fixed[digest] for digest in digests]
                if updated != digests:
                    self.put(db, "lot", key, {**data, "photos": updated})

    def _fit_asset(self, digest):
        """The hash of this photo once it meets the standard (its own hash if
        it already does, or cannot be read and is left alone)."""
        try:
            path = self.asset(digest)
            if not path.exists() or image.meets_standard(path):
                return digest
            with Image.open(io.BytesIO(path.read_bytes())) as img:
                return self.store_photo(image.conform(img))
        except OSError, ValueError:
            log.exception("Could not bring shared photo %s up to the standard", digest)
            return digest

    def _merge_output(self, db, rows):
        """Add history counted on a computer before it connected. The dates it
        was counted on are kept, and the earliest date wins. Only lots that
        still qualify on the host are added, so a lot that was deleted or
        cleared on the host is never brought back by an old local copy."""
        for stage, test in (
            ("started", output.is_started),
            ("info", output.is_info_filled),
        ):
            for row in rows.get(stage, []):
                entry = output.OutputLog.decode_row(row)
                lot_data = self.get(db, "lot", f"{entry.auction}/{entry.lot}")
                if lot_data is None:
                    continue
                lot = Lot(**{k: v for k, v in lot_data.items() if k != "photos"})
                if not test(lot):
                    continue
                key = f"{stage}/{entry.auction}/{entry.lot}"
                current = self.get(db, "output", key)
                if current is None or entry.at < datetime.fromisoformat(current["at"]):
                    self.put(
                        db,
                        "output",
                        key,
                        {
                            "at": entry.at.isoformat(),
                            "title": entry.title,
                            "gun_type": entry.gun_type,
                        },
                    )

    def _set_output(self, db, auction, lot):
        """Keep the started and info-filled records in step with the lot.
        The host stamps the time when a stage is first reached; a lot that
        leaves a stage (cleared) loses its record."""
        for stage, present in (
            ("started", output.is_started(lot)),
            ("info", output.is_info_filled(lot)),
        ):
            key = f"{stage}/{auction}/{lot.lot_number}"
            current = self.get(db, "output", key)
            if present and current is None:
                self.put(
                    db,
                    "output",
                    key,
                    {
                        "at": output.local_now().isoformat(),
                        "title": lot.title.strip(),
                        "gun_type": lot.gun_type.strip(),
                    },
                )
            elif not present and current is not None:
                db.execute("DELETE FROM records WHERE kind='output' AND key=?", (key,))
                self._bump(db)

    @staticmethod
    def _forget_output(db, auction, numbers):
        """Drop output records for deleted lots (all lots when numbers is None)."""
        if numbers is None:
            db.execute(
                "DELETE FROM records WHERE kind='output' AND (key LIKE ? OR key LIKE ?)",
                (f"started/{auction}/%", f"info/{auction}/%"),
            )
        else:
            for n in numbers:
                for stage in ("started", "info"):
                    db.execute(
                        "DELETE FROM records WHERE kind='output' AND key=?",
                        (f"{stage}/{auction}/{n}",),
                    )
        Database._bump(db)

    @staticmethod
    def _bump(db):
        db.execute(
            "UPDATE meta SET value=CAST(value AS INTEGER)+1 WHERE key='revision'"
        )

    def asset(self, digest):
        return self.assets / _shared_photo_name(digest)

    @staticmethod
    def photo_expectations(db):
        """Return expected photo paths (relative to Photos) and hashes in a snapshot."""
        tables = {
            name
            for (name,) in db.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }
        filenames = {}

        def collect(record):
            photos = record["photos"]
            if not isinstance(photos, list):
                raise TypeError("Invalid shared photo list")
            for digest in photos:
                filenames[_shared_photo_name(digest)] = digest

        if "records" in tables:
            for (raw,) in db.execute("SELECT data FROM records WHERE kind='lot'"):
                collect(json.loads(raw))
        if "photo_publications" in tables:
            for (raw,) in db.execute("SELECT data FROM photo_publications"):
                collect(json.loads(raw))
        if "recovery" in tables:
            for (raw,) in db.execute("SELECT payload FROM recovery"):
                for record in json.loads(raw)["records"]:
                    collect(record)
        if not filenames:
            return {}
        row = db.execute("SELECT value FROM meta WHERE key='identity'").fetchone()
        if not row or not re.fullmatch(r"[a-f0-9]{32}", row[0]):
            raise ValueError("Invalid shared database identity")
        folder = _shared_assets_path(row[0])
        return {folder / name: digest for name, digest in filenames.items()}

    def store_photo(self, raw):
        if len(raw) > 12 * 1024 * 1024:
            raise ValueError("Photo exceeds 12 MB")
        with Image.open(io.BytesIO(raw)) as img:
            if img.format != "JPEG":
                raise ValueError("Shared photos must be processed JPEG images")
            img.verify()
        digest = hashlib.sha256(raw).hexdigest()
        path = self.asset(digest)
        if not path.exists():
            storage.atomic_write(path, raw)
        return digest

    def _migrate(self):
        with self.transaction() as db:
            if db.execute("SELECT 1 FROM meta WHERE key='imported'").fetchone():
                return
            # Any unreadable source aborts the transaction, leaving originals intact.
            for auction in excel.list_auctions(self.config.auctions_dir):
                self.put(db, "auction", auction, {"number": auction})
                for lot in catalogue.load(
                    excel.auction_path(self.config.auctions_dir, auction),
                    lot_details.details_path(self.config.data_dir, auction),
                ):
                    photos = [
                        self.store_photo(p.read_bytes())
                        for p in image.lot_photo_files(
                            lot.lot_number, self.config.auction_photos_dir(auction)
                        )
                    ]
                    self.put(
                        db,
                        "lot",
                        f"{auction}/{lot.lot_number}",
                        {**lot_data(lot), "photos": photos},
                    )
            folder = self.config.data_dir / "shipping"
            for journal in folder.glob(".*.json.transaction"):
                storage.recover(journal)
            for path in folder.glob("*.json"):
                batch = shipping.load_batch(path)
                self.put(db, "shipping", shipping_key(batch.auction), batch_data(batch))
            db.execute("INSERT INTO meta VALUES ('imported','1')")

    def snapshot(self, db):
        auctions = {
            key: []
            for (key,) in db.execute("SELECT key FROM records WHERE kind='auction'")
        }
        for key, raw in db.execute(
            "SELECT key,data FROM records WHERE kind='lot' ORDER BY CAST(substr(key,instr(key,'/')+1) AS INTEGER)"
        ):
            auctions[key.split("/")[0]].append(json.loads(raw))
        batches = {
            key: json.loads(raw)["auction"]
            for key, raw in db.execute(
                "SELECT key,data FROM records WHERE kind='shipping'"
            )
        }
        revision = int(
            db.execute("SELECT value FROM meta WHERE key='revision'").fetchone()[0]
        )
        outputs = {"started": [], "info": []}
        for key, raw in db.execute(
            "SELECT key,data FROM records WHERE kind='output' ORDER BY key"
        ):
            stage, auction, lot = key.split("/")
            outputs[stage].append(
                {**json.loads(raw), "auction": int(auction), "lot": int(lot)}
            )
        return {
            "identity": self.identity,
            "revision": revision,
            "auctions": auctions,
            "shipping": batches,
            "output": outputs,
        }

    def _archive_recovery(self, db, kind, auction, records):
        photos = {
            self.asset(digest): self.asset(digest).read_bytes()
            for record in records
            for digest in record["photos"]
        }
        # Export names use lot-number ordering, never host filesystem paths.
        named = {
            Path(f"{image.image_name(record['lot_number'], i)}.jpg"): photos[
                self.asset(digest)
            ]
            for record in records
            for i, digest in enumerate(record["photos"])
        }
        return recovery.archive(
            db,
            kind,
            auction,
            {"records": records, "photos": recovery.photo_data(named)},
        )

    @staticmethod
    def _queue_photos(db, auction, record):
        # Commit the projection work with the record so a crash cannot lose it.
        db.execute(
            "INSERT INTO photo_publications VALUES (?,?,?) "
            "ON CONFLICT(auction,lot) DO UPDATE SET data=excluded.data",
            (auction, record["lot_number"], json.dumps(record)),
        )

    def _publish_pending_photos(self):
        pending = 0
        try:
            with self.connect() as db:
                for auction, lot, raw in db.execute(
                    "SELECT auction,lot,data FROM photo_publications"
                ).fetchall():
                    try:
                        self._publish_photos(auction, json.loads(raw))
                    except OSError, ValueError:
                        pending += 1
                        log.warning(
                            "Photo folder update still pending for auction %s lot %s",
                            auction,
                            lot,
                            exc_info=True,
                        )
                        continue
                    db.execute(
                        "DELETE FROM photo_publications WHERE auction=? AND lot=?",
                        (auction, lot),
                    )
        except sqlite3.Error:
            log.warning("Could not finish pending photo folder updates", exc_info=True)
            return max(1, pending)
        return pending

    def _publish_photos(self, auction, record):
        """Maintain user-facing copies; immutable shared assets remain authoritative."""
        folder = self.config.auction_photos_dir(auction)
        lot = record["lot_number"]
        journal = folder / f".{lot}.transaction"
        with storage.lock:
            storage.recover(journal)
            existing = image.lot_photo_files(lot, folder)
            wanted = {
                image.saved_photo_target(
                    folder / f"{image.image_name(lot, i)}.jpg", existing
                ): self.asset(digest)
                for i, digest in enumerate(record["photos"])
            }
            changes = {}
            for path, source in wanted.items():
                raw = source.read_bytes()
                if not path.exists() or path.read_bytes() != raw:
                    changes[path] = raw
            for path in existing:
                # Only remove app-published JPG copies; leave manually named variants alone.
                if path not in wanted and path.suffix == ".jpg":
                    changes[path] = None
            if changes:
                storage.commit(changes, journal)

    def dispatch(self, op, args):
        # Keep publication serialized with saves, but only publish committed data.
        with self.lock:
            result = self._dispatch(op, args)
            pending = self._publish_pending_photos()
            if op == "snapshot":
                result["photo_publication_pending"] = pending
                result["atomic_local_copy"] = True
            return result

    def _dispatch(self, op, args):
        with self.transaction() as db:
            if op == "snapshot":
                # A computer uploads its own history before reading the host's.
                if args.get("output"):
                    self._merge_output(db, args["output"])
                return self.snapshot(db)
            if op == "recovery_list":
                return recovery.entries(db)
            if op == "recovery_get":
                kind, auction, payload = recovery.get(db, args["id"])
                return {"kind": kind, "auction": auction, **payload}
            if op == "recovery_restore":
                kind, auction, payload = recovery.get(db, args["id"])
                number(auction)
                if kind not in {"lots", "auction"}:
                    raise ValueError(
                        "Export previous revisions instead of replacing current work."
                    )
                existing = self.get(db, "auction", auction)
                if kind == "auction" and existing is not None:
                    raise Conflict(
                        "Auction number is already in use; nothing was overwritten."
                    )
                if kind == "lots" and existing is None:
                    raise Conflict("Restore the deleted auction first.")
                records = payload["records"]
                for record in records:
                    lot = validated_lot(
                        {k: v for k, v in record.items() if k != "photos"}
                    )
                    if self.get(db, "lot", f"{auction}/{lot.lot_number}") is not None:
                        raise Conflict(
                            "Lot number is already in use; nothing was overwritten."
                        )
                    for digest in record["photos"]:
                        if not self.asset(digest).is_file():
                            raise ValueError(
                                "An archived photo is missing from the host"
                            )
                if kind == "auction":
                    self.put(db, "auction", auction, {"number": auction})
                for record in records:
                    self.put(db, "lot", f"{auction}/{record['lot_number']}", record)
                    self._queue_photos(db, auction, record)
                    self._set_output(
                        db,
                        auction,
                        validated_lot(
                            {k: v for k, v in record.items() if k != "photos"}
                        ),
                    )
                return auction
            if op == "photo":
                try:
                    raw = self.asset(args["hash"]).read_bytes()
                except FileNotFoundError:
                    raise NetworkError(
                        "A shared photo is missing from the host’s Photos folder. "
                        "Check the folder on the host or restore the missing photo from a backup."
                    ) from None
                return base64.b64encode(raw).decode()
            if op in {"new_auction", "new_lot"}:
                # Offline edits are replayed with a request identity: a retry
                # after a lost response returns the same record instead of
                # creating a duplicate.
                request = args.get("request")
                if request is None:
                    return self._create(db, op, args)
                if not isinstance(request, str) or not re.fullmatch(
                    r"[A-Za-z0-9-]{1,80}", request
                ):
                    raise ValueError("Invalid request identity")
                key = f"request:{request}"
                row = db.execute(
                    "SELECT value FROM meta WHERE key=?", (key,)
                ).fetchone()
                if row:
                    return json.loads(row[0])
                result = self._create(db, op, args)
                db.execute("INSERT INTO meta VALUES (?,?)", (key, json.dumps(result)))
                return result
            if op == "save_lot":
                auction = number(args["auction"])
                lot = validated_lot(args["lot"])
                key = f"{auction}/{lot.lot_number}"
                old = self.get(db, "lot", key)
                if old is None:
                    raise Conflict("This lot was deleted. Your edits have been kept.")
                photos = args["photos"]
                if not isinstance(photos, list) or len(photos) > PHOTO_LIMIT:
                    raise ValueError("Too many photos")
                hashes = [photo["hash"] for photo in photos]
                updated = {**lot_data(lot), "photos": hashes}
                # Check for a conflicting edit first: a replayed offline edit
                # may refer to photos of an earlier edit the host refused.
                if old != args["expected"] and old != updated:
                    raise Conflict(
                        "Someone else changed this lot. Your edits have been kept; reload the lot before saving again."
                    )
                self._receive_photos(photos)
                if old != updated:
                    self._archive_recovery(db, "revision", auction, [old])
                    self.put(db, "lot", key, updated)
                self._queue_photos(db, auction, updated)
                self._set_output(db, auction, lot)
                return updated
            if op == "copy_local_lot":
                auction = number(args["auction"])
                lot = validated_lot(args["lot"])
                key = f"{auction}/{lot.lot_number}"
                token = args["copy"]
                if not isinstance(token, str) or not re.fullmatch(
                    r"[a-f0-9]{32}", token
                ):
                    raise ValueError("Invalid auction copy identity")
                receipt = f"copy:{token}:{key}"
                row = db.execute(
                    "SELECT value FROM meta WHERE key=?", (receipt,)
                ).fetchone()
                if row:
                    return row[0] == "1"
                added = self.get(db, "lot", key) is None
                if added:
                    photos = args["photos"]
                    if not isinstance(photos, list) or len(photos) > PHOTO_LIMIT:
                        raise ValueError("Too many photos")
                    self._receive_photos(photos)
                    updated = {
                        **lot_data(lot),
                        "photos": [photo["hash"] for photo in photos],
                    }
                    if self.get(db, "auction", auction) is None:
                        self.put(db, "auction", auction, {"number": auction})
                    self.put(db, "lot", key, updated)
                    self._set_output(db, auction, lot)
                    self._queue_photos(db, auction, updated)
                db.execute(
                    "INSERT INTO meta VALUES (?,?)", (receipt, "1" if added else "0")
                )
                return added
            if op == "import_lots":
                auction = number(args["auction"])
                lots = [validated_lot(v) for v in args["lots"]]
                self.put(db, "auction", auction, {"number": auction})
                added = []
                for lot in lots:
                    key = f"{auction}/{lot.lot_number}"
                    if self.get(db, "lot", key) is None:
                        self.put(db, "lot", key, {**lot_data(lot), "photos": []})
                        self._set_output(db, auction, lot)
                        added.append(lot_data(lot))
                return added
            if op == "delete":
                auction = number(args["auction"])
                current = self.snapshot(db)["auctions"].get(str(auction))
                if current != args["expected"]:
                    raise Conflict(
                        "The auction changed while deleting. Refresh and try again."
                    )
                numbers = args["numbers"]
                selected = (
                    current
                    if numbers is None
                    else [
                        v
                        for v in current
                        if v["lot_number"] in {number(n) for n in numbers}
                    ]
                )
                self._archive_recovery(
                    db, "auction" if numbers is None else "lots", auction, selected
                )
                for record in selected:
                    self._queue_photos(db, auction, {**record, "photos": []})
                if numbers is None:
                    db.execute(
                        "DELETE FROM records WHERE kind='auction' AND key=?",
                        (str(auction),),
                    )
                    db.execute(
                        "DELETE FROM records WHERE kind='lot' AND key LIKE ?",
                        (f"{auction}/%",),
                    )
                else:
                    for n in numbers:
                        db.execute(
                            "DELETE FROM records WHERE kind='lot' AND key=?",
                            (f"{auction}/{number(n)}",),
                        )
                self._forget_output(
                    db,
                    auction,
                    None if numbers is None else [number(n) for n in numbers],
                )
                db.execute(
                    "UPDATE meta SET value=CAST(value AS INTEGER)+1 WHERE key='revision'"
                )
                return True
            if op in {
                "get_shipping",
                "save_shipping",
                "export_shipping",
                "export_selected_shipping",
            }:
                key = args["key"]
                if not isinstance(key, str) or not re.fullmatch(r"[a-f0-9]{24}", key):
                    raise ValueError("Invalid shipping auction")
                current = self.get(db, "shipping", key)
                if op == "get_shipping":
                    if current is None:
                        raise Conflict("Shipping auction is missing")
                    return current
                if op == "save_shipping":
                    updated = batch_data(as_batch(args["batch"]))
                    expected = args["expected"]
                    if shipping_key(updated["auction"]) != key:
                        raise ValueError("Shipping auction identity changed")
                    if current is None:
                        if expected is not None:
                            raise Conflict("This shipping auction was deleted")
                        if any(
                            p["exported_at"] or p["exported_file"]
                            for b in updated["buyers"]
                            for p in b["packages"]
                        ):
                            raise ValueError(
                                "New imports cannot contain an export history"
                            )
                    elif current != updated:
                        if expected is None:
                            raise Conflict(
                                "This auction already has shipping progress. Select it from the list."
                            )
                        expected = batch_data(as_batch(expected))
                        if any(
                            updated[k] != current[k] or expected[k] != current[k]
                            for k in ("version", "auction", "source")
                        ):
                            raise ValueError("Auction identity cannot be edited")
                        before = {b["id"]: b for b in expected["buyers"]}
                        after = {b["id"]: b for b in updated["buyers"]}
                        now = {b["id"]: b for b in current["buyers"]}
                        if before.keys() != after.keys() or now.keys() != after.keys():
                            raise Conflict("Buyer list changed; reload the auction")
                        merged = []
                        for buyer in current["buyers"]:
                            ident = buyer["id"]
                            new, base = after[ident], before[ident]
                            if new != base:
                                if buyer != base and buyer != new:
                                    raise Conflict(
                                        f"Someone else changed {buyer['name'] or 'this buyer'}. Your edits have been kept; reload before saving again."
                                    )
                                old_boxes = {p["id"]: p for p in buyer["packages"]}
                                new_boxes = {p["id"]: p for p in new["packages"]}
                                for ident, box in old_boxes.items():
                                    if (
                                        box["exported_at"]
                                        and new_boxes.get(ident) != box
                                    ):
                                        raise Conflict(
                                            "Exported packages cannot be changed"
                                        )
                                for ident, box in new_boxes.items():
                                    old_box = old_boxes.get(ident, {})
                                    if any(
                                        box[k] != old_box.get(k, "")
                                        for k in ("exported_at", "exported_file")
                                    ):
                                        raise ValueError(
                                            "Export history is managed by the host"
                                        )
                                if any(
                                    p["exported_at"] for p in buyer["packages"]
                                ) and any(
                                    new[k] != buyer[k]
                                    for k in (*shipping.ADDRESS_FIELDS, "pickup")
                                ):
                                    raise Conflict(
                                        "An exported buyer's address cannot be changed"
                                    )
                                merged.append(new)
                            else:
                                merged.append(buyer)
                        updated["buyers"] = merged
                    if current != updated:
                        self.put(db, "shipping", key, updated)
                    return updated
                if op == "export_selected_shipping" and not isinstance(
                    args.get("buyer_ids"), list
                ):
                    raise ValueError("Selected export requires a customer list")
                export_id = args["id"]
                if not isinstance(export_id, str) or not re.fullmatch(
                    r"[a-f0-9]{32}", export_id
                ):
                    raise ValueError("Invalid export identity")
                row = db.execute(
                    "SELECT batch,csv FROM exports WHERE id=?", (export_id,)
                ).fetchone()
                if row:
                    if row[0] != key:
                        raise ValueError("Export belongs to another auction")
                    return {
                        "batch": current,
                        "csv": base64.b64encode(row[1]).decode(),
                        "id": export_id,
                    }
                if current is None or current != args["expected"]:
                    raise Conflict(
                        "Shipping progress changed. Refresh before exporting."
                    )
                measurements = args["measurements"]
                if type(measurements) is not bool:
                    raise ValueError("Invalid export option")
                raw, batch = shipping.prepare_export(
                    as_batch(current),
                    f"shared:{export_id}",
                    include_measurements=measurements,
                    buyer_ids=args.get("buyer_ids"),
                )
                self.put(db, "shipping", key, batch_data(batch))
                db.execute("INSERT INTO exports VALUES (?,?,?)", (export_id, key, raw))
                return {
                    "batch": batch_data(batch),
                    "csv": base64.b64encode(raw).decode(),
                    "id": export_id,
                }
            if op == "download_export":
                ident = args["id"]
                row = db.execute(
                    "SELECT csv FROM exports WHERE id=?", (ident,)
                ).fetchone()
                if row is None:
                    raise ValueError("This export is not available on this host")
                return base64.b64encode(row[0]).decode()
            raise ValueError("Unknown sharing operation")

    def _receive_photos(self, photos):
        for photo in photos:
            digest = photo["hash"]
            path = self.asset(digest)
            if "data" in photo:
                raw = base64.b64decode(photo["data"], validate=True)
                if self.store_photo(raw) != digest:
                    raise ValueError("Photo identity does not match its contents")
            elif not path.is_file():
                raise ValueError("Photo is missing from the host")

    def _create(self, db, op, args):
        """Allocate a new auction or lot. A number chosen while offline is kept
        when it is still free; otherwise the host assigns the next one."""
        requested = args.get("number")
        if requested is not None:
            number(requested)
        if op == "new_auction":
            if requested is not None and self.get(db, "auction", requested) is None:
                auction = requested
            else:
                auctions = [
                    int(k)
                    for (k,) in db.execute(
                        "SELECT key FROM records WHERE kind='auction'"
                    )
                ]
                auction = numbering.next_auction(
                    auctions, self.config.step, self.config.start_at
                )
            self.put(db, "auction", auction, {"number": auction})
            return auction
        auction = number(args["auction"])
        if self.get(db, "auction", auction) is None:
            raise Conflict("This auction was deleted. Refresh the catalogue.")
        if (
            requested is not None
            and auction <= requested < auction + self.config.step
            and self.get(db, "lot", f"{auction}/{requested}") is None
        ):
            lot = Lot(requested)
        else:
            lots = [
                Lot(v["lot_number"])
                for v in self.snapshot(db)["auctions"][str(auction)]
            ]
            lot = Lot(numbering.next_lot(lots, auction, self.config.step))
        data = {**lot_data(lot), "photos": []}
        self.put(db, "lot", f"{auction}/{lot.lot_number}", data)
        return data


class Host:
    def __init__(self, config, code, port=PORT, *, bind="0.0.0.0", discovery=True):
        if not valid_code(code):
            raise ValueError("Invalid pairing code")
        self.db = Database(config)
        self.code = code
        self.pairing_code = pairing_code(code)
        self._auth_lock = threading.Lock()
        self._auth_failures = deque()
        self.name = socket.gethostname()
        self.closed = threading.Event()
        self.discovery_socket = None
        self.discovery_thread = None
        host = self

        class Handler(BaseHTTPRequestHandler):
            def setup(self):
                super().setup()
                self.connection.settimeout(10)

            def log_message(self, *args):
                pass  # Never log buyer data or pairing codes.

            def do_POST(self):
                status, result = 200, None
                try:
                    if (
                        self.path != "/rpc"
                        or not private_address(self.client_address[0])
                        or self.headers.get("Origin")
                    ):
                        raise ValueError("Only local app connections are supported")
                    status = host._authorize(
                        self.client_address[0], self.headers.get("Authorization", "")
                    )
                    if status != 200:
                        raw = json.dumps(
                            {
                                "error": (
                                    "Too many incorrect pairing attempts. Try again in a minute."
                                    if status == 429
                                    else "Pairing code does not match"
                                )
                            }
                        ).encode()
                        self.send_response(status)
                        self.send_header("Content-Type", "application/json")
                        self.send_header("Content-Length", str(len(raw)))
                        if status == 429:
                            self.send_header("Retry-After", "60")
                        self.end_headers()
                        self.wfile.write(raw)
                        return
                    if self.headers.get("Content-Type") != "application/json":
                        raise ValueError("Expected JSON request")
                    length = int(self.headers.get("Content-Length", "0"))
                    if not 0 < length <= MAX_BODY:
                        raise ValueError("Request exceeds sharing limit")
                    payload = json.loads(self.rfile.read(length))
                    if payload.get("identity") not in {None, "", host.db.identity}:
                        raise Conflict(
                            "This is a different host. Pair with it again in Settings."
                        )
                    result = host.db.dispatch(payload["op"], payload.get("args", {}))
                except Conflict as e:
                    status, result = 409, {"error": str(e)}
                except (
                    ValueError,
                    TypeError,
                    KeyError,
                    OSError,
                    shipping.ShippingError,
                ) as e:
                    status, result = 400, {"error": str(e)}
                except Exception:  # noqa: BLE001 - contain request failures without exposing host details
                    status, result = (
                        500,
                        {
                            "error": "The host could not complete the operation. Your edits have been kept."
                        },
                    )
                raw = json.dumps(result, allow_nan=False).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                try:
                    self.wfile.write(raw)
                except BrokenPipeError, ConnectionResetError:
                    pass

        class Server(ThreadingHTTPServer):
            allow_reuse_port = False

        self.server = Server((bind, port), Handler)
        self.server.daemon_threads = True
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        try:
            if discovery:
                self.discovery_socket = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                self.discovery_socket.bind(("0.0.0.0", DISCOVERY_PORT))
                self.discovery_socket.settimeout(0.3)
                self.discovery_thread = threading.Thread(
                    target=self._discover, daemon=True
                )
                self.discovery_thread.start()
            self.thread.start()
        except BaseException:
            self.closed.set()
            self.server.server_close()
            if self.discovery_socket:
                self.discovery_socket.close()
            raise

    def _authorize(self, peer, authorization):
        # Bound guessing against the shorter code and bound tracking memory.
        with self._auth_lock:
            now = time.monotonic()
            while self._auth_failures and self._auth_failures[0][0] <= now - 60:
                self._auth_failures.popleft()
            if (
                len(self._auth_failures) >= 100
                or sum(address == peer for _, address in self._auth_failures) >= 12
            ):
                return 429
            provided = authorization.encode("utf-8")
            if any(
                hmac.compare_digest(provided, ("Bearer " + code).encode())
                for code in {self.code, self.pairing_code}
            ):
                return 200
            self._auth_failures.append((now, peer))
            return 401

    def _discover(self):
        while not self.closed.is_set():
            try:
                data, peer = self.discovery_socket.recvfrom(1024)
                if data == MAGIC and private_address(peer[0]):
                    raw = json.dumps(
                        {
                            "name": self.name,
                            "port": self.port,
                            "identity": self.db.identity,
                        }
                    ).encode()
                    self.discovery_socket.sendto(raw, peer)
            except TimeoutError, OSError:
                continue

    def close(self):
        if self.closed.is_set():
            return
        self.closed.set()
        if self.discovery_socket:
            self.discovery_socket.close()
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)
        if self.discovery_thread:
            self.discovery_thread.join(timeout=1)


def find_hosts(timeout=1.5, *, destinations=None):
    found = {}
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        sock.bind(("0.0.0.0", 0))
        sock.settimeout(0.2)
        for address in destinations or ["255.255.255.255", "127.0.0.1"]:
            try:
                sock.sendto(MAGIC, (address, DISCOVERY_PORT))
            except OSError:
                continue
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                raw, peer = sock.recvfrom(2048)
                data = json.loads(raw)
                if (
                    not private_address(peer[0])
                    or not isinstance(data["name"], str)
                    or len(data["name"]) > 255
                    or not re.fullmatch(r"[a-f0-9]{32}", data["identity"])
                ):
                    continue
                address = endpoint(peer[0], data["port"])
                previous = found.get(data["identity"])
                if previous is None or "127.0.0.1" in previous["address"]:
                    found[data["identity"]] = {**data, "address": address}
            except OSError, ValueError, KeyError, TypeError:
                continue
    return list(found.values())


class Client:
    def __init__(self, address, code, *, identity="", cache=None, history=None):
        self.address = endpoint(address)
        self.code = code
        self.identity = identity
        self.cache = cache or Path()
        # Only a client given a cache folder keeps an offline copy; one-off
        # clients (such as Settings' connection test) must not write one.
        self._keeps_offline = cache is not None
        self.timeout = 12
        self._next_discovery = 0.0
        # Set while the host is unreachable: work continues from the saved
        # snapshot and the background poll reconnects, without blocking.
        self.offline = False
        # Returns this computer's own history to merge on the next snapshot.
        self.history = history

    def request(self, op, **args):
        if self.offline:
            raise Unavailable(OFFLINE)
        raw = json.dumps(
            {"op": op, "args": args, "identity": self.identity}, allow_nan=False
        ).encode()
        if len(raw) > MAX_BODY:
            raise NetworkError(
                "Too many photos for one save (64 MB limit). Use smaller images."
            )
        req = Request(
            self.address + "/rpc",
            data=raw,
            headers={
                "Authorization": "Bearer " + self.code,
                "Content-Type": "application/json",
            },
        )
        try:
            # LAN traffic must not go through configured corporate HTTP proxies.
            with build_opener(ProxyHandler({})).open(
                req, timeout=self.timeout
            ) as response:
                raw = response.read(MAX_BODY + 1)
                if len(raw) > MAX_BODY:
                    raise NetworkError("Host response is too large")
                return json.loads(raw)
        except HTTPError as e:
            if e.code == 401:
                raise NetworkError("Pairing code does not match the host") from None
            try:
                message = json.loads(e.read(4096))["error"]
            except ValueError, KeyError:
                message = f"Host returned error {e.code}"
            raise (Conflict if e.code == 409 else NetworkError)(message) from None
        except (URLError, TimeoutError, OSError) as e:
            raise Unavailable(
                "Host is unavailable. Reconnecting automatically; keep it awake with Simple Auction open. Your edits have been kept."
            ) from e
        except ValueError as e:
            raise NetworkError("The host sent an invalid response") from e

    def _upload(self):
        """This computer's output history, if it can be merged now. While
        edits made offline wait to be sent, it may name lots by numbers the
        host is about to change, so it waits as well (and the host's answer
        carries `pending`, telling the window not to adopt it)."""
        if not self.history:
            return {}, None
        store = self.store()
        if store is None:
            return {"output": self.history()}, None
        if store.pending():
            return {}, None
        numbers = store.history_numbers()
        rows = self.history()
        if numbers["auctions"] or numbers["lots"]:
            rows = offline.renumber_history(rows, numbers)
            return {"output": rows}, store
        return {"output": rows}, None

    def snapshot(self):
        """The host's catalogue, or the copy kept on this computer while the
        host is unreachable (then `offline` is set until a poll reconnects)."""
        if self.offline:
            return self._offline_view()
        try:
            return self._fetch()
        except Unavailable:
            store = self.store()
            if store is None or store.cached() is None:
                raise
            self.offline = True
            return self._offline_view()

    def _fetch(self):
        known_store = self.store()
        generation = known_store.generation() if known_store else None
        upload, renumbered = self._upload()
        try:
            result = self.request("snapshot", **upload)
        except NetworkError:
            # Reboots can change DHCP addresses. Only reconnect to the saved
            # database identity, then authenticate and verify before adopting it.
            if not self.identity or time.monotonic() < self._next_discovery:
                raise
            self._next_discovery = time.monotonic() + 15
            try:
                hosts = find_hosts(timeout=0.6)
            except OSError:
                raise Unavailable(
                    "Host is unavailable. Reconnecting automatically."
                ) from None
            for host in hosts:
                if host["identity"] != self.identity:
                    continue
                candidate = Client(
                    host["address"], self.code, identity=self.identity, cache=self.cache
                )
                candidate.timeout = self.timeout
                try:
                    result = candidate.request("snapshot", **upload)
                except Unavailable:
                    continue
                if result["identity"] != self.identity:
                    raise Conflict(
                        "This is a different host. Pair with it again in Settings."
                    )
                self.address = candidate.address
                break
            else:
                raise
        if self.identity and result["identity"] != self.identity:
            raise NetworkError("Host identity changed; pair again")
        self.identity = result["identity"]
        if renumbered is not None:
            renumbered.forget_history_numbers()
        store = self.store()
        if store is None:
            return result
        store.remember(result, generation)
        return store.view() or result

    # -- working offline ----------------------------------------------------

    def store(self):
        """Saved snapshot and queued edits for this host, once it is known."""
        if not self.identity or not self._keeps_offline:
            return None
        return offline.Store(self.cache / self.identity / "offline")

    def _offline_view(self):
        store = self.store()
        view = store.view() if store else None
        if view is None:
            raise Unavailable(NO_OFFLINE_COPY)
        return view

    def pending(self):
        store = self.store()
        return len(store.pending()) if store else 0

    def _direct(self):
        """Send now, unless offline or older edits must reach the host first."""
        store = self.store()
        return store is None or (not self.offline and not store.pending())

    def commit_lot(self, auction, lot, expected):
        """Save to the host, or queue the save on this computer while it is
        unreachable. Returns the record the host will hold."""
        if self._direct():
            try:
                return self.save_lot(auction, lot, expected)
            except Unavailable:
                if self.store() is None:
                    raise
                # The host may still have committed it: replaying the same
                # save is accepted as already applied.
                self.offline = True
        photos = []
        for path in lot.photos:
            raw, digest = self._photo_bytes(path, expected["photos"])
            self._cache_photo(digest, raw)
            photos.append(digest)
        if len(photos) > PHOTO_LIMIT:
            raise NetworkError("Too many photos")
        data = lot_data(validated_lot(lot_data(lot)))
        updated = {**data, "photos": photos}
        if updated != expected:
            self.store().add(
                {
                    "op": "save_lot",
                    "auction": number(auction),
                    "lot": data,
                    "photos": photos,
                    "expected": expected,
                }
            )
        return updated

    def new_auction(self, step, start_at=None):
        request = uuid4().hex
        if self._direct():
            try:
                return self.request("new_auction", request=request)
            except Unavailable:
                if self.store() is None:
                    raise
                self.offline = True
        view = self._offline_view()
        auction = numbering.next_auction(
            [int(a) for a in view["auctions"]], step, start_at
        )
        self.store().add({"op": "new_auction", "auction": auction, "request": request})
        return auction

    def new_lot(self, auction, step):
        request = uuid4().hex
        if self._direct():
            try:
                return self.request("new_lot", auction=auction, request=request)
            except Unavailable:
                if self.store() is None:
                    raise
                self.offline = True
        lots = self._offline_view()["auctions"].get(str(auction))
        if lots is None:
            raise Conflict("This auction was deleted. Refresh the catalogue.")
        lot = numbering.next_lot([Lot(v["lot_number"]) for v in lots], auction, step)
        self.store().add(
            {"op": "new_lot", "auction": auction, "lot": lot, "request": request}
        )
        return offline.empty_record(lot)

    def sync(self):
        """Replay edits made offline, oldest first, through the host's usual
        checks. Returns the lot numbers the host assigned to lots created
        offline and the edits it refused, which are kept on this computer."""
        result = {"auctions": {}, "lots": {}, "conflicts": [], "synced": 0}
        store = self.store()
        if store is None:
            return result
        # Persisted, so an interrupted sync keeps renumbering later entries.
        numbers = store.renumbered()
        auctions, lots = numbers["auctions"], numbers["lots"]
        baselines = store.replay_baselines()
        while entries := store.pending():
            path, entry = entries[0]
            op, auction = entry["op"], entry["auction"]
            request = entry.get("request", path.stem)
            try:
                if op == "new_auction":
                    got = number(
                        self.request("new_auction", number=auction, request=request)
                    )
                    if got != auction:
                        auctions[auction] = got
                else:
                    n = entry["lot"] if op == "new_lot" else entry["lot"]["lot_number"]
                    at, an = offline.moved(numbers, auction, n)
                    if op == "new_lot":
                        data = self.request(
                            "new_lot", auction=at, number=an, request=request
                        )
                        if (at, data["lot_number"]) != (auction, n):
                            lots[(auction, n)] = (at, data["lot_number"])
                    else:
                        key = f"{auction}/{n}"
                        prior = baselines.get(key, {})
                        if prior.get("path") == path.name:
                            accepted = prior["accepted"]
                        else:
                            baseline = (
                                prior["accepted"]
                                if entry["expected"] == prior.get("local")
                                else None
                            )
                            accepted = self._replay_lot_save(at, an, entry, baseline)
                            baselines[key] = {
                                "path": path.name,
                                "accepted": accepted,
                                "local": {**entry["lot"], "photos": entry["photos"]},
                            }
                            store.keep_replay_baselines(baselines)
                        store.remember_lot(at, accepted)
            except Unavailable:
                raise  # retried, in order, on the next poll
            except NetworkError as e:
                # Refused (changed or deleted on the host, auction full…).
                # Keep it, with its photos, rather than block later edits.
                result["conflicts"].append(
                    store.keep_conflict(path, entry, str(e), self._cached_photo)
                )
            if auctions or lots:
                store.save_renumbered(numbers)
            store.remove(path)
            result["synced"] += 1
        result["auctions"], result["lots"] = dict(auctions), dict(lots)
        store.finish_renumbering(numbers)
        store.keep_replay_baselines({})
        return result

    def _replay_lot_save(self, auction, number, entry, baseline=None):
        expected = {**entry["expected"], "lot_number": number}
        lot = {**entry["lot"], "lot_number": number}
        hashes = entry["photos"]
        if baseline is not None:
            # The prior save may have merged host fields the offline editor
            # never saw. Replay only the delta from what the editor did see.
            lot = self._merge_lot_fields(expected, lot, baseline)
            expected = baseline
        before = expected["photos"]
        photos = self._queued_photos(hashes, before)
        try:
            return self.request(
                "save_lot", auction=auction, lot=lot, photos=photos, expected=expected
            )
        except Conflict:
            if len(hashes) <= len(before) or hashes[: len(before)] != before:
                raise  # Never merge a removal or reorder automatically.

            # Read the host directly: snapshot() overlays the queued edit.
            snapshot = self.request("snapshot")
            current = next(
                (
                    record
                    for record in snapshot["auctions"].get(str(auction), [])
                    if record["lot_number"] == number
                ),
                None,
            )
            if current is None or current["photos"] not in (before, hashes):
                raise

            merged = self._merge_lot_fields(expected, lot, current)
            # Use the new baseline so another intervening edit still conflicts.
            return self.request(
                "save_lot", auction=auction, lot=merged, photos=photos, expected=current
            )

    @staticmethod
    def _merge_lot_fields(expected, lot, current):
        merged = {key: value for key, value in current.items() if key != "photos"}
        for key, value in lot.items():
            if value != expected.get(key):
                if current.get(key) not in (expected.get(key), value):
                    raise Conflict("Someone else changed this field on the host.")
                merged[key] = value
        return merged

    def prefetch(self, snapshot, limit=24):
        """Download a few photos not yet on this computer, newest auctions
        first, so lots can still be opened while the host is unreachable."""
        fetched = 0
        for auction in sorted(snapshot["auctions"], key=int, reverse=True):
            for record in snapshot["auctions"][auction]:
                for digest in record["photos"]:
                    path = self._cached_photo(digest)
                    if path.exists():
                        continue
                    self._download(digest, path)
                    fetched += 1
                    if fetched >= limit:
                        return fetched
        return fetched

    def _cached_photo(self, digest):
        if not re.fullmatch(r"[a-f0-9]{64}", digest):
            raise NetworkError("Invalid shared photo identity")
        return self.cache / self.identity / "photos" / (digest + ".jpg")

    def _download(self, digest, path):
        try:
            raw = base64.b64decode(self.request("photo", hash=digest), validate=True)
        except Unavailable:
            if self.offline:
                raise Unavailable(
                    "This lot's photos have not been downloaded to this computer yet. Open it again once the host is reachable."
                ) from None
            raise
        if hashlib.sha256(raw).hexdigest() != digest:
            raise NetworkError("Downloaded photo is incomplete")
        storage.atomic_write(path, raw)

    def _queued_photos(self, hashes, known):
        records = []
        for digest in hashes:
            record = {"hash": digest}
            if digest not in known:
                try:
                    raw = self._cached_photo(digest).read_bytes()
                except OSError:
                    raw = b""
                if hashlib.sha256(raw).hexdigest() != digest:
                    raise Conflict(
                        "A photo saved while offline is missing from this computer."
                    )
                record["data"] = base64.b64encode(raw).decode()
            records.append(record)
        return records

    @staticmethod
    def _photo_bytes(path, known):
        raw = path.read_bytes()
        digest = hashlib.sha256(raw).hexdigest()
        if digest not in known:
            # Apply the existing photo processing for newly added images.
            with Image.open(io.BytesIO(raw)) as img:
                raw = image.conform(img)
            digest = hashlib.sha256(raw).hexdigest()
        return raw, digest

    def materialize(self, data):
        lot = validated_lot({k: v for k, v in data.items() if k != "photos"})
        folder = self.cache / self.identity / "photos"
        # Keep each ordered photo set separate: a newer sync must not overwrite
        # paths still referenced by an open form or an unsaved draft.
        revision = hashlib.sha256(json.dumps(data["photos"]).encode()).hexdigest()
        named_folder = folder / "lots" / str(lot.lot_number) / revision
        paths = []
        for index, digest in enumerate(data["photos"]):
            path = self._cached_photo(digest)
            if (
                not path.exists()
                or hashlib.sha256(path.read_bytes()).hexdigest() != digest
            ):
                self._download(digest, path)
            named = named_folder / f"{image.image_name(lot.lot_number, index)}.jpg"
            if (
                not named.exists()
                or hashlib.sha256(named.read_bytes()).hexdigest() != digest
            ):
                storage.atomic_write(named, path.read_bytes())
            paths.append(named)
        lot.photos = paths
        return lot

    def _cache_photo(self, digest, raw):
        target = self._cached_photo(digest)
        if (
            not target.is_file()
            or hashlib.sha256(target.read_bytes()).hexdigest() != digest
        ):
            storage.atomic_write(target, raw)

    def save_lot(self, auction, lot, expected):
        store = self.store()
        photos = []
        for path in lot.photos:
            raw, digest = self._photo_bytes(path, expected["photos"])
            if store is not None:
                self._cache_photo(digest, raw)
            record = {"hash": digest}
            if digest not in expected["photos"]:
                record["data"] = base64.b64encode(raw).decode()
            photos.append(record)
        saved = self.request(
            "save_lot",
            auction=auction,
            lot=lot_data(lot),
            photos=photos,
            expected=expected,
        )
        if store is not None:
            store.remember_lot(auction, saved)
        return saved


class LocalClient(Client):
    """Continue using the migrated database when LAN hosting is turned off."""

    def __init__(self, db, cache):
        self.db = db
        self.identity = db.identity
        self.cache = cache
        self.history = None
        self.address = "local"
        self.code = ""
        self.offline = False
        self._next_discovery = float("inf")

    def store(self):
        return None  # The database is on this computer; nothing to queue.

    def request(self, op, **args):
        try:
            return self.db.dispatch(op, args)
        except Conflict, NetworkError:
            raise
        except (OSError, ValueError, TypeError, sqlite3.Error) as e:
            raise NetworkError(str(e)) from e


def _local_copy_folder(config, identity):
    if not isinstance(identity, str) or not re.fullmatch(r"[a-f0-9]{32}", identity):
        return None
    return config.data_dir / "shared-copies" / identity


def pending_local_copies(config, identity):
    folder = _local_copy_folder(config, identity)
    return (
        {int(p.stem) for p in folder.glob("*.txt") if re.fullmatch(r"[0-9]+", p.stem)}
        if folder is not None
        else set()
    )


def unshared_auctions(config, snapshot, deletions=()):
    """This computer's spreadsheet auctions missing from the shared catalogue.

    Sharing shows only the shared database. Workbooks it never imported (a
    joining computer's own auctions, or ones from before the one-time import)
    stay on disk but out of sight. Auctions deleted from the shared catalogue
    after their workbook last changed are not offered again.
    """
    deleted = {}
    for entry in deletions:
        if entry["kind"] == "auction":
            at = datetime.fromisoformat(entry["created"])
            deleted[entry["auction"]] = max(at, deleted.get(entry["auction"], at))
    found = {}
    resume = pending_local_copies(config, snapshot.get("identity"))
    for auction in excel.list_auctions(config.auctions_dir):
        if str(auction) in snapshot["auctions"] and auction not in resume:
            continue
        workbook = excel.auction_path(config.auctions_dir, auction)
        if not workbook.is_file():
            continue
        changed = workbook.stat().st_mtime
        details = lot_details.details_path(config.data_dir, auction)
        try:
            changed = max(changed, details.stat().st_mtime)
        except FileNotFoundError:
            pass
        if auction in deleted and deleted[auction] >= datetime.fromtimestamp(
            changed, UTC
        ):
            continue
        found[auction] = changed
    return found


def copy_local_auction(client, config, auction):
    """Copy whole lots atomically; retries never update an existing shared lot."""
    folder = _local_copy_folder(config, client.identity)
    if folder is None:
        raise NetworkError("Connect to the host before copying local auctions.")
    if not client.request("snapshot").get("atomic_local_copy"):
        raise NetworkError(
            "Update Simple Auction on the host before copying local auctions."
        )
    marker = folder / f"{number(auction)}.txt"
    with storage.lock:
        lots = catalogue.load(
            excel.auction_path(config.auctions_dir, auction),
            lot_details.details_path(config.data_dir, auction),
        )
        if marker.exists():
            token = marker.read_text(encoding="ascii")
        else:
            token = uuid4().hex
            storage.atomic_write(marker, token.encode("ascii"))
    added = 0
    for lot in lots:
        with storage.lock:
            photos = [
                {"hash": digest, "data": base64.b64encode(raw).decode()}
                for path in image.lot_photo_files(
                    lot.lot_number, config.auction_photos_dir(auction)
                )
                for raw, digest in [client._photo_bytes(path, ())]
            ]
        added += client.request(
            "copy_local_lot",
            auction=auction,
            lot=lot_data(lot),
            photos=photos,
            copy=token,
        )
    if not lots:
        client.request("import_lots", auction=auction, lots=[])
    marker.unlink(missing_ok=True)
    return added


def local_addresses():
    addresses = set()
    try:
        for result in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            address = result[4][0]
            if private_address(address) and not address.startswith("127."):
                addresses.add(address)
        # Selecting a LAN route doesn't send any traffic.
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.connect(("192.168.255.255", 1))
            address = sock.getsockname()[0]
            if private_address(address) and not address.startswith("127."):
                addresses.add(address)
    except OSError:
        pass
    return sorted(addresses)
