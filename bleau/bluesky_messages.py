"""Group whole Bluesky posts with their photos inside Slack's message limits."""

from dataclasses import dataclass

from .bluesky import Thread

MAX_PAGES = 4


@dataclass(frozen=True)
class Page:
    text: str
    blocks: list[dict]
    videos: list[tuple[str, str]]
    unavailable: int


def _section(text, kind="plain_text"):
    return {"type": "section", "text": {"type": kind, "text": text}}


def photo_links(blocks):
    """Keep the validated CDN links in place if Slack rejects an image block."""
    return [
        _section(f"<{block['image_url']}|Open photo>", "mrkdwn")
        if block["type"] == "image"
        else block
        for block in blocks
    ]


def _blocks(post, number, count):
    prefix = f"{number}/{count}  " if count > 1 else ""
    body = prefix + post.text[:3000]
    for start in range(0, len(body), 3000):
        if part := body[start : start + 3000].strip():
            yield _section(part)
    for url, alt in post.images:
        yield {
            "type": "image",
            "image_url": url,
            "alt_text": alt or f"Photo from Bluesky post {number}",
        }
    if post.video:
        yield _section(f"🎬 <{post.url}|View video on Bluesky>", "mrkdwn")
    elif (not post.images and not post.text) or post.unavailable:
        yield _section(f"<{post.url}|View post on Bluesky>", "mrkdwn")


def messages(thread: Thread, hint):
    posts = thread.posts
    count = len(posts)
    anchor = posts[thread.anchor]
    label = f"{count} posts" if count > 1 else "1 post"
    header = f"🧵 *<https://bsky.app/profile/{anchor.did}|@{anchor.handle}>*  ·  {label}  ·  <{anchor.url}|View on Bluesky>"
    pages = [[]]
    size = block_count = 0
    for i, post in enumerate(posts):
        blocks = list(_blocks(post, i + 1, count))
        length = sum(len(b.get("text", {}).get("text", "")) for b in blocks)
        # Reserve two of the 50 blocks for the author and deletion hint.
        if size + length > 12000 or block_count + len(blocks) > 48:
            pages.append([])
            size = block_count = 0
        if i == thread.anchor:
            anchor_page = len(pages) - 1
        pages[-1].append((i, blocks))
        size += length
        block_count += len(blocks)

    # Include the shared post even when it is near the end of a very long thread.
    start = max(0, anchor_page + 1 - MAX_PAGES)
    selected = pages[start : start + MAX_PAGES]
    seen = set()
    for part, page in enumerate(selected, 1):
        title = header
        if len(selected) > 1:
            title += f"  ·  Part {part}/{len(selected)}"
        footer = hint
        if part == len(selected):
            if len(pages) > MAX_PAGES:
                footer = "Only part of this long thread fits here.\n" + hint
            elif thread.branched:
                footer = (
                    "The author continued in multiple branches on Bluesky.\n" + hint
                )
        blocks = [_section(title, "mrkdwn")]
        videos = []
        unavailable = 0
        for i, post_blocks in page:
            blocks.extend(post_blocks)
            post = posts[i]
            unavailable += post.unavailable
            if post.video and post.video not in seen:
                seen.add(post.video)
                caption = f"Bluesky video · <{post.url}|Post {i + 1}/{count} by @{anchor.handle}>"
                videos.append((post.url, caption))
        blocks.append(
            {"type": "context", "elements": [{"type": "plain_text", "text": footer}]}
        )
        yield Page(f"{title}\n{footer}", blocks, videos, unavailable)
