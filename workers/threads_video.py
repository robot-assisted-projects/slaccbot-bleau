"""Download allowlisted direct MP4s inside the isolated media worker."""

import time
from http.client import HTTPException, HTTPSConnection
from urllib.parse import urlsplit

from bleau.links import parse, video_site
from bleau.media_limits import CHUNK, DOWNLOAD_LIMIT, MAX_BYTES
from bleau.threads_media import media_url

from .http_worker import Rejected

HEADERS = {
    "User-Agent": "Slaccbot-Bleau/1.0",
    "Accept": "video/mp4",
    "Accept-Encoding": "identity",
}
TWITTER_HOST = "video.twimg.com"


def twitter_video_url(raw):
    """Return a strict HTTPS video.twimg.com MP4 URL or None."""
    if not isinstance(raw, str):
        return None
    raw = raw.strip()
    url = parse(raw)
    if (
        not url
        or url.scheme != "https"
        or url.netloc != TWITTER_HOST
        or video_site(url) != TWITTER_HOST
    ):
        return None
    try:
        port = url.port
    except ValueError:
        return None
    if (
        url.username is not None
        or url.password is not None
        or port is not None
        or url.fragment
        or not url.path.startswith("/")
        or not url.path.lower().endswith(".mp4")
    ):
        return None
    return url.geturl()


def _direct_url(raw, source):
    if source == "threads":
        return media_url(raw)
    if source == "twitter":
        return twitter_video_url(raw)
    if source is None:
        return media_url(raw) or twitter_video_url(raw)


def _size(response):
    if response.status in (401, 403):
        raise Rejected("access_denied")
    if response.status == 429:
        raise Rejected("rate_limited")
    if response.status != 200 or response.getheader("Transfer-Encoding"):
        raise Rejected("download_failed")
    content_type = (response.getheader("Content-Type") or "").split(";")[0]
    if content_type.strip().lower() != "video/mp4":
        raise Rejected("format_unavailable")
    declared = response.getheader("Content-Length", "")
    if not declared.isascii() or not declared.isdigit():
        raise Rejected("download_failed")
    size = int(declared)
    if not size:
        raise Rejected("download_failed")
    if size > MAX_BYTES:
        raise Rejected("too_large", file_bytes=size)
    return size


def download_mp4(raw, path, *, source=None):
    """Recheck the destination here. Never follow redirects or forward cookies."""
    url = _direct_url(raw, source)
    if not url:
        raise Rejected("download_failed")
    target = urlsplit(url)
    request_path = target._replace(scheme="", netloc="").geturl()
    deadline = time.monotonic() + DOWNLOAD_LIMIT
    conn = HTTPSConnection("proxy", 8080, timeout=30)
    try:
        conn.set_tunnel(target.hostname, 443)
        conn.request("GET", request_path, headers=HEADERS)
        with conn.getresponse() as response:
            remaining = _size(response)
            with path.open("xb") as output:
                while remaining:
                    chunk = response.read(min(CHUNK, remaining))
                    if time.monotonic() >= deadline:
                        raise Rejected("timeout")
                    if not chunk:
                        raise Rejected("download_failed")
                    output.write(chunk)
                    remaining -= len(chunk)
    except TimeoutError:
        raise Rejected("timeout") from None
    except (OSError, HTTPException, ValueError):
        raise Rejected("download_failed") from None
    finally:
        conn.close()
