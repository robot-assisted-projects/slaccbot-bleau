"""Read a public Threads embed without cookies, credentials or external redirects."""

import re
from dataclasses import dataclass
from html.parser import HTMLParser
from http.client import HTTPException, HTTPSConnection
from urllib.parse import urljoin, urlsplit

from .links import parse
from .listeners.threads import HOST, SHARE, embed
from .preview_http import PublicReads
from .threads_media import media_url

HEADERS = {"User-Agent": "Slaccbot-Bleau/1.0", "Accept": "text/html"}
MAX_HTML = 256 * 1024
HANDLE = re.compile(r"[a-zA-Z0-9_][a-zA-Z0-9_.]{0,63}")
VOID = {
    "area",
    "base",
    "br",
    "col",
    "embed",
    "hr",
    "img",
    "input",
    "link",
    "meta",
    "param",
    "source",
    "track",
    "wbr",
}


@dataclass(frozen=True)
class Embed:
    url: str
    text: str | None = None
    images: tuple[str, ...] = ()
    videos: tuple[str, ...] = ()
    unavailable: int = 0
    handle: str | None = None
    avatar: str | None = None
    date_label: str | None = None
    created: str | None = None
    alt: tuple[str, ...] = ()
    author_id: str | None = None
    name: str | None = None
    created_timestamp: int | None = None

    @property
    def permalink(self):
        return self.url.removesuffix("/embed")


class PostText(HTMLParser):
    """Read the first post only, excluding quoted posts, stats and page chrome."""

    def __init__(self):
        super().__init__()
        self.author = ""
        self.body = ""
        self.avatar = None
        self.avatar_depth = 0
        self.date_label = ""
        self.created = None
        self.field = None
        self.field_depth = 0
        self.field_tag = None
        self.seen_author = False
        self.seen_body = False
        self.body_complete = False
        self.stopped = False
        self.stack = []
        self.media_depth = 0
        self.video_depth = 0
        self.video_selected = False
        self.unavailable = 0
        # Keep the first appearance of each CDN URL in document order.
        self.images = {}
        self.videos = {}

    def _finish_field(self):
        if self.field == "body":
            self.body_complete = True
        self.field = None
        self.field_tag = None
        self.field_depth = 0

    def _is_icon(self, classes):
        for token in classes:
            word = token.lower()
            if any(
                part in word
                for part in (
                    "icon",
                    "badge",
                    "avatar",
                    "emoji",
                    "profile",
                    "logo",
                    "poster",
                )
            ):
                return True
        return False

    def _select_video(self, attributes):
        # The sources of a single <video> are alternate encodings of one clip.
        mime = (attributes.get("type") or "").split(";")[0].strip().lower()
        if self.video_selected or mime not in ("", "video/mp4"):
            return
        if url := media_url(attributes.get("src")):
            self.video_selected = True
            self.videos[url] = None

    def _end_video(self):
        if not self.video_selected:
            self.unavailable += 1
        self.video_depth -= 1

    def _start(self, tag, attrs, self_closing=False):
        if self.stopped:
            return
        attributes = dict(attrs)
        classes = (attributes.get("class") or "").split()
        if any("quot" in token.lower() for token in classes):
            self.stopped = True
            return
        if not self.seen_author and not self.seen_body and not self.media_depth:
            if "AvatarContainer" in classes and not self_closing and tag not in VOID:
                self.avatar_depth = len(self.stack) + 1
            if tag == "img" and (self.avatar_depth or "AvatarImage" in classes):
                self.avatar = self.avatar or media_url(attributes.get("src"))
        if self.field is None:
            if self.seen_author and (tag == "time" or "Timestamp" in classes):
                self.created = attributes.get("datetime")
                self.field = "date"
                self.field_depth = len(self.stack)
                self.field_tag = tag
            elif "AuthorIdentity" in classes:
                if self.seen_author:
                    self.stopped = True
                    return
                self.seen_author = True
                self.field = "author"
                self.field_depth = len(self.stack)
                self.field_tag = tag
            elif "BodyTextContainer" in classes:
                if self.seen_body:
                    self.stopped = True
                    return
                self.seen_body = True
                self.field = "body"
                self.field_depth = len(self.stack)
                self.field_tag = tag
        media_started = False
        if self.field is None and any(
            "mediacontainer" in token.lower() for token in classes
        ):
            media_started = True
            self.media_depth += 1
        video_started = False
        if tag == "video" and self.media_depth > 0:
            video_started = True
            self.video_depth += 1
            self.video_selected = False
            self._select_video(attributes)
        elif tag == "source" and self.video_depth:
            self._select_video(attributes)
        if tag == "br" and self.field == "body":
            self.body += "\n"
        if (
            tag == "img"
            and self.media_depth
            and not self.video_depth
            and not self._is_icon(classes)
        ):
            src = attributes.get("src")
            if not (isinstance(src, str) and ".svg" in src.lower()):
                url = media_url(src)
                if not url:
                    self.unavailable += 1
                else:
                    self.images.setdefault(
                        url, (attributes.get("alt") or "").strip()[:1000]
                    )
        if self_closing or tag in VOID:
            if video_started:
                self._end_video()
            if media_started:
                self.media_depth -= 1
            if (
                self.field is not None
                and self.field_tag == tag
                and len(self.stack) <= self.field_depth
            ):
                self._finish_field()
            return
        self.stack.append((tag, media_started, video_started))

    def handle_starttag(self, tag, attrs):
        self._start(tag, attrs)

    def handle_startendtag(self, tag, attrs):
        self._start(tag, attrs, True)

    def handle_endtag(self, tag):
        if self.stopped:
            return
        while self.stack:
            name, media_started, video_started = self.stack.pop()
            if video_started:
                self._end_video()
            if media_started:
                self.media_depth -= 1
            if name == tag:
                break
        if len(self.stack) < self.avatar_depth:
            self.avatar_depth = 0
        if self.field is not None and len(self.stack) <= self.field_depth:
            self._finish_field()

    def handle_data(self, data):
        if self.stopped or self.field is None:
            return
        if self.field == "author":
            self.author += data
        elif self.field == "body":
            self.body += data
        elif self.field == "date":
            self.date_label += data

    def preview(self):
        body = self.body.strip()
        if not body or not self.body_complete:
            return None
        return body if len(body) <= 3000 else body[:2999] + "…"

    def result(self, url):
        handle = self.author.strip().removeprefix("@")
        if not HANDLE.fullmatch(handle):
            handle = None
        return Embed(
            url=url,
            text=self.preview(),
            images=tuple(self.images),
            videos=tuple(self.videos),
            unavailable=self.unavailable,
            handle=handle,
            avatar=self.avatar if handle else None,
            date_label=" ".join(self.date_label.split())[:100],
            created=self.created,
            alt=tuple(self.images.values()),
        )


