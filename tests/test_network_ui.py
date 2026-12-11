import base64
import csv
import json
import socket

import pytest
from openpyxl import load_workbook
from PIL import Image
from PySide6.QtCore import QEventLoop, QSettings, QTimer
from PySide6.QtWidgets import QApplication, QFileDialog, QMessageBox
from test_network import batch

from simple_auction.services import network, shipping
from simple_auction.services.config import Config
from simple_auction.ui import main_page, strings
from simple_auction.ui.settings import SettingsDialog


@pytest.fixture
def app(monkeypatch):
    app = QApplication.instance() or QApplication([])
    monkeypatch.setattr(main_page.source_update, "repo_root", lambda: None)
    monkeypatch.setattr(main_page, "is_frozen", lambda: False)
    monkeypatch.setattr(main_page.api_key, "saved", lambda: None)
    return app


@pytest.fixture
def host(app, tmp_path):
    cfg = Config(base_dir=tmp_path / "host", photos_dir=tmp_path / "hostphotos")
    host = network.Host(
        cfg, network.new_code(), port=0, bind="127.0.0.1", discovery=False
    )
    yield host
    host.close()


@pytest.fixture
def windows(app, host, tmp_path):
    windows = []
    for i in range(2):
        settings = network.Sharing(
            "join", f"127.0.0.1:{host.port}", network.PORT, host.code, host.db.identity
        )
        cfg = Config(
            base_dir=tmp_path / f"client{i}",
            photos_dir=tmp_path / f"pics{i}",
            sharing=settings,
        )
        page = main_page.MainPage(cfg)
        page._ui_state = QSettings(
            str(tmp_path / f"window{i}.ini"), QSettings.Format.IniFormat
        )
        page._network_timer.stop()
        page.show()
        windows.append(page)
    app.processEvents()
    yield windows
    for page in windows:
        page._autosave.stop()
        page.shipping._save_timer.stop()
        page.form._dirty = False
        page.shipping.dirty = False
        page.close()
        page.deleteLater()
    app.processEvents()


def poll(window):
    window._poll_shared()
    worker = window._poll_worker
    assert worker is not None
    loop = QEventLoop()
    worker.finished.connect(loop.quit)
    QTimer.singleShot(8000, loop.quit)
    loop.exec()
    QApplication.instance().processEvents()
    assert window._poll_worker is None


def test_shared_photos_folder_warning_does_not_hide_saved_photos(
    windows, host, tmp_path, monkeypatch
):
    a, b = windows
    a.create_auction()
    photo = tmp_path / "new.png"
    Image.new("RGB", (100, 100), "blue").save(photo)
    publish = host.db._publish_photos

    def unavailable(*_args):
        raise PermissionError("Photos directory is unavailable")

    monkeypatch.setattr(host.db, "_publish_photos", unavailable)
    a.form.set_photos([photo])
    a.form._mark_dirty()
    assert a.flush()
    poll(b)
    assert "Photos folder update pending" in b.network_status.text()
    b.open_lot(a.auction_no, a.lot_no)
    [saved] = b.form.collect().photos
    with Image.open(saved) as image:
        assert image.getpixel((0, 0))[2] > 200

    monkeypatch.setattr(host.db, "_publish_photos", publish)
    poll(b)
    assert "Photos folder update pending" not in b.network_status.text()
    assert (host.db.config.auction_photos_dir(a.auction_no) / saved.name).is_file()


def test_archived_offline_edit_is_reported_once_even_without_host(windows, monkeypatch):
    _, page = windows
    store = page.client.store()
    edit = {"op": "new_lot", "auction": 41000, "lot": 41001}
    path = store.add(edit)
    archive = store.keep_conflict(path, edit, "Lot no longer available", None)
    path.unlink()

    def disconnected(*_args, **_kwargs):
        raise network.Unavailable("Host disconnected")

    monkeypatch.setattr(network.Client, "request", disconnected)
    monkeypatch.setattr(network, "find_hosts", lambda *_a, **_k: [])
    notices = []
    monkeypatch.setattr(QMessageBox, "warning", lambda *_args: notices.append(_args))

    poll(page)
    poll(page)

    assert [notice[1] for notice in notices] == [strings.SYNC_CONFLICTS_TITLE]
    assert str(archive) in notices[0][2]
    assert (archive / "edit.json").exists()
    assert store.unseen_conflicts() == []


