"""The synchronous client."""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any, Callable, Iterator, List, Mapping, Optional, Union

import httpx

from . import errors
from ._base import (
    DEFAULT_MAX_RETRIES,
    DEFAULT_TIMEOUT,
    BaseClient,
    ComputerRef,
    JobRef,
    PrintJobsBase,
    EVENTS_TIMEOUT,
    _events_params,
    _identity,
    _list,
    _SseParser,
    _one,
    _seg,
    select_printer,
)
from .models import Download, JobState, LoginResult, Printer, PrintJob, ServerInfo, WebhookEvent, WhoAmI

__all__ = ["RelayPrint"]


class PrintJobs(PrintJobsBase):
    def iterate(self, *, page_size: int = 100, limit: Optional[int] = None) -> Iterator[PrintJob]:
        """Every job, newest first, fetching pages as needed. ``limit`` stops after that many."""
        offset, seen = 0, 0
        while True:
            page: List[PrintJob] = self.list(limit=page_size, offset=offset)
            for job in page:
                yield job
                seen += 1
                if limit is not None and seen >= limit:
                    return
            if len(page) < page_size:
                return
            offset += page_size

    def wait(self, job: JobRef, *, timeout: float = 120.0, poll_interval: float = 1.0, raise_on_failure: bool = True,
             on_change: Optional[Callable[[PrintJob], None]] = None) -> PrintJob:
        """Poll until the job is done, failed or cancelled -> the final :class:`PrintJob`.

        Raises :class:`JobFailedError` when it ends in ``error``/``cancelled`` (unless
        ``raise_on_failure=False``) and :class:`JobTimeoutError` after ``timeout`` seconds.
        ``on_change`` is called with the job each time its state changes.
        """
        deadline = time.monotonic() + timeout
        last_state = None
        while True:
            current: PrintJob = self.get(job)
            if current.state != last_state:
                last_state = current.state
                if on_change:
                    on_change(current)
            if current.is_final:
                if raise_on_failure and current.state != JobState.DONE:
                    raise errors.JobFailedError(current)
                return current
            if time.monotonic() >= deadline:
                raise errors.JobTimeoutError(current, timeout)
            time.sleep(min(poll_interval, max(0.0, deadline - time.monotonic())))


