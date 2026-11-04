"""Update actions must not get ahead of saving the current staff work."""

from types import SimpleNamespace

import pytest
from PySide6.QtCore import QSettings
from PySide6.QtWidgets import QApplication, QMessageBox

from simple_auction.services import catalogue
from simple_auction.services.config import Config
from simple_auction.services.source_update import SourceStatus
from simple_auction.services.updates import UpdateInfo
from simple_auction.ui import main_page, source_update_dialog, strings, update_dialog

URL = "https://example.invalid/update.exe"


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def page(app, tmp_path, monkeypatch):
    monkeypatch.setattr(main_page.source_update, "repo_root", lambda: None)
    monkeypatch.setattr(main_page, "is_frozen", lambda: False)
    config = Config(base_dir=tmp_path / "catalogue", photos_dir=tmp_path / "photos")
    window = main_page.MainPage(config)
    window._ui_state = QSettings(
        str(tmp_path / "window.ini"), QSettings.Format.IniFormat
    )
    yield window
    window._autosave.stop()
    window.shipping._save_timer.stop()
    window.form.mark_saved()
    window.shipping.dirty = False
    window.close()
    window.deleteLater()
    app.processEvents()


def _dirty_lot(window):
    window.create_auction()
    window.form.make.setText("Colt")
    window.form.title.setText("Nice gun")
    window.form._apply_title_fields()
    assert window.form.is_dirty()
    return window._path(window.auction_no)


def _recording_dialog(calls):
    """Stands in for a modal update dialog; records the guard it was given."""

    class Dialog:
        restart_requested = SimpleNamespace(connect=lambda _slot: None)

        def __init__(self, *args, **kwargs):
            calls.append(kwargs.get("before_update"))

        def exec(self):
            return 0

    return Dialog


def test_failed_save_prevents_windows_install_and_quit(app, monkeypatch, tmp_path):
    info = UpdateInfo("99.0.0", URL, "", True, "a" * 64)
    calls = []
    dialog = update_dialog.UpdateDialog(None, info, before_update=lambda: False)
    monkeypatch.setattr(update_dialog, "can_install_update_windows", lambda: True)
    monkeypatch.setattr(
        update_dialog,
        "launch_windows_installer",
        lambda path: calls.append("install") or True,
    )
    monkeypatch.setattr(
        update_dialog.QCoreApplication, "quit", lambda: calls.append("quit")
    )
    try:
        dialog._on_download_complete(True, str(tmp_path / "update.exe"), "Windows")
        assert calls == []
    finally:
        dialog.close()
        dialog.deleteLater()


def test_windows_install_runs_only_after_guard_saved_work(app, monkeypatch, tmp_path):
    info = UpdateInfo("99.0.0", URL, "", True, "a" * 64)
    order = []
    outcomes = iter([False, True])
    dialog = update_dialog.UpdateDialog(
        None, info, before_update=lambda: order.append("save") or next(outcomes)
    )
    monkeypatch.setattr(update_dialog, "can_install_update_windows", lambda: True)
    monkeypatch.setattr(
        update_dialog,
        "launch_windows_installer",
        lambda path: order.append("install") or True,
    )
    monkeypatch.setattr(
        update_dialog.QCoreApplication, "quit", lambda: order.append("quit")
    )
    try:
        path = str(tmp_path / "update.exe")
        dialog._on_download_complete(True, path, "Windows")
        assert order == ["save"]
        dialog._on_download_complete(True, path, "Windows")
        assert order == ["save", "save", "install", "quit"]
    finally:
        dialog.close()
        dialog.deleteLater()


def test_failed_save_prevents_source_update(app, monkeypatch, tmp_path):
    monkeypatch.setattr(
        source_update_dialog.SourceCheckThread, "start", lambda self: None
    )
    started = []
    monkeypatch.setattr(
        source_update_dialog.SourceApplyThread,
        "start",
        lambda self: started.append(True),
    )
    dialog = source_update_dialog.SourceUpdateDialog(
        tmp_path, before_update=lambda: False
    )
    dialog._on_checked(SourceStatus(behind=1, changes=["Update"]), "")
    try:
        dialog._apply()
        assert started == []
        assert dialog._update_btn.isEnabled()
    finally:
        dialog.close()
        dialog.deleteLater()


def test_source_update_retry_after_blocked_save_applies_once(
    app, monkeypatch, tmp_path
):
    monkeypatch.setattr(
        source_update_dialog.SourceCheckThread, "start", lambda self: None
    )
    order = []
    outcomes = iter([False, True])
    monkeypatch.setattr(
        source_update_dialog.SourceApplyThread,
        "start",
        lambda self: order.append("apply"),
    )
    dialog = source_update_dialog.SourceUpdateDialog(
        tmp_path, before_update=lambda: order.append("save") or next(outcomes)
    )
    dialog._on_checked(SourceStatus(behind=1, changes=["Update"]), "")
    try:
        dialog._apply()
        assert order == ["save"] and dialog._update_btn.isEnabled()
        dialog._apply()
        assert order == ["save", "save", "apply"]
        assert not dialog._update_btn.isEnabled()
    finally:
        dialog.close()
        dialog.deleteLater()


