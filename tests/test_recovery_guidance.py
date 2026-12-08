import json
from uuid import uuid4

import pytest
from PIL import Image
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication, QFileDialog, QMessageBox

from simple_auction.models import Lot
from simple_auction.services import (
    backup,
    catalogue,
    excel,
    lot_details,
    offline,
    storage,
)
from simple_auction.services.config import Config
from simple_auction.ui.backup_dialog import BackupDialog
from simple_auction.ui.recovery_dialog import RecoveryDialog


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def config(tmp_path):
    return Config(base_dir=tmp_path / "main", photos_dir=tmp_path / "photos")


@pytest.fixture
def messages(monkeypatch):
    shown = []
    for name in ("warning", "information"):
        monkeypatch.setattr(
            QMessageBox,
            name,
            lambda _self, title, text, *a, _n=name: shown.append((_n, title, text)),
        )
    monkeypatch.setattr(RecoveryDialog, "io", lambda self, callback: callback())
    return shown


@pytest.fixture
def revised(config):
    """Auction 41000: lot 41001 has one archived revision (its photo included),
    lot 41002 has one, so the auction history holds two revisions."""
    workbook = excel.auction_path(config.auctions_dir, 41000)
    details = lot_details.details_path(config.data_dir, 41000)
    photos = config.auction_photos_dir(41000)
    photos.mkdir(parents=True, exist_ok=True)
    photo = photos / "41001.jpg"
    Image.new("RGB", (12, 12), "red").save(photo)
    catalogue.add(workbook, details, [Lot(41001, title="One"), Lot(41002, title="Two")])
    catalogue.save(workbook, details, photos, Lot(41001, title="One", photos=[photo]))
    catalogue.save(workbook, details, photos, Lot(41001, title="One edited"))
    catalogue.save(workbook, details, photos, Lot(41002, title="Two edited"))
    return config, workbook, details


def _rows(dialog):
    return [dialog.items.item(i).text() for i in range(dialog.items.count())]


def _selectable(dialog):
    return [
        i
        for i in range(dialog.items.count())
        if dialog.items.item(i).flags() & Qt.ItemFlag.ItemIsSelectable
    ]


def _contents(dialog, row):
    dialog.items.setCurrentRow(row)
    dialog.show_button.click()
    return dialog.preview.toPlainText()


def test_lot_context_scopes_revisions_and_all_history_restores_global_view(
    app, revised, messages
):
    config, workbook, details = revised
    dialog = RecoveryDialog(config, auction=41000, lot_number=41001)
    try:
        assert dialog.scope.currentText() == "Lot 41001 in auction 41000"
        rows = _rows(dialog)
        assert len(rows) == 1
        assert all("Previous saved revision" in row for row in rows)
        preview = _contents(dialog, 0)
        assert "Lots: 41001" in preview
        assert "Two" not in preview
        assert "Photos: 1" in preview and "41001.jpg" in preview
        assert "Title: One" in preview
        assert dialog.preview.isReadOnly()
        assert dialog.preview.textInteractionFlags() & (
            Qt.TextInteractionFlag.TextSelectableByMouse
        )
        dialog.items.setCurrentRow(0)
        assert not dialog.restore_button.isEnabled()

        dialog.scope.setCurrentIndex(0)
        assert dialog.scope.currentText() == "All history"
        assert len(_rows(dialog)) == 2
        # Viewing never changes the live catalogue.
        assert {
            lot.lot_number: lot.title for lot in catalogue.load(workbook, details)
        } == {
            41001: "One edited",
            41002: "Two edited",
        }
        assert not messages
    finally:
        dialog.close()


def test_auction_scope_and_empty_lot_state_are_explained(app, revised, messages):
    config, _, _ = revised
    dialog = RecoveryDialog(config, auction=41000)
    try:
        assert dialog.scope.currentText() == "Auction 41000"
        assert len(_rows(dialog)) == 2
    finally:
        dialog.close()

    empty = RecoveryDialog(config, auction=41000, lot_number=41099)
    try:
        rows = _rows(empty)
        assert len(rows) == 1
        assert "No saved revisions" in rows[0] and "lot 41099" in rows[0]
        assert _selectable(empty) == []
        assert not empty.restore_button.isEnabled()
        assert not empty.export_button.isEnabled()
        assert not empty.show_button.isEnabled()
    finally:
        empty.close()


