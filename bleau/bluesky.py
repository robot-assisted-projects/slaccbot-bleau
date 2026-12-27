"""Read a bounded public Bluesky thread and its connected author threads."""

import re
from dataclasses import dataclass
from http.client import HTTPSConnection
from urllib.parse import unquote, urlencode, urlsplit

from .links import BSKY_DID, BSKY_HANDLE, BSKY_KEY, bluesky_post
from .preview_http import PublicReads, ReadFailure

HEADERS = {"User-Agent": "Slaccbot-Bleau/1.0", "Accept": "application/json"}
MAX_BYTES = 4 * 1024 * 1024
DEPTH = 80
CONTEXT_DEPTH = 12
AVATAR = re.compile(
    r"https://cdn\.bsky\.app/img/avatar(?:_thumbnail)?/plain/"
    r"([a-zA-Z0-9%:.-]{1,512})/[a-zA-Z0-9]{1,128}(?:@(?:jpe?g|png|webp))?"
)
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
    name: str | None = None
    avatar: str | None = None
    created: str | None = None
    quote: "Post | None" = None
    quote_unavailable: bool = False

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
    issue: str = ""


def _obj(value):
    return value if isinstance(value, dict) else {}


def _list(value):
    return value if isinstance(value, list) else []


def _hidden(view):
    labels = view.get("labels")
    if isinstance(labels, dict):
        labels = labels.get("values")
    return any(
        _obj(label).get("val") in ("!no-unauthenticated", "!hide", "!takedown")
        and not label.get("neg")
        for label in _list(labels)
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


def _media(embed, did):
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
    return _view(view, _obj(view.get("record")), _obj(view.get("embed")))


def _quote(embed, parent_uri):
    """Read one embedded feed post, excluding cards, lists and hidden records."""
    if embed.get("$type") == "app.bsky.embed.recordWithMedia#view":
        embed = _obj(embed.get("record"))
    elif embed.get("$type") != "app.bsky.embed.record#view":
        return None, False
    view = _obj(embed.get("record"))
    kind = view.get("$type")
    if kind != "app.bsky.embed.record#viewRecord":
        return None, kind in (
            "app.bsky.embed.record#viewBlocked",
            "app.bsky.embed.record#viewNotFound",
            "app.bsky.embed.record#viewDetached",
        )
    record = _obj(view.get("value"))
    if (
        view.get("uri") == parent_uri
        or record.get("$type", "app.bsky.feed.post") != "app.bsky.feed.post"
    ):
        return None, False
    # The public AppView supplies the quote's hydrated media in embeds, not
    # in value.embed (which contains raw blob references).
    embeds = _list(view.get("embeds"))
    media = _obj(embeds[0]) if embeds else {}
    post = _view(view, record, media, quoted=True)
    return post, post is None


def _view(view, record, embed, *, quoted=False):
    author = _obj(view.get("author"))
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
        or _hidden(record)
    ):
        return None
    prefix = f"at://{did}/app.bsky.feed.post/"
    key = uri.removeprefix(prefix)
    if not uri.startswith(prefix) or not BSKY_KEY.fullmatch(key):
        return None
    parent = _obj(_obj(record.get("reply")).get("parent")).get("uri")
    avatar = author.get("avatar")
    if not (
        isinstance(avatar, str)
        and (match := AVATAR.fullmatch(avatar))
        and unquote(match[1]) == did
    ):
        avatar = None
    quote, unavailable = (None, False) if quoted else _quote(embed, uri)
    return Post(
        did,
        handle,
        key,
        parent if isinstance(parent, str) else None,
        text.strip(),
        *_media(embed, did),
        author.get("displayName"),
        avatar,
        record.get("createdAt"),
        quote,
        unavailable,
    )


def _fetch(requests, uri, depth, height, limit):
    query = urlencode({"uri": uri, "depth": depth, "parentHeight": height})
    doc = requests.json(
        HTTPSConnection,
        "public.api.bsky.app",
        8,
        f"/xrpc/app.bsky.feed.getPostThread?{query}",
        HEADERS,
        limit,
    )
    node = _obj(doc.get("thread"))
    if node.get("$type") == "app.bsky.feed.defs#notFoundPost":
        raise ReadFailure("not_found")
    view = _obj(node.get("post"))
    if (
        node.get("$type") == "app.bsky.feed.defs#blockedPost"
        or _hidden(view)
        or _hidden(_obj(view.get("author")))
    ):
        raise ReadFailure("access_denied")
    return node


def _append_self_replies(posts, cursor, seen, depth):
    """Append only unambiguous self-replies, never a side conversation."""
    for _ in range(depth):
        children = {}
        for reply in _list(cursor.get("replies")):
            child = _post(reply)
            if (
                child
                and child.did == posts[-1].did
                and child.uri not in seen
                and child.parent == posts[-1].uri
            ):
                children[child.uri] = child, reply
        if len(children) != 1:
            return len(children) > 1
        child, cursor = next(iter(children.values()))
        posts.append(child)
        seen.add(child.uri)
    return False


def _chain(node, actor, key, requests, active):
    anchor = _post(node)
    if not anchor:
        raise ReadFailure("invalid_response")
    if anchor.key != key or actor not in (anchor.did, anchor.handle):
        raise ReadFailure("wrong_post")
    path = [(anchor, node)]
    seen = {anchor.uri}
    cursor = node
    for _ in range(DEPTH):
        cursor = cursor.get("parent")
        parent = _post(cursor)
        if not parent or parent.uri in seen or parent.uri != path[-1][0].parent:
            break
        seen.add(parent.uri)
        path.append((parent, cursor))

    # Ancestors normally omit their other replies. At most once, check the
    # nearest change of author where another reply is known to exist.
    issue = ""
    for i in range(1, len(path)):
        post, cursor = path[i]
        count = cursor["post"].get("replyCount")
        if (
            post.did == path[i - 1][0].did
            or cursor.get("replies")
            or type(count) is not int
            or count <= 1
        ):
            continue
        if active and not active():
            break
        try:
            extra = _fetch(requests, post.uri, CONTEXT_DEPTH, 0, MAX_BYTES // 4)
        except ReadFailure as exc:
            issue = exc.reason
            break  # Keep the original path even if extra context is unavailable.
        if (
            (same := _post(extra))
            and same.uri == post.uri
            and same.parent == post.parent
            and (extra["post"].get("cid") == cursor["post"].get("cid"))
        ):
            path[i] = post, extra
        else:
            issue = "wrong_post" if same else "invalid_response"
        break

    posts = []
    branched = False
    for i in reversed(range(len(path))):
        post, cursor = path[i]
        posts.append(post)
        if i == 0:
            index = len(posts) - 1
            branched |= _append_self_replies(posts, cursor, seen, DEPTH)
        elif post.did != path[i - 1][0].did:
            branched |= _append_self_replies(posts, cursor, seen, CONTEXT_DEPTH)
    return Thread(posts, index, branched, issue)


def read(target, *, requests=None, active=None):
    """Use only the cached, public AppView. Never follow redirects or record links."""
    parts = bluesky_post(urlsplit(target))
    if not parts:
        return None
    actor, key = parts
    requests = requests or PublicReads()
    uri = f"at://{actor}/app.bsky.feed.post/{key}"
    node = _fetch(requests, uri, DEPTH, DEPTH, MAX_BYTES)
    return _chain(node, actor, key, requests, active)
