import asyncio
import json
import re
import time
from types import SimpleNamespace as NS

import httpx
import pytest
from google.genai._gaos.lib import compat_errors
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication

from simple_auction.constants import RESEARCH_MODEL
from simple_auction.models import Lot
from simple_auction.services import catalogue, check_findings, lot_check
from simple_auction.services.check_findings import (
    ACCEPTED,
    DISMISSED,
    Finding,
    LotFindings,
)
from simple_auction.services.config import Config
from simple_auction.services.lot_check import Issue, parse_findings
from simple_auction.services.research import ResearchFailedError
from simple_auction.ui import auction_check_dialog, main_page, strings
from simple_auction.ui.auction_check_dialog import AuctionCheckDialog


class Stream:
    def __init__(self, events):
        self.events = iter(events)
        self.closed = False

    def __aiter__(self):
        return self

    async def __anext__(self):
        try:
            return next(self.events)
        except StopIteration:
            raise StopAsyncIteration from None

    async def close(self):
        self.closed = True


class Client:
    def __init__(self, create):
        self.closed = self.async_closed = False
        self.aio = NS(interactions=NS(create=create), aclose=self.aclose)

    async def aclose(self):
        self.async_closed = True

    def close(self):
        self.closed = True


def answer(data, status="completed"):
    return [
        NS(event_type="interaction.created", interaction=NS(id="x")),
        NS(event_type="step.delta", delta=NS(type="text", text=json.dumps(data))),
        NS(event_type="interaction.completed", interaction=NS(id="x", status=status)),
    ]


def requested_numbers(request):
    return [int(n) for n in re.findall(r"Lot number: (\d+)", request["input"])]


def test_parse_keeps_requested_lots_and_drops_malformed_issues():
    text = json.dumps(
        {
            "lots": [
                {
                    "lot_number": 1,
                    "issues": [
                        {
                            "field": "Title",
                            "problem": " Typo  in\nmake ",
                            "suggestion": "Colt",
                        },
                        {
                            "field": "Title",
                            "problem": "Typo in make",
                            "suggestion": "Colt",
                        },
                        {"field": "Year", "problem": "", "suggestion": ""},
                        "nonsense",
                    ],
                },
                {"lot_number": 2, "issues": []},
                {"lot_number": 99, "issues": [{"field": "x", "problem": "y"}]},
                {"lot_number": "3", "issues": []},
            ]
        }
    )
    assert parse_findings(text, {1, 2, 3}) == {
        1: [Issue("Title", "Typo in make", "Colt")],
        2: [],
    }
    with pytest.raises(ResearchFailedError):
        parse_findings("not json", {1})
    with pytest.raises(ResearchFailedError):
        parse_findings("[]", {1})


def test_every_lot_checked_in_sequential_batches_and_omissions_retried_once():
    lots = [
        Lot(n, title=f"Lot {n}", owner="Secret Owner", book_no="B-7")
        for n in range(45, 0, -1)
    ]
    requests, streams, sent = [], [], {}

    async def create(**request):
        requests.append(request)
        numbers = requested_numbers(request)
        for n in numbers:
            sent[n] = sent.get(n, 0) + 1
        # Lot 7 is never answered; lot 30 is left out only the first time.
        answered = [n for n in numbers if n != 7 and (n != 30 or sent[n] > 1)]
        stream = Stream(
            answer(
                {
                    "lots": [
                        {
                            "lot_number": n,
                            "issues": [
                                {"field": "Title", "problem": "Bad", "suggestion": ""}
                            ]
                            if n % 10 == 0
                            else [],
                        }
                        for n in answered
                    ]
                }
            )
        )
        streams.append(stream)
        return stream

    client = Client(create)

    async def run():
        found = {}
        async for batch in lot_check.check_lots_async(lots, client=client):
            found.update(batch)
        return found

    found = asyncio.run(run())
    assert set(found) == set(range(1, 46)) - {7}
    assert sorted(n for n, issues in found.items() if issues) == [10, 20, 30, 40]
    batches = [requested_numbers(r) for r in requests]
    # Omitted lots join the next batch and are retried once, not in a loop.
    assert batches == [
        list(range(1, 21)),
        list(range(21, 41)),
        [*range(41, 46), 7, 30],
    ]
    assert sent[7] == 2
    for request in requests:
        assert request["model"] == RESEARCH_MODEL
        assert request["store"] is False
        assert "tools" not in request
        assert request["response_format"]["schema"] == lot_check.check_schema()
        assert "Secret Owner" not in request["input"]
        assert "B-7" not in request["input"]
    assert all(stream.closed for stream in streams)
    assert not client.closed  # a supplied client stays open


