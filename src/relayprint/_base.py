"""What the sync and async clients share: configuration, request building, response decoding and
the API's resources.

Each resource method is written once. It returns ``self._c._call(...)``: the sync client's
``_call`` performs the request and returns the result, and the async client's returns an awaitable
of it. Helpers that loop (paging, waiting) live in the client modules.
"""

from __future__ import annotations

import base64
import os
from pathlib import Path
from typing import IO, Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Union
from urllib.parse import quote

import httpx

from . import errors
from ._version import __version__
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
    WhoAmI,
)

DEFAULT_BASE_URL = "https://relayserver.lolaswebdev.co.uk"
DEFAULT_TIMEOUT = 30.0
DEFAULT_MAX_RETRIES = 2
MAX_UPLOAD_BYTES = 100 * 1024 * 1024

# Requests that are safe to send twice. POST is never retried: a repeated POST /printjobs would print twice.
_RETRYABLE_METHODS = {"GET", "HEAD", "OPTIONS", "PUT", "DELETE"}
_RETRYABLE_STATUS = {429, 502, 503, 504}

PrinterRef = Union[int, Printer]
ComputerRef = Union[int, Computer]
JobRef = Union[int, PrintJob]
Document = Union[bytes, bytearray, memoryview, str, "os.PathLike[str]", IO[bytes]]


def _id(ref: Any, what: str) -> int:
    """Accept either an id or a model with an ``id``."""
    if isinstance(ref, bool):
        raise TypeError(f"Expected a {what} id, got a bool")
    if isinstance(ref, int):
        return ref
    value = getattr(ref, "id", None)
    if isinstance(value, int):
        return value
    if isinstance(ref, str) and ref.isdigit():
        return int(ref)
    raise TypeError(f"Expected a {what} id or {what} object, got {type(ref).__name__}")


def _seg(value: Any) -> str:
    """One URL path segment, escaped."""
    return quote(str(value), safe="")


def read_document(document: Document) -> bytes:
    """Bytes from bytes, a file path, or an open binary file."""
    if isinstance(document, (bytes, bytearray, memoryview)):
        return bytes(document)
    if isinstance(document, (str, os.PathLike)):
        return Path(document).read_bytes()
    if hasattr(document, "read"):
        data = document.read()
        if isinstance(data, str):
            raise TypeError("Open the file in binary mode ('rb')")
        return data
    raise TypeError(f"Expected bytes, a path or a binary file, got {type(document).__name__}")


def _sse_message(event: str, data: str) -> Optional["WebhookEvent"]:
    """Turn one Server-Sent Events message into an event (None for keep-alives)."""
    import json as _json

    from .models import WebhookEvent

    if not event and not data:
        return None
    try:
        payload = _json.loads(data) if data else {}
    except ValueError:
        payload = {}
    if event == "ready" or not isinstance(payload, dict) or "event" not in payload:
        return WebhookEvent.from_dict({"event": event or "message", "time": 0, "data": payload if isinstance(payload, dict) else {}})
    return WebhookEvent.from_dict(payload)


class _SseParser:
    """Feeds lines of a ``text/event-stream`` and returns complete messages."""

    def __init__(self) -> None:
        self.event = ""
        self.data: List[str] = []

    def feed(self, line: str) -> Optional["WebhookEvent"]:
        line = line.rstrip("\r")
        if line == "":
            msg = _sse_message(self.event, "\n".join(self.data))
            self.event, self.data = "", []
            return msg
        if line.startswith(":"):
            return None
        name, _, value = line.partition(":")
        value = value[1:] if value.startswith(" ") else value
        if name == "event":
            self.event = value
        elif name == "data":
            self.data.append(value)
        return None


def _events_params(computer: Any, all_accounts: bool) -> Dict[str, str]:
    params: Dict[str, str] = {}
    if computer is not None:
        params["computer"] = str(_id(computer, "computer"))
    if all_accounts:
        params["all"] = "1"
    return params


# The server sends a keep-alive every 10 seconds; silence longer than this means a dead connection.
EVENTS_TIMEOUT = httpx.Timeout(10.0, read=35.0)


def _list(cls: Any) -> Callable[[Any], List[Any]]:
    return lambda data: [cls.from_dict(x) for x in (data or [])]


