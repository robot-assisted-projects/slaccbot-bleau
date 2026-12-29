"""Bounded public Threads conversations from FxEmbed's Atmosphere API."""

import re
import time
from dataclasses import dataclass, replace
from http.client import HTTPSConnection
from itertools import pairwise
from threading import Lock

from .listeners.threads import HOST
from .preview_http import PublicReads, RateLimited, ReadFailure, check_status
from .threads_media import media_url
from .threads_preview import HANDLE, Embed

HEADERS = {
    "User-Agent": "Slaccbot-Bleau/1.0 (+https://github.com/robot-assisted-projects/slaccbot-bleau)",
    "Accept": "application/json",
}
MAX_BYTES = 1024 * 1024
REPLY_COUNT = 5
CONTEXT_COUNT = 10
MAX_LOOKUPS = 4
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
    gap: int | None = None  # Index of the first post after an unverified gap.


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
            return parents[::-1], None
        parents.append(post)
        seen.add(post.url)
        child = row
    return parents[::-1], child if len(rows) <= 50 else None


def _same_author(left, right):
    return left.author_id == right.author_id and left.handle == right.handle


def _direct(row, original):
    """An author ID alone cannot prove which post was the parent."""
    target = row.get("replying_to")
    if target is not None and (
        not isinstance(target, dict)
        or target.get("screen_name")
        not in (None, "", original["author"]["screen_name"])
    ):
        raise ReadFailure("unlinked")
    if not _linked(row, original):
        return False
    status = (target or {}).get("status")
    return row.get("parent_id") == original["id"] or (
        bool(status)
        and status != original["author"]["id"]
        and status in (original["id"], original.get("media_pk"))
    )


def _fill_gap(original, doc, posts, seen, follow):
    """A compact reply may jump straight to the last post of a long sequence.

    Work back through the focal post's ancestors. Each window is inserted
    before the last, so a failed lookup preserves the public suffix we found.
    """
    start, end = posts[-2:]
    insert = len(posts) - 1
    while True:
        parents, first = _ancestors(doc, {end.url})
        for i, post in enumerate(parents):
            if post.url == start.url:
                if not _same_author(post, start):
                    raise ReadFailure("wrong_post")
                parents = parents[i + 1 :]
                connected = True
                break
        else:
            if first is None:
                raise ReadFailure("unlinked")
            connected = _direct(first, original)
            if not parents and not connected:
                raise ReadFailure("unlinked")
            # When the anchor is outside this window, only keep a strictly
            # ordered run of the same author's posts between the known ends.
            times = [p.created_timestamp for p in (start, *parents, end)]
            if parents and (not all(times) or any(a >= b for a, b in pairwise(times))):
                raise ReadFailure("unlinked")
        if any(not _same_author(p, start) or p.url in seen for p in parents):
            raise ReadFailure("unlinked")
        posts[insert:insert] = parents
        seen.update(p.url for p in parents)
        if connected:
            return
        end = parents[0]
        doc, _ = follow(first["id"], end)


def _prefix(doc, anchor, seen, follow):
    """A link to the middle or end can itself have a truncated parent window."""
    parents, first = _ancestors(doc, seen)
    while first and (first.get("replying_to") or first.get("parent_id")):
        if not parents or not _same_author(parents[0], anchor):
            return parents, True, ""
        try:
            extra, _ = follow(first["id"], parents[0])
        except ReadFailure as exc:
            return parents, True, exc.reason
        older, first = _ancestors(extra, seen)
        if not older:
            return parents, True, "unlinked"
        parents[:0] = older
    return parents, first is None, ""


def _continuation(doc, author_post, seen):
    parent = doc["status"]
    matches = {}
    for row in _items(doc.get("replies"))[:CONTEXT_COUNT]:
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


class _Lookups:
    """One budget for the shared post, continuations, parents and a transient retry."""

    def __init__(self, reader, active):
        self.reader = reader
        self.active = active
        self.requested = set()
        self.remaining = MAX_LOOKUPS
        self.retried = False

    def __call__(self, code, expected=None):
        if code in self.requested:
            raise ReadFailure("unlinked")
        self.requested.add(code)
        count = CONTEXT_COUNT if expected else REPLY_COUNT
        while self.remaining:
            if not self.active():
                raise ReadFailure("source_deleted")
            self.remaining -= 1
            try:
                doc, post = self.reader._fetch(code, count=count)
            except ReadFailure as exc:
                if (
                    exc.reason != "service_unavailable"
                    or isinstance(exc, RateLimited)
                    or self.retried
                    or not self.remaining
                    or not self.active()
                ):
                    raise
                self.retried = True
                time.sleep(1)
                continue
            if expected and not _same_author(post, expected):
                raise ReadFailure("wrong_post")
            return doc, post
        raise ReadFailure("lookup_limit")


class Reader:
    """Keep only selected posts in a small, short-lived in-memory cache."""

    def __init__(self):
        self.requests = PublicReads()
        self.lock = Lock()
        self.cache = {}

    def _fetch(self, code, *, count):
        doc = self.requests.json(
            HTTPSConnection,
            "api.fxembed.com",
            10,
            f"/2/threads/conversation/{code}?count={count}",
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
        follow = _Lookups(self, active)
        doc, anchor = follow(code)
        if not active():
            return None
        seen = {anchor.url}
        posts, earlier, issue = _prefix(doc, anchor, seen, follow)
        index = len(posts)
        posts.append(anchor)
        note = ""
        gap = None
        while active():
            matches = _continuation(doc, anchor, seen)
            if len(matches) > 1:
                note = "The author continued in multiple branches on Threads. Open the post to choose a branch. Retrying won’t select one."
                break
            if not matches:
                break
            row, child = matches[0]
            seen.add(child.url)
            posts.append(child)
            # Even a reply with no children can hide earlier self-replies.
            boundary = len(posts) - 1
            if issue:
                # An earlier lookup failed. Keep the reply already in hand.
                gap = boundary
                break
            try:
                extra, focal = follow(row["id"], child)
                if focal.quote and not child.quote:
                    posts[-1] = replace(
                        child, quote=focal.quote, quote_unavailable=False
                    )
                _fill_gap(doc["status"], extra, posts, seen, follow)
            except ReadFailure as exc:
                gap = boundary
                issue = exc.reason
                note = "More replies may be available on Threads."
                break
            doc = extra
        if not active():
            return None
        result = Conversation(tuple(posts), index, earlier, note, issue, gap)
        with self.lock:
            if len(self.cache) >= CACHE_SIZE:
                del self.cache[next(iter(self.cache))]
            self.cache[code] = time.monotonic() + CACHE_SECONDS, result
        return result
