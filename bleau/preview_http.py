"""Share overlapping public reads and respect backoff separately for each site."""

import time
from concurrent.futures import Future
from contextlib import closing
from email.utils import parsedate_to_datetime
from threading import Lock


class RateLimited(Exception):
    pass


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
        self.pending = {}

    def limited(self):
        with self.lock:
            return self.until > time.monotonic()

    def request(self, connection, host, timeout, method, path, headers, limit=0):
        key = host, method, path, limit
        with self.lock:
            if self.until > time.monotonic():
                raise RateLimited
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
                        with self.lock:
                            self.until = max(self.until, time.monotonic() + delay)
                        raise RateLimited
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
