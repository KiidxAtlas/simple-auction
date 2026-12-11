"""User-accessible, persistent recovery (never silently replaces current work).

History rows are read-only until an explicit restore/export. Unsaved shared drafts
are only listed, previewed and exported as copies; they are never applied.
"""

import json
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID

from PySide6.QtCore import Qt, QUrl
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QHBoxLayout,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QVBoxLayout,
)

from simple_auction.services import network, recovery, storage
from simple_auction.services.excel import ExcelLockedError
from simple_auction.ui.background import run_io
from simple_auction.ui.flow_layout import FlowLayout

HISTORY_ERRORS = (OSError, ValueError, TypeError, network.NetworkError)
KIND_NAMES = {
    "revision": "Previous saved revision",
    "lots": "Deleted lots",
    "auction": "Deleted auction",
}
DRAFT_KIND = "draft"
DRAFT_FOLDER = "shared-drafts"
REJECTED_KIND = "rejected"
LOCAL_EDIT_KINDS = {DRAFT_KIND, REJECTED_KIND}
EMPTY_VALUES = ("", None, False, [], {})


def _lot_numbers(payload):
    numbers = []
    for lot in payload.get("lots", []):
        try:
            numbers.append(int(lot["lot_number"]))
        except KeyError, TypeError, ValueError:
            continue
    return numbers


def _field_lines(lot):
    lines = []
    for key, value in lot.items():
        if key in {"lot_number", "photos"} or value in EMPTY_VALUES:
            continue
        label = key.replace("_", " ").capitalize()
        if isinstance(value, dict | list):
            value = json.dumps(value, ensure_ascii=False)
        lines.append(f"    {label}: {value}")
    return lines