@pytest.mark.parametrize("busy", ["catalogue", "shipping"])
def test_update_is_postponed_while_either_workspace_is_busy(page, monkeypatch, busy):
    _dirty_lot(page)
    path = page._path(page.auction_no)
    before = path.read_bytes()
    warnings = []
    monkeypatch.setattr(QMessageBox, "warning", lambda *a: warnings.append(a[1]))
    saves = []
    monkeypatch.setattr(catalogue, "save", lambda *a, **k: saves.append(a))
    if busy == "catalogue":
        page._io_busy = True
    else:
        page.shipping.busy = True
    try:
        assert page._prepare_update() is False
        assert warnings == ["Update postponed"]
        assert saves == []
        assert page.form.is_dirty()
        assert path.read_bytes() == before
    finally:
        page._io_busy = False
        page.shipping.busy = False


def test_failed_lot_save_blocks_update_and_retry_after_it_succeeds(page, monkeypatch):
    _dirty_lot(page)
    real_save = catalogue.save
    failed = False

    def fail_once(*args, **kwargs):
        nonlocal failed
        if not failed:
            failed = True
            raise OSError("disk full")
        return real_save(*args, **kwargs)

    monkeypatch.setattr(catalogue, "save", fail_once)
    warnings = []
    monkeypatch.setattr(QMessageBox, "warning", lambda *a: warnings.append(a[1]))
    assert page._prepare_update() is False
    assert page.form.is_dirty()
    assert warnings and warnings[-1] == strings.ERROR_TITLE
    assert page._prepare_update() is True
    assert not page.form.is_dirty()
    saved = catalogue.load(page._path(page.auction_no), page._details(page.auction_no))
    assert saved[0].title == "Colt Nice Gun"


def test_failed_shipping_save_blocks_before_leaving_lot(page, monkeypatch):
    _dirty_lot(page)
    calls = []
    monkeypatch.setattr(
        page.shipping, "flush", lambda *a, **k: calls.append("ship") or False
    )
    monkeypatch.setattr(page, "_leave_lot", lambda: calls.append("lot") or True)
    assert page._prepare_update() is False
    assert calls == ["ship"]
    assert page.form.is_dirty()


def test_shipping_is_flushed_before_the_open_lot_is_saved(page, monkeypatch):
    _dirty_lot(page)
    calls = []
    real_flush = page.shipping.flush
    monkeypatch.setattr(
        page.shipping,
        "flush",
        lambda *a, **k: calls.append("ship") or real_flush(*a, **k),
    )
    real_leave = page._leave_lot
    monkeypatch.setattr(page, "_leave_lot", lambda: calls.append("lot") or real_leave())
    assert page._prepare_update() is True
    assert calls == ["ship", "lot"]
    assert not page.form.is_dirty()


def test_restart_warns_and_does_not_launch_when_close_is_refused(page, monkeypatch):
    launched, quits, warnings = [], [], []
    monkeypatch.setattr(
        main_page.subprocess, "Popen", lambda *a, **k: launched.append(a)
    )
    monkeypatch.setattr(main_page.QApplication, "quit", lambda: quits.append(True))
    monkeypatch.setattr(QMessageBox, "warning", lambda *a: warnings.append(a[1]))
    page.close = lambda: False
    page._restart_after_update()
    assert warnings == ["Restart postponed"]
    assert launched == [] and quits == []


def test_update_menu_and_button_prompts_receive_the_save_guard(
    app, tmp_path, monkeypatch
):
    monkeypatch.setattr(main_page.source_update, "repo_root", lambda: tmp_path)
    monkeypatch.setattr(main_page, "is_frozen", lambda: False)
    monkeypatch.setattr(main_page, "SourceCheckThread", lambda root: _Idle())
    calls = []
    monkeypatch.setattr(main_page, "SourceUpdateDialog", _recording_dialog(calls))
    window = main_page.MainPage(
        Config(base_dir=tmp_path / "c", photos_dir=tmp_path / "p")
    )
    window._ui_state = QSettings(str(tmp_path / "w.ini"), QSettings.Format.IniFormat)
    try:
        help_menu = window.menuBar().actions()[-1].menu()
        action = next(
            a for a in help_menu.actions() if a.text() == strings.MENU_CHECK_UPDATES
        )
        action.trigger()
        window.update_button.click()
        assert calls == [window._prepare_update] * 2
    finally:
        window._autosave.stop()
        window.form.mark_saved()
        window.close()
        window.deleteLater()
        app.processEvents()


def test_startup_app_update_prompt_receives_the_save_guard(page, monkeypatch):
    calls = []
    monkeypatch.setattr(main_page, "UpdateDialog", _recording_dialog(calls))
    info = UpdateInfo("99.0.0", URL, "", True, "a" * 64)
    page._on_startup_update_checked(info)
    assert calls == [page._prepare_update]


class _Idle:
    """Startup check thread stand-in; the real one would run git or curl."""

    checked = SimpleNamespace(connect=lambda _slot: None)

    def start(self):
        pass

    def isRunning(self):
        return False
