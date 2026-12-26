"""Fixed worker endpoints. Never follow redirects or forward client credentials."""

import http.client
import json
import re
from contextlib import contextmanager
from dataclasses import dataclass
from typing import BinaryIO

from .media_limits import MAX_BYTES, WORKER_TIMEOUT
from .proposal_limits import PROPOSAL_CLIENT_TIMEOUT, SUPPORT_CLIENT_TIMEOUT


@dataclass(frozen=True)
class VideoStream:
    size: int
    body: BinaryIO


class MediaFailure(Exception):
    KNOWN = {
        "rate_limited",
        "login_required",
        "access_denied",
        "timeout",
        "too_large",
        "no_video",
        "format_unavailable",
        "download_failed",
        "reddit_resolution_failed",
        "no_output",
        "validation_failed",
    }

    def __init__(self, reason, *, file_bytes=None):
        self.reason = reason if reason in self.KNOWN else "download_failed"
        self.file_bytes = file_bytes
        super().__init__(self.reason)


def probe(host):
    client = http.client.HTTPConnection(host, 8080, timeout=1)
    try:
        client.request("GET", "/health")
        return (
            "reachable" if client.getresponse().status == 204 else "unexpected response"
        )
    except (OSError, http.client.HTTPException):
        return "busy or unreachable"
    finally:
        client.close()


@contextmanager
def worker_response(host, data, timeout):
    client = http.client.HTTPConnection(host, 8080, timeout=timeout)
    try:
        client.request(
            "POST", "/", json.dumps(data).encode(), {"Content-Type": "application/json"}
        )
        with client.getresponse() as response:
            yield response
    finally:
        client.close()


def request_worker(host, data, limit, timeout):
    """Small, bounded Pi responses only."""
    with worker_response(host, data, timeout) as response:
        if response.status == 204:
            reason = response.getheader("X-Bleau-Reason")
            if host == "pi" and reason == "proposal_timeout":
                raise TimeoutError("proposal timeout")
            if host == "support" and reason == "support_timeout":
                raise TimeoutError("support timeout")
            return None
        if (
            response.status != 200
            or not 0 < int(response.getheader("Content-Length", "0")) <= limit
        ):
            raise RuntimeError("invalid worker response")
        return response.read()


@contextmanager
def fetch_video(url, *, threads=False):
    """Expose the validated MP4 while keeping its worker connection open."""
    data = {"url": url}
    if threads:
        data["source"] = "threads"
    with worker_response("media", data, WORKER_TIMEOUT) as response:
        if response.status == 204:
            reason = response.getheader("X-Bleau-Reason") or "no_video"
            size = None
            if reason == "too_large":
                raw = response.getheader("X-Bleau-File-Bytes", "")
                if re.fullmatch(r"[0-9]{1,18}", raw) and int(raw) > MAX_BYTES:
                    size = int(raw)
            raise MediaFailure(reason, file_bytes=size)
        if (
            response.status != 200
            or response.getheader("Transfer-Encoding")
            or response.getheader("Content-Type") != "video/mp4"
        ):
            raise RuntimeError("invalid media response")
        declared = response.getheader("Content-Length", "")
        if not declared.isascii() or not declared.isdigit():
            raise RuntimeError("invalid media length")
        size = int(declared)
        if size == 0:
            raise RuntimeError("empty media response")
        if size > MAX_BYTES:
            raise MediaFailure("too_large", file_bytes=size)
        yield VideoStream(size, response)


def ask_pi(request, sources):
    result = request_worker(
        "pi",
        {"request": request, "sources": sources},
        128_000,
        timeout=PROPOSAL_CLIENT_TIMEOUT,
    )
    return json.loads(result)


def explain(evidence):
    result = request_worker("support", evidence, 16_384, timeout=SUPPORT_CLIENT_TIMEOUT)
    return result.decode().strip() if result else ""
