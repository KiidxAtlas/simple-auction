"""The single app bar, backup reminder, command palette and flow stretch."""

from datetime import UTC, datetime, timedelta

import pytest
from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QLabel, QWidget

from simple_auction.services.config import Config
from simple_auction.ui import main_page, strings
from simple_auction.ui.command_palette import Command, CommandPalette, matches
from simple_auction.ui.flow_layout import FlowLayout


@pytest.fixture
def app():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def window(app, tmp_path, monkeypatch):
    monkeypatch.setattr(main_page.source_update, "repo_root", lambda: None)
    monkeypatch.setattr(main_page, "is_frozen", lambda: False)
    page = main_page.MainPage(
        Config(base_dir=tmp_path / "catalogue", photos_dir=tmp_path / "photos")
    )
    yield page
    page._autosave.stop()
    page.form.mark_saved()
    page.close()
    page.deleteLater()


def test_backup_reminder_only_when_missing_or_old():
    now = datetime(2026, 12, 11, tzinfo=UTC)
    assert main_page.backup_reminder(None, now)[0] == strings.BACKUP_NONE
    recent = {"created_at": (now - timedelta(days=2)).isoformat(), "path": "/b"}
    text, tip = main_page.backup_reminder(recent, now)
    assert text == "" and "/b" in tip
    old = {"created_at": (now - timedelta(days=9)).isoformat(), "path": "/b"}
    assert main_page.backup_reminder(old, now)[0] == "Backup 9 days old"
    # An unreadable date is not treated as overdue.
    assert main_page.backup_reminder({"created_at": "?"}, now)[0] == ""


def test_flow_stretch_pushes_later_items_right(app):
    host = QWidget()
    layout = FlowLayout(host, spacing=4)
    left, right = QLabel("left"), QLabel("right")
    layout.addWidget(left)
    layout.addStretch()
    layout.addWidget(right)
    host.resize(600, 40)
    host.show()
    app.processEvents()
    assert left.x() == 0
    assert right.geometry().right() == 599
    # Too narrow for one row: it still wraps, nothing overlaps.
    host.resize(left.sizeHint().width() + 2, 80)
    app.processEvents()
    assert right.y() > left.y()
    host.deleteLater()


def test_palette_filters_by_every_word_and_runs_the_choice(app):
    ran = []
    commands = [
        Command("Export auction…", lambda: ran.append("export")),
        Command("New lot", lambda: ran.append("new"), "Ctrl+N"),
        Command(
            "41001  Colt Python", lambda: ran.append("lot"), "Auction 41000", "Lots"
        ),
    ]
    assert matches(commands[2], "python 41000")
    assert not matches(commands[2], "python ruger")
    dialog = CommandPalette(commands)
    # Lots only appear once something is typed.
    assert dialog.results.count() == 2
    dialog.search.setText("colt")
    assert dialog.results.count() == 1
    dialog.search.setText("")
    QTest.keyClick(dialog.search, Qt.Key.Key_Down)
    QTest.keyClick(dialog.search, Qt.Key.Key_Return)
    assert dialog.chosen is commands[1]
    dialog.chosen.run()
    assert ran == ["new"]
    dialog.search.setText("zzz")
    assert dialog.results.count() == 0 and not dialog.empty.isHidden()
    dialog.deleteLater()


def test_one_app_bar_and_slim_auction_row(window):
    labels = {
        b.text() for b in window.auction_toolbar.findChildren(main_page.QPushButton)
    }
    # Recovery and backup live in Tools, not in the auction row.
    assert "Recover deleted items…" not in labels
    assert "Back up now…" not in labels
    assert window.spellcheck_button.objectName() != "primary"
    # Auction-only commands are hidden until an auction is open.
    assert window.auction_export.isHidden() and not window.auction_export.isEnabled()
    window.create_auction()
    assert not window.auction_export.isHidden()


def test_palette_lists_lots_and_opens_one(window, monkeypatch):
    window.create_auction()
    auction, first = window.auction_no, window.lot_no
    window.form.make.setText("Colt")
    window.form.owner.setText("J. Smith")
    assert window.flush()
    window.create_lot(auction)
    assert window.lot_no != first
    lots = [c for c in window._commands() if c.group == "Lots"]
    target = next(c for c in lots if c.label.startswith(str(first)))
    target.run()
    assert (window.auction_no, window.lot_no) == (auction, first)


def test_identification_puts_serial_first_and_one_c_and_r_label(app, window):
    window.create_auction()
    form = window.form
    form.resize(1100, 900)
    form.show()
    app.processEvents()
    grid = form.id_grid.grid

    def row(widget):
        return grid.getItemPosition(grid.indexOf(widget))[0]

    serial_row = row(form.serial.parentWidget().parentWidget())
    assert (
        serial_row < row(form.make.parentWidget()) < row(form.gun_type.parentWidget())
    )
    # C&R has one label: the checkbox's own text.
    assert grid.indexOf(form.c_and_r) >= 0
