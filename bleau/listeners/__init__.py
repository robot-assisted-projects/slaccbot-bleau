"""Each listener is a pure URL matcher with its own exclusion settings."""

from collections.abc import Callable
from dataclasses import dataclass
from urllib.parse import SplitResult

from ..links import links
from . import archive, twitter, video


@dataclass(frozen=True)
class Listener:
    name: str
    match: Callable[[SplitResult, dict], str | None]
    upload: bool = False


LISTENERS = (
    Listener("archive", archive.match),
    Listener("twitter", twitter.match),
    Listener("video", video.match, upload=True),
)


def actions(event, settings):
    urls = list(links(event.get("text", "")))
    for listener in LISTENERS:
        config = settings[listener.name]
        if event["channel"] in config["channels"] or event["user"] in config["users"]:
            continue
        seen = set()
        for url in urls:
            target = listener.match(url, config)
            if target and target not in seen:
                seen.add(target)
                yield listener, target