EXCEL_HEADERS = ["Lot Number", "Title", "Description", "Owner", "Book Number"]


def read_xlsx(path):
    sheet = load_workbook(path).active
    assert [cell.value for cell in sheet[1]] == EXCEL_HEADERS
    return sheet


def test_two_windows_share_create_edit_photos_and_csv(windows, tmp_path, monkeypatch):
    a, b = windows
    a.create_auction()
    a.form.title.setText("Shared title")
    source = tmp_path / "new.png"
    Image.new("RGB", (160, 120), "blue").save(source)
    a.form._photos = [source]
    a.form.book_no.setText("00789")
    assert a.flush()
    poll(b)
    b.open_lot(a.auction_no, a.lot_no)
    assert b.form.title.text() == "Shared Title"
    assert len(b.form.collect().photos) == 1
    with Image.open(b.form.collect().photos[0]) as img:
        assert img.format == "JPEG"
    b.form.owner.setText("Other person")
    assert b.flush()
    poll(a)
    assert a.form.owner.text() == "Other Person"
    output = tmp_path / "export.csv"
    monkeypatch.setattr(
        QFileDialog,
        "getSaveFileName",
        lambda *args: (str(output), strings.EXPORT_CSV_FILTER),
    )
    a.export_auction(a.auction_no)
    with output.open(encoding="cp1252", newline="") as stream:
        lots = list(csv.DictReader(stream))
    assert list(lots[0]) == [
        "Lot Number",
        "Title",
        "Description",
        "Owner",
        "Book Number",
    ]
    assert lots[0]["Owner"] == "Other Person"
    assert lots[0]["Title"] == "Shared Title"
    assert lots[0]["Book Number"] == "00789"

    workbook = tmp_path / "shared.xlsx"
    monkeypatch.setattr(
        QFileDialog,
        "getSaveFileName",
        lambda *args: (str(workbook), strings.EXPORT_XLSX_FILTER),
    )
    a.export_auction(a.auction_no)
    sheet = read_xlsx(workbook)
    assert sheet["D2"].value == "Other Person"
    assert sheet["E2"].value == "00789"
    assert sheet["E2"].number_format == "@"


@pytest.mark.parametrize(
    ("name", "selected", "expected"),
    [
        ("export.csv", strings.EXPORT_CSV_FILTER, "export.csv"),
        ("export.xlsx", strings.EXPORT_XLSX_FILTER, "export.xlsx"),
        ("export", strings.EXPORT_XLSX_FILTER, "export.xlsx"),
        ("export", strings.EXPORT_CSV_FILTER, "export.csv"),
        ("export.txt", strings.EXPORT_CSV_FILTER, None),
        ("", strings.EXPORT_CSV_FILTER, None),
    ],
)
def test_local_export_formats_and_cancel(
    app, tmp_path, monkeypatch, name, selected, expected
):
    page = main_page.MainPage(
        Config(base_dir=tmp_path / "local", photos_dir=tmp_path / "photos")
    )
    try:
        page.create_auction()
        page.form.title.setText('Café, "special"')
        page.form.book_no.setText("0123")
        page.form.desc.setPlainText("First line\nSecond line")
        assert page.flush()
        errors = []
        chosen = str(tmp_path / name) if name else ""
        monkeypatch.setattr(
            QFileDialog, "getSaveFileName", lambda *args: (chosen, selected)
        )
        monkeypatch.setattr(QMessageBox, "critical", lambda *args: errors.append(args))
        page.export_auction(page.auction_no)
        if expected is None:
            assert not list(tmp_path.glob("export*"))
            assert len(errors) == (1 if name else 0)
        elif expected.endswith(".csv"):
            with (tmp_path / expected).open(encoding="cp1252", newline="") as stream:
                lots = list(csv.DictReader(stream))
            assert list(lots[0]) == [
                "Lot Number",
                "Title",
                "Description",
                "Owner",
                "Book Number",
            ]
            assert lots[0]["Title"] == 'Café, "Special"'
            assert lots[0]["Book Number"] == "0123"
            assert not errors
        else:
            sheet = read_xlsx(tmp_path / expected)
            assert sheet["B2"].value == 'Café, "Special"'
            assert sheet["C2"].value == "First line Second line"
            assert sheet["E2"].value == "0123"
            assert sheet["E2"].number_format == "@"
            assert not errors
    finally:
        page._autosave.stop()
        page.shipping._save_timer.stop()
        page.form._dirty = False
        page.close()
        page.deleteLater()
        app.processEvents()


