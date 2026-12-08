"""Non-blocking, cancellable FedEx quote requests owned by the shipping page."""

import json
from time import monotonic
from urllib.parse import urlencode

from PySide6.QtCore import QObject, QUrl, Signal
from PySide6.QtNetwork import QNetworkAccessManager, QNetworkRequest

from simple_auction.services.fedex_rates import account_price


class FedExQuote(QObject):
    succeeded = Signal(str)
    failed = Signal(str)

    def __init__(self, settings, parent):
        super().__init__(parent)
        self.settings = settings
        self._manager = QNetworkAccessManager(self)
        self._reply = None
        self._token = ""
        self._expires = 0.0

    def cancel(self):
        if self._reply is not None:
            reply, self._reply = self._reply, None
            reply.abort()

    def request(self, payload):
        self.cancel()
        if monotonic() < self._expires:
            self._rate(payload)
            return
        form = urlencode(
            {
                "grant_type": "client_credentials",
                "client_id": self.settings.key,
                "client_secret": self.settings.secret,
            }
        ).encode()
        self._post(
            "/oauth/token",
            "application/x-www-form-urlencoded",
            form,
            lambda data: self._authorize(data, payload),
        )

    def _authorize(self, data, payload):
        token = data["access_token"]
        if (
            not isinstance(token, str)
            or not token.isascii()
            or not token
            or not all(33 <= ord(char) <= 126 for char in token)
        ):
            raise ValueError("Invalid token")
        self._token = token
        self._expires = monotonic() + max(0, int(data["expires_in"]) - 60)
        self._rate(payload)

    def _rate(self, payload):
        item = payload["requestedShipment"]["requestedPackageLineItems"][0]
        signature = item.get("packageSpecialServices", {}).get(
            "signatureOptionType", ""
        )
        self._post(
            "/rate/v1/rates/quotes",
            "application/json",
            json.dumps(payload).encode(),
            lambda data: self._show_rate(data, signature),
            token=self._token,
        )

    def _show_rate(self, data, signature):
        try:
            price = account_price(data, self.settings.service, signature)
        except ValueError as error:
            self.failed.emit(str(error))
        else:
            self.succeeded.emit(f"{price:.2f}")

    def _post(self, path, content_type, body, callback, *, token=None):
        request = QNetworkRequest(QUrl("https://apis.fedex.com" + path))
        request.setRawHeader(b"Content-Type", content_type.encode())
        request.setAttribute(
            QNetworkRequest.Attribute.RedirectPolicyAttribute,
            QNetworkRequest.RedirectPolicy.ManualRedirectPolicy,
        )
        request.setTransferTimeout(10000)
        if token:
            request.setRawHeader(b"Authorization", b"Bearer " + token.encode())
        reply = self._manager.post(request, body)
        self._reply = reply

        def done():
            try:
                if self._reply is not reply:
                    return
                self._reply = None
                status = reply.attribute(
                    QNetworkRequest.Attribute.HttpStatusCodeAttribute
                )
                if status == 401:
                    self._expires = 0
                if status != 200:
                    raise ValueError("FedEx request failed")
                callback(json.loads(bytes(reply.readAll())))
            except KeyError, TypeError, ValueError, OverflowError:
                self.failed.emit(
                    "Needs review — FedEx estimate unavailable. Check the account or change box details to retry."
                )
            finally:
                reply.deleteLater()

        reply.finished.connect(done)
