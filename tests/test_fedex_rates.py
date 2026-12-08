from decimal import Decimal

import pytest

from simple_auction.services.fedex_rates import RateSettings, account_price
from simple_auction.services.shipping import Buyer, Package


def test_payload_uses_packed_measurements_and_explicit_ground_signature():
    settings = RateSettings(
        "account", "key", "secret", "1 Test St", "Boston", "MA", "02108", "FEDEX_GROUND"
    )
    buyer = Buyer(
        "buyer",
        name="Buyer name",
        email="buyer@example.test",
        address1="12 Test St",
        city="Albany",
        state="NY",
        zip="12207",
        country="US",
    )
    package = Package(weight_oz=40, length=10.1, width=7, height=5)
    data = settings.payload(buyer, package, "DIRECT")
    shipment = data["requestedShipment"]
    assert "Buyer name" not in str(data)
    assert "buyer@example.test" not in str(data)
    assert shipment["rateRequestType"] == ["ACCOUNT"]
    assert shipment["serviceType"] == "FEDEX_GROUND"
    assert shipment["recipient"]["address"]["postalCode"] == "12207"
    assert shipment["requestedPackageLineItems"] == [
        {
            "weight": {"units": "LB", "value": 2.5},
            "dimensions": {"units": "IN", "length": 11, "width": 7, "height": 5},
            "packageSpecialServices": {
                "specialServiceTypes": ["SIGNATURE_OPTION"],
                "signatureOptionType": "DIRECT",
            },
        }
    ]


def reply(
    rate_type="PAYOR_ACCOUNT_SHIPMENT",
    currency="USD",
    amount=12.34,
    service="FEDEX_GROUND",
):
    return {
        "serviceType": service,
        "ratedShipmentDetails": [
            {"rateType": rate_type, "currency": currency, "totalNetCharge": amount},
        ],
    }


def test_selects_account_price_for_requested_service_only():
    data = {
        "output": {
            "rateReplyDetails": [
                reply("PAYOR_LIST_SHIPMENT"),
                reply(service="FEDEX_2_DAY"),
                reply(),
            ]
        }
    }
    assert account_price(data, "FEDEX_GROUND") == Decimal("12.34")


def test_signature_rate_must_match_requested_option():
    result = {**reply(), "signatureOptionType": "DIRECT"}
    data = {"output": {"rateReplyDetails": [result]}}
    assert account_price(data, "FEDEX_GROUND", "DIRECT") == Decimal("12.34")
    with pytest.raises(ValueError, match="Needs review"):
        account_price(data, "FEDEX_GROUND", "ADULT")


@pytest.mark.parametrize(
    "rows, alerts",
    [
        ([reply("PAYOR_LIST_SHIPMENT")], []),
        ([reply(currency="CAD")], []),
        ([reply(service="FEDEX_2_DAY")], []),
        ([reply(), reply(amount=13)], []),
        ([reply()], [{"code": "SPECIAL_SERVICE_UNAVAILABLE"}]),
    ],
)
def test_missing_ambiguous_or_flagged_rate_needs_review(rows, alerts):
    with pytest.raises(ValueError, match="Needs review"):
        account_price(
            {"output": {"rateReplyDetails": rows, "alerts": alerts}}, "FEDEX_GROUND"
        )