@pytest.mark.parametrize(
    ("gun_type", "caliber", "expected"),
    [
        ("Shotgun", "", True),
        ("shotgun", "", True),
        ("Pump Shotgun", "", True),  # a typed Type naming a shotgun
        ("", "12 GA", True),
        ("", "20 gauge", True),
        ("", "12ga", True),
        ("Over/Under", "28 Gauge", True),
        ("", "12 bore", True),
        ("", ".410 GA", True),
        ("", ".45 LC/.410", False),  # e.g. a revolver; Gemini decides
        ("Handgun", ".410 GA", False),  # an explicit Type wins
        ("Rifle", "12 GA", False),  # reported as a contradiction instead
        ("", ".30-06", False),
        ("", "", False),
    ],
)
def test_shotguns_identified_from_type_and_caliber_not_title(
    gun_type, caliber, expected
):
    lot = Lot(1, title="Shotgun", gun_type=gun_type, caliber=caliber)
    assert lot_check.is_shotgun(lot) is expected


def _requests_for(lots):
    requests = []

    async def create(**request):
        requests.append(request)
        return Stream(answer({"lots": []}))

    async def run():
        async for _found in lot_check.check_lots_async(
            lots, client=Client(create), batch_size=len(lots)
        ):
            pass

    asyncio.run(run())
    return requests


def test_shotguns_and_ca_legality_are_tagged_in_the_request():
    lots = [
        Lot(1, make="Remington", model="870", caliber="12 GA", desc="Pump."),
        Lot(2, make="Colt", model="Python", gun_type="Handgun", caliber=".357"),
        Lot(3, make="Ruger", ca_legality="Legal for CA"),
        Lot(4, make="Colt", ca_legality="Not CA legal", owner="Owner X"),
    ]
    requests = _requests_for(lots)
    text = requests[0]["input"]
    intro, *blocks = text.split("\n\n")
    assert re.fullmatch(r"The current year is \d{4}\. Check these 4 lots\.", intro)
    assert [block.split("\n")[:2] for block in blocks] == [
        ['<lot kind="shotgun" ca_legality="not set">', "Lot number: 1"],
        ['<lot ca_legality="not set">', "Lot number: 2"],
        ['<lot ca_legality="Legal for CA">', "Lot number: 3"],
        ['<lot ca_legality="Not CA legal">', "Lot number: 4"],
    ]
    assert "Owner X" not in text
    prompt = requests[0]["system_instruction"]
    assert prompt == lot_check.CHECK_PROMPT
    assert 'kind="shotgun"' in prompt
    assert "ca_legality" in prompt
    assert all(word in prompt for word in ("choke", "removable", "fixed"))


# Whitespace-folded, so the checks below don't depend on line wrapping.
CHECK_PROMPT_FOLDED = " ".join(lot_check.CHECK_PROMPT.split()).casefold()


@pytest.mark.parametrize(
    ("rule", "terms"),
    [
        (
            "caliber problems",
            [
                "malformed caliber",
                "doesn't exist",
                "never chambered in",
                "gauge on a Rifle or Handgun",
                "differs from the caliber or gauge named in the Title or Description",
            ],
        ),
        (
            "wrong or contradictory data",
            [
                "Wrong or contradictory data",
                "factually wrong",
                "Model the Make never made",
                "C&R eligible",
                "50 years",
            ],
        ),
        (
            "CA legality areas",
            [
                "Roster of Handguns Certified for Sale",
                "Assault weapon",
                "more than 10 rounds",
                "Other CA-restricted items",
                ".50 BMG",
                "never for a lot marked Not CA legal",
            ],
        ),
        (
            "federal NFA items",
            [
                "Federal (NFA) items",
                "suppressor",
                "short-barreled rifle",
                "short-barreled shotgun",
                "machine gun",
                "destructive device",
                "any other weapon",
                "obliterated",
            ],
        ),
        (
            "noise bar for legality",
            [
                "use field Legality",
                "possible, not certain",
                "Never give a legal ruling",
                "never judge other states' laws",
                "never infer a feature, capacity or length the details don't state",
                "prices or valuations",
            ],
        ),
    ],
)
def test_prompt_covers_each_rule(rule, terms):
    missing = [t for t in terms if t.casefold() not in CHECK_PROMPT_FOLDED]
    assert not missing, f"{rule}: {missing}"