def test_csv_encoding_error_preserves_existing_export_and_excel_text(
    app, tmp_path, monkeypatch
):
    page = main_page.MainPage(
        Config(base_dir=tmp_path / "local", photos_dir=tmp_path / "photos")
    )
    try:
        page.create_auction()
        page.form.title.setText("東京")
        page.form.book_no.setText("007")
        assert page.flush()
        destination = tmp_path / "export.csv"
        destination.write_bytes(b"previous catalogue")
        errors = []
        monkeypatch.setattr(
            QFileDialog, "getSaveFileName", lambda *args: (str(destination), "")
        )
        monkeypatch.setattr(QMessageBox, "critical", lambda *args: errors.append(args))

        page.export_auction(page.auction_no)

        assert len(errors) == 1
        assert destination.read_bytes() == b"previous catalogue"
        assert page.form.title.text() == "東京"
        destination = tmp_path / "export.xlsx"
        page.export_auction(page.auction_no)
        sheet = read_xlsx(destination)
        assert sheet["B2"].value == "東京"
        assert sheet["E2"].value == "007"
        assert len(errors) == 1
    finally:
        page._autosave.stop()
        page.shipping._save_timer.stop()
        page.form._dirty = False
        page.close()
        page.deleteLater()
        app.processEvents()


def test_conflicting_draft_is_retained_and_explicit_reload_resolves(
    windows, monkeypatch
):
    a, b = windows
    a.create_auction()
    poll(b)
    b.open_lot(a.auction_no, a.lot_no)
    a.form.title.setText("Alice")
    b.form.title.setText("Bob draft")
    assert a.flush()
    assert not b.flush()
    poll(b)
    assert b.form.title.text() == "Bob Draft" and b.form.is_dirty()
    assert "your edits kept" in b.network_status.text()
    monkeypatch.setattr(
        QMessageBox, "question", lambda *args: QMessageBox.StandardButton.Yes
    )
    b.reload_shared()
    assert b.form.title.text() == "Alice" and not b.form.is_dirty()
    drafts = list((b.config.data_dir / "shared-drafts").glob("*.json"))
    assert len(drafts) == 1
    assert json.loads(drafts[0].read_text())["lot"]["title"] == "Bob Draft"


def test_shipping_ui_merges_updates_and_recovers_failed_download(
    windows, tmp_path, monkeypatch
):
    a, b = windows
    initial = network.batch_data(batch())
    key = network.shipping_key(initial["auction"])
    a.client.request("save_shipping", key=key, batch=initial, expected=None)
    for window in windows:
        assert window.shipping.activate()
        window.shipping.buyers.setCurrentCell(0 if window is a else 1, 0)
    a.shipping.measurements["weight_lb"].setText("2.5")
    b.shipping.measurements["weight_lb"].setText("3")
    assert a.shipping.flush() and b.shipping.flush()
    poll(a)
    assert [v.packages[0].weight_oz for v in a.shipping.batch.buyers] == [40, 48]
    for window in windows:
        for key in ("length", "width", "height"):
            window.shipping.measurements[key].setText("10")
        window.shipping.ready_next.click()
        assert window.shipping.flush()
    poll(a)
    output = tmp_path / "ship.csv"
    actual_write = main_page.storage.atomic_write

    def fail_output(path, data):
        if path == output:
            raise OSError("disk full")
        return actual_write(path, data)

    monkeypatch.setattr(main_page.storage, "atomic_write", fail_output)
    with pytest.raises(shipping.ShippingError, match="host saved"):
        a.shipping._export_batch(output, True)
    assert a.shipping._pending_export_path().exists()
    poll(a)
    assert "Recover" in a.shipping.export_button.text()
    monkeypatch.setattr(main_page.storage, "atomic_write", actual_write)
    saved = a.shipping._export_batch(output, True)
    assert output.is_file() and not a.shipping._pending_export_path().exists()
    assert all(p.exported_at for buyer in saved.buyers for p in buyer.packages)
    poll(b)
    assert not b.shipping._ready()
    export = b.shipping._last_export()
    raw = b.client.request(
        "download_export", id=export.exported_file.removeprefix("shared:")
    )
    assert base64.b64decode(raw) == output.read_bytes()


