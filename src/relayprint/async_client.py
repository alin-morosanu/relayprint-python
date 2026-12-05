"""The asyncio client: the same API as :class:`relayprint.RelayPrint`, with every call awaited."""

from __future__ import annotations

import asyncio
import time
from pathlib import Path
from typing import Any, AsyncIterator, Awaitable, Callable, List, Mapping, Optional, Union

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
from .client import _describe
from .models import Download, JobState, LoginResult, Printer, PrintJob, ServerInfo, WebhookEvent, WhoAmI

__all__ = ["AsyncRelayPrint"]


class AsyncPrintJobs(PrintJobsBase):
    async def iterate(self, *, page_size: int = 100, limit: Optional[int] = None) -> AsyncIterator[PrintJob]:
        """Every job, newest first: ``async for job in rp.printjobs.iterate(): ...``"""
        offset, seen = 0, 0
        while True:
            page: List[PrintJob] = await self.list(limit=page_size, offset=offset)
            for job in page:
                yield job
                seen += 1
                if limit is not None and seen >= limit:
                    return
            if len(page) < page_size:
                return
            offset += page_size

    async def wait(self, job: JobRef, *, timeout: float = 120.0, poll_interval: float = 1.0, raise_on_failure: bool = True,
                   on_change: Optional[Callable[[PrintJob], Union[None, Awaitable[None]]]] = None) -> PrintJob:
        """Poll until the job is done, failed or cancelled -> the final :class:`PrintJob`.
        See :meth:`relayprint.client.PrintJobs.wait`."""
        deadline = time.monotonic() + timeout
        last_state = None
        while True:
            current: PrintJob = await self.get(job)
            if current.state != last_state:
                last_state = current.state
                if on_change:
                    result = on_change(current)
                    if asyncio.iscoroutine(result):
                        await result
            if current.is_final:
                if raise_on_failure and current.state != JobState.DONE:
                    raise errors.JobFailedError(current)
                return current
            if time.monotonic() >= deadline:
                raise errors.JobTimeoutError(current, timeout)
            await asyncio.sleep(min(poll_interval, max(0.0, deadline - time.monotonic())))


class AsyncRelayPrint(BaseClient):
    """Asyncio client for the Relay Print API.

    >>> async with AsyncRelayPrint("rp_...") as rp:
    ...     printer = await rp.find_printer(default=True)
    ...     job_id = await rp.printjobs.print_pdf(printer, "invoice.pdf")
    ...     job = await rp.printjobs.wait(job_id)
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
        http_client: Optional[httpx.AsyncClient] = None,
    ) -> None:
        super().__init__(api_key, base_url=base_url, token=token, timeout=timeout, max_retries=max_retries, headers=headers)
        self._owns_http = http_client is None
        self._http = http_client or httpx.AsyncClient(timeout=timeout, follow_redirects=True)
        self.printjobs = AsyncPrintJobs(self)

    async def close(self) -> None:
        if self._owns_http:
            await self._http.aclose()

    async def __aenter__(self) -> "AsyncRelayPrint":
        return self

    async def __aexit__(self, *exc: Any) -> None:
        await self.close()

    async def _call(self, method: str, path: str, *, cast: Callable[[Any], Any] = _identity, json: Any = None,
                    params: Optional[Mapping[str, Any]] = None, content: Optional[bytes] = None,
                    content_type: Optional[str] = None) -> Any:
        headers = self._headers()
        if content_type:
            headers["Content-Type"] = content_type
        attempt = 0
        while True:
            response: Optional[httpx.Response] = None
            try:
                response = await self._http.request(method, self._url(path), headers=headers, json=json, params=params, content=content)
            except httpx.TimeoutException as e:
                if not self._should_retry(method, attempt, self.max_retries, None):
                    raise errors.ConnectionError(f"Timed out talking to {self.base_url}: {e}") from e
            except httpx.TransportError as e:
                if not self._should_retry(method, attempt, self.max_retries, None):
                    raise errors.ConnectionError(f"Couldn't reach {self.base_url}: {e}") from e
            else:
                if not (response.status_code in (429, 502, 503, 504) and self._should_retry(method, attempt, self.max_retries, response.status_code)):
                    return cast(self._check(response, method, path))
            await asyncio.sleep(self._backoff(attempt, response))
            attempt += 1

    async def ping(self) -> bool:
        try:
            return bool((await self._call("GET", "ping")).get("ok"))
        except errors.RelayPrintError:
            return False

    async def info(self) -> ServerInfo:
        return await self._call("GET", "info", cast=_one(ServerInfo))

    async def downloads(self) -> List[Download]:
        return await self._call("GET", "downloads", cast=_list(Download))

    async def download(self, name: Union[str, Download], to: Union[str, Path, None] = None) -> Union[bytes, Path]:
        n = name.name if isinstance(name, Download) else name
        data: bytes = await self._call("GET", f"downloads/{_seg(n)}", cast=bytes)
        if to is None:
            return data
        target = Path(to)
        if target.is_dir():
            target = target / n
        target.write_bytes(data)
        return target

    # ----- live updates -----

    async def events(self, *, computer: Optional[ComputerRef] = None, all_accounts: bool = False,
                     reconnect: bool = True) -> AsyncIterator[WebhookEvent]:
        """Live updates: yield each :class:`WebhookEvent` the server pushes, as it happens.

        Covers print job states (``printjob.state``), computers connecting, disconnecting, signing
        in or being removed, and printer lists changing. A ``ready`` event arrives every time the
        stream (re)connects; reload whatever you show then, as events may have been missed while
        disconnected. With ``reconnect=True`` (the default) dropped connections are retried
        forever; authentication errors are raised.

        ``computer``: also keep that computer marked as connected while listening (for agents).
        ``all_accounts``: administrators hear about every account.

        >>> async for ev in rp.events():
        ...     if ev.event == "printjob.state":
        ...         print(ev.print_job_id, ev.state)
        """
        params = _events_params(computer, all_accounts)
        attempt = 0
        while True:
            try:
                headers = dict(self._headers(), Accept="text/event-stream")
                async with self._http.stream("GET", self._url("events"), headers=headers, params=params, timeout=EVENTS_TIMEOUT) as r:
                    if r.status_code >= 400:
                        await r.aread()
                        self._check(r, "GET", "events")
                    parser = _SseParser()
                    async for line in r.aiter_lines():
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
            await asyncio.sleep(min(30.0, 1.0 * 2 ** attempt))
            attempt = min(attempt + 1, 5)

    async def login(self, email: str, password: str, *, use: bool = True) -> LoginResult:
        result: LoginResult = await self._call("POST", "auth/login", json={"email": email, "password": password}, cast=_one(LoginResult))
        if use:
            self.token = result.token
        return result

    async def signup(self, email: str, password: str, *, name: str = "", use: bool = True) -> LoginResult:
        result: LoginResult = await self._call("POST", "auth/signup", json={"name": name, "email": email, "password": password}, cast=_one(LoginResult))
        if use:
            self.token = result.token
        return result

    async def logout(self) -> None:
        if self.token:
            await self._call("POST", "auth/logout")
            self.token = None

    async def whoami(self) -> WhoAmI:
        return await self._call("GET", "whoami", cast=_one(WhoAmI))

    async def find_printer(self, name: Optional[str] = None, *, computer: Optional[ComputerRef] = None,
                           default: Optional[bool] = None, online: Optional[bool] = None) -> Printer:
        found = select_printer(await self.printers.list(), name=name, computer=computer, default=default, online=online)
        if found is None:
            raise errors.NotFoundError("No printer matches " + _describe(name, computer, default, online), 404)
        return found
