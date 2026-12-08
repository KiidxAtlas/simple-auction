import csv
import io

import pytest

from simple_auction.services import shipping


@pytest.mark.parametrize("delimiter", [",", ";", "\t"])
def test_native_winning_bidder_report_with_summary_and_compact_headers(
    tmp_path, delimiter
):
    stream = io.StringIO(newline="")
    stream.write(
        "Example, Auctions\rFall Auction\rWinning Bidder Count: 1\rTotal Sales: $30\r\n"
    )
    writer = csv.writer(stream, delimiter=delimiter)
    writer.writerow(
        [
            "Full Name",
            "First Name",
            "Last Name",
            "username",
            "bidderId",
            "paddleid",
            "email",
            "Confirmed Address 1",
            "Confirmed Postal Code",
            "Shipping 1",
            "Shipping 2",
            "Shipping City",
            "Shipping state",
            "Shipping country",
            "Shipping Postal Code",
            "lotnumber",
            "lottitle",
        ]
    )
    for lot in ("001", "002"):
        writer.writerow(
            [
                "Jane Doe",
                "Jane",
                "Doe",
                "jane",
                "0042",
                "007",
                "jane@example.test",
                "Old address",
                "99999",
                "12 Main St",
                "Unit 2",
                "Boston",
                "Massachusetts",
                "United States",
                "02108",
                lot,
                f"Example{delimiter} lot\nwith a second line",
            ]
        )
    path = tmp_path / "WinningBidderReport.csv"
    path.write_bytes(stream.getvalue().encode())
    sheet = shipping.read_report(path)
    batch = shipping.build_batch(
        sheet, shipping.guess_mapping(sheet.headers), "Fall", path.name, "US"
    )
    assert len(batch.buyers) == 1
    buyer = batch.buyers[0]
    assert buyer.id == "0042"
    assert buyer.address1 == "12 Main St"
    assert buyer.address2 == "Unit 2"
    assert buyer.zip == "02108"
    assert buyer.country == "US"
    assert list(buyer.lots) == ["001", "002"]
    assert buyer.lots["001"] == f"Example{delimiter} lot\nwith a second line"
    assert shipping.decode(shipping.encode(batch)) == batch
