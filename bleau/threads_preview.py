"""Read a public Threads embed without cookies, credentials or external redirects."""

from contextlib import closing
from dataclasses import dataclass
from html.parser import HTMLParser
from http.client import HTTPException, HTTPSConnection
from urllib.parse import urljoin, urlsplit

from .links import parse
from .listeners.threads import HOST, SHARE, embed
from .threads_media import MAX_IMAGES, MAX_VIDEOS, media_url

HEADERS = {"User-Agent": "Slaccbot-Bleau/1.0", "Accept": "text/html"}
MAX_HTML = 256 * 1024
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


class PostText(HTMLParser):
    """Read the first post only, excluding quoted posts, stats and page chrome."""

    def __init__(self):
        super().__init__()
        self.author = ""
        self.body = ""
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
        self.images = []
        self.videos = []
        self._seen_images = set()
        self._seen_videos = set()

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

    def _add_media(self, collection, seen, raw, limit):
        if len(collection) >= limit:
            return
        url = media_url(raw)
        if not url or url in seen:
            return
        seen.add(url)
        collection.append(url)

    def _start(self, tag, attrs, self_closing=False):
        if self.stopped:
            return
        attributes = dict(attrs)
        classes = (attributes.get("class") or "").split()
        if self.seen_author and any("quot" in token.lower() for token in classes):
            self.stopped = True
            return
        if self.field is None:
            if "AuthorIdentity" in classes:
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
        if tag == "br" and self.field == "body":
            self.body += "\n"
        if tag == "img" and self.media_depth > 0 and not self._is_icon(classes):
            src = attributes.get("src")
            if not (isinstance(src, str) and ".svg" in src.lower()):
                self._add_media(self.images, self._seen_images, src, MAX_IMAGES)
        if tag == "video" and self.media_depth > 0:
            self._add_media(
                self.videos, self._seen_videos, attributes.get("src"), MAX_VIDEOS
            )
        if tag == "source" and self.video_depth > 0 and self.media_depth > 0:
            self._add_media(
                self.videos, self._seen_videos, attributes.get("src"), MAX_VIDEOS
            )
        if self_closing:
            if video_started:
                self.video_depth -= 1
            if media_started:
                self.media_depth -= 1
            if (
                self.field is not None
                and self.field_tag == tag
                and len(self.stack) <= self.field_depth
            ):
                self._finish_field()
            return
        if tag not in VOID:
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
                self.video_depth -= 1
            if media_started:
                self.media_depth -= 1
            if name == tag:
                break
        if self.field is not None and len(self.stack) <= self.field_depth:
            self._finish_field()

    def handle_data(self, data):
        if self.stopped or self.field is None:
            return
        if self.field == "author":
            self.author += data
        elif self.field == "body":
            self.body += data

    def preview(self):
        body = self.body.strip()
        if not body or not self.body_complete:
            return None
        author = self.author.strip()
        text = f"@{author}\n{body}" if author else body
        return text if len(text) <= 3000 else text[:2999] + "…"


def resolve_share(url):
    # Inspect a single redirect. Only a recognized post can produce an embed.
    with closing(HTTPSConnection(HOST, timeout=5)) as client:
        client.request("HEAD", urlsplit(url).path, headers=HEADERS)
        with client.getresponse() as response:
            if response.status not in (301, 302, 303, 307, 308):
                return None
            dest = parse(urljoin(url, response.getheader("Location") or ""))
            if dest and dest.scheme == "https":
                return embed(dest)


def read_post(url):
    """Return the embed link and original-post media when available."""
    if SHARE.fullmatch(urlsplit(url).path):
        try:
            url = resolve_share(url)
        except (OSError, HTTPException, ValueError):
            return None
        if not url:
            return None
    try:
        with closing(HTTPSConnection(HOST, timeout=5)) as client:
            client.request("GET", urlsplit(url).path, headers=HEADERS)
            with client.getresponse() as response:
                if response.status != 200:
                    return Embed(url)
                html = response.read(MAX_HTML + 1)
        if len(html) <= MAX_HTML:
            post = PostText()
            post.feed(html.decode("utf-8"))
            post.close()
            return Embed(
                url,
                post.preview(),
                tuple(post.images),
                tuple(post.videos),
            )
    except (OSError, HTTPException, ValueError):
        pass
    return Embed(url)


def read(url):
    """Return the public embed link even when a text preview is unavailable."""
    embed_post = read_post(url)
    if not embed_post:
        return None, None
    return embed_post.url, embed_post.text