def _one(cls: Any) -> Callable[[Any], Any]:
    return lambda data: cls.from_dict(data)


def _identity(data: Any) -> Any:
    return data


class BaseClient:
    """Configuration and request plumbing shared by :class:`RelayPrint` and :class:`AsyncRelayPrint`."""

    def __init__(
        self,
        api_key: Optional[str] = None,
        *,
        base_url: Optional[str] = None,
        token: Optional[str] = None,
        timeout: Union[float, httpx.Timeout, None] = DEFAULT_TIMEOUT,
        max_retries: int = DEFAULT_MAX_RETRIES,
        headers: Optional[Mapping[str, str]] = None,
    ) -> None:
        self.base_url = (base_url or os.environ.get("RELAYPRINT_BASE_URL") or DEFAULT_BASE_URL).rstrip("/")
        if "://" not in self.base_url:
            self.base_url = "https://" + self.base_url
        self.api_key = api_key if api_key is not None else os.environ.get("RELAYPRINT_API_KEY")
        self.token = token
        self.timeout = timeout
        self.max_retries = max(0, int(max_retries))
        self._extra_headers = dict(headers or {})

        self.account = AccountResource(self)
        self.webhooks = WebhooksResource(self)
        self.computers = ComputersResource(self)
        self.printers = PrintersResource(self)
        self.admin = AdminResource(self)
        self.agent = AgentResource(self)

    # ----- configuration -----

    def _auth_headers(self) -> Dict[str, str]:
        # A sign-in token (from login) wins over the API key, so admin tools can sign in by password.
        if self.token:
            return {"Authorization": f"Bearer {self.token}"}
        if self.api_key:
            return {"X-Api-Key": self.api_key}
        return {}

    def _headers(self) -> Dict[str, str]:
        h = {"Accept": "application/json", "User-Agent": f"relayprint-python/{__version__}"}
        h.update(self._extra_headers)
        h.update(self._auth_headers())
        return h

    def __repr__(self) -> str:
        auth = "token" if self.token else ("api_key" if self.api_key else "none")
        return f"{type(self).__name__}(base_url={self.base_url!r}, auth={auth})"

    # ----- request / response -----

    def _url(self, path: str) -> str:
        return self.base_url + "/" + path.lstrip("/")

    @staticmethod
    def _decode(response: httpx.Response) -> Any:
        ctype = response.headers.get("content-type", "")
        if "json" in ctype:
            try:
                return response.json()
            except ValueError:
                return response.text
        if ctype.startswith("text/"):
            return response.text
        return response.content

    def _check(self, response: httpx.Response, method: str, path: str) -> Any:
        if response.status_code >= 400:
            raise errors.error_for(response.status_code, self._decode(response), method, path)
        return self._decode(response)

    @staticmethod
    def _should_retry(method: str, attempt: int, max_retries: int, status: Optional[int]) -> bool:
        if attempt >= max_retries or method not in _RETRYABLE_METHODS:
            return False
        return status is None or status in _RETRYABLE_STATUS

    @staticmethod
    def _backoff(attempt: int, response: Optional[httpx.Response]) -> float:
        if response is not None:
            retry_after = response.headers.get("retry-after", "")
            if retry_after.isdigit():
                return min(float(retry_after), 30.0)
        return min(0.5 * (2**attempt), 8.0)

    def _call(self, method: str, path: str, *, cast: Callable[[Any], Any] = _identity, json: Any = None,
              params: Optional[Mapping[str, Any]] = None, content: Optional[bytes] = None,
              content_type: Optional[str] = None) -> Any:
        raise NotImplementedError


class _Resource:
    def __init__(self, client: BaseClient) -> None:
        self._c = client


# --------------------------------------------------------------------------------------------
# Your account
# --------------------------------------------------------------------------------------------


class ApiKeysResource(_Resource):
    """The signed-in account's API keys."""

    def list(self) -> Any:
        """Every key of this account, revoked ones included -> ``list[ApiKey]``."""
        return self._c._call("GET", "account/apikeys", cast=_list(ApiKey))

    def create(self, description: str = "API key") -> Any:
        """Make a new key -> the key string (``rp_...``). Store it safely: it's a password."""
        return self._c._call("POST", "account/apikeys", json={"description": description}, cast=_identity)

    def revoke(self, key: Union[str, ApiKey]) -> Any:
        """Revoke one of this account's keys. Requests with it fail from then on."""
        k = key.key if isinstance(key, ApiKey) else key
        return self._c._call("DELETE", f"account/apikeys/{_seg(k)}")