class RelayPrint(BaseClient):
    """Client for the Relay Print API.

    >>> from relayprint import RelayPrint
    >>> rp = RelayPrint("rp_...")                       # or set RELAYPRINT_API_KEY
    >>> printer = rp.printers.list()[0]
    >>> job_id = rp.printjobs.print_pdf(printer, "invoice.pdf")
    >>> rp.printjobs.wait(job_id).state
    <JobState.DONE: 'done'>

    ``base_url`` defaults to ``RELAYPRINT_BASE_URL`` or the hosted service. Authenticate with an
    API key, or with :meth:`login` (email and password). Use it as a context manager, or call
    :meth:`close`, to release connections.
    """

    def __init__(
        self,
        api_key: Optional[str] = None,
        *,
        base_url: Optional[str] = None,
        token: Optional[str] = None,
        timeout: Union[float, httpx.Timeout, None] = DEFAULT_TIMEOUT,
        max_retries: int = DEFAULT_MAX_RETRIES,
        headers: Optional[Mapping[str, str]] = None,
        http_client: Optional[httpx.Client] = None,
    ) -> None:
        super().__init__(api_key, base_url=base_url, token=token, timeout=timeout, max_retries=max_retries, headers=headers)
        self._owns_http = http_client is None
        self._http = http_client or httpx.Client(timeout=timeout, follow_redirects=True)
        self.printjobs = PrintJobs(self)

    # ----- lifecycle -----

    def close(self) -> None:
        if self._owns_http:
            self._http.close()

    def __enter__(self) -> "RelayPrint":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()

    # ----- transport -----

    def _call(self, method: str, path: str, *, cast: Callable[[Any], Any] = _identity, json: Any = None,
              params: Optional[Mapping[str, Any]] = None, content: Optional[bytes] = None,
              content_type: Optional[str] = None) -> Any:
        headers = self._headers()
        if content_type:
            headers["Content-Type"] = content_type
        attempt = 0
        while True:
            response: Optional[httpx.Response] = None
            try:
                response = self._http.request(method, self._url(path), headers=headers, json=json, params=params, content=content)
            except httpx.TimeoutException as e:
                if not self._should_retry(method, attempt, self.max_retries, None):
                    raise errors.ConnectionError(f"Timed out talking to {self.base_url}: {e}") from e
            except httpx.TransportError as e:
                if not self._should_retry(method, attempt, self.max_retries, None):
                    raise errors.ConnectionError(f"Couldn't reach {self.base_url}: {e}") from e
            else:
                if not (response.status_code in (429, 502, 503, 504) and self._should_retry(method, attempt, self.max_retries, response.status_code)):
                    return cast(self._check(response, method, path))
            time.sleep(self._backoff(attempt, response))
            attempt += 1

    # ----- public, unauthenticated -----

    def ping(self) -> bool:
        """True when the server answers."""
        try:
            return bool(self._call("GET", "ping").get("ok"))
        except errors.RelayPrintError:
            return False

    def info(self) -> ServerInfo:
        """The server's name, version, public address and whether sign-ups are open."""
        return self._call("GET", "info", cast=_one(ServerInfo))

    def downloads(self) -> List[Download]:
        """Desktop-client installers the server offers."""
        return self._call("GET", "downloads", cast=_list(Download))

    def download(self, name: Union[str, Download], to: Union[str, Path, None] = None) -> Union[bytes, Path]:
        """Fetch an installer -> its bytes, or the saved path when ``to`` (a file or folder) is given."""
        n = name.name if isinstance(name, Download) else name
        data: bytes = self._call("GET", f"downloads/{_seg(n)}", cast=bytes)
        if to is None:
            return data
        target = Path(to)
        if target.is_dir():
            target = target / n
        target.write_bytes(data)
        return target

    # ----- live updates -----

    def events(self, *, computer: Optional[ComputerRef] = None, all_accounts: bool = False,
               reconnect: bool = True) -> Iterator[WebhookEvent]:
        """Live updates: yield each :class:`WebhookEvent` the server pushes, as it happens.

        Covers print job states (``printjob.state``), computers connecting, disconnecting, signing
        in or being removed, and printer lists changing. A ``ready`` event arrives every time the
        stream (re)connects; reload whatever you show then, as events may have been missed while
        disconnected. With ``reconnect=True`` (the default) dropped connections are retried
        forever; authentication errors are raised.

        ``computer``: also keep that computer marked as connected while listening (for agents).
        ``all_accounts``: administrators hear about every account.

        >>> for ev in rp.events():
        ...     if ev.event == "printjob.state":
        ...         print(ev.print_job_id, ev.state)
        """
        params = _events_params(computer, all_accounts)
        attempt = 0
        while True:
            try:
                headers = dict(self._headers(), Accept="text/event-stream")
                with self._http.stream("GET", self._url("events"), headers=headers, params=params, timeout=EVENTS_TIMEOUT) as r:
                    if r.status_code >= 400:
                        r.read()
                        self._check(r, "GET", "events")
                    parser = _SseParser()
                    for line in r.iter_lines():
                        ev = parser.feed(line)
                        if ev is not None:
                            attempt = 0
                            yield ev
            except (httpx.TransportError, httpx.TimeoutException) as e:
                if not reconnect:
                    raise errors.ConnectionError(f"Live updates from {self.base_url} stopped: {e}") from e
            except errors.APIError as e:
                if not reconnect or e.status_code < 500:
                    raise
            else:
                if not reconnect:
                    return
            time.sleep(min(30.0, 1.0 * 2 ** attempt))
            attempt = min(attempt + 1, 5)

    # ----- signing in -----

    def login(self, email: str, password: str, *, use: bool = True) -> LoginResult:
        """Sign in with email and password -> :class:`LoginResult` (session ``token`` + account).

        With ``use=True`` the client authenticates with that token from now on. Sessions last 30
        days; prefer API keys for programs.
        """
        result: LoginResult = self._call("POST", "auth/login", json={"email": email, "password": password}, cast=_one(LoginResult))
        if use:
            self.token = result.token
        return result

    def signup(self, email: str, password: str, *, name: str = "", use: bool = True) -> LoginResult:
        """Create an account (when the server allows sign-ups) and sign in to it."""
        result: LoginResult = self._call("POST", "auth/signup", json={"name": name, "email": email, "password": password}, cast=_one(LoginResult))
        if use:
            self.token = result.token
        return result

    def logout(self) -> None:
        """End the current sign-in session (API keys are unaffected)."""
        if self.token:
            self._call("POST", "auth/logout")
            self.token = None

    def whoami(self) -> WhoAmI:
        """The account behind the credentials, with counts of its computers, printers and jobs."""
        return self._call("GET", "whoami", cast=_one(WhoAmI))

    # ----- conveniences -----

    def find_printer(self, name: Optional[str] = None, *, computer: Optional[ComputerRef] = None,
                     default: Optional[bool] = None, online: Optional[bool] = None) -> Printer:
        """The first printer matching the filters; raises :class:`NotFoundError` if none does.

        ``rp.find_printer("Zebra ZD420")``, ``rp.find_printer(default=True, online=True)``
        """
        found = select_printer(self.printers.list(), name=name, computer=computer, default=default, online=online)
        if found is None:
            raise errors.NotFoundError("No printer matches " + _describe(name, computer, default, online), 404)
        return found


def _describe(name: Any, computer: Any, default: Any, online: Any) -> str:
    parts = [f"{k}={v!r}" for k, v in (("name", name), ("computer", computer), ("default", default), ("online", online)) if v is not None]
    return ", ".join(parts) or "(any)"
