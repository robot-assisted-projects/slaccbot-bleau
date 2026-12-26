"""Slack mrkdwn parsing and strict input validation shared with the downloader."""

import re
from urllib.parse import SplitResult, parse_qs, urlsplit

LINK = re.compile(
    r'<(https?://[^<>|\s]+)(?:\|[^<>]*)?>|(?<![\w@/])(https?://[^\s<>"|]+)',
    re.IGNORECASE,
)
_LABEL = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
BSKY_HANDLE = re.compile(rf"(?:{_LABEL}\.)+(?=[a-z]){_LABEL}")
BSKY_DID = re.compile(rf"did:(?:plc:[a-z2-7]{{24}}|web:{BSKY_HANDLE.pattern})")
BSKY_KEY = re.compile(r"[a-zA-Z0-9_]{1,64}")


def parse(raw: str) -> SplitResult | None:
    if len(raw) > 2048 or re.search(r"[\s\x00-\x1f\x7f\\<>|]", raw):
        return None
    try:
        url = urlsplit(raw)
    except ValueError:
        return None
    if url.scheme not in ("http", "https") or not re.fullmatch(
        r"[a-z0-9.-]+", url.netloc, re.IGNORECASE | re.ASCII
    ):
        return None
    return url._replace(netloc=url.netloc.lower())


def links(text: str):
    seen = set()
    for m in LINK.finditer(text):
        raw = m[1] or m[2].rstrip(".,!?:;]}'")
        while not m[1] and raw.endswith(")") and raw.count(")") > raw.count("("):
            raw = raw[:-1]
        url = parse(raw.replace("&amp;", "&"))
        if url and url not in seen:
            seen.add(url)
            yield url


def domain(url: SplitResult, host: str) -> bool:
    return url.netloc == host or url.netloc.endswith("." + host)


def bluesky_post(url: SplitResult) -> tuple[str, str] | None:
    """Only individual posts. Also accept URL-encoded colons in account DIDs."""
    if url.netloc not in ("bsky.app", "www.bsky.app"):
        return None
    match = re.fullmatch(r"/profile/([^/]{1,261})/post/([^/]+)/?", url.path)
    if not match or not BSKY_KEY.fullmatch(match[2]) or not match[1].isascii():
        return None
    actor = match[1].lower().replace("%3a", ":")
    if BSKY_DID.fullmatch(actor) or (
        len(actor) <= 253 and BSKY_HANDLE.fullmatch(actor)
    ):
        return actor, match[2]


def video_site(url: SplitResult) -> str | None:
    """Admit supported post links and direct Twitter video MP4s."""
    host = url.netloc.removeprefix("www.").removeprefix("m.")
    path = url.path
    if host == "youtube.com" and path == "/watch" and parse_qs(url.query).get("v"):
        return "youtube"
    patterns = {
        "youtube.com": r"/(?:shorts|embed|live)/[\w-]+",
        "youtu.be": r"/[\w-]+",
        "instagram.com": r"/(?:[\w.]+/)?(?:p|reels?|tv)/[\w-]+",
        "tiktok.com": r"/(?:@[^/]+/video/\d+|t/[\w-]+)",
        "vm.tiktok.com": r"/[\w-]+",
        "vt.tiktok.com": r"/[\w-]+",
        "reddit.com": r"/(?:(?:r|user)/[^/]+/)?(?:comments|s)/[\w-]+",
        "old.reddit.com": r"/(?:r/[^/]+/)?comments/\w+",
        "redd.it": r"/[a-zA-Z0-9]+",
        "v.redd.it": r"/[a-zA-Z0-9]+",
        "vimeo.com": r"/\d+",
        "player.vimeo.com": r"/video/\d+",
        "dailymotion.com": r"/video/[\w-]+",
        "dai.ly": r"/[\w-]+",
        "streamable.com": r"/[\w-]+",
        "clips.twitch.tv": r"/[\w-]+",
        "twitch.tv": r"/(?:videos/\d+|[\w-]+/clip/[\w-]+)",
        "facebook.com": r"/(?:[^/]+/videos/\d+|reel/\d+|share/[vr]/[\w-]+)",
        "video.twimg.com": r"/.+\.(?i:mp4)$",
    }
    if host in patterns and re.match(patterns[host] + r"(?:/|$)", path, re.ASCII):
        return "reddit" if host.endswith(("reddit.com", "redd.it")) else host
    return None