class AccountResource(_Resource):
    """The account the client is signed in as."""

    def __init__(self, client: BaseClient) -> None:
        super().__init__(client)
        self.api_keys = ApiKeysResource(client)

    def get(self) -> Any:
        """-> :class:`Account`."""
        return self._c._call("GET", "account", cast=lambda d: Account.from_dict(d["account"]))

    def update(self, *, name: Optional[str] = None, email: Optional[str] = None, password: Optional[str] = None,
               current_password: Optional[str] = None) -> Any:
        """Change the name, email or password -> the updated :class:`Account`.

        Changing the email or password needs ``current_password``. Passwords need 8+ characters.
        """
        body = {k: v for k, v in {"name": name, "email": email, "password": password, "current_password": current_password}.items() if v is not None}
        return self._c._call("PATCH", "account", json=body, cast=_one(Account))


class WebhooksResource(_Resource):
    """Addresses the server posts events to: print job state changes and computers (dis)connecting.

    Deliveries are a JSON list of events, sent with the webhook's secret in the
    ``X-Relay-Webhook-Secret`` header. See :mod:`relayprint.webhooks` for parsing and checking them.
    """

    def list(self) -> Any:
        """-> ``list[Webhook]``, each with how its last delivery went."""
        return self._c._call("GET", "webhooks", cast=_list(Webhook))

    def create(self, url: str, *, secret: str = "", events: Sequence[str] = ("all",)) -> Any:
        """Register an http(s) address -> :class:`Webhook`.

        ``events`` is any of ``"all"``, ``"printjobs"`` and ``"computers"``.
        """
        return self._c._call("POST", "webhooks", json={"url": url, "secret": secret, "events": list(events)}, cast=_one(Webhook))

    def delete(self, webhook: Union[int, Webhook]) -> Any:
        return self._c._call("DELETE", f"webhooks/{_id(webhook, 'webhook')}")

    def test(self, webhook: Union[int, Webhook]) -> Any:
        """Send a ``test`` event to the webhook now. The outcome shows up in ``list()`` shortly after."""
        return self._c._call("POST", f"webhooks/{_id(webhook, 'webhook')}/test")


# --------------------------------------------------------------------------------------------
# Computers and printers
# --------------------------------------------------------------------------------------------


class ComputersResource(_Resource):
    """Computers running the desktop client signed in to this account."""

    def list(self) -> Any:
        """-> ``list[Computer]`` with their current ``state``."""
        return self._c._call("GET", "computers", cast=_list(Computer))

    def get(self, computer: ComputerRef) -> Any:
        """-> :class:`Computer`."""
        return self._c._call("GET", f"computers/{_id(computer, 'computer')}", cast=_one(Computer))

    def printers(self, computer: ComputerRef) -> Any:
        """The printers of one computer -> ``list[Printer]``."""
        return self._c._call("GET", f"computers/{_id(computer, 'computer')}/printers", cast=_list(Printer))

    def delete(self, computer: ComputerRef) -> Any:
        """Forget a computer and its printers. A client that's still running adds it again."""
        return self._c._call("DELETE", f"computers/{_id(computer, 'computer')}")


class PrintersResource(_Resource):
    """Printers shared by this account's computers."""

    def list(self) -> Any:
        """-> ``list[Printer]``. Printers of disconnected computers show as ``offline``."""
        return self._c._call("GET", "printers", cast=_list(Printer))

    def get(self, printer: PrinterRef) -> Any:
        """-> :class:`Printer`."""
        return self._c._call("GET", f"printers/{_id(printer, 'printer')}", cast=_one(Printer))


