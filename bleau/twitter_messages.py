"""Render FxTwitter data as Slack blocks. Only trusted labels go into mrkdwn."""

import re

PHOTO = re.compile(
    r"https://pbs\.twimg\.com/media/[a-zA-Z0-9_-]{1,128}\.(?:jpg|png|jpeg|gif)"
    r"(?:\?name=(?:orig|large|medium|small))?"
)
MAX_MESSAGES = 4


def _section(text, kind="plain_text"):
    return {"type": "section", "text": {"type": kind, "text": text}}


def _blocks(post, number, count):
    prefix = f"{number}/{count}  " if count > 1 else ""
    text = prefix + post["text"].strip()
    media = post.get("media")
    if not isinstance(media, dict):
        media = {}
    photos = media.get("photos")
    images = []
    if isinstance(photos, list):
        for photo in photos[:4]:
            if not isinstance(photo, dict):
                continue
            url, alt = photo.get("url"), photo.get("altText")
            if isinstance(url, str) and PHOTO.fullmatch(url):
                images.append(
                    {
                        "type": "image",
                        # Use the default display size even for large originals.
                        "image_url": url.partition("?")[0],
                        "alt_text": alt[:1000]
                        if isinstance(alt, str) and alt.strip()
                        else f"Photo from post {number}",
                    }
                )
    if text.strip():
        for start in range(0, len(text), 3000):
            if part := text[start : start + 3000].strip():
                yield _section(part)
    yield from images
    if media.get("videos") or (not images and not post["text"].strip()):
        label = "View video on X" if media.get("videos") else "View post on X"
        yield _section(f"<https://x.com/i/status/{post['id']}|{label}>", "mrkdwn")


def messages(posts, post_id, hint):
    """Leave room for the author and deletion hint within Slack's 50 blocks."""
    handle = posts[0]["author"]["screen_name"]
    label = f"{len(posts)} posts" if len(posts) > 1 else "1 post"
    header = f"🧵 *<https://x.com/{handle}|@{handle}>*  ·  {label}  ·  <https://x.com/{handle}/status/{post_id}|View on X>"
    pages = [[]]
    size = 0
    truncated = False
    for i, post in enumerate(posts, 1):
        for block in _blocks(post, i, len(posts)):
            length = len(block.get("text", {}).get("text", ""))
            if len(pages[-1]) >= 48 or size + length > 12000:
                if len(pages) == MAX_MESSAGES:
                    truncated = True
                    break
                pages.append([])
                size = 0
            pages[-1].append(block)
            size += length
        if truncated:
            break
    for index, page in enumerate(pages, 1):
        title = header
        if len(pages) > 1:
            title += f"  ·  Part {index}/{len(pages)}"
        footer = hint
        if truncated and index == len(pages):
            footer = "This thread is too long to show in full here.\n" + hint
        yield (
            f"{title}\n{footer}",
            [
                _section(title, "mrkdwn"),
                *page,
                {
                    "type": "context",
                    "elements": [{"type": "plain_text", "text": footer}],
                },
            ],
        )
