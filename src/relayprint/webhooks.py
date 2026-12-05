"""Receiving webhook deliveries from a Relay Print server.

The server POSTs a JSON list of events to each webhook, with the webhook's secret in the
``X-Relay-Webhook-Secret`` header::

    [{"event": "printjob.state", "time": 1796454302000,
      "data": {"printJobId": 42, "state": "done", "message": ""}}]

Events: ``printjob.state`` (data: printJobId, state, and message/title/printerId when known),
``computer.connected`` / ``computer.disconnected`` (data: computerId, name, state) and ``test``.

Flask example::

    from relayprint.webhooks import parse_webhook, WebhookVerificationError

    @app.post("/relayprint")
    def relayprint_hook():
        try:
            events = parse_webhook(request.get_data(), request.headers, secret=SECRET)
        except WebhookVerificationError:
            abort(401)
        for e in events:
            if e.event == "printjob.state":
                print(e.print_job_id, e.state)
        return "", 204
"""

from __future__ import annotations

import hmac
import json
from typing import Any, List, Mapping, Optional, Union

from .errors import RelayPrintError
from .models import WebhookEvent

__all__ = ["SECRET_HEADER", "WebhookVerificationError", "verify_webhook", "parse_webhook"]

SECRET_HEADER = "X-Relay-Webhook-Secret"


class WebhookVerificationError(RelayPrintError):
    """The delivery's secret header is missing or wrong."""


def _header(headers: Mapping[str, Any], name: str) -> Optional[str]:
    getter = getattr(headers, "get", None)
    if getter is not None:
        value = getter(name)
        if value is not None:
            return str(value)
    lname = name.lower()
    for k, v in dict(headers).items():
        if str(k).lower() == lname:
            return str(v)
    return None


def verify_webhook(headers: Mapping[str, Any], secret: str) -> bool:
    """True when the delivery carries ``secret`` (compared in constant time)."""
    got = _header(headers, SECRET_HEADER)
    return got is not None and hmac.compare_digest(got.encode(), secret.encode())


def parse_webhook(body: Union[bytes, str, list], headers: Optional[Mapping[str, Any]] = None, *, secret: Optional[str] = None) -> List[WebhookEvent]:
    """Decode a delivery into :class:`WebhookEvent` objects.

    With ``secret`` (recommended), ``headers`` are checked first and
    :class:`WebhookVerificationError` is raised when they don't carry it.
    """
    if secret is not None:
        if headers is None or not verify_webhook(headers, secret):
            raise WebhookVerificationError("The webhook secret is missing or wrong")
    data = json.loads(body) if isinstance(body, (bytes, str)) else body
    if isinstance(data, dict):
        data = [data]
    if not isinstance(data, list):
        raise ValueError("A webhook delivery is a JSON list of events")
    return [WebhookEvent.from_dict(e) for e in data]