def test_settings_host_toggle_and_real_pairing_test(app, host, tmp_path):
    dialog = SettingsDialog(Config(base_dir=tmp_path), [])
    dialog.show_section("Sharing")
    dialog.show()
    app.processEvents()
    widget = dialog.network
    assert not widget.enabled.isChecked()
    widget.enabled.setChecked(True)
    widget.host_toggle.setChecked(True)
    assert widget.host_panel.isVisible() and not widget.join_panel.isVisible()
    settings = widget.value()
    assert (
        settings.mode == "host"
        and len(settings.code) == 6
        and settings.code.isascii()
        and settings.code.isdigit()
    )
    widget.host_toggle.setChecked(False)
    widget.address.setText(f"127.0.0.1:{host.port}")
    widget.code.setText(host.code)
    widget.test_connection()
    assert "Connected" in widget.status.text()
    assert widget.value().share_id == host.db.identity
    dialog.close()
    dialog.deleteLater()
    app.processEvents()


def test_saving_host_settings_starts_server_and_switching_off_stops_it(
    app, tmp_path, monkeypatch
):
    path = tmp_path / "config.json"
    save = Config.save
    monkeypatch.setattr(Config, "save", lambda self: save(self, path))
    actual_host = network.Host
    monkeypatch.setattr(
        network,
        "Host",
        lambda config, code, port: actual_host(
            config, code, port, bind="127.0.0.1", discovery=False
        ),
    )
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    page = main_page.MainPage(
        Config(base_dir=tmp_path / "data", photos_dir=tmp_path / "pics")
    )
    page._ui_state = QSettings(str(tmp_path / "window.ini"), QSettings.Format.IniFormat)

    def host_settings(dialog):
        dialog.network.enabled.setChecked(True)
        dialog.network.host_toggle.setChecked(True)
        dialog.network.port.setText(str(port))
        dialog.accept()
        return dialog.result()

    monkeypatch.setattr(SettingsDialog, "exec", host_settings)
    page.open_settings()
    assert page.host and page.client.snapshot()["identity"] == page.host.db.identity
    page.create_auction()
    saved = Config.load(path)
    identity = page.host.db.identity
    code = saved.sharing.code
    assert saved.sharing.mode == "host"
    page.close()
    page.deleteLater()
    app.processEvents()
    # Reopening after an app update or power cycle restores hosting without Settings.
    page = main_page.MainPage(Config.load(path))
    page._ui_state = QSettings(
        str(tmp_path / "reopened.ini"), QSettings.Format.IniFormat
    )
    assert page.host and page.host.code == code
    assert page.host.db.identity == identity
    assert len(page.client.snapshot()["auctions"]) == 1

    def disable(dialog):
        dialog.network.enabled.setChecked(False)
        dialog.accept()
        return dialog.result()

    monkeypatch.setattr(SettingsDialog, "exec", disable)
    page.open_settings()
    assert page.host is None and isinstance(page.client, network.LocalClient)
    assert len(page.client.snapshot()["auctions"]) == 1
    assert Config.load(path).sharing.mode == "off"
    page.close()
    page.deleteLater()
    app.processEvents()


def test_disconnected_client_can_open_settings_and_keep_unsaved_draft(
    windows, monkeypatch
):
    a, b = windows
    a.create_auction()
    poll(b)
    b.open_lot(a.auction_no, a.lot_no)
    b.form.title.setText("Keep this draft")
    original_request = b.client.request

    def offline(*args, **kwargs):
        raise network.NetworkError("host unavailable")

    monkeypatch.setattr(b.client, "request", offline)
    assert not b.flush()

    def save_settings(dialog):
        dialog.accept()
        return dialog.result()

    monkeypatch.setattr(SettingsDialog, "exec", save_settings)
    save = Config.save
    monkeypatch.setattr(
        Config, "save", lambda self: save(self, self.base_dir / "config.json")
    )
    b.open_settings()
    assert b.form.title.text() == "Keep This Draft"
    assert b.form.is_dirty()
    backups = list((b.config.data_dir / "shared-drafts").glob("*.json"))
    assert (
        backups
        and json.loads(backups[-1].read_text())["lot"]["title"] == "Keep This Draft"
    )
    monkeypatch.setattr(b.client, "request", original_request)
    assert b.flush()


