"""Each listener is a pure URL matcher with its own exclusion settings."""

from collections.abc import Callable
from dataclasses import dataclass
from urllib.parse import SplitResult

from ..links import domain, links, video_site
from . import archive, bluesky, threads, twitter, video


@dataclass(frozen=True)
class Listener:
    name: str
    match: Callable[[SplitResult, dict], str | None]
    upload: bool = False


LISTENERS = (
    Listener("archive", archive.match),
    Listener("twitter", twitter.match),
    Listener("bluesky", bluesky.match),
    Listener("threads", threads.match),
    Listener("video", video.match, upload=True),
)


@dataclass(frozen=True)
class Decision:
    feature: str
    site: str
    target: str | None = None
    upload: bool = False
    skip: str | None = None


def site_label(url, settings):
    """Use only known labels, even for URLs with user-controlled subdomains."""
    if not url:
        return "other"
    if site := video_site(url):
        if site == "youtu.be":
            return "youtube"
        if site in ("vm.tiktok.com", "vt.tiktok.com"):
            return "tiktok.com"
        return site
    for host in (
        "twitter.com",
        "x.com",
        "bsky.app",
        *threads.DOMAINS,
        *settings["archive"]["publishers"],
    ):
        if domain(url, host):
            return host
    return "other"


def decisions(event, settings):
    seen = set()
    for url in links(event.get("text", "")):
        matched = False
        for listener in LISTENERS:
            config = settings[listener.name]
            target = listener.match(url, config)
            if not target:
                continue
            matched = True
            identity = twitter.post_id(target) if listener.name == "twitter" else None
            key = (listener.name, identity or target)
            if key in seen:
                continue
            seen.add(key)
            excluded = (
                event["channel"] in config["channels"]
                or event["user"] in config["users"]
            )
            yield Decision(
                listener.name,
                site_label(url, settings),
                target,
                listener.upload,
                "excluded" if excluded else None,
            )
        if not matched:
            yield Decision("link", site_label(url, settings), skip="unsupported_link")