def test_legality_findings_use_the_same_format_and_are_informational():
    text = json.dumps(
        {
            "lots": [
                {
                    "lot_number": 5,
                    "issues": [
                        {
                            "field": "Legality",
                            "problem": "Barrel length 10.5 inches on a Rifle is "
                            "possibly a short-barreled rifle (NFA).",
                            "suggestion": "Confirm NFA registration and "
                            "transfer requirements",
                        },
                        {
                            "field": "Caliber",
                            "problem": "A 12 GA caliber on a Rifle.",
                            "suggestion": "",
                        },
                    ],
                }
            ]
        }
    )
    legality, caliber = parse_findings(text, {5})[5]
    assert legality.field == "Legality"
    # Nothing to apply: staff verify, then dismiss or edit the lot.
    assert check_findings.fix_key(legality) is None
    assert check_findings.fix_key(caliber) is None


def test_owned_client_closed_and_api_error_ends_check(monkeypatch):
    def create(**request):
        raise compat_errors.RateLimitError(
            "busy",
            response=httpx.Response(429, request=httpx.Request("POST", "https://x")),
            body=None,
        )

    async def acreate(**request):
        create(**request)

    client = Client(acreate)
    monkeypatch.setattr(lot_check, "make_client", lambda: client)

    async def run():
        async for _batch in lot_check.check_lots_async([Lot(1)]):
            pass

    with pytest.raises(compat_errors.RateLimitError):
        asyncio.run(run())
    assert client.closed and client.async_closed


def _wait(app, condition, seconds=5):
    deadline = time.monotonic() + seconds
    while not condition() and time.monotonic() < deadline:
        app.processEvents()
        time.sleep(0.01)
    assert condition()


@pytest.fixture
def app():
    return QApplication.instance() or QApplication([])


def test_dialog_reports_partial_results_and_failure(app, monkeypatch):
    async def fake(lots, custom_fields=()):
        yield {1: [Issue("Caliber", "Model never made in this caliber", "9mm")]}
        raise compat_errors.RateLimitError(
            "busy",
            response=httpx.Response(429, request=httpx.Request("POST", "https://x")),
            body=None,
        )

    monkeypatch.setattr(lot_check, "check_lots_async", fake)
    dialog = AuctionCheckDialog(5, [Lot(2, title="Two"), Lot(1, title="One")])
    assert dialog.start_button.text() == "Check 2 lots"
    dialog.start_button.click()
    _wait(app, lambda: dialog._job is None)
    assert dialog.error == strings.RESEARCH_BUSY
    rows = [dialog.tree.topLevelItem(i) for i in range(dialog.tree.topLevelItemCount())]
    assert [r.text(0) for r in rows] == ["1 · One", "2 · Two"]
    assert [r.text(2) for r in rows] == ["1 problem", "Not checked"]
    assert rows[0].child(0).text(1) == "Caliber"
    assert rows[0].child(0).text(3) == "9mm"
    assert "1 lot(s) not checked" in dialog.summary.text()
    assert strings.RESEARCH_BUSY in dialog.summary.text()
    assert dialog.start_button.text() == "Check again"
    dialog.deleteLater()