def test_drafts_are_listed_previewed_and_exported_copy_only(
    app, config, tmp_path, messages, monkeypatch
):
    workbook = excel.auction_path(config.auctions_dir, 41000)
    details = lot_details.details_path(config.data_dir, 41000)
    catalogue.add(workbook, details, [Lot(41001, title="Live title")])
    folder = config.data_dir / "shared-drafts"
    folder.mkdir(parents=True)
    identity = uuid4().hex
    draft = {
        "identity": "host",
        "auction": 41000,
        "lot": {"lot_number": 41001, "title": "Draft title", "photos": ["x"]},
        "lot_base": None,
        "shipping": None,
        "shipping_key": "",
        "shipping_base": None,
    }
    (folder / f"{identity}.json").write_text(json.dumps(draft), encoding="utf-8")
    (folder / f"{identity}.photos").mkdir()
    (folder / f"{identity}.photos" / "0.jpg").write_bytes(b"photo-bytes")
    (folder / "broken.json").write_text("{not json", encoding="utf-8")

    dialog = RecoveryDialog(config)
    try:
        dialog.source.setCurrentIndex(dialog.source.findData("drafts"))
        assert not dialog.scope.isEnabled()
        rows = _rows(dialog)
        assert len(rows) == 2
        assert any("Unsaved lot 41001 (not applied)" in row for row in rows)
        assert any("Unreadable draft" in row for row in rows)
        draft_row = next(
            row for row in range(2) if "Unsaved lot 41001" in _rows(dialog)[row]
        )
        for row in range(2):
            dialog.items.setCurrentRow(row)
            assert not dialog.restore_button.isEnabled()
        dialog.items.setCurrentRow(draft_row)
        text = dialog.preview.toPlainText()
        assert "NOT applied" in text
        assert "Draft title" in text
        assert "Live title" not in text
        assert dialog.export_button.text() == "&Export draft copy…"
        assert dialog.export_button.isEnabled()

        out = tmp_path / "out"
        out.mkdir()
        monkeypatch.setattr(
            QFileDialog, "getExistingDirectory", lambda *a, **k: str(out)
        )
        dialog.export_selected()
        copied = out / f"draft-{identity}"
        assert json.loads((copied / "draft.json").read_text(encoding="utf-8")) == draft
        assert (copied / "photos" / "0.jpg").read_bytes() == b"photo-bytes"
        assert messages[-1][0] == "information"
        assert "NOT applied" in messages[-1][2]
        # Original draft and live catalogue are untouched.
        assert (folder / f"{identity}.json").exists()
        assert [lot.title for lot in catalogue.load(workbook, details)] == [
            "Live title"
        ]
    finally:
        dialog.close()


def test_acknowledged_rejected_edit_remains_previewable_and_exports_without_applying(
    app, config, tmp_path, messages, monkeypatch
):
    store = offline.Store(config.data_dir / "shared-cache" / uuid4().hex / "offline")
    photo = tmp_path / "cached.jpg"
    photo.write_bytes(b"archived photo")
    entry = {
        "op": "save_lot",
        "auction": 41000,
        "lot": {"lot_number": 41000, "title": "My offline edit"},
        "photos": ["cached"],
    }
    identity = uuid4().hex
    archive = store.keep_conflict(
        store.outbox / f"000000000001-{identity}.json",
        entry,
        "Host changed the lot",
        lambda _: photo,
    )
    store.acknowledge_conflicts([archive])
    out = tmp_path / "out"
    out.mkdir()
    monkeypatch.setattr(QFileDialog, "getExistingDirectory", lambda *a, **k: str(out))

    dialog = RecoveryDialog(config)
    try:
        dialog.source.setCurrentIndex(dialog.source.findData("rejected"))
        assert dialog.items.count() == 1
        dialog.items.setCurrentRow(0)
        assert not dialog.restore_button.isEnabled()
        text = dialog.preview.toPlainText()
        assert "NOT applied" in text and "My offline edit" in text
        assert "Host changed the lot" in text
        dialog.export_selected()
        copied = out / f"rejected-{identity}"
        assert json.loads((copied / "edit.json").read_bytes()) == {
            **entry,
            "error": "Host changed the lot",
        }
        assert (copied / "photos" / "41000.jpg").read_bytes() == photo.read_bytes()
        assert (archive / "edit.json").is_file()
    finally:
        dialog.close()


def _shared_draft(config):
    folder = config.data_dir / "shared-drafts"
    folder.mkdir(parents=True)
    identity = uuid4().hex
    draft = {
        "identity": "host",
        "auction": 41000,
        "lot": {"lot_number": 41001, "title": "Draft title", "photos": []},
        "lot_base": None,
        "shipping": None,
        "shipping_key": "",
        "shipping_base": None,
    }
    path = folder / f"{identity}.json"
    path.write_text(json.dumps(draft), encoding="utf-8")
    return identity, path, draft