def select_printer(printers: Iterable[Printer], *, name: Optional[str] = None, computer: Optional[ComputerRef] = None,
                   default: Optional[bool] = None, online: Optional[bool] = None) -> Optional[Printer]:
    """The first printer matching every given filter, or None.

    ``name`` matches the system name or the description, ignoring case. ``computer`` is a
    computer id or :class:`Computer`. ``default``/``online`` filter on those flags.
    """
    computer_id = _id(computer, "computer") if computer is not None else None
    for p in printers:
        if name is not None and name.lower() not in (p.name.lower(), p.description.lower()):
            continue
        if computer_id is not None and p.computer_id != computer_id:
            continue
        if default is not None and p.default != default:
            continue
        if online is not None and p.online != online:
            continue
        return p
    return None


# --------------------------------------------------------------------------------------------
# Print jobs
# --------------------------------------------------------------------------------------------


class PrintJobsBase(_Resource):
    """Send documents to printers and follow them."""

    def list(self, *, limit: int = 100, offset: int = 0) -> Any:
        """Newest first -> ``list[PrintJob]``. ``limit`` is capped at 1000 by the server."""
        return self._c._call("GET", "printjobs", params={"limit": limit, "offset": offset}, cast=_list(PrintJob))

    def get(self, job: JobRef) -> Any:
        """-> :class:`PrintJob`."""
        return self._c._call("GET", f"printjobs/{_id(job, 'print job')}", cast=_one(PrintJob))

    def states(self, job: JobRef) -> Any:
        """The job's history, oldest first -> ``list[JobStateEvent]``."""
        return self._c._call("GET", f"printjobs/{_id(job, 'print job')}/states", cast=_list(JobStateEvent))

    def cancel(self, job: JobRef) -> Any:
        """Cancel a job that hasn't started printing. Raises :class:`BadRequestError` otherwise."""
        return self._c._call("DELETE", f"printjobs/{_id(job, 'print job')}")

    def create(self, printer: PrinterRef, *, content_type: Union[str, ContentType], content: str = "",
               title: str = "", source: str = "", qty: int = 1) -> Any:
        """Queue a job from an already-encoded ``content`` -> the new job's id (int).

        Most code wants :meth:`print_pdf`, :meth:`print_raw`, :meth:`print_url` or
        :meth:`print_test_page` instead, which take care of the encoding.
        """
        body = {
            "printerId": _id(printer, "printer"),
            "title": title,
            "contentType": str(ContentType(content_type) if not isinstance(content_type, ContentType) else content_type),
            "content": content,
            "source": source or f"relayprint-python/{__version__}",
            "qty": qty,
        }
        return self._c._call("POST", "printjobs", json=body, cast=int)

    def print_pdf(self, printer: PrinterRef, document: Document, *, title: Optional[str] = None, qty: int = 1, source: str = "") -> Any:
        """Print a PDF given as bytes, a file path or an open binary file -> job id."""
        data = read_document(document)
        if not data.startswith(b"%PDF"):
            raise ValueError("That doesn't look like a PDF (it doesn't start with %PDF). Use print_raw for other data.")
        _check_size(data)
        return self.create(printer, content_type=ContentType.PDF_BASE64, content=base64.b64encode(data).decode("ascii"),
                           title=title if title is not None else _title_for(document, "Document"), qty=qty, source=source)

    def print_raw(self, printer: PrinterRef, data: Union[Document, str], *, title: Optional[str] = None, qty: int = 1,
                  source: str = "", encoding: str = "utf-8") -> Any:
        """Send bytes to the printer exactly as they are (ZPL, ESC/POS, PCL, PostScript...) -> job id.

        A ``str`` that isn't an existing file path is sent as text in ``encoding``.
        """
        if isinstance(data, str) and not os.path.isfile(data):
            raw = data.encode(encoding)
        else:
            raw = read_document(data)
        _check_size(raw)
        return self.create(printer, content_type=ContentType.RAW_BASE64, content=base64.b64encode(raw).decode("ascii"),
                           title=title if title is not None else _title_for(data, "Raw data"), qty=qty, source=source)

    def print_url(self, printer: PrinterRef, url: str, *, raw: bool = False, title: Optional[str] = None, qty: int = 1, source: str = "") -> Any:
        """Have the printing computer download and print a document from an http(s) address -> job id.

        The address must be reachable from that computer. ``raw=True`` sends the download to the
        printer as it is instead of treating it as a PDF.
        """
        if not url.startswith(("http://", "https://")):
            raise ValueError("The URL must start with http:// or https://")
        return self.create(printer, content_type=ContentType.RAW_URI if raw else ContentType.PDF_URI, content=url,
                           title=title if title is not None else url.rsplit("/", 1)[-1] or url, qty=qty, source=source)

    def print_test_page(self, printer: PrinterRef, *, title: str = "Test page", source: str = "") -> Any:
        """Print the server's test page -> job id."""
        return self.create(printer, content_type=ContentType.TEST_PAGE, content="test", title=title, source=source)


