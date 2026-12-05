"""Python client for the Relay Print API.

Relay Print sends print jobs from your software to printers on other computers: each computer
runs the Relay Print desktop client, and this library talks to the server they connect to.

    from relayprint import RelayPrint

    with RelayPrint("rp_your_api_key") as rp:
        printer = rp.find_printer("Office LaserJet")
        job_id = rp.printjobs.print_pdf(printer, "invoice.pdf")
        print(rp.printjobs.wait(job_id).state)     # JobState.DONE

``AsyncRelayPrint`` offers the same calls for asyncio.
"""

from ._base import DEFAULT_BASE_URL, select_printer
from ._version import __version__
from .async_client import AsyncRelayPrint
from .client import RelayPrint
from .errors import (
    APIError,
    AuthenticationError,
    BadRequestError,
    ConnectionError,
    JobFailedError,
    JobTimeoutError,
    NotFoundError,
    PayloadTooLargeError,
    PermissionDeniedError,
    RelayPrintError,
    ServerError,
)
from .models import (
    Account,
    AccountDetail,
    AccountSummary,
    AdminComputer,
    ApiKey,
    Computer,
    ContentType,
    CreatedAccount,
    Download,
    JobState,
    JobStateEvent,
    LoginResult,
    Printer,
    PrinterReport,
    PrintJob,
    ServerInfo,
    Settings,
    Stats,
    Webhook,
    WebhookEvent,
    WhoAmI,
)
from .webhooks import WebhookVerificationError, parse_webhook, verify_webhook

__all__ = [
    "__version__",
    "DEFAULT_BASE_URL",
    "RelayPrint",
    "AsyncRelayPrint",
    "select_printer",
    # errors
    "RelayPrintError",
    "ConnectionError",
    "APIError",
    "BadRequestError",
    "AuthenticationError",
    "PermissionDeniedError",
    "NotFoundError",
    "PayloadTooLargeError",
    "ServerError",
    "JobFailedError",
    "JobTimeoutError",
    # models
    "Account",
    "AccountDetail",
    "AccountSummary",
    "AdminComputer",
    "ApiKey",
    "Computer",
    "ContentType",
    "CreatedAccount",
    "Download",
    "JobState",
    "JobStateEvent",
    "LoginResult",
    "Printer",
    "PrinterReport",
    "PrintJob",
    "ServerInfo",
    "Settings",
    "Stats",
    "Webhook",
    "WebhookEvent",
    "WhoAmI",
    # webhooks
    "WebhookVerificationError",
    "parse_webhook",
    "verify_webhook",
]
