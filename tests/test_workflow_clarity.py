"""Catalogue issue checks match the individual per-lot checks."""

from dataclasses import replace

from simple_auction.models import Lot
from simple_auction.services import dossier


def test_indexed_publication_checks_match_individual_checks(tmp_path):
    approved = dossier.empty() | {
        "status": "Source checked",
        "required_shots": list(dossier.SHOTS),
        "review_approved": True,
        "research_complete": True,
    }
    first = Lot(
        1001,
        make="Colt",
        model="Python",
        serial="A 123",
        title="Colt Python",
        condition="Good",
        dossier=approved,
        photos=[tmp_path / "photo.jpg"],
    )
    auctions = {
        1000: [first, Lot(1002)],
        2000: [replace(first, lot_number=2001, serial="a123")],
        3000: [replace(first, lot_number=3001, serial="A-123")],
    }
    indexed = dossier.catalogue_issues(auctions)
    for auction, lots in auctions.items():
        for lot in lots:
            assert indexed[(auction, lot.lot_number)] == dossier.issues(
                lot, bool(dossier.duplicates(lot, auction, auctions))
            )
    assert ("Duplicate make/serial needs review", "duplicates") in indexed[(1000, 1001)]
    assert indexed[(3000, 3001)] == []