def _select_draft(dialog):
    dialog.source.setCurrentIndex(dialog.source.findData("drafts"))
    dialog.items.setCurrentRow(
        next(
            row
            for row in range(dialog.items.count())
            if "Unsaved lot 41001" in _rows(dialog)[row]
        )
    )


def test_failed_draft_copy_leaves_no_folder_so_retry_succeeds(
    app, config, tmp_path, messages, monkeypatch
):
    identity, path, draft = _shared_draft(config)
    out = tmp_path / "out"
    out.mkdir()
    copied = out / f"draft-{identity}"
    monkeypatch.setattr(QFileDialog, "getExistingDirectory", lambda *a, **k: str(out))
    real_commit = storage.commit

    def failing_commit(changes, journal):
        raise OSError("disk full")

    dialog = RecoveryDialog(config)
    try:
        _select_draft(dialog)
        monkeypatch.setattr(storage, "commit", failing_commit)
        dialog.export_selected()
        assert messages[-1][:2] == ("warning", "Export stopped")
        assert "disk full" in messages[-1][2]
        assert not copied.exists()
        assert json.loads(path.read_text(encoding="utf-8")) == draft

        monkeypatch.setattr(storage, "commit", real_commit)
        dialog.export_selected()
        assert messages[-1][0] == "information"
        assert json.loads((copied / "draft.json").read_text(encoding="utf-8")) == draft
        assert [p.name for p in out.iterdir()] == [copied.name]
    finally:
        dialog.close()


def test_draft_copy_never_overwrites_an_existing_folder(
    app, config, tmp_path, messages, monkeypatch
):
    identity, path, draft = _shared_draft(config)
    out = tmp_path / "out"
    existing = out / f"draft-{identity}"
    existing.mkdir(parents=True)
    (existing / "mine.txt").write_text("keep me", encoding="utf-8")
    monkeypatch.setattr(QFileDialog, "getExistingDirectory", lambda *a, **k: str(out))
    dialog = RecoveryDialog(config)
    try:
        _select_draft(dialog)
        dialog.export_selected()
        assert messages[-1][:2] == ("warning", "Export stopped")
        assert sorted(p.name for p in existing.iterdir()) == ["mine.txt"]
        assert (existing / "mine.txt").read_text(encoding="utf-8") == "keep me"
        assert json.loads(path.read_text(encoding="utf-8")) == draft
    finally:
        dialog.close()


def test_unreadable_draft_is_explained_not_applied(app, config, messages):
    folder = config.data_dir / "shared-drafts"
    folder.mkdir(parents=True)
    (folder / "broken.json").write_text("{not json", encoding="utf-8")
    dialog = RecoveryDialog(config)
    try:
        dialog.source.setCurrentIndex(dialog.source.findData("drafts"))
        dialog.items.setCurrentRow(0)
        assert "cannot be read" in dialog.preview.toPlainText()
        assert not dialog.restore_button.isEnabled()
    finally:
        dialog.close()


def test_empty_drafts_state_says_what_drafts_are(app, config, messages):
    dialog = RecoveryDialog(config)
    try:
        dialog.source.setCurrentIndex(dialog.source.findData("drafts"))
        rows = _rows(dialog)
        assert len(rows) == 1 and "No unsaved drafts" in rows[0]
        assert _selectable(dialog) == []
    finally:
        dialog.close()


def test_backup_status_guides_first_backup_and_missing_file(
    app, config, tmp_path, monkeypatch
):
    monkeypatch.setattr(backup, "last_backup_status", lambda: None)
    dialog = BackupDialog(config)
    try:
        assert "No full backup has been recorded" in dialog.status.text()
        assert dialog.backup_button.text() == "&Back up now…"
        assert dialog.backup_button.isDefault()
        assert dialog.backup_button.isEnabled()
        assert dialog.restore_button.isEnabled()
        assert not dialog.activate_button.isEnabled()
    finally:
        dialog.close()

    missing = tmp_path / "gone.zip"
    monkeypatch.setattr(
        backup,
        "last_backup_status",
        lambda: {"created_at": "2026-01-01T10:00:00", "path": str(missing)},
    )
    dialog = BackupDialog(config)
    try:
        assert "Last full backup: 2026-01-01T10:00:00" in dialog.status.text()
        assert "not at the recorded location" in dialog.status.text()
    finally:
        dialog.close()

    present = tmp_path / "ok.zip"
    present.write_bytes(b"zip")
    monkeypatch.setattr(
        backup,
        "last_backup_status",
        lambda: {"created_at": "2026-01-01T10:00:00", "path": str(present)},
    )
    dialog = BackupDialog(config)
    try:
        assert "not at the recorded location" not in dialog.status.text()
    finally:
        dialog.close()
