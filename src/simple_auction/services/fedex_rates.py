"""FedEx account rate request and response contracts; never purchases labels."""

import os
from dataclasses import dataclass, field
from decimal import Decimal
from math import ceil

from simple_auction.services import shipping_pricing

SERVICES = {"FEDEX_GROUND": False, "GROUND_HOME_DELIVERY": True}


@dataclass(frozen=True)
class RateSettings:
    account: str = field(repr=False)
    key: str = field(repr=False)
    secret: str = field(repr=False)
    street: str = field(repr=False)
    city: str
    state: str
    postal_code: str
    service: str

    @classmethod
    def from_env(cls):
        names = (
            "ACCOUNT",
            "API_KEY",
            "API_SECRET",
            "ORIGIN_STREET",
            "ORIGIN_CITY",
            "ORIGIN_STATE",
            "ORIGIN_ZIP",
            "SERVICE",
        )
        values = [os.environ.get(f"FEDEX_{name}", "").strip() for name in names]
        if not any(values):
            return None
        if not all(values) or values[-1] not in SERVICES:
            raise ValueError(
                "Check FedEx setup: credentials, origin and ground service are required."
            )
        return cls(*values)

    def payload(self, buyer, package, signature):
        item = {
            "weight": {"units": "LB", "value": package.weight_oz / 16},
            "dimensions": {
                "units": "IN",
                "length": ceil(package.length),
                "width": ceil(package.width),
                "height": ceil(package.height),
            },
        }
        if signature:
            item["packageSpecialServices"] = {
                "specialServiceTypes": ["SIGNATURE_OPTION"],
                "signatureOptionType": signature,
            }
        return {
            "accountNumber": {"value": self.account},
            "requestedShipment": {
                "shipper": {
                    "address": {
                        "streetLines": [self.street],
                        "city": self.city,
                        "stateOrProvinceCode": self.state,
                        "postalCode": self.postal_code,
                        "countryCode": "US",
                    }
                },
                "recipient": {
                    "address": {
                        "streetLines": [
                            line for line in (buyer.address1, buyer.address2) if line
                        ],
                        "city": buyer.city,
                        "stateOrProvinceCode": buyer.state,
                        "postalCode": buyer.zip,
                        "countryCode": "US",
                        "residential": SERVICES[self.service],
                    }
                },
                "pickupType": "USE_SCHEDULED_PICKUP",
                "serviceType": self.service,
                "packagingType": "YOUR_PACKAGING",
                "rateRequestType": ["ACCOUNT"],
                "requestedPackageLineItems": [item],
            },
        }


def account_price(data, service, signature=""):
    """Accept only an unambiguous USD account rate for the requested options."""
    try:
        output = data["output"]
        prices = {
            shipping_pricing.number(rate["totalNetCharge"])
            for reply in output["rateReplyDetails"]
            if reply.get("serviceType") == service
            and (not signature or reply.get("signatureOptionType") == signature)
            and not reply.get("alerts")
            for rate in reply["ratedShipmentDetails"]
            if rate.get("rateType") in ("ACCOUNT", "PAYOR_ACCOUNT_SHIPMENT")
            and rate.get("currency") == "USD"
        }
        if not data.get("alerts") and not output.get("alerts") and len(prices) == 1:
            price = prices.pop()
            if price == price.quantize(Decimal("0.01")):
                return price
    except AttributeError, KeyError, TypeError, ValueError:
        pass
    raise ValueError("Needs review — FedEx did not return a matching account estimate.")
