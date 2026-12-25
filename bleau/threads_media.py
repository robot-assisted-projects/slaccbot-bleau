"""Shared validation for public Threads image and video URLs."""

import re
from urllib.parse import urlsplit

MAX_URL = 3000  # Slack image block limit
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