def test_button_checks_every_lot_of_open_auction_and_opens_flagged_lot(
    app, tmp_path, monkeypatch
):
    monkeypatch.setattr(main_page.source_update, "repo_root", lambda: None)
    monkeypatch.setattr(main_page, "is_frozen", lambda: False)
    seen = []

    async def fake(lots, custom_fields=()):
        seen.append([lot.lot_number for lot in lots])
        yield {lot.lot_number: [] for lot in lots[:2]}
        yield {lots[2].lot_number: [Issue("Description", "Says shotgun", "")]}

    monkeypatch.setattr(lot_check, "check_lots_async", fake)
    config = Config(base_dir=tmp_path / "catalogue", photos_dir=tmp_path / "photos")
    page = main_page.MainPage(config)
    try:
        catalogue.add(
            page._path(1),
            page._details(1),
            [Lot(1, title="A"), Lot(2, title="B"), Lot(3, title="C")],
        )
        catalogue.add(page._path(2), page._details(2), [Lot(9, title="Other")])
        page.refresh()
        page.open_lot(1, 1)

        def execute(dialog):
            dialog.start_button.click()
            _wait(app, lambda: dialog._job is None)
            rows = [
                dialog.tree.topLevelItem(i)
                for i in range(dialog.tree.topLevelItemCount())
            ]
            assert [r.text(2) for r in rows] == [
                "No problems found",
                "No problems found",
                "1 problem",
            ]
            assert dialog.progress.value() == 3
            dialog.only_problems.setChecked(True)
            assert dialog.tree.topLevelItemCount() == 1
            dialog._open(dialog.tree.topLevelItem(0).child(0))
            return 1

        monkeypatch.setattr(auction_check_dialog.AuctionCheckDialog, "exec", execute)
        page.ai_check_button.click()
        assert seen == [[1, 2, 3]]
        assert (page.auction_no, page.lot_no) == (1, 3)
        # The check reports only; saved lots are unchanged.
        assert [
            lot.title for lot in catalogue.load(page._path(1), page._details(1))
        ] == [
            "A",
            "B",
            "C",
        ]
    finally:
        page._autosave.stop()
        page.form.mark_saved()
        page.close()
        page.deleteLater()
        app.processEvents()


def _rows(dialog):
    return [dialog.tree.topLevelItem(i) for i in range(dialog.tree.topLevelItemCount())]


def _children(row):
    return [row.child(i) for i in range(row.childCount())]


def _no_gemini(monkeypatch):
    async def fail(lots, custom_fields=()):
        raise AssertionError("Gemini was asked again")
        yield  # pragma: no cover

    monkeypatch.setattr(lot_check, "check_lots_async", fail)


def test_saved_findings_reopen_without_gemini_and_can_be_dismissed(
    app, tmp_path, monkeypatch
):
    _no_gemini(monkeypatch)
    one = Lot(1, title="One", caliber="9mn")
    two = Lot(2, title="Two")
    caliber = Issue("Caliber", "Misspelt caliber", "9mm")
    legality = Issue("Legality", "Possible SBR", "Confirm NFA registration")
    saved = {
        1: LotFindings(
            lot_check.fingerprint(one), [Finding(caliber), Finding(legality)]
        ),
        2: LotFindings("edited since", [Finding(Issue("Year", "Future", "1990"))]),
        9: LotFindings("deleted lot", [Finding(Issue("Make", "Typo", "Colt"))]),
    }
    store = tmp_path / "5 ai check.json"
    check_findings.save(store, saved)
    dialog = AuctionCheckDialog(
        5,
        [two, one],
        findings=check_findings.load(store),
        store=store,
        apply_fix=lambda lot, issue: lot,
    )
    assert dialog.start_button.text() == "Check again"
    first, second = _rows(dialog)
    assert first.text(2) == "2 problems"
    assert second.text(2) == "1 problem · lot changed since the check"
    assert "1 lot(s) changed since the check" in dialog.summary.text()
    caliber_item, legality_item = _children(first)
    dialog.tree.setCurrentItem(caliber_item)
    assert dialog.accept_button.isEnabled() and dialog.dismiss_button.isEnabled()
    dialog.tree.setCurrentItem(legality_item)  # informational: nothing to apply
    assert not dialog.accept_button.isEnabled()
    assert dialog.dismiss_button.isEnabled()
    dialog.tree.setCurrentItem(_children(second)[0])  # out of date
    assert not dialog.accept_button.isEnabled()

    dialog.tree.setCurrentItem(legality_item)
    dialog.dismiss_button.click()
    first = _rows(dialog)[0]
    assert [c.text(1) for c in _children(first)] == ["Caliber"]
    assert first.text(2) == "1 problem (1 accepted or dismissed)"
    dialog.show_resolved.setChecked(True)
    resolved = _children(_rows(dialog)[0])[1]
    assert resolved.text(3) == "Dismissed: Confirm NFA registration"
    dialog.tree.setCurrentItem(resolved)
    assert not dialog.dismiss_button.isEnabled()
    dialog.deleteLater()

    stored = check_findings.load(store)
    assert set(stored) == {1, 2}  # the deleted lot's findings are dropped
    assert [f.status for f in stored[1].findings] == ["open", DISMISSED]
    # Reopened later: the dismissal is still there.
    again = AuctionCheckDialog(5, [one, two], findings=stored, store=store)
    assert [c.text(1) for c in _children(_rows(again)[0])] == ["Caliber"]
    again.deleteLater()