class RecoveryDialog(QDialog):
    def __init__(
        self, config, client=None, parent=None, *, auction=None, lot_number=None
    ):
        super().__init__(parent)
        self.config, self.client = config, client
        self.scope_auction, self.scope_lot = auction, lot_number
        self._payloads = {}
        self.photos_restored = False
        self.setWindowTitle("Recover deleted items")
        self.resize(820, 640)
        layout = QVBoxLayout(self)
        label = QLabel(
            "Deleted lots and auctions can be restored with their photos. Existing numbers are never overwritten.\n"
            "In an empty standalone lot, use Version history to restore just the photos from a previous revision. "
            "You can also export a snapshot and add photos manually. Unsaved drafts and rejected offline edits are never applied automatically."
        )
        label.setWordWrap(True)
        layout.addWidget(label)

        top = QHBoxLayout()
        self.source = QComboBox()
        self.source.setAccessibleName("History source")
        self.source.setToolTip("Choose which saved history to show")
        if client:
            self.source.addItem("Shared host history", "shared")
        self.source.addItem("This computer's standalone history", "local")
        self.source.addItem("Unsaved drafts (not applied)", "drafts")
        self.source.addItem("Rejected offline edits on this computer", REJECTED_KIND)
        self.source.currentIndexChanged.connect(self.reload)
        top.addWidget(self.source, 1)
        self.scope = QComboBox()
        self.scope.setAccessibleName("Show revisions for")
        self.scope.setToolTip("Limit the list to one auction or lot")
        self.scope.addItem("All history", None)
        if auction is not None:
            self.scope.addItem(f"Auction {auction}", ("auction", auction))
        if auction is not None and lot_number is not None:
            self.scope.addItem(
                f"Lot {lot_number} in auction {auction}",
                ("lot", auction, lot_number),
            )
            self.scope.setCurrentIndex(2)
        elif auction is not None:
            self.scope.setCurrentIndex(1)
        self.scope.currentIndexChanged.connect(self.reload)
        top.addWidget(self.scope, 1)
        layout.addLayout(top)

        self.items = QListWidget()
        self.items.setAccessibleName("Saved items")
        layout.addWidget(self.items, 2)
        self.preview = QPlainTextEdit()
        self.preview.setReadOnly(True)
        self.preview.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse
            | Qt.TextInteractionFlag.TextSelectableByKeyboard
        )
        self.preview.setAccessibleName("Item contents")
        self.preview.setPlaceholderText("Select an item to see its contents.")
        layout.addWidget(self.preview, 2)

        actions = FlowLayout(spacing=8)
        self.restore_button = QPushButton("&Restore deleted items")
        self.restore_button.clicked.connect(self.restore_selected)
        actions.addWidget(self.restore_button)
        self.restore_photos_button = QPushButton("Restore &photos only…")
        self.restore_photos_button.clicked.connect(self.restore_selected_photos)
        self.restore_photos_button.setVisible(client is None and lot_number is not None)
        actions.addWidget(self.restore_photos_button)
        self.show_button = QPushButton("&Show contents")
        self.show_button.clicked.connect(lambda: self._show_preview(self.selected()))
        actions.addWidget(self.show_button)
        self.export_button = QPushButton("&Export snapshot…")
        self.export_button.clicked.connect(self.export_selected)
        actions.addWidget(self.export_button)
        drafts = QPushButton("Open saved edits &folder")
        drafts.clicked.connect(self.open_drafts)
        actions.addWidget(drafts)
        layout.addLayout(actions)
        self.items.currentItemChanged.connect(self.selection_changed)
        self.items.itemActivated.connect(lambda _: self._show_preview(self.selected()))
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
        self.reload()

    def io(self, callback):
        return run_io(self, "Recovering saved data…", callback)

    def _mode(self):
        return self.source.currentData()

    def selected(self):
        item = self.items.currentItem()
        return item.data(Qt.ItemDataRole.UserRole) if item else None

    def selection_changed(self, *_):
        entry = self.selected()
        self.restore_button.setEnabled(
            bool(entry and entry["kind"] in {"lots", "auction"})
        )
        self.restore_photos_button.setEnabled(self._can_restore_photos(entry))
        self.export_button.setEnabled(bool(entry))
        self.show_button.setEnabled(bool(entry))
        if entry and entry["kind"] == DRAFT_KIND:
            self.export_button.setText("&Export draft copy…")
        elif entry and entry["kind"] == REJECTED_KIND:
            self.export_button.setText("&Export edit copy…")
        else:
            self.export_button.setText("&Export snapshot…")
        if entry is None:
            self.preview.setPlainText("")
        elif entry["kind"] in LOCAL_EDIT_KINDS:
            # Drafts are small local files, so they preview immediately.
            self._show_preview(entry)
        else:
            # Shared history needs a host request; load it only on request.
            self.preview.setPlainText(
                "Press “Show contents” to view lot numbers, photos and text. "
                "Viewing never changes current work."
            )

    # Loading -----------------------------------------------------------------

    def _payload(self, source, identity):
        key = (source, identity)
        if key not in self._payloads:
            if source == "shared":
                payload = self.client.request("recovery_get", id=identity)
            else:
                with storage.lock, recovery.connect(self.config.data_dir) as db:
                    kind, auction, data = recovery.get(db, identity)
                payload = {"kind": kind, "auction": auction, **data}
            if not isinstance(payload, dict):
                raise ValueError("Recovery entry is malformed")
            lots, photos = payload.get("lots", []), payload.get("photos", {})
            if not isinstance(lots, list) or not all(
                isinstance(lot, dict) for lot in lots
            ):
                raise ValueError("Recovery lots are malformed")
            if not isinstance(photos, dict):
                raise ValueError("Recovery photos are malformed")
            self._payloads[key] = payload
        return self._payloads[key]

    def _history(self, source):
        if source == "shared":
            return self.client.request("recovery_list")
        return recovery.list_local(self.config)

    def _in_scope(self, source, entry):
        scope = self.scope.currentData()
        if scope is None:
            return True
        if entry["auction"] != scope[1]:
            return False
        if scope[0] == "auction":
            return True
        try:
            return scope[2] in _lot_numbers(self._payload(source, entry["id"]))
        except HISTORY_ERRORS:
            # Keep an unreadable entry discoverable without hiding valid revisions.
            entry["unavailable"] = True
            return True

    def _drafts_folder(self):
        return self.config.data_dir / DRAFT_FOLDER

    def _draft_entries(self, source):
        rejected = source == REJECTED_KIND
        paths = (
            (self.config.data_dir / "shared-cache").glob(
                "*/offline/conflicts/*/edit.json"
            )
            if rejected
            else self._drafts_folder().glob("*.json")
        )
        entries = []
        for path in paths:
            try:
                stamp = datetime.fromtimestamp(path.stat().st_mtime, UTC).astimezone()
            except OSError:
                continue
            entry = {
                "id": path.parent.name.rsplit("-", 1)[-1] if rejected else path.stem,
                "kind": REJECTED_KIND if rejected else DRAFT_KIND,
                "path": path,
                "created": stamp.strftime("%Y-%m-%d %H:%M"),
                "stamp": stamp,
                "source": source,
                "auction": None,
                "lot": None,
            }
            try:
                draft = json.loads(path.read_text(encoding="utf-8"))
                if not isinstance(draft, dict):
                    raise TypeError("not a draft")
                entry["auction"] = draft.get("auction")
                lot = draft.get("lot")
                entry["lot"] = lot.get("lot_number") if isinstance(lot, dict) else None
                if rejected and isinstance(lot, int):
                    entry["lot"] = lot
            except OSError, ValueError, TypeError:
                entry["unreadable"] = True
            entries.append(entry)
        return sorted(entries, key=lambda e: e["stamp"], reverse=True)

    def reload(self, *_):
        self.items.clear()
        source = self._mode()
        local_edit = source in {"drafts", REJECTED_KIND}
        self.scope.setEnabled(not local_edit)
        try:
            if local_edit:
                entries = self.io(lambda: self._draft_entries(source))
            else:

                def load_history():
                    result = []
                    for value in self._history(source):
                        entry = {**value, "source": source}
                        if self._in_scope(source, entry):
                            result.append(entry)
                    return result

                entries = self.io(load_history)
            for entry in entries:
                self.items.addItem(self._row(entry))
            if not entries:
                self._add_empty_message(source)
        except HISTORY_ERRORS as e:
            QMessageBox.warning(self, "Recovery unavailable", str(e))
            self._add_empty_message(source, unavailable=True)
        self.selection_changed()

    def _row(self, entry):
        if entry["kind"] in LOCAL_EDIT_KINDS:
            rejected = entry["kind"] == REJECTED_KIND
            if entry.get("unreadable"):
                warning = (
                    "Unreadable rejected edit (not applied)"
                    if rejected
                    else "Unreadable draft (cannot be shown or applied)"
                )
                text = f"{entry['created']} — {warning}"
            else:
                what = (
                    f"lot {entry['lot']}"
                    if entry["lot"] is not None
                    else "shipping changes"
                    if entry["kind"] == DRAFT_KIND
                    else "auction change"
                )
                prefix = "Rejected offline edit: " if rejected else "Unsaved "
                text = f"{entry['created']} — Auction {entry['auction']} — {prefix}{what} (not applied)"
        else:
            name = KIND_NAMES.get(entry["kind"], entry["kind"])
            text = f"{entry['created']} — Auction {entry['auction']} — {name}"
        if entry.get("unavailable"):
            text += " — Contents unavailable; lot scope unconfirmed"
        item = QListWidgetItem(text)
        item.setData(Qt.ItemDataRole.UserRole, entry)
        return item

    def _add_empty_message(self, source, unavailable=False):
        if unavailable:
            message = "Recovery history could not be read. Nothing was changed."
        elif source == "drafts":
            message = (
                "No unsaved drafts. Drafts appear here when edits are kept because the shared host "
                "changed or the app closed before they were saved."
            )
        elif source == REJECTED_KIND:
            message = "No rejected offline edits have been archived on this computer."
        elif (
            self.scope.currentData() is not None
            and self.scope.currentData()[0] == "lot"
        ):
            _, auction, lot = self.scope.currentData()
            message = (
                f"No saved revisions or deletions for lot {lot} in auction {auction}. "
                "Choose All history to see other revisions."
            )
        elif self.scope.currentData() is not None:
            message = (
                f"No saved history for auction {self.scope.currentData()[1]}. "
                "Choose All history to see other auctions."
            )
        else:
            message = "No recovery history yet. Only changes made after this feature was installed are recorded."
        item = QListWidgetItem(message)
        item.setFlags(Qt.ItemFlag.NoItemFlags)
        self.items.addItem(item)

    # Preview -----------------------------------------------------------------

    def _show_preview(self, entry):
        if entry is None:
            self.preview.setPlainText("")
            return
        try:
            if entry["kind"] in LOCAL_EDIT_KINDS:
                text = self.io(lambda: self._draft_text(entry))
            else:
                payload = self.io(lambda: self._payload(entry["source"], entry["id"]))
                text = self._history_text(entry, payload)
        except (*HISTORY_ERRORS, KeyError) as e:
            text = f"This item could not be shown: {e}\nNothing was changed."
        self.preview.setPlainText(text)

    def _history_text(self, entry, payload):
        source = (
            "Shared host history" if entry["source"] == "shared" else "This computer"
        )
        lines = [
            KIND_NAMES.get(entry["kind"], entry["kind"]),
            f"Source: {source}",
            f"Saved: {entry['created']}",
            f"Auction: {entry['auction']}",
        ]
        numbers = _lot_numbers(payload)
        lines.append("Lots: " + (", ".join(str(n) for n in numbers) or "none recorded"))
        photos = recovery.decode_photos(payload)
        lines.append(
            f"Photos: {len(photos)} ({sum(len(v) for v in photos.values()) // 1024} KB)"
        )
        for lot in payload.get("lots", []):
            number = lot.get("lot_number", "?")
            lines += ["", f"Lot {number}"]
            names = sorted(
                name
                for name in photos
                if name.split(".")[0].split("-")[0] == str(number)
            )
            lines.append("    Photos: " + (", ".join(names) if names else "none"))
            lines += _field_lines(lot)
        lines += [
            "",
            "Viewing does not change current work. Export a snapshot to copy text and photos.",
        ]
        return "\n".join(lines)

    def _draft_text(self, entry):
        if entry.get("unreadable"):
            return (
                "This saved edit file cannot be read, so its contents cannot be shown.\n"
                "Nothing was applied. Open the saved edits folder to keep or move the file."
            )
        draft = json.loads(entry["path"].read_text(encoding="utf-8"))
        if not isinstance(draft, dict):
            raise TypeError("Draft contents are malformed")
        lot = draft.get("lot")
        lines = [
            (
                "Rejected offline edit"
                if entry["kind"] == REJECTED_KIND
                else "Unsaved draft"
            )
            + " — NOT applied",
            f"Saved: {entry['created']}",
            f"Auction: {draft.get('auction')}",
        ]
        if entry["kind"] == REJECTED_KIND and draft.get("error"):
            lines.append(f"Host refused this edit: {draft['error']}")
        if isinstance(lot, dict):
            lines.append(f"Lot: {lot.get('lot_number')}")
            lines.append(f"Lot photos saved with draft: {len(lot.get('photos') or [])}")
            lines += _field_lines(lot)
        if draft.get("shipping") is not None:
            lines.append("Shipping changes: saved with this draft")
        lines += [
            "",
            "How to use this saved edit:",
            "1. Nothing here has been applied to your catalogue or the shared host.",
            "2. Check the current lot first; this draft may be older than the saved record.",
            f"3. Use “Export {'edit' if entry['kind'] == REJECTED_KIND else 'draft'} copy…” to save its text and photos to a new folder,",
            "   then copy the fields you need back into the lot yourself.",
        ]
        return "\n".join(lines)

    # Actions -----------------------------------------------------------------

    def _can_restore_photos(self, entry) -> bool:
        return bool(
            self.client is None
            and self.scope_lot is not None
            and entry
            and entry["source"] == "local"
            and entry["kind"] == "revision"
            and entry["auction"] == self.scope_auction
        )

    def restore_selected_photos(self):
        entry = self.selected()
        if not self._can_restore_photos(entry):
            return
        if (
            QMessageBox.question(
                self,
                "Restore photos only",
                f"Copy the photos from this revision back to lot {self.scope_lot}? "
                "This only works if the lot has no photos. Lot details will not change.",
                defaultButton=QMessageBox.StandardButton.No,
            )
            != QMessageBox.StandardButton.Yes
        ):
            return
        try:
            count = self.io(
                lambda: recovery.restore_lot_photos(
                    self.config, entry["id"], self.scope_auction, self.scope_lot
                )
            )
        except (*HISTORY_ERRORS, KeyError) as e:
            QMessageBox.warning(self, "Photos not restored", str(e))
            return
        self.photos_restored = True
        QMessageBox.information(
            self,
            "Photos restored",
            f"Restored {count} photo(s). Lot details were not changed.",
        )
        self.accept()

    def restore_selected(self):
        entry = self.selected()
        if not entry or entry["kind"] not in {"lots", "auction"}:
            return
        if (
            QMessageBox.question(
                self,
                "Restore deleted items",
                "Restore this deletion? If any number is already in use, nothing will be overwritten.",
            )
            != QMessageBox.StandardButton.Yes
        ):
            return
        try:
            shared = entry["source"] == "shared"
            self.io(
                lambda: (
                    self.client.request("recovery_restore", id=entry["id"])
                    if shared
                    else recovery.restore_local(self.config, entry["id"])
                )
            )
            QMessageBox.information(
                self,
                "Recovered",
                "Deleted items were restored. History is retained for reference.",
            )
            self.reload()
        except (
            OSError,
            ValueError,
            TypeError,
            network.NetworkError,
            ExcelLockedError,
        ) as e:
            QMessageBox.warning(self, "Restore stopped", str(e))

    def export_selected(self):
        entry = self.selected()
        if not entry:
            return
        if entry["kind"] in LOCAL_EDIT_KINDS:
            self._export_draft(entry)
            return
        folder = QFileDialog.getExistingDirectory(
            self, "Choose a parent folder for the recovered snapshot"
        )
        if not folder:
            return
        try:
            safe_id = UUID(entry["id"]).hex
        except ValueError, TypeError, AttributeError:
            QMessageBox.warning(self, "Export stopped", "Invalid recovery identity")
            return
        destination = Path(folder) / f"recovered-{safe_id}"
        try:
            shared = entry["source"] == "shared"

            def export():
                if shared:
                    payload = self.client.request("recovery_get", id=entry["id"])
                    recovery.export_snapshot(payload, destination)
                else:
                    recovery.export_local(self.config, entry["id"], destination)

            self.io(export)
            QMessageBox.information(
                self,
                "Snapshot exported",
                f"Text and photos saved to {destination}. Current work was not changed.",
            )
        except HISTORY_ERRORS as e:
            QMessageBox.warning(self, "Export stopped", str(e))

    def _export_draft(self, entry):
        folder = QFileDialog.getExistingDirectory(
            self, "Choose a parent folder for the draft copy"
        )
        if not folder:
            return
        try:
            safe_id = UUID(entry["id"]).hex
        except ValueError, TypeError, AttributeError:
            QMessageBox.warning(self, "Export stopped", "Invalid draft identity")
            return
        rejected = entry["kind"] == REJECTED_KIND
        destination = Path(folder) / (
            f"rejected-{safe_id}" if rejected else f"draft-{safe_id}"
        )

        def export():
            # Copy bytes only; an archived edit is never parsed back into live records.
            files = {
                Path(entry["path"].name if rejected else "draft.json"): entry[
                    "path"
                ].read_bytes()
            }
            photos = (
                entry["path"].parent
                if rejected
                else entry["path"].with_suffix(".photos")
            )
            if photos.is_dir():
                for source in sorted(
                    photos.glob("*.jpg") if rejected else photos.iterdir()
                ):
                    if source.is_file():
                        files[Path("photos") / source.name] = source.read_bytes()
            recovery.export_files(destination, files)

        try:
            self.io(export)
            QMessageBox.information(
                self,
                "Edit copy exported" if rejected else "Draft copy exported",
                f"Saved text and photos to {destination}. It was NOT applied to your catalogue; "
                "copy the fields you need back into the lot after checking the current record.",
            )
        except (OSError, ValueError, TypeError) as e:
            QMessageBox.warning(self, "Export stopped", str(e))

    def open_drafts(self):
        if self._mode() == REJECTED_KIND:
            entry = self.selected()
            folder = (
                entry["path"].parent if entry else self.config.data_dir / "shared-cache"
            )
        else:
            folder = self._drafts_folder()
        folder.mkdir(parents=True, exist_ok=True)
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(folder)))