@pytest.mark.parametrize("buyer_ids", [None, ["1"]])
def test_pending_export_can_be_recovered_after_restarting_shipping_page(
    windows, tmp_path, monkeypatch, buyer_ids
):
    a, _ = windows
    data = network.batch_data(batch())
    key = network.shipping_key(data["auction"])
    a.client.request("save_shipping", key=key, batch=data, expected=None)
    page = a.shipping
    page.activate()
    actual_request = a.client.request
    dropped = False

    def lose_response(op, **args):
        nonlocal dropped
        result = actual_request(op, **args)
        if op in {"export_shipping", "export_selected_shipping"} and not dropped:
            dropped = True
            raise network.NetworkError("Lost export response")
        return result

    monkeypatch.setattr(a.client, "request", lose_response)
    with pytest.raises(network.NetworkError):
        page._export_batch(tmp_path / "lost.csv", False, buyer_ids)
    assert (
        json.loads(page._pending_export_path().read_bytes())["buyer_ids"] == buyer_ids
    )
    monkeypatch.setattr(a.client, "request", actual_request)
    restarted = main_page.ShippingPage(page.folder)
    restarted.set_connection(a.client, True)
    try:
        assert restarted.activate()
        assert not restarted._ready()
        assert restarted.export_button.isEnabled()
        assert "Recover" in restarted.export_button.text()
        recovered = restarted._export_batch(tmp_path / "recovered.csv", False)
        assert recovered.buyers[0].packages[0].exported_at
        assert bool(recovered.buyers[1].packages[0].exported_at) == (buyer_ids is None)
        assert not restarted.export_selected_button.isEnabled()
        assert (tmp_path / "recovered.csv").exists()
        assert not restarted._pending_export_path().exists()
    finally:
        restarted.deleteLater()
        QApplication.instance().processEvents()


@pytest.mark.parametrize("mode", ["host", "join"])
def test_legacy_pairing_is_displayed_as_six_digits_without_forgetting_it(
    app, tmp_path, mode
):
    legacy = "saved-code-from-the-previous-version"
    settings = network.Sharing(mode, "127.0.0.1", network.PORT, legacy)
    dialog = SettingsDialog(Config(base_dir=tmp_path, sharing=settings), [])
    try:
        field = dialog.network.host_code if mode == "host" else dialog.network.code
        assert field.text() == network.pairing_code(legacy)
        assert len(field.text()) == 6
        assert dialog.sharing().code == legacy
    finally:
        dialog.deleteLater()
        app.processEvents()


