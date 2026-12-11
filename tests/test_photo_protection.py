from datetime import UTC, datetime, timedelta

import pytest
from PIL import Image
from PySide6.QtWidgets import QMessageBox

from simple_auction.services import backup, catalogue, image, recovery
from simple_auction.services.config import Config
from simple_auction.services.network import Sharing
from simple_auction.ui import main_page, recovery_dialog


@pytest.fixture
def paths(tmp_path, monkeypatch):
    monkeypatch.setattr(backup, "AUTO_ROOT", tmp_path / "automatic")
    monkeypatch.setattr(backup, "STATUS_PATH", tmp_path / "status.json")
    config = Config(base_dir=tmp_path / "working", photos_dir=tmp_path / "pictures")
    config.auctions_dir.mkdir(parents=True)
    config.photos_dir.mkdir()
    return config


def test_automatic_backup_recovers_files_from_before_disappearance(paths, tmp_path):
    folder = paths.auction_photos_dir(41000)
    folder.mkdir()
    photo = folder / "41001.jpg"
    Image.new("RGB", (12, 12), "red").save(photo)
    original = photo.read_bytes()
    today = datetime(2026, 12, 11, tzinfo=UTC)
    first = backup.create_automatic_backup(paths, now=today)
    assert backup.last_backup_status(backup.STATUS_PATH)["path"] == str(first.path)
    photo.unlink()
    assert backup.create_automatic_backup(paths, now=today) is None
    second = backup.create_automatic_backup(paths, now=today + timedelta(days=1))
    assert first.path.is_file() and second.path != first.path
    restored = backup.restore_backup(first.path, tmp_path / "restore")
    assert (
        restored.config.auction_photos_dir(41000) / photo.name
    ).read_bytes() == original
    assert not photo.exists()


def test_failed_backup_can_retry_and_clients_do_not_back_up(paths):
    today = datetime.now(UTC)
    paths.photos_dir.rmdir()
    with pytest.raises(backup.BackupError, match="unavailable"):
        backup.create_automatic_backup(paths, now=today)
    assert not list(backup.AUTO_ROOT.rglob("*.zip"))
    paths.photos_dir.mkdir()
    paths.sharing = Sharing(mode="join")
    assert backup.create_automatic_backup(paths, now=today) is None
    paths.sharing = Sharing()
    assert backup.create_automatic_backup(paths, now=today) is not None


def test_photo_discovery_accepts_exact_number_and_jpeg_variants(tmp_path):
    for name in (
        "41001.JPG",
        "41001-10.jpeg",
        "41001-2.JpEg",
        "410010.jpg",
        "41001-other.jpg",
    ):
        Image.new("RGB", (12, 12), "red").save(tmp_path / name, format="JPEG")
    (tmp_path / "41001-3.jpg").mkdir()
    photos = image.lot_photo_files(41001, tmp_path)
    assert [p.name for p in photos] == ["41001.JPG", "41001-2.JpEg", "41001-10.jpeg"]
    saved = image.process_photos(41001, photos, tmp_path)
    assert len(saved) == 3 and all(p.is_file() for p in saved)
    assert image.lot_photo_files(41001, tmp_path) == saved
    assert (tmp_path / "410010.jpg").is_file()


