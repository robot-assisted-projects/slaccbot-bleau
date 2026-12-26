"""Read a bounded public Bluesky thread and keep the author's connected posts."""

import json
import re
from contextlib import closing
from dataclasses import dataclass
from http.client import HTTPException, HTTPSConnection
from urllib.parse import unquote, urlencode, urlsplit

from .links import BSKY_DID, BSKY_HANDLE, BSKY_KEY, bluesky_post

HEADERS = {"User-Agent": "Slaccbot-Bleau/1.0", "Accept": "application/json"}
MAX_BYTES = 4 * 1024 * 1024
DEPTH = 80
PHOTO = re.compile(
    r"https://cdn\.bsky\.app/img/feed_(?:fullsize|thumbnail)/plain/"
    r"([a-zA-Z0-9%:.-]{1,512})/[a-zA-Z0-9]{1,128}(?:@(?:jpe?g|png|webp))?"
)


@dataclass(frozen=True)
class Post:
    did: str
    handle: str
    key: str
    parent: str | None
    text: str
    images: tuple[tuple[str, str], ...]
    video: str | None
    unavailable: int

    @property
    def uri(self):
        return f"at://{self.did}/app.bsky.feed.post/{self.key}"

    @property
    def url(self):
        return f"https://bsky.app/profile/{self.did}/post/{self.key}"


@dataclass(frozen=True)
class Thread:
    posts: list[Post]
    anchor: int
    branched: bool


def _obj(value):
    return value if isinstance(value, dict) else {}


def _list(value):
    return value if isinstance(value, list) else []


def _hidden(view):
    return any(
        _obj(label).get("val") in ("!no-unauthenticated", "!hide", "!takedown")
        and not label.get("neg")
        for label in _list(view.get("labels"))
    )


def _photo(image, did):
    for field in ("fullsize", "thumb"):
        url = image.get(field)
        if not isinstance(url, str) or not (match := PHOTO.fullmatch(url)):
            continue
        if unquote(match[1]) == did:
            # The default CDN response can be WebP. Slack image blocks accept JPEG.
            base, _, fmt = url.partition("@")
            return url if fmt in ("jpeg", "jpg", "png") else base + "@jpeg"


def _media(view, did):
    # A quote can carry its own attachments. Only inspect the outer post's media.
    embed = _obj(view.get("embed"))
    if embed.get("$type") == "app.bsky.embed.recordWithMedia#view":
        embed = _obj(embed.get("media"))
    images = {}
    video = None
    unavailable = 0
    if embed.get("$type") == "app.bsky.embed.images#view":
        photos = _list(embed.get("images"))
        for photo in photos[:4]:
            image = _obj(photo)
            if url := _photo(image, did):
                alt = image.get("alt")
                images[url] = alt.strip()[:1000] if isinstance(alt, str) else ""
            else:
                unavailable += 1
        if not photos:
            unavailable += 1
    elif embed.get("$type") == "app.bsky.embed.video#view":
        # The CID is for deduplication only. Never send a playlist URL to the worker.
        cid = embed.get("cid")
        if isinstance(cid, str) and re.fullmatch(r"[a-zA-Z0-9]{1,128}", cid):
            video = cid
        else:
            unavailable += 1
    return tuple(images.items()), video, unavailable


def _post(node):
    if _obj(node).get("$type") != "app.bsky.feed.defs#threadViewPost":
        return None
    view = _obj(node.get("post"))
    author = _obj(view.get("author"))
    record = _obj(view.get("record"))
    did, handle = author.get("did"), author.get("handle")
    uri, text = view.get("uri"), record.get("text")
    if (
        not isinstance(did, str)
        or len(did) > 261
        or not BSKY_DID.fullmatch(did)
        or not isinstance(handle, str)
        or len(handle) > 253
        or not BSKY_HANDLE.fullmatch(handle)
        or not isinstance(uri, str)
        or not isinstance(text, str)
        or _hidden(view)
        or _hidden(author)
    ):
        return None
    prefix = f"at://{did}/app.bsky.feed.post/"
    key = uri.removeprefix(prefix)
    if not uri.startswith(prefix) or not BSKY_KEY.fullmatch(key):
        return None
    parent = _obj(_obj(record.get("reply")).get("parent")).get("uri")
    return Post(did, handle, key, parent, text.strip(), *_media(view, did))


def _chain(node, actor, key):
    anchor = _post(node)
    if not anchor or anchor.key != key or actor not in (anchor.did, anchor.handle):
        return None
    posts = [anchor]
    seen = {anchor.key}
    cursor = node
    while len(posts) <= DEPTH and (parent := _post(cursor.get("parent"))):
        if (
            parent.did != anchor.did
            or parent.key in seen
            or parent.uri != posts[-1].parent
        ):
            break
        posts.append(parent)
        seen.add(parent.key)
        cursor = cursor["parent"]
    posts.reverse()
    index = len(posts) - 1
    cursor = node
    for _ in range(DEPTH):
        children = {}
        for reply in _list(cursor.get("replies")):
            child = _post(reply)
            if (
                child
                and child.did == anchor.did
                and child.key not in seen
                and child.parent == posts[-1].uri
            ):
                children[child.key] = child, reply
        if len(children) != 1:
            return Thread(posts, index, len(children) > 1)
        child, cursor = next(iter(children.values()))
        posts.append(child)
        seen.add(child.key)
    return Thread(posts, index, False)


def read(target):
    """One unauthenticated AppView request. No redirects or Slack URL parameters."""
    parts = bluesky_post(urlsplit(target))
    if not parts:
        return None
    actor, key = parts
    query = urlencode(
        {
            "uri": f"at://{actor}/app.bsky.feed.post/{key}",
            "depth": DEPTH,
            "parentHeight": DEPTH,
        }
    )
    try:
        with closing(HTTPSConnection("public.api.bsky.app", timeout=8)) as client:
            client.request(
                "GET", f"/xrpc/app.bsky.feed.getPostThread?{query}", headers=HEADERS
            )
            with client.getresponse() as response:
                if response.status != 200:
                    return None
                data = response.read(MAX_BYTES + 1)
        if len(data) <= MAX_BYTES:
            return _chain(_obj(json.loads(data)).get("thread"), actor, key)
    except (OSError, HTTPException, ValueError, RecursionError):
        return None