def _check_size(data: bytes) -> None:
    # base64 grows data by a third; the server refuses bodies over 100 MB.
    if len(data) * 4 // 3 + 1024 > MAX_UPLOAD_BYTES:
        raise ValueError(f"The document is {len(data) / 1048576:.1f} MB; the server accepts about 75 MB. Use print_url for large files.")


def _title_for(document: Any, fallback: str) -> str:
    if isinstance(document, (str, os.PathLike)) and os.path.isfile(document):
        return Path(document).name
    name = getattr(document, "name", None)
    if isinstance(name, str) and name:
        return Path(name).name
    return fallback


# --------------------------------------------------------------------------------------------
# Administration (admin accounts only)
# --------------------------------------------------------------------------------------------


class AdminAccountsResource(_Resource):
    def list(self) -> Any:
        """Every account with counts -> ``list[AccountSummary]``."""
        return self._c._call("GET", "admin/accounts", cast=_list(AccountSummary))

    def create(self, email: str, *, name: str = "", password: Optional[str] = None, role: str = "user") -> Any:
        """Make an account -> :class:`CreatedAccount` with its first API key, and the generated
        password when ``password`` is omitted."""
        return self._c._call("POST", "admin/accounts", json={"email": email, "name": name, "password": password or "", "role": role},
                             cast=_one(CreatedAccount))

    def get(self, account: Union[int, Account]) -> Any:
        """-> :class:`AccountDetail` with keys, computers and printers."""
        return self._c._call("GET", f"admin/accounts/{_id(account, 'account')}", cast=_one(AccountDetail))

    def update(self, account: Union[int, Account], *, name: Optional[str] = None, email: Optional[str] = None,
               role: Optional[str] = None, suspended: Optional[bool] = None, password: Optional[str] = None) -> Any:
        """Change an account -> :class:`Account`. Setting a password or suspending signs it out everywhere."""
        body = {k: v for k, v in {"name": name, "email": email, "role": role, "suspended": suspended, "password": password}.items() if v is not None}
        return self._c._call("PATCH", f"admin/accounts/{_id(account, 'account')}", json=body, cast=_one(Account))

    def suspend(self, account: Union[int, Account]) -> Any:
        return self.update(account, suspended=True)

    def unsuspend(self, account: Union[int, Account]) -> Any:
        return self.update(account, suspended=False)

    def delete(self, account: Union[int, Account]) -> Any:
        """Delete an account with its keys, computers, printers, webhooks and jobs."""
        return self._c._call("DELETE", f"admin/accounts/{_id(account, 'account')}")

    def create_api_key(self, account: Union[int, Account], description: str = "Made by an administrator") -> Any:
        """Make a key for any account -> the key string."""
        return self._c._call("POST", f"admin/accounts/{_id(account, 'account')}/apikeys", json={"description": description})


class AdminComputersResource(_Resource):
    def list(self) -> Any:
        """Every computer on the server with its owner and printers -> ``list[AdminComputer]``."""
        return self._c._call("GET", "admin/computers", cast=_list(AdminComputer))

    def delete(self, computer: ComputerRef) -> Any:
        return self._c._call("DELETE", f"admin/computers/{_id(computer, 'computer')}")


class AdminSettingsResource(_Resource):
    def get(self) -> Any:
        """-> :class:`Settings`."""
        return self._c._call("GET", "admin/settings", cast=_one(Settings))

    def update(self, *, service_name: Optional[str] = None, allow_signup: Optional[bool] = None,
               contact_email: Optional[str] = None, public_url: Optional[str] = None) -> Any:
        """-> the updated :class:`Settings`."""
        body = {k: v for k, v in {"service_name": service_name, "allow_signup": allow_signup, "contact_email": contact_email,
                                  "public_url": public_url}.items() if v is not None}
        return self._c._call("PATCH", "admin/settings", json=body, cast=_one(Settings))