def test_backup_and_restore_photos_through_app(paths, tmp_path, monkeypatch):
    monkeypatch.setattr(main_page.source_update, "repo_root", lambda: None)
    monkeypatch.setattr(main_page, "is_frozen", lambda: False)
    page = main_page.MainPage(paths)
    page.show()
    try:
        page.create_auction()
        a, n = page.auction_no, page.lot_no
        photo = tmp_path / "original.jpg"
        Image.new("RGB", (12, 12), "red").save(photo)
        page.form.set_photos([photo])
        page.form.owner.setText("Original owner")
        page._run_automatic_backup()
        archived = image.lot_photo_files(n, paths.auction_photos_dir(a))
        assert len(archived) == 1
        raw = archived[0].read_bytes()
        assert len(list(backup.AUTO_ROOT.rglob("*.zip"))) == 1
        page.form.set_photos([])
        page.form.owner.setText("Current Owner")
        monkeypatch.setattr(page, "_trash", lambda p: None)
        assert page.flush()
        identity = recovery.list_local(paths)[0]["id"]
        with pytest.raises(ValueError, match="revision of this lot"):
            recovery.restore_lot_photos(paths, identity, a, n + 1)
        before = page._path(a).read_bytes(), page._details(a).read_bytes()

        monkeypatch.setattr(
            QMessageBox, "question", lambda *args, **kw: QMessageBox.StandardButton.Yes
        )
        monkeypatch.setattr(QMessageBox, "information", lambda *args: None)

        def select_revision(dialog):
            dialog.items.setCurrentRow(0)
            assert dialog.restore_photos_button.isEnabled()
            dialog.restore_photos_button.click()
            return dialog.result()

        monkeypatch.setattr(recovery_dialog.RecoveryDialog, "exec", select_revision)
        page.open_version_history()
        assert [p.read_bytes() for p in page.form.collect().photos] == [raw]
        assert page.form.owner.text() == "Current Owner"
        assert not page.form.photos_changed()
        assert before == (page._path(a).read_bytes(), page._details(a).read_bytes())
        with pytest.raises(ValueError, match="already has photos"):
            recovery.restore_lot_photos(paths, identity, a, n)
        assert (
            catalogue.load(page._path(a), page._details(a))[0].owner == "Current Owner"
        )
    finally:
        page.close()
        page.deleteLater()


def test_missing_saved_photos_are_reported_after_reopening(
    paths, tmp_path, monkeypatch
):
    monkeypatch.setattr(main_page.source_update, "repo_root", lambda: None)
    page = main_page.MainPage(paths)
    page.show()
    try:
        page.create_auction()
        a, n = page.auction_no, page.lot_no
        original = tmp_path / "original.jpg"
        Image.new("RGB", (20, 20), "red").save(original)
        page.form.set_photos([original])
        page.form.owner.setText("Owner")
        assert page.flush()
        saved = page.form.collect().photos[0]
        raw = saved.read_bytes()
        saved.unlink()
        page._clear()
        page.open_lot(a, n)
        assert page.form.photo_warning.isVisible()
        assert "1 saved photo is missing" in page.form.photo_warning.text()
        page.form.owner.setText("New Owner")
        assert page.flush()
        assert "1 saved photo is missing" in page.form.photo_warning.text()
        assert page.form.restore_photos.isVisible()
        page.form.owner.setText("Pending")
        page.form.restore_photos.click()
        assert saved.read_bytes() == raw
        assert not page.form.photo_warning.isVisible()
        assert not page.form.restore_photos.isVisible()
        assert not page.form.photos_changed()
        assert page.form.owner.text() == "Pending"
        assert page.form.is_dirty()
    finally:
        page.close()
        page.deleteLater()


@pytest.mark.parametrize("source", ["current", "revision", "backup", "none"])
def test_restore_partial_lot(paths, tmp_path, source):
    page = main_page.MainPage(paths)
    try:
        page.create_auction()
        a, n = page.auction_no, page.lot_no
        originals = [tmp_path / f"{color}.jpg" for color in ("red", "blue")]
        for p in originals:
            Image.new("RGB", (12, 12), p.stem).save(p)
        page.form.set_photos(originals)
        page.form.owner.setText("Owner")
        assert page.flush()
        first, second = page.form.collect().photos
        raw = second.read_bytes()
        if source != "current":
            recovery.photo_copy_path(page._details(a), n).unlink()
        if source == "revision":
            page.form.owner.setText("Changed")
            assert page.flush()
        if source == "backup":
            backup.create_automatic_backup(paths)
        if source == "current":
            Image.new("RGB", (12, 12), "green").save(first)
        second.unlink()
        unchanged = [first, page._path(a), page._details(a)]
        before = [p.read_bytes() for p in unchanged]
        state = recovery.restore_missing_photos(paths, a, n)
        assert before == [p.read_bytes() for p in unchanged]
        if source == "none":
            assert state.missing == (second.name,)
            assert not second.exists()
        else:
            assert not state.missing
            assert second.read_bytes() == raw
    finally:
        page.close()
        page.deleteLater()