def test_findings_are_shown_in_full_and_flagged_lots_stand_out(
    app, tmp_path, monkeypatch
):
    _no_gemini(monkeypatch)
    one = Lot(1, title="One", caliber="9mn")
    two = Lot(2, title="Two")
    saved = {
        1: LotFindings(
            lot_check.fingerprint(one),
            [Finding(Issue("Caliber", "9mn isn't a caliber", "9mm"))],
        ),
        2: LotFindings(lot_check.fingerprint(two), []),
    }
    dialog = AuctionCheckDialog(
        5, [one, two], findings=saved, apply_fix=lambda lot, issue: lot
    )
    flagged, clean = _rows(dialog)
    assert not flagged.icon(0).isNull() and clean.icon(0).isNull()
    assert flagged.background(0).color().alpha() > 0
    assert clean.background(0).style() == Qt.BrushStyle.NoBrush
    assert flagged.font(0).weight() > clean.font(0).weight()
    (finding,) = _children(flagged)
    assert [finding.text(c) for c in (1, 2, 3)] == [
        "Caliber",
        "9mn isn't a caliber",
        "9mm",
    ]
    assert "Accept fix or Dismiss" in dialog.detail.text()
    dialog.tree.setCurrentItem(flagged)
    assert "• Caliber: 9mn isn't a caliber" in dialog.detail.text()
    dialog.tree.setCurrentItem(finding)
    text = dialog.detail.text()
    assert "Problem: 9mn isn't a caliber" in text
    assert "Suggested fix: 9mm" in text
    assert "Accept fix saves" in text
    dialog.dismiss_button.click()
    flagged = _rows(dialog)[0]
    assert flagged.icon(0).isNull()  # nothing open: no longer marked
    dialog.deleteLater()


def test_accepting_a_fix_saves_it_and_keeps_other_findings_current(
    app, tmp_path, monkeypatch
):
    _no_gemini(monkeypatch)
    lot = Lot(1, title="One", caliber="9mn", make="Clot")
    caliber = Issue("Caliber", "Misspelt caliber", "9mm")
    make = Issue("Make", "Misspelt make", "Colt")
    store = tmp_path / "5 ai check.json"
    calls, failures = [], []

    def apply_fix(current, issue):
        calls.append((current, issue))
        if issue.field == "Make":
            raise ValueError("Lot 1 changed or was deleted since the check.")
        return Lot(1, title="One", caliber="9mm", make="Clot")

    monkeypatch.setattr(
        auction_check_dialog.QMessageBox,
        "warning",
        lambda parent, title, text: failures.append(text),
    )
    dialog = AuctionCheckDialog(
        5,
        [lot],
        findings={
            1: LotFindings(
                lot_check.fingerprint(lot), [Finding(caliber), Finding(make)]
            )
        },
        store=store,
        apply_fix=apply_fix,
    )
    dialog.tree.setCurrentItem(_children(_rows(dialog)[0])[0])
    dialog.accept_button.click()
    assert calls == [(lot, caliber)]
    assert dialog.lots[0].caliber == "9mm"
    row = _rows(dialog)[0]
    assert row.text(2) == "1 problem (1 accepted or dismissed)"  # not out of date
    dialog.tree.setCurrentItem(_children(row)[0])
    assert dialog.accept_button.isEnabled()
    dialog.accept_button.click()  # the save is refused: the finding stays open
    assert failures == ["Lot 1 changed or was deleted since the check."]
    stored = check_findings.load(store)[1]
    assert [f.status for f in stored.findings] == [ACCEPTED, "open"]
    assert stored.fingerprint == lot_check.fingerprint(dialog.lots[0])
    dialog.deleteLater()


