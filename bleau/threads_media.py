"""Validate and stream original-post Threads media without exposing credentials."""

import re
import ssl
from contextlib import contextmanager
from http.client import HTTPException, HTTPSConnection
from urllib.parse import urlsplit

from .media_limits import MAX_BYTES
from .services import MediaFailure, VideoStream

MAX_IMAGES = 10
MAX_VIDEOS = 2
MAX_URL = 2048
SOURCE_TIMEOUT = 30
PROXY_HOST = "proxy"
PROXY_PORT = 8080
HEADERS = {
    "User-Agent": "Slaccbot-Bleau/1.0",
    "Accept": "video/mp4",
    "Accept-Encoding": "identity",
}
LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", re.ASCII)
DOMAINS = ("cdninstagram.com", "fbcdn.net")


def _host_allowed(host):
    if not host or len(host) > 253:
        return False
    labels = host.split(".")
    if any(not LABEL.fullmatch(label) for label in labels):
        return False
    return any(host == domain or host.endswith("." + domain) for domain in DOMAINS)


def media_url(raw):
    """Return a direct HTTPS Meta CDN URL or None. Query signatures are kept."""
    if not isinstance(raw, str):
        return None
    raw = raw.strip()
    if not raw or len(raw) > MAX_URL:
        return None
    if re.search(r"[\s\x00-\x1f\x7f\\]", raw):
        return None
    try:
        url = urlsplit(raw)
        port = url.port
    except ValueError:
        return None
    if (
        url.scheme != "https"
        or url.username is not None
        or url.password is not None
        or port is not None
        or url.fragment
        or not url.path.startswith("/")
    ):
        return None
    host = (url.hostname or "").lower()
    if url.netloc.lower() != host or not _host_allowed(host):
        return None
    return raw


@contextmanager
def open_video(raw):
    """Stream one allowlisted MP4 through the public-only CONNECT proxy."""
    url = media_url(raw)
    if not url:
        raise MediaFailure("download_failed")
    target = urlsplit(url)
    host = target.hostname
    path = target._replace(scheme="", netloc="", fragment="").geturl()
    conn = HTTPSConnection(PROXY_HOST, PROXY_PORT, timeout=SOURCE_TIMEOUT)
    try:
        conn.set_tunnel(host, 443)
        conn.request("GET", path, headers=HEADERS)
        with conn.getresponse() as response:
            if response.status != 200:
                raise MediaFailure("download_failed")
            if response.getheader("Transfer-Encoding"):
                raise MediaFailure("download_failed")
            content_type = (response.getheader("Content-Type") or "").split(";")[0]
            if content_type.strip().lower() != "video/mp4":
                raise MediaFailure("download_failed")
            declared = response.getheader("Content-Length", "")
            if not declared.isascii() or not declared.isdigit():
                raise MediaFailure("download_failed")
            size = int(declared)
            if size <= 0:
                raise MediaFailure("download_failed")
            if size > MAX_BYTES:
                raise MediaFailure("too_large")
            yield VideoStream(size, response)
    except MediaFailure:
        raise
    except (OSError, HTTPException, ValueError, ssl.SSLError):
        raise MediaFailure("download_failed") from None
    finally:
        conn.close()
