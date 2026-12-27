"""Bounded public Threads conversations from FxEmbed's Atmosphere API."""

import re
import time
from dataclasses import dataclass, replace
from http.client import HTTPSConnection
from itertools import pairwise
from threading import Lock

from .listeners.threads import HOST
from .preview_http import PublicReads, ReadFailure, check_status
from .threads_media import media_url
from .threads_preview import HANDLE, Embed

HEADERS = {
    "User-Agent": "Slaccbot-Bleau/1.0 (+https://github.com/robot-assisted-projects/slaccbot-bleau)",
    "Accept": "application/json",
}
MAX_BYTES = 1024 * 1024
REPLY_COUNT = 5
CACHE_SECONDS = 30
CACHE_SIZE = 16
CODE = re.compile(r"[a-zA-Z0-9_-]{1,64}")
TARGET = re.compile(rf"https://{re.escape(HOST)}/t/({CODE.pattern})/embed")


@dataclass(frozen=True)
class Conversation:
    posts: tuple[Embed, ...]
    anchor: int = 0
    earlier: bool = False
    note: str = ""
    issue: str = ""


def _items(value):
    return value if isinstance(value, list) else []


def _post(row, kind="status", *, quoted=False):
    if (
        not isinstance(row, dict)
        or row.get("type") != kind
        or row.get("provider") != "threads"
    ):
        return None
    code, author, body = row.get("id"), row.get("author"), row.get("text")
    if (
        not isinstance(code, str)
        or not CODE.fullmatch(code)
        or not isinstance(body, str)
        or not isinstance(author, dict)
        or author.get("protected")
        or author.get("is_private")
    ):
        return None
    handle, uid = author.get("screen_name"), author.get("id")
    if (
        not isinstance(handle, str)
        or not HANDLE.fullmatch(handle)
        or not isinstance(uid, str)
        or not re.fullmatch(r"[1-9][0-9]{0,29}", uid)
    ):
        return None
    media = row.get("media")
    if not isinstance(media, dict):
        media = {}
    images, videos = {}, {}
    missing = 0
    for key, dest in (("photos", images), ("videos", videos)):
        for item in _items(media.get(key))[:20]:
            url = media_url(item.get("url")) if isinstance(item, dict) else None
            if not url:
                missing += 1
                continue
            alt = item.get("altText") or item.get("alt_text")
            dest.setdefault(url, alt.strip()[:1000] if isinstance(alt, str) else "")
    source = row.get("quote") if not quoted else None
    quote = None
    if isinstance(source, dict) and source.get("id") != code:
        quote = _post(source, quoted=True)
    if not (body.strip() or images or videos or quote):
        return None
    name = author.get("name")
    timestamp = row.get("created_timestamp")
    return Embed(
        url=f"https://{HOST}/t/{code}/embed",
        text=body.strip()[:12000],
        images=tuple(images),
        videos=tuple(videos),
        unavailable=missing,
        handle=handle,
        avatar=media_url(author.get("avatar_url")),
        alt=tuple(images.values()),
        author_id=uid,
        name=name[:100] if isinstance(name, str) and name != handle else None,
        created_timestamp=timestamp if type(timestamp) is int else None,
        quote=quote,
        quote_unavailable=bool(source and not quote),
    )


def _linked(child, parent):
    # The ordered thread prefix can omit reply metadata. On status rows
    # replying_to.status can also be the parent's *author* ID. Direct reply
    # rows carry an explicit parent shortcode, which must always match.
    code = parent["id"]
    if child.get("parent_id", code) != code:
        return False
    target = child.get("replying_to")
    if target is None:
        return True
    if not isinstance(target, dict):
        return False
    author = parent["author"]
    if target.get("screen_name") and target["screen_name"] != author["screen_name"]:
        return False
    return not target.get("status") or target["status"] in (
        code,
        author["id"],
        parent.get("media_pk"),
    )


def _ancestors(doc, seen):
    """Keep the contiguous, public suffix of the containing thread."""
    rows = _items(doc.get("thread"))
    child = doc["status"]
    parents = []
    for row in reversed(rows[-50:]):
        # On a standalone post FxEmbed echoes the status in thread[0].
        if isinstance(row, dict) and row.get("id") == child["id"]:
            continue
        post = _post(row)
        if not post or post.url in seen or not _linked(child, row):
            return parents[::-1], True
        parents.append(post)
        seen.add(post.url)
        child = row
    return parents[::-1], bool(child.get("replying_to") or len(rows) > 50)


