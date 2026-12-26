"""Share overlapping public reads and respect backoff separately for each site."""

import json
import time
from concurrent.futures import Future
from contextlib import closing
from email.utils import parsedate_to_datetime
from http.client import HTTPException
from threading import Lock


class ReadFailure(Exception):
    """Only a fixed reason travels from the public reader to the renderer."""

    def __init__(self, reason):
        self.reason = reason
        super().__init__(reason)


class RateLimited(ReadFailure):
    def __init__(self, reason="rate_limited"):
        super().__init__(reason)


def check_status(status):
    if status == 200:
        return
    if status == 429:
        raise RateLimited()
    if status in (401, 403):
        raise ReadFailure("access_denied")
    if status in (404, 410):
        raise ReadFailure("not_found")
    if status in (408, 504):
        raise ReadFailure("timeout")
    if type(status) is int and 500 <= status < 600:
        raise ReadFailure("service_unavailable")
    if type(status) is int and 300 <= status < 400:
        raise ReadFailure("redirect")
    raise ReadFailure("invalid_response")


def _delay(value):
    if isinstance(value, str):
        try:
            if value.strip().isdigit():
                return max(1, int(value)) if len(value.strip()) <= 10 else 60
            return max(1, parsedate_to_datetime(value).timestamp() - time.time())
        except (ValueError, TypeError, OverflowError, OSError):
            pass
    return 60


class PublicReads:
    """One instance per upstream. Never cache content or signed links after a read."""

    def __init__(self):
        self.lock = Lock()
        self.until = 0
        self.cooldown = "rate_limited"
        self.pending = {}

    def limited(self):
        with self.lock:
            return self.until > time.monotonic()

    def fetch(self, connection, host, timeout, method, path, headers, limit=0):
        try:
            status, data = self.request(
                connection, host, timeout, method, path, headers, limit
            )
        except TimeoutError:
            raise ReadFailure("timeout") from None
        except (OSError, HTTPException):
            raise ReadFailure("connection_failed") from None
        if method == "HEAD" and status in (301, 302, 303, 307, 308):
            return data
        check_status(status)
        if method == "HEAD":
            raise ReadFailure("invalid_share")
        if data is None:
            raise ReadFailure("too_large")
        return data

    def json(self, connection, host, timeout, path, headers, limit):
        data = self.fetch(connection, host, timeout, "GET", path, headers, limit)
        try:
            doc = json.loads(data)
        except (ValueError, RecursionError):
            raise ReadFailure("invalid_response") from None
        if not isinstance(doc, dict):
            raise ReadFailure("invalid_response")
        return doc

    def request(self, connection, host, timeout, method, path, headers, limit=0):
        key = host, method, path, limit
        with self.lock:
            if self.until > time.monotonic():
                raise RateLimited(self.cooldown)
            pending = self.pending.get(key)
            if not pending:
                self.pending[key] = result = Future()
        if pending:
            return pending.result()
        try:
            with closing(connection(host, timeout=timeout)) as client:
                client.request(method, path, headers=headers)
                with client.getresponse() as response:
                    status = response.status
                    retry_after = (
                        response.getheader("Retry-After")
                        if status in (429, 503)
                        else None
                    )
                    if status == 429 or retry_after:
                        delay = _delay(retry_after)
                        reason = (
                            "rate_limited" if status == 429 else "service_unavailable"
                        )
                        with self.lock:
                            until = time.monotonic() + delay
                            if until > self.until:
                                self.until, self.cooldown = until, reason
                        raise RateLimited(reason)
                    if method == "HEAD":
                        data = response.getheader("Location")
                    elif status == 200:
                        data = response.read(limit + 1)
                        if len(data) > limit:
                            data = None
                    else:
                        data = None
            result.set_result((status, data))
            return status, data
        except BaseException as exc:
            result.set_exception(exc)
            raise
        finally:
            with self.lock:
                del self.pending[key]
