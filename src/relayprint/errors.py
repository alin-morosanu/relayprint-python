"""Exceptions raised by the Relay Print client."""

from __future__ import annotations

from typing import Any, Optional

__all__ = [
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
]


class RelayPrintError(Exception):
    """Base class for every error this library raises."""


class ConnectionError(RelayPrintError):  # noqa: A001 - deliberately mirrors the builtin's meaning
    """The server could not be reached (DNS, refused connection, TLS, timeout)."""


class APIError(RelayPrintError):
    """The server answered with an error status.

    ``status_code`` is the HTTP status, ``message`` the server's ``error`` text and ``body`` the
    decoded response (a dict when the server sent JSON, otherwise the raw text).
    """

    def __init__(self, message: str, status_code: int, body: Any = None, method: str = "", path: str = ""):
        super().__init__(message)
        self.message = message
        self.status_code = status_code
        self.body = body
        self.method = method
        self.path = path

    def __str__(self) -> str:
        where = f" ({self.method} {self.path})" if self.method else ""
        return f"{self.status_code}: {self.message}{where}"


class BadRequestError(APIError):
    """400: the request was refused, for example an unknown printer or invalid content."""


class AuthenticationError(APIError):
    """401: missing, unknown or revoked API key, wrong password, or an expired sign-in."""


class PermissionDeniedError(APIError):
    """403: the account is suspended, sign-ups are closed, or an admin-only call was made."""


class NotFoundError(APIError):
    """404: no such resource in this account (or no such endpoint)."""


class PayloadTooLargeError(APIError):
    """413: the request body exceeded the server's limit (100 MB)."""


class ServerError(APIError):
    """5xx: the server (or a proxy in front of it) failed."""


class JobFailedError(RelayPrintError):
    """A print job ended in the ``error`` or ``cancelled`` state while being waited for."""

    def __init__(self, job: Any):
        self.job = job
        state = getattr(job, "state", "?")
        message = getattr(job, "message", "") or ""
        super().__init__(f"Print job {getattr(job, 'id', '?')} ended as {state}" + (f": {message}" if message else ""))


class JobTimeoutError(RelayPrintError):
    """A print job did not finish within the time allowed."""

    def __init__(self, job: Any, timeout: float):
        self.job = job
        self.timeout = timeout
        super().__init__(f"Print job {getattr(job, 'id', '?')} was still {getattr(job, 'state', '?')} after {timeout:g}s")


_BY_STATUS = {400: BadRequestError, 401: AuthenticationError, 403: PermissionDeniedError, 404: NotFoundError, 413: PayloadTooLargeError}


def error_for(status: int, body: Any, method: str = "", path: str = "") -> APIError:
    """Build the right exception for an error response."""
    message: Optional[str] = None
    if isinstance(body, dict):
        message = body.get("error") or body.get("message")
    elif isinstance(body, str) and body.strip():
        message = body.strip()[:500]
    cls = _BY_STATUS.get(status) or (ServerError if status >= 500 else APIError)
    return cls(message or f"HTTP {status}", status, body, method, path)