def test_saved_client_reconnects_when_host_returns_at_new_address(
    app, tmp_path, monkeypatch
):
    save = Config.save
    monkeypatch.setattr(
        Config, "save", lambda self: save(self, self.base_dir / "config.json")
    )
    find_hosts = network.find_hosts
    monkeypatch.setattr(
        network,
        "find_hosts",
        lambda timeout=1.5: find_hosts(timeout, destinations=["127.0.0.1"]),
    )
    warnings = []
    monkeypatch.setattr(QMessageBox, "warning", lambda *args: warnings.append(args))
    cfg = Config(base_dir=tmp_path / "host", photos_dir=tmp_path / "host-pics")
    original = network.Host(cfg, "000042", port=0, bind="127.0.0.1", discovery=False)
    old_port = original.port
    identity = original.db.identity
    original.close()
    joining = Config(
        base_dir=tmp_path / "client",
        photos_dir=tmp_path / "client-pics",
        sharing=network.Sharing(
            "join", f"127.0.0.1:{old_port}", network.PORT, "000042", identity
        ),
    )
    joining.save()
    path = joining.base_dir / "config.json"
    page = main_page.MainPage(Config.load(path))
    page._ui_state = QSettings(str(tmp_path / "client.ini"), QSettings.Format.IniFormat)
    page._network_timer.stop()
    moved = stranger = reopened = None
    try:
        assert (
            warnings == []
        )  # A saved connection waits quietly for a late-starting host.
        assert Config.load(path).sharing == joining.sharing
        # Another computer can occupy the old address after DHCP changes. Its
        # database must never be adopted, even if it happens to use the same PIN.
        stranger_cfg = Config(
            base_dir=tmp_path / "stranger", photos_dir=tmp_path / "stranger-pics"
        )
        stranger = network.Host(
            stranger_cfg, "000042", port=old_port, bind="127.0.0.1", discovery=False
        )
        moved = network.Host(cfg, "000042", port=0, bind="127.0.0.1", discovery=True)
        moved.db.dispatch("new_auction", {})
        page.client._next_discovery = (
            0  # Avoid waiting for the offline discovery cooldown in this test.
        )
        poll(page)
        address = f"http://127.0.0.1:{moved.port}"
        assert page.client.address == address
        assert page.client.identity == identity != stranger.db.identity
        assert "Connected" in page.network_status.text()
        saved = Config.load(path).sharing
        assert (saved.address, saved.code, saved.share_id) == (
            address,
            "000042",
            identity,
        )
        assert len(page._shared_snapshot["auctions"]) == 1
        page.close()
        page.deleteLater()
        app.processEvents()
        page = None
        reopened = main_page.MainPage(Config.load(path))
        reopened._ui_state = QSettings(
            str(tmp_path / "restarted.ini"), QSettings.Format.IniFormat
        )
        reopened._network_timer.stop()
        assert reopened.client.address == address
        assert reopened.client.identity == identity
        # A restart opens the saved copy at once; the first poll connects.
        assert "Offline" in reopened.network_status.text()
        assert len(reopened._shared_snapshot["auctions"]) == 1
        poll(reopened)
        assert "Connected" in reopened.network_status.text()
        assert not reopened.client.offline
        moved.close()
        poll(reopened)
        assert "Offline" in reopened.network_status.text()
        assert reopened.client.offline
        assert len(reopened._shared_snapshot["auctions"]) == 1
        assert Config.load(path).sharing == saved
        assert warnings == []
    finally:
        for window in (page, reopened):
            if window is not None:
                window.close()
                window.deleteLater()
        if stranger:
            stranger.close()
        if moved:
            moved.close()
        app.processEvents()


def test_remote_deletion_keeps_dirty_local_form(windows):
    a, b = windows
    a.create_auction()
    poll(b)
    b.open_lot(a.auction_no, a.lot_no)
    b.form.title.setText("Keep my unsaved work")
    snapshot = a.client.snapshot()
    a.client.request(
        "delete",
        auction=a.auction_no,
        numbers=[a.lot_no],
        expected=snapshot["auctions"][str(a.auction_no)],
    )
    poll(b)
    assert b.form.is_dirty()
    assert b.form.title.text() == "Keep my unsaved work"
    assert not b.flush()
    assert b.form.title.text() == "Keep My Unsaved Work"


def test_reload_stops_if_draft_cannot_be_preserved(windows, monkeypatch):
    a, b = windows
    a.create_auction()
    poll(b)
    b.open_lot(a.auction_no, a.lot_no)
    b.form.title.setText("Keep this draft")
    monkeypatch.setattr(
        QMessageBox, "question", lambda *args: QMessageBox.StandardButton.Yes
    )
    warnings = []
    monkeypatch.setattr(QMessageBox, "warning", lambda *args: warnings.append(args))

    def fail():
        raise OSError("Disk full")

    monkeypatch.setattr(b, "_connection_drafts", fail)
    b.reload_shared()
    assert b.form.title.text() == "Keep this draft"
    assert b.form.is_dirty()
    assert warnings


def test_preserved_draft_contains_independent_photo_copy(windows, tmp_path):
    from pathlib import Path

    a, _ = windows
    a.create_auction()
    source = tmp_path / "draft-photo.png"
    Image.new("RGB", (100, 100), "green").save(source)
    a.form.set_photos([source])
    a.form._mark_dirty()
    draft = a._connection_drafts()
    data = json.loads(draft["backup"].read_text())
    copied = Path(data["lot"]["photos"][0])
    assert copied != source
    assert copied.read_bytes() == source.read_bytes()