class AdminDownloadsResource(_Resource):
    def upload(self, name: str, document: Document) -> Any:
        """Publish a desktop-client installer on the Downloads page. ``name`` decides the listed OS:
        ``.dmg``/``.pkg`` or "mac" -> macOS, ``.exe``/``.msi`` or "windows" -> Windows, else Linux."""
        data = read_document(document)
        if len(data) > MAX_UPLOAD_BYTES:
            raise ValueError("The server accepts uploads up to 100 MB")
        return self._c._call("POST", f"admin/downloads/{_seg(name)}", content=data, content_type="application/octet-stream")

    def delete(self, name: str) -> Any:
        return self._c._call("DELETE", f"admin/downloads/{_seg(name)}")


class AdminResource(_Resource):
    """Server administration. Every call raises :class:`PermissionDeniedError` for non-admins."""

    def __init__(self, client: BaseClient) -> None:
        super().__init__(client)
        self.accounts = AdminAccountsResource(client)
        self.computers = AdminComputersResource(client)
        self.settings = AdminSettingsResource(client)
        self.downloads = AdminDownloadsResource(client)

    def stats(self) -> Any:
        """-> :class:`Stats` for the whole server."""
        return self._c._call("GET", "admin/stats", cast=_one(Stats))

    def revoke_api_key(self, key: Union[str, ApiKey]) -> Any:
        """Revoke any account's key."""
        k = key.key if isinstance(key, ApiKey) else key
        return self._c._call("DELETE", f"admin/apikeys/{_seg(k)}")


# --------------------------------------------------------------------------------------------
# The print-agent protocol (what the desktop client speaks)
# --------------------------------------------------------------------------------------------


class AgentResource(_Resource):
    """The calls a print agent makes: register a computer, report its printers, take jobs, fetch
    their documents and report progress. Use this to build your own agent, for example for a
    headless Raspberry Pi; see ``examples/agent.py``.
    """

    def hello(self, *, name: str, hostname: str, os: str, version: str, computer_id: Optional[int] = None) -> Any:
        """Register (or re-register) this computer -> :class:`Computer`. Keep its ``id`` and pass
        it as ``computer_id`` next time, so restarts don't add a new computer."""
        body: Dict[str, Any] = {"name": name, "hostname": hostname, "os": os, "version": version}
        if computer_id is not None:
            body["computer_id"] = computer_id
        return self._c._call("POST", "client/hello", json=body, cast=_one(Computer))

    def report_printers(self, computer: ComputerRef, printers: Sequence[Union[PrinterReport, Mapping[str, Any]]]) -> Any:
        """Replace the computer's printer list -> ``list[Printer]`` with their ids. Printers left
        out are removed."""
        payload = [p.to_payload() if isinstance(p, PrinterReport) else dict(p) for p in printers]
        return self._c._call("PUT", f"client/computers/{_id(computer, 'computer')}/printers", json=payload, cast=_list(Printer))

    def take_jobs(self, computer: ComputerRef) -> Any:
        """Claim queued jobs for this computer's printers -> ``list[PrintJob]`` (now
        ``sent_to_client``). Also marks the computer as connected; call it every few seconds."""
        return self._c._call("GET", f"client/computers/{_id(computer, 'computer')}/jobs", cast=_list(PrintJob))

    def job_content(self, job: JobRef) -> Any:
        """The job's document -> bytes. For ``pdf_uri``/``raw_uri`` jobs this is the address to download."""
        return self._c._call("GET", f"client/printjobs/{_id(job, 'print job')}/content", cast=bytes)

    def update_job_state(self, job: JobRef, state: Union[str, JobState], *, message: str = "", client_version: str = "") -> Any:
        """Report progress: ``downloading``, ``printing``, ``done`` or ``error`` -> dict. Returns
        ``{"cancelled": True}`` if the job was cancelled meanwhile: stop working on it."""
        return self._c._call("POST", f"client/printjobs/{_id(job, 'print job')}/state",
                             json={"state": str(state), "message": message, "client_version": client_version})

    def bye(self, computer: ComputerRef) -> Any:
        """Mark the computer as disconnected straight away (on shutdown)."""
        return self._c._call("POST", f"client/computers/{_id(computer, 'computer')}/bye")
