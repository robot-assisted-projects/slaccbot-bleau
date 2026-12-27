"""Extract direct MP4 URLs from FxTwitter thread media."""

import hashlib

from .links import parse
from .thread_blocks import quote_label

HOST = "video.twimg.com"
MAX_URL = 2048


def video_url(raw):
    if not isinstance(raw, str):
        return None
    raw = raw.strip()
    if not raw or len(raw) > MAX_URL:
        return None
    url = parse(raw)
    if not url or url.scheme != "https" or url.netloc != HOST:
        return None
    if url.fragment or not url.path.startswith("/"):
        return None
    if not url.path.lower().endswith(".mp4"):
        return None
    return url.geturl()


def clip_id(url):
    # The CDN can refresh query parameters between requests. Only the
    # validated path identifies the clip, but downloads need the full URL.
    return hashlib.sha256(url.partition("?")[0].encode()).hexdigest()


def clips(posts):
    result = {}
    for post in posts:
        if not isinstance(post, dict):
            continue
        media = post.get("media")
        if not isinstance(media, dict):
            continue
        videos = media.get("videos")
        if not isinstance(videos, list):
            continue
        for video in videos:
            raw = video.get("url") if isinstance(video, dict) else video
            url = video_url(raw)
            if url:
                result.setdefault(clip_id(url), url)
    return result


def labeled(post, number, *, quoted=False):
    """Keep the caption with the validated source. Neither is persisted."""
    handle = post["author"]["screen_name"]
    source = f"https://x.com/{handle}/status/{post['id']}"
    label = quote_label(handle, number) if quoted else f"Post {number} by @{handle}"
    caption = f"Twitter video · <{source}|{label}>"
    return {key: (url, caption) for key, url in clips([post]).items()}