def test_joining_window_keeps_working_offline_and_syncs_when_host_returns(
    windows, host, monkeypatch
):
    a, b = windows
    warnings = []
    monkeypatch.setattr(QMessageBox, "warning", lambda *args: warnings.append(args))
    a.create_auction()
    auction, first = a.auction_no, a.lot_no
    poll(b)
    config, code = host.db.config, host.code
    host.close()
    host.close = lambda: None  # the fixture would stop it again
    returned = None
    try:
        # Unreachable: browse, edit and add lots from the copy on this computer.
        b.open_lot(auction, first)
        assert b.client.offline
        assert "Offline" in b.network_status.text()
        b.form.owner.setText("J. Smith")
        b.form.title.setText("Edited offline")
        assert b.flush()
        assert b.form.save_state.text().startswith(
            main_page.strings.SAVED_OFFLINE + " · "
        )
        assert (auction, first) in b._last_saved
        b.create_lot(auction)
        assert b.lot_no == first + 1
        b.form.title.setText("Added offline")
        b.form.make.setText("Maker")
        b.form.condition.setCurrentIndex(b.form.condition.findText("Good"))
        assert b.flush()
        assert "2 edits" in b.network_status.text()
        # Output is counted, and its page drawn, from this computer alone.
        assert b.output.has(auction, first + 1)
        assert b.info_chip.text() == "1 filled in"
        reports = []
        monkeypatch.setattr(
            b.output_page, "show_report", lambda *args: reports.append(args)
        )
        b.refresh_output()
        [(_, pipeline, *_)] = reports
        assert pipeline is not None and pipeline.total == 2
        poll(b)  # still unreachable: nothing lost, nothing blocks
        assert b.client.offline and b.lot_no == first + 1
        assert b.output.has(auction, first + 1)  # the old host copy isn't adopted
        assert warnings == []

        # The host returns; someone else took the lot number used offline.
        returned = network.Host(config, code, port=0, bind="127.0.0.1", discovery=False)
        returned.db.dispatch("new_lot", {"auction": auction})
        b.client.address = f"http://127.0.0.1:{returned.port}"  # as discovery would
        poll(b)
        assert not b.client.offline
        assert "Connected" in b.network_status.text()
        assert (b.auction_no, b.lot_no) == (auction, first + 2)
        assert b.form.title.text() == "Maker Added Offline Good Condition"
        lots = {
            v["lot_number"]: v["title"]
            for v in returned.db.dispatch("snapshot", {})["auctions"][str(auction)]
        }
        # The saved title is composed from the make and condition as well.
        assert lots == {
            first: "Edited Offline",
            first + 1: "",
            first + 2: "Maker Added Offline Good Condition",
        }
        # The output counted offline follows the lot to its new number.
        counted = returned.db.dispatch("snapshot", {})["output"]["info"]
        assert [(r["auction"], r["lot"]) for r in counted] == [(auction, first + 2)]
        assert b.output.has(auction, first + 2)
        assert not b.output.has(auction, first + 1)
        # Later saves of the renumbered open lot go to its new number.
        b.form.title.setText("Edited after sync")
        assert b.flush()
        poll(b)
        after = {
            v["lot_number"]: v["title"]
            for v in returned.db.dispatch("snapshot", {})["auctions"][str(auction)]
        }
        # Replacing the whole title deliberately removes generated wording;
        # reconnecting must not put it back or discard the underlying fields.
        assert after[first + 2] == "Edited After Sync"
        b.open_lot(auction, first)
        b.open_lot(auction, first + 2)
        assert b.form.title.text() == "Edited After Sync"
        assert b.form.make.text() == "Maker"
        assert b.form.condition.currentText() == "Good"
        assert after[first + 1] == ""
        assert warnings == []
    finally:
        if returned:
            returned.close()