def is_share(url):
    return SHARE.fullmatch(urlsplit(url).path)


def resolve_share(url, requests):
    # Inspect a single redirect. Only a recognized post can produce an embed.
    try:
        status, location = requests.request(
            HTTPSConnection, HOST, 5, "HEAD", urlsplit(url).path, HEADERS
        )
        if status in (301, 302, 303, 307, 308):
            dest = parse(urljoin(url, location or ""))
            if dest and dest.scheme == "https":
                return embed(dest)
    except (OSError, HTTPException, ValueError):
        return None


def read_post(url, *, requests=None):
    """Return the embed link and original-post media when available."""
    requests = requests or PublicReads()
    if is_share(url):
        url = resolve_share(url, requests)
        if not url:
            return None
    try:
        _, html = requests.request(
            HTTPSConnection, HOST, 5, "GET", urlsplit(url).path, HEADERS, MAX_HTML
        )
        if html:
            post = PostText()
            post.feed(html.decode("utf-8"))
            post.close()
            return post.result(url)
    except (OSError, HTTPException, ValueError):
        pass
    return Embed(url)


def read(url):
    """Return the public embed link even when a text preview is unavailable."""
    embed_post = read_post(url)
    if not embed_post:
        return None, None
    text = embed_post.text
    if text and embed_post.handle:
        text = f"@{embed_post.handle}\n{text}"[:3000]
    return embed_post.url, text