def test_check_again_replaces_findings_but_keeps_dismissals_of_unchanged_lots(
    app, tmp_path, monkeypatch
):
    lot = Lot(1, title="One")
    old = Issue("Year", "Implausible", "")
    gone = Issue("Make", "Typo", "Colt")

    async def fake(lots, custom_fields=()):
        yield {1: [old, Issue("Caliber", "Missing unit", "")]}

    monkeypatch.setattr(lot_check, "check_lots_async", fake)
    store = tmp_path / "5 ai check.json"
    dialog = AuctionCheckDialog(
        5,
        [lot],
        findings={
            1: LotFindings(
                lot_check.fingerprint(lot), [Finding(old, DISMISSED), Finding(gone)]
            )
        },
        store=store,
    )
    dialog.start_button.click()
    _wait(app, lambda: dialog._job is None)
    stored = check_findings.load(store)[1]
    assert [(f.issue.field, f.status) for f in stored.findings] == [
        ("Year", DISMISSED),
        ("Caliber", "open"),
    ]
    dialog.deleteLater()


def test_accepted_fix_is_saved_to_the_lot_and_findings_reopen_from_disk(
    app, tmp_path, monkeypatch
):
    monkeypatch.setattr(main_page.source_update, "repo_root", lambda: None)
    monkeypatch.setattr(main_page, "is_frozen", lambda: False)
    asked = []

    async def fake(lots, custom_fields=()):
        asked.append([lot.lot_number for lot in lots])
        yield {
            1: [Issue("Caliber", "9mn isn't a caliber", "9mm")],
            2: [Issue("Legality", "30-round magazine listed", "Verify CA status")],
        }

    monkeypatch.setattr(lot_check, "check_lots_async", fake)
    config = Config(base_dir=tmp_path / "catalogue", photos_dir=tmp_path / "photos")
    page = main_page.MainPage(config)
    try:
        catalogue.add(
            page._path(1),
            page._details(1),
            [
                Lot(
                    1,
                    make="Colt",
                    model="1911",
                    caliber="9mn",
                    title="Colt 1911 9mn Pistol",
                    title_fields=list(config.title_fields),
                    desc="Caliber: 9mn\n\nShips with a 9mn magazine.",
                ),
                Lot(2, title="AR-15 with 30-round magazine"),
            ],
        )
        page.refresh()
        page.open_lot(1, 1)
        runs = []

        def execute(dialog):
            runs.append(dialog)
            if len(runs) == 1:
                dialog.start_button.click()
                _wait(app, lambda: dialog._job is None)
                caliber, legality = (_children(row)[0] for row in _rows(dialog))
                dialog.tree.setCurrentItem(legality)
                assert not dialog.accept_button.isEnabled()
                dialog.tree.setCurrentItem(caliber)
                dialog.accept_button.click()
            else:  # reopened: the saved findings, without asking Gemini
                assert [r.text(2) for r in _rows(dialog)] == [
                    "No problems found (1 accepted or dismissed)",
                    "1 problem",
                ]
            return 0

        monkeypatch.setattr(auction_check_dialog.AuctionCheckDialog, "exec", execute)
        page.ai_check_button.click()
        saved = {
            lot.lot_number: lot
            for lot in catalogue.load(page._path(1), page._details(1))
        }
        assert saved[1].caliber == "9mm"
        assert saved[1].title == "Colt 1911 9mm Pistol"
        assert saved[1].desc == "Caliber: 9mm\n\nShips with a 9mn magazine."
        assert saved[2].title == "AR-15 with 30-round magazine"  # informational
        assert page.form.caliber.text() == "9mm"  # the open lot shows the fix
        assert not page.form.is_dirty()
        store = check_findings.findings_path(config.data_dir, 1)
        assert store == config.data_dir / "1 ai check.json"
        assert check_findings.load(store)[1].findings[0].status == ACCEPTED
        # The main lot list marks the lot still left with an open finding,
        # and keeps marking it after a reload from disk.
        assert page.sidebar.flagged() == [(1, 2)]
        page.refresh()
        assert page.sidebar.flagged() == [(1, 2)]

        page.ai_check_button.click()
        assert len(runs) == 2 and asked == [[1, 2]]
    finally:
        page._autosave.stop()
        page.form.mark_saved()
        page.close()
        page.deleteLater()
        app.processEvents()