def test_joining_computer_is_offered_its_own_hidden_auctions(windows, monkeypatch):
    from simple_auction.models import Lot
    from simple_auction.services import catalogue, excel
    from simple_auction.services.lot_details import details_path

    a, _ = windows
    for auction in (77000, 78000):
        path = excel.auction_path(a.config.auctions_dir, auction)
        excel.create_auction(path)
        catalogue.add(
            path,
            details_path(a.config.data_dir, auction),
            [Lot(auction, title=f"Mine {auction}")],
        )
    asked = []
    answer = {"copy": True}

    def clicked(box):
        asked.append(box.text())
        label = main_page.strings.LOCAL_AUCTIONS_COPY
        return next(
            (b for b in box.buttons() if answer["copy"] and b.text() == label), None
        )

    monkeypatch.setattr(QMessageBox, "exec", lambda box: 0)
    monkeypatch.setattr(QMessageBox, "clickedButton", clicked)
    # Copy one, decline the other.
    (path := excel.auction_path(a.config.auctions_dir, 78000)).rename(
        path.with_suffix(".hidden")
    )
    a._local_offer = None
    poll(a)
    assert len(asked) == 1 and "Auction 77000" in asked[0]
    assert "77000" in a._shared_snapshot["auctions"]
    assert a._catalogue_lots[77000][0].title == "Mine 77000"
    path.with_suffix(".hidden").rename(path)
    answer["copy"] = False
    a._local_offer = None
    poll(a)
    assert len(asked) == 2 and "Auction 78000" in asked[1]
    assert "78000" not in a._shared_snapshot["auctions"]
    # A declined auction is not asked about again until its workbook changes.
    a._local_offer = None
    poll(a)
    assert len(asked) == 2


@pytest.mark.parametrize("host_up", [True, False])
@pytest.mark.parametrize("remove_host", ["turn off sharing", "clear saved address"])
def test_disabling_sharing_in_settings_is_not_reconnected_after_restart(
    app, host, tmp_path, monkeypatch, host_up, remove_host
):
    save = Config.save
    monkeypatch.setattr(
        Config, "save", lambda self: save(self, self.base_dir / "config.json")
    )
    joining = Config(
        base_dir=tmp_path / "client",
        photos_dir=tmp_path / "client-pics",
        sharing=network.Sharing(
            "join", f"127.0.0.1:{host.port}", network.PORT, host.code, host.db.identity
        ),
    )
    joining.save()
    path = joining.base_dir / "config.json"
    page = main_page.MainPage(Config.load(path))
    page._ui_state = QSettings(str(tmp_path / "client.ini"), QSettings.Format.IniFormat)
    page._network_timer.stop()
    reopened = None
    try:
        # Cache the shared copy while connected, then optionally lose the host.
        poll(page)
        assert "Connected" in page.network_status.text()
        if not host_up:
            host.close()
            host.close = lambda: None  # the fixture would stop it again

        def disable(dialog):
            if remove_host == "clear saved address":
                dialog.network.address.clear()
            else:
                dialog.network.enabled.setChecked(False)
                dialog.network.port.clear()  # Hidden host settings cannot block turning sharing off.
            dialog.accept()
            return dialog.result()

        monkeypatch.setattr(SettingsDialog, "exec", disable)
        warnings = []
        monkeypatch.setattr(QMessageBox, "warning", lambda *args: warnings.append(args))
        page.open_settings()
        assert not warnings
        saved = Config.load(path).sharing
        assert saved.mode == "off"
        assert saved.address == ""
        assert saved.share_id == ""
        assert page.config.sharing.mode == "off"
        assert page.host is None
        page.close()
        page.deleteLater()
        app.processEvents()
        page = None

        # After a restart nothing may contact a host, even one that is still
        # running, and the periodic poll must not be scheduled.
        def contacted(name):
            def fail(*args, **kwargs):
                raise AssertionError(f"restart contacted the network via {name}")

            return fail

        monkeypatch.setattr(network, "Client", contacted("Client"))
        monkeypatch.setattr(network, "Host", contacted("Host"))
        monkeypatch.setattr(network, "find_hosts", contacted("find_hosts"))
        reopened = main_page.MainPage(Config.load(path))
        reopened._ui_state = QSettings(
            str(tmp_path / "restarted.ini"), QSettings.Format.IniFormat
        )
        assert reopened.config.sharing.mode == "off"
        assert reopened.host is None
        assert not reopened._network_timer.isActive()
        assert reopened.network_status.isHidden()
        app.processEvents()
        assert reopened._poll_worker is None
    finally:
        for window in (page, reopened):
            if window is not None:
                window.close()
                window.deleteLater()
        app.processEvents()
