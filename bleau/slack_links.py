"""Parse Slack message permalinks and read their image attachments."""

import re
from urllib.parse import parse_qs

from .links import parse

HOST = re.compile(r"(?:[a-z0-9-]+\.)+slack\.com")
ARCHIVES = re.compile(r"/archives/([CG][A-Z0-9]{8,})/p(\d{10})(\d{6})?/?")
THREAD_TS = re.compile(r"\d{10}(?:\.\d{1,6})?")
MAX_IMAGES = 10


def parse_permalink(url):
    """Return (channel, ts, thread_ts) for a same-workspace message link."""
    if (
        url.scheme != "https"
        or not HOST.fullmatch(url.netloc)
        or not (match := ARCHIVES.fullmatch(url.path))
    ):
        return None
    channel, seconds, micros = match.groups()
    ts = f"{seconds}.{micros}" if micros else seconds
    query = parse_qs(url.query)
    thread_values = query.get("thread_ts", [])
    thread_ts = ts
    if thread_values:
        candidate = thread_values[0]
        if not THREAD_TS.fullmatch(candidate):
            return None
        thread_ts = candidate
    return channel, ts, thread_ts


def read_message(client, channel, ts, thread_ts):
    if thread_ts != ts:
        page = client.conversations_replies(
            channel=channel,
            ts=thread_ts,
            oldest=ts,
            latest=ts,
            inclusive=True,
            limit=15,
        )
    else:
        page = client.conversations_history(
            channel=channel,
            latest=ts,
            oldest=ts,
            inclusive=True,
            limit=1,
        )
    try:
        messages = page.get("messages")
    except AttributeError:
        return None
    if not isinstance(messages, list):
        return None
    for message in messages:
        if isinstance(message, dict) and message.get("ts") == ts:
            return message
    return None


def image_blocks(message):
    files = message.get("files") if isinstance(message, dict) else None
    if not isinstance(files, list):
        return []
    images = []
    for file in files:
        if len(images) >= MAX_IMAGES:
            break
        if not isinstance(file, dict):
            continue
        if file.get("is_deleted") or file.get("mode") in (
            "tombstone",
            "hidden_by_limit",
        ):
            continue
        mimetype = file.get("mimetype")
        if (
            not isinstance(mimetype, str)
            or not mimetype.startswith("image/")
            or mimetype == "image/svg+xml"
        ):
            continue
        raw = file.get("url_private")
        if not isinstance(raw, str):
            continue
        url = parse(raw)
        if not url or url.scheme != "https" or url.netloc != "files.slack.com":
            continue
        alt = file.get("title") or file.get("name")
        if not isinstance(alt, str) or not alt.strip():
            alt = "Image"
        images.append(
            {
                "type": "image",
                "image_url": raw,
                "alt_text": alt.strip()[:1000],
            }
        )
    return images