def test_selecting_a_flagged_lot_shows_its_findings_to_accept_or_dismiss(
    app, tmp_path, monkeypatch
):
    _no_gemini(monkeypatch)
    monkeypatch.setattr(main_page.source_update, "repo_root", lambda: None)
    monkeypatch.setattr(main_page, "is_frozen", lambda: False)
    config = Config(base_dir=tmp_path / "catalogue", photos_dir=tmp_path / "photos")
    page = main_page.MainPage(config)
    try:
        catalogue.add(
            page._path(1),
            page._details(1),
            [
                Lot(
                    1,
                    make="Cott",
                    model="1911",
                    caliber="9mn",
                    title="Cott 1911 9mn Pistol",
                    title_fields=list(config.title_fields),
                ),
                Lot(2, title="Ruger 10/22"),
            ],
        )
        (one, _two) = catalogue.load(page._path(1), page._details(1))
        store = check_findings.findings_path(config.data_dir, 1)
        check_findings.save(
            store,
            {
                1: LotFindings(
                    lot_check.fingerprint(one, config.custom_fields),
                    [
                        Finding(Issue("Caliber", "9mn isn't a caliber", "9mm")),
                        Finding(Issue("Make", "Misspelt make", "Colt")),
                        Finding(Issue("Legality", "Check CA roster", "Verify")),
                    ],
                )
            },
        )
        page.refresh()
        assert page.sidebar.flagged() == [(1, 1)]
        card = page.form.findings

        page.open_lot(1, 2)  # a lot without findings shows none
        assert card.isHidden()
        page.open_lot(1, 1)  # selecting the flagged lot shows each finding
        assert not card.isHidden()
        assert card.title.text() == "AI check: 3 open finding(s)"
        rows = card.rows()
        assert [
            (r.field.text(), r.problem.text(), r.suggestion.text()) for r in rows
        ] == [
            ("Caliber", "9mn isn't a caliber", "Suggested fix: 9mm"),
            ("Make", "Misspelt make", "Suggested fix: Colt"),
            ("Legality", "Check CA roster", "Suggested fix: Verify"),
        ]
        assert [r.accept.isEnabled() for r in rows] == [True, True, False]

        def stored_lot():
            return catalogue.load(page._path(1), page._details(1))[0]

        rows[0].accept.click()  # applies only the caliber fix
        lot = stored_lot()
        assert (lot.caliber, lot.make) == ("9mm", "Cott")
        assert lot.title == "Cott 1911 9mm Pistol"
        assert page.form.caliber.text() == "9mm"
        rows = card.rows()
        assert [r.field.text() for r in rows] == ["Make", "Legality"]
        assert rows[0].accept.isEnabled()  # the other fixes still apply
        assert page.sidebar.flagged() == [(1, 1)]

        rows[0].dismiss.click()  # dismissing leaves the lot as it was
        assert stored_lot() == lot
        assert page.form.make.text() == "Cott"
        card.rows()[0].dismiss.click()
        assert card.isHidden()
        assert page.sidebar.flagged() == []  # nothing open: no longer marked
        assert [f.status for f in check_findings.load(store)[1].findings] == [
            ACCEPTED,
            DISMISSED,
            DISMISSED,
        ]
        page.open_lot(1, 2)
        page.open_lot(1, 1)  # reselected: the resolved findings stay hidden
        assert card.isHidden()
    finally:
        page._autosave.stop()
        page.form.mark_saved()
        page.close()
        page.deleteLater()
        app.processEvents()