def _same_author(left, right):
    return left.author_id == right.author_id and left.handle == right.handle


def _between(doc, original, anchor, child, seen):
    # A reply can represent the last post in a row of self-replies.
    parents, _ = _ancestors(doc, {child.url})
    rows = _items(doc.get("thread"))
    for i, post in enumerate(parents):
        if post.url == anchor.url and _same_author(post, anchor):
            parents = parents[i + 1 :]
            break
    else:
        # FxEmbed sometimes returns just the reply row, without repeating
        # the original. Require an intact chain strictly between both posts.
        if not rows or rows == [doc["status"]]:
            return [] if _linked(doc["status"], original) else None
        if len(rows) != len(parents) or not _linked(rows[0], original):
            return None
        times = [p.created_timestamp for p in (anchor, *parents, child)]
        if not all(times) or any(a >= b for a, b in pairwise(times)):
            return None
    if all(_same_author(p, anchor) and p.url not in seen for p in parents):
        return parents


def _continuation(doc, author_post, seen):
    parent = doc["status"]
    matches = {}
    for row in _items(doc.get("replies"))[:REPLY_COUNT]:
        if not isinstance(row, dict) or row.get("parent_id") != parent["id"]:
            continue
        post = _post(row, "substatus")
        if (
            post
            and post.url not in seen
            and _same_author(post, author_post)
            and _linked(row, parent)
        ):
            matches.setdefault(row["id"], (row, post))
    return list(matches.values())


class Reader:
    """Keep only selected posts in a small, short-lived in-memory cache."""

    def __init__(self):
        self.requests = PublicReads()
        self.lock = Lock()
        self.cache = {}

    def _fetch(self, code):
        doc = self.requests.json(
            HTTPSConnection,
            "api.fxembed.com",
            10,
            f"/2/threads/conversation/{code}?count={REPLY_COUNT}",
            HEADERS,
            MAX_BYTES,
        )
        check_status(doc.get("code"))
        focal = doc.get("status")
        if isinstance(focal, dict):
            if focal.get("id") != code:
                raise ReadFailure("wrong_post")
            author = focal.get("author")
            if isinstance(author, dict) and (
                author.get("protected") or author.get("is_private")
            ):
                raise ReadFailure("access_denied")
            if focal.get("type") == "tombstone":
                raise ReadFailure("unavailable")
            if post := _post(focal):
                return doc, post
        raise ReadFailure("invalid_response")

    def read(self, target, active):
        match = TARGET.fullmatch(target)
        if not match:
            return None
        code = match[1]
        with self.lock:
            now = time.monotonic()
            self.cache = {k: v for k, v in self.cache.items() if v[0] > now}
            if code in self.cache:
                return self.cache[code][1]
        doc, anchor = self._fetch(code)
        if not active():
            return None
        seen = {anchor.url}
        posts, earlier = _ancestors(doc, seen)
        index = len(posts)
        posts.append(anchor)
        issue = note = ""
        # One page of direct replies per lookup. Never walk cursors, quoted
        # posts, or other people's replies. A failed second read keeps page one.
        for lookup in range(2):
            matches = _continuation(doc, anchor, seen)
            if len(matches) > 1:
                note = "The author continued in multiple branches on Threads. Open the post to choose a branch. Retrying won’t select one."
                break
            if not matches:
                break
            row, child = matches[0]
            seen.add(child.url)
            posts.append(child)
            count = row.get("replies")
            if type(count) is not int or count <= 0:
                break
            if lookup or not active():
                note = "More replies may be available on Threads. Retrying won’t extend the two-request limit."
                break
            try:
                extra, focal = self._fetch(row["id"])
                if not _same_author(focal, child):
                    raise ReadFailure("wrong_post")
                middle = _between(extra, doc["status"], anchor, child, seen)
                if middle is None:
                    raise ReadFailure("unlinked")
            except ReadFailure as exc:
                issue = exc.reason
                note = "More replies may be available on Threads."
                break
            if focal.quote and not child.quote:
                # A compact reply can omit a quote supplied by the full status.
                posts[-1] = replace(child, quote=focal.quote, quote_unavailable=False)
            posts[-1:-1] = middle
            seen.update(post.url for post in middle)
            doc = extra
        if not active():
            return None
        result = Conversation(tuple(posts), index, earlier, note, issue)
        with self.lock:
            if len(self.cache) >= CACHE_SIZE:
                del self.cache[next(iter(self.cache))]
            self.cache[code] = time.monotonic() + CACHE_SECONDS, result
        return result
