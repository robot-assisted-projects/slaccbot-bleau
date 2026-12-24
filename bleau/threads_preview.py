"""Read a public Threads embed without cookies, credentials or external redirects."""

from contextlib import closing
from html.parser import HTMLParser
from http.client import HTTPException, HTTPSConnection
from urllib.parse import urljoin, urlsplit

from .links import parse
from .listeners.threads import HOST, SHARE, embed

HEADERS = {"User-Agent": "Slaccbot-Bleau/1.0", "Accept": "text/html"}
MAX_HTML = 256 * 1024


class PostText(HTMLParser):
    """Read the first post only, excluding quoted posts, stats and page chrome."""

    def __init__(self):
        super().__init__()
        self.author = ""
        self.body = ""
        self.field = None
        self.done = False
        self.depth = 0

    def handle_starttag(self, tag, attrs):
        if self.done:
            return
        if self.field:
            if tag == self.container:
                self.depth += 1
            elif tag == "br":
                self.handle_data("\n")
            return
        classes = (dict(attrs).get("class") or "").split()
        if "AuthorIdentity" in classes:
            # A media-only post can quote someone else's text.
            if self.author:
                self.done = True
                return
            self.field = "author"
        elif "BodyTextContainer" in classes:
            self.field = "body"
        else:
            return
        self.container = tag
        self.depth = 1

    def handle_endtag(self, tag):
        if self.field and tag == self.container:
            self.depth -= 1
            if not self.depth:
                self.done = self.field == "body"
                self.field = None

    def handle_data(self, data):
        if self.field == "author":
            self.author += data
        elif self.field == "body":
            self.body += data

    def preview(self):
        body = self.body.strip()
        if not body or not self.done:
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


def read(url):
    """Return the public embed link even when a text preview is unavailable."""
    if SHARE.fullmatch(urlsplit(url).path):
        try:
            url = resolve_share(url)
        except (OSError, HTTPException, ValueError):
            return None, None
        if not url:
            return None, None
    try:
        with closing(HTTPSConnection(HOST, timeout=5)) as client:
            client.request("GET", urlsplit(url).path, headers=HEADERS)
            with client.getresponse() as response:
                if response.status != 200:
                    return url, None
                html = response.read(MAX_HTML + 1)
        if len(html) <= MAX_HTML:
            post = PostText()
            post.feed(html.decode("utf-8"))
            post.close()
            return url, post.preview()
    except (OSError, HTTPException, ValueError):
        pass
    return url, None
