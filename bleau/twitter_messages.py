"""Render FxTwitter data as Slack blocks. Only trusted labels go into mrkdwn."""

import re

from . import twitter_videos
from .fxtwitter import HANDLE, parent_id, quoted_post
from .preview_errors import twitter_context
from .thread_blocks import MAX_MESSAGES as MAX_MESSAGES
from .thread_blocks import (
    Entry,
    button,
    byline,
    context,
    pages,
    reply_to,
    section,
    text,
)

PHOTO = re.compile(
    r"https://pbs\.twimg\.com/media/[a-zA-Z0-9_-]{1,128}\.(?:jpg|png|jpeg|gif)"
    r"(?:\?name=(?:orig|large|medium|small))?"
)

AVATAR = re.compile(
    r"https://pbs\.twimg\.com/(?:profile_images/[0-9]{1,20}|sticky/default_profile_images)"
    r"/[a-zA-Z0-9_-]{1,128}\.(?:jpg|png|jpeg|gif)"
)
DELETE = "twitter_delete"
RETRY_THREAD = "twitter_retry_thread"
RETRY_VIDEO = "twitter_retry_video"
OPEN = "twitter_open"  # Older replies still have a View on X button.
OPEN_XNOTME = "twitter_open_xnotme"


def actions(post_path=None, retry=None):
    buttons = []
    if post_path:
        buttons.append(
            button("View on xnotme", OPEN_XNOTME, url=f"https://xnotme.com{post_path}")
        )
    if retry:
        label = "Retry videos" if retry == RETRY_VIDEO else "Retry thread"
        buttons.append(button(label, retry, style="primary"))
    buttons.append(button("Delete", DELETE, style="danger"))
    return {"type": "actions", "elements": buttons}


def notice(message, *, post_path=None, retry=None):
    return [
        section(message, "mrkdwn"),
        actions(post_path, retry),
    ]


def _byline(post, number, count, shared, positions, *, quoted):
    author = post["author"]
    handle = author["screen_name"]
    url = f"https://x.com/{handle}/status/{post['id']}"
    avatar = author.get("avatar_url")
    yield byline(
        url,
        handle,
        avatar=avatar if isinstance(avatar, str) and AVATAR.fullmatch(avatar) else None,
        name=author.get("name"),
        ts=post.get("created_timestamp"),
        number=number,
        count=count,
        shared=shared,
        quoted=quoted,
    )
    if quoted:
        return
    parent = parent_id(post)
    if not parent:
        return
    position, target = positions.get(
        parent, (None, post["replying_to"].get("screen_name"))
    )
    if isinstance(target, str) and HANDLE.fullmatch(target):
        yield reply_to(
            f"https://x.com/{target}/status/{parent}", target, position, number
        )


def _media(post, number, clips):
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
                        "image_url": url.partition("?")[0],
                        "alt_text": alt[:1000]
                        if isinstance(alt, str) and alt.strip()
                        else f"Photo from post {number}",
                    }
                )
    yield from images
    if clips:
        yield context(text("🎬 Video uploads separately in this Slack thread."))
    elif media.get("videos") or (
        not images and not post["text"].strip() and not post.get("quote")
    ):
        label = "View video on X" if media.get("videos") else "View post on X"
        yield section(f"<https://x.com/i/status/{post['id']}|{label}>", "mrkdwn")


def _entry(post, number, positions, shared, upload_videos, *, quoted=False):
    clips = twitter_videos.labeled(post, number, quoted=quoted) if upload_videos else {}
    media = list(_media(post, number, clips))
    raw = post.get("media")
    missing = 0
    if isinstance(raw, dict):
        photos = raw.get("photos")
        if isinstance(photos, list):
            missing += len(photos) - sum(block["type"] == "image" for block in media)
        videos = raw.get("videos")
        if upload_videos and isinstance(videos, list):
            missing += sum(
                not twitter_videos.video_url(
                    item.get("url") if isinstance(item, dict) else item
                )
                for item in videos
            )
    quote = None
    if not quoted and post.get("quote"):
        if source := quoted_post(post):
            quote = _entry(source, number, positions, False, upload_videos, quoted=True)
        else:
            media.append(context(text("↳ Quoted post unavailable.")))
    return Entry(
        list(_byline(post, number, len(positions), shared, positions, quoted=quoted)),
        post["text"],
        media,
        clips,
        shared,
        missing,
        quote,
    )


def messages(posts, post_id, *, upload_videos=True, issues=()):
    """Keep each post together and reserve space for notes and buttons."""
    positions = {
        p["id"]: (i, p["author"]["screen_name"]) for i, p in enumerate(posts, 1)
    }
    handle = positions[post_id][1]
    post_path = f"/{handle}/status/{post_id}"
    count = len(posts)
    participants = len({p["author"]["id"] for p in posts})
    title = "Post on X" if count == 1 else f"🧵 Twitter thread · {count} posts"
    if participants > 1:
        title = f"🧵 Twitter conversation · {count} posts · {participants} participants"

    entries = (
        _entry(post, number, positions, post["id"] == post_id, upload_videos)
        for number, post in enumerate(posts, 1)
    )
    source = f"@{handle} · <https://x.com{post_path}|View on X>"
    yield from pages(
        entries,
        title,
        source,
        actions(post_path),
        earlier=parent_id(posts[0]),
        final_note=twitter_context(issues),
    )
