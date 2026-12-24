"""Read connected public self-replies from FxTwitter's bounded thread endpoint."""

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


def _parent(post):
    reply = post.get("replying_to")
    if isinstance(reply, dict) and isinstance(parent := reply.get("status"), str):
        # Twitter IDs increase over time. Reject cycles and malformed edges.
        if ID.fullmatch(parent) and int(parent) < int(post["id"]):
            return parent


def _chain(posts, post_id):
    """Walk through the shared post, stopping at gaps or ambiguous branches."""
    children = {}
    for key, post in posts.items():
        parent = _parent(post)
        if parent in posts:
            children.setdefault(parent, []).append(key)
    chain = [posts[post_id]]
    while (parent := _parent(chain[-1])) in posts:
        chain.append(posts[parent])
    chain.reverse()
    key = post_id
    while len(children.get(key, [])) == 1:
        key = children[key][0]
        chain.append(posts[key])
    return chain


def read(post_id):
    """Long threads can have different windows at the start, middle and end."""
    posts = {}
    seen = set()
    cursor = post_id
    chain = []
    for _ in range(4):
        seen.add(cursor)
        page = _page(cursor)
        if not page:
            break
        author_id = page[0]["author"]["id"]
        if posts and posts[post_id]["author"]["id"] != author_id:
            break
        for post in page:
            if _valid(post) and post["author"]["id"] == author_id:
                posts.setdefault(post["id"], post)
        chain = _chain(posts, post_id)
        first, last = chain[0], chain[-1]
        # The first page can stop after 30 replies even when more exist.
        if _parent(first) and first["id"] not in seen:
            cursor = first["id"]
        elif len(chain) >= 30 and last["id"] not in seen:
            cursor = last["id"]
        else:
            break
    return chain