def test_stale_photo_edit_does_not_remove_new_disk_files(paths, tmp_path, monkeypatch):
    monkeypatch.setattr(main_page.source_update, "repo_root", lambda: None)
    page = main_page.MainPage(paths)
    try:
        page.create_auction()
        a, n = page.auction_no, page.lot_no
        original = tmp_path / "original.jpg"
        Image.new("RGB", (20, 20), "red").save(original)
        extra = paths.auction_photos_dir(a) / f"{n}.jpg"
        extra.parent.mkdir()
        Image.new("RGB", (20, 20), "blue").save(extra)
        before = extra.read_bytes()
        page.form.set_photos([original])
        page.form.owner.setText("Owner")
        assert not page.flush()
        assert extra.read_bytes() == before
        assert page.form.is_dirty()
        assert page.form.reload_photos.isVisibleTo(page.form)
        monkeypatch.setattr(
            QMessageBox, "question", lambda *args: QMessageBox.StandardButton.Yes
        )
        page.form.reload_photos.click()
        assert not page.form.is_dirty()
        assert page.form.owner.text() == "Owner"
        assert extra.read_bytes() == before
    finally:
        page.form.mark_saved()
        page.close()
        page.deleteLater()


def test_text_save_does_not_accept_same_name_photo_replacement(
    paths, tmp_path, monkeypatch
):
    monkeypatch.setattr(main_page.source_update, "repo_root", lambda: None)
    page = main_page.MainPage(paths)
    try:
        page.create_auction()
        original = tmp_path / "original.jpg"
        Image.new("RGB", (20, 20), "red").save(original)
        page.form.set_photos([original])
        page.form.owner.setText("Owner")
        assert page.flush()
        saved = page.form.collect().photos[0]
        Image.new("RGB", (20, 20), "blue").save(saved)
        replacement = saved.read_bytes()
        page.form.owner.setText("New Owner")
        assert page.flush()
        assert page.form.reload_photos.isVisibleTo(page.form)
        page.form.set_photos([])
        page.form.owner.setText("Another edit")
        assert page.form.photos_changed()
        assert not page.flush()
        assert saved.read_bytes() == replacement
    finally:
        page.form.mark_saved()
        page.close()
        page.deleteLater()


@pytest.mark.parametrize("available", [True, False])
def test_declining_photos_folder_switch_keeps_original(
    paths, tmp_path, monkeypatch, available
):
    monkeypatch.setattr(main_page.source_update, "repo_root", lambda: None)
    monkeypatch.setattr(main_page.api_key, "saved", lambda: None)
    page = main_page.MainPage(paths)
    old_root = paths.photos_dir
    new_root = tmp_path / "empty"
    if available:
        (new_root / "auction 41000 photos").mkdir(parents=True)
    prompts = []

    def choose(dialog):
        dialog.photos.setText(str(new_root))
        return True

    def decline(parent, title, text, buttons, default):
        prompts.append((text, default))
        return default

    monkeypatch.setattr(main_page.SettingsDialog, "exec", choose)
    monkeypatch.setattr(QMessageBox, "question", decline)
    try:
        page.open_settings()
        assert len(prompts) == 1
        assert ("No auction photos" if available else "unavailable") in prompts[0][0]
        assert prompts[0][1] == QMessageBox.StandardButton.No
        assert paths.photos_dir == old_root
    finally:
        page.close()
        page.deleteLater()
