"""Read a public reply chain and its authors' threads from FxTwitter."""

import json
import re
from contextlib import closing
from http.client import HTTPException, HTTPSConnection

HEADERS = {"User-Agent": "Slaccbot-Bleau/1.0", "Accept": "application/json"}
MAX_BYTES = 2 * 1024 * 1024
ID = re.compile(r"[1-9][0-9]{0,19}")
HANDLE = re.compile(r"[a-zA-Z0-9_]{1,15}")


def _valid(post):
    if not isinstance(post, dict) or not isinstance(post.get("author"), dict):
        return False
    author = post["author"]
    return (
        post.get("type") == "status"
        and isinstance(post.get("id"), str)
        and ID.fullmatch(post["id"])
        and isinstance(author.get("id"), str)
        and ID.fullmatch(author["id"])
        and isinstance(author.get("screen_name"), str)
        and HANDLE.fullmatch(author["screen_name"])
        and not author.get("protected")
        and isinstance(post.get("text"), str)
    )


def _page(post_id):
    if not ID.fullmatch(post_id):
        return None
    try:
        with closing(HTTPSConnection("api.fxtwitter.com", timeout=6)) as client:
            client.request("GET", f"/2/thread/{post_id}", headers=HEADERS)
            with client.getresponse() as response:
                if response.status != 200:
                    return None
                data = response.read(MAX_BYTES + 1)
        if len(data) > MAX_BYTES:
            return None
        doc = json.loads(data)
    except (HTTPException, OSError, ValueError, RecursionError):
        return None
    if not isinstance(doc, dict) or doc.get("code") != 200:
        return None
    anchor = doc.get("status")
    if not _valid(anchor) or anchor["id"] != post_id:
        return None
    posts = doc.get("thread")
    return [anchor, *(posts if isinstance(posts, list) else [])]


def parent_id(post):
    reply = post.get("replying_to")
    if isinstance(reply, dict) and isinstance(parent := reply.get("status"), str):
        # Twitter IDs increase over time. Reject cycles and malformed edges.
        if ID.fullmatch(parent) and int(parent) < int(post["id"]):
            return parent


def _threads(posts, post_id):
    """Follow exact parents across authors. Only follow self-replies forward."""
    children = {}
    for key, post in posts.items():
        parent = parent_id(post)
        if parent in posts and posts[parent]["author"]["id"] == post["author"]["id"]:
            children.setdefault(parent, []).append(key)
    path = [posts[post_id]]
    while (parent := parent_id(path[-1])) in posts:
        path.append(posts[parent])

    # A reply can refer to the middle of another author's thread. Finish
    # that thread before showing the reply, without including sibling replies.
    threads = []
    for post in reversed(path):
        if not threads or threads[-1][-1]["author"]["id"] != post["author"]["id"]:
            threads.append([])
        threads[-1].append(post)
    for thread in threads:
        while len(next_ids := children.get(thread[-1]["id"], [])) == 1:
            thread.append(posts[next_ids[0]])
    return threads


def _cursors(threads, include_context):
    first = threads[0][0]
    if parent := parent_id(first):
        # Long pages can cut off earlier self-replies. A short page may
        # omit the parent entirely, in which case look it up by ID.
        if len(threads[0]) >= 30 or not include_context:
            yield first["id"]
        if include_context:
            yield parent
    for thread in reversed(threads):
        if len(thread) >= 30:
            yield thread[-1]["id"]
        if thread is not threads[0]:
            # FxTwitter may only show the path to the shared post. Ask for
            # the other author's thread at the point where the two meet.
            yield parent_id(thread[0])


def read(post_id, *, include_context=True):
    """Bound the entire conversation to four requests, including gap filling."""
    posts = {}
    seen = set()
    cursor = post_id
    threads = []
    for _ in range(4):
        seen.add(cursor)
        page = _page(cursor)
        if page and (
            cursor not in posts
            or page[0]["author"]["id"] == posts[cursor]["author"]["id"]
        ):
            author_id = posts.get(post_id, page[0])["author"]["id"]
            for post in page:
                if _valid(post) and (
                    include_context or post["author"]["id"] == author_id
                ):
                    posts.setdefault(post["id"], post)
            threads = _threads(posts, post_id)
        if not threads:
            break
        cursor = next(
            (key for key in _cursors(threads, include_context) if key not in seen), None
        )
        if not cursor:
            break
    return [post for thread in threads for post in thread]
