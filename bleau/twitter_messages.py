"""Render FxTwitter data as Slack blocks. Only trusted labels go into mrkdwn."""

import re
from dataclasses import dataclass
from datetime import UTC, datetime

from . import twitter_videos
from .diagnosis import CAUSES, STAGES
from .fxtwitter import HANDLE, parent_id
from .media_limits import MAX_BYTES, MAX_SIZE_LABEL, SLACK_GB

PHOTO = re.compile(
    r"https://pbs\.twimg\.com/media/[a-zA-Z0-9_-]{1,128}\.(?:jpg|png|jpeg|gif)"
    r"(?:\?name=(?:orig|large|medium|small))?"
)
MAX_MESSAGES = 4
PAGE_CHARS = 12000

VIDEO_ERRORS = {
    "rate_limited": "X is temporarily limiting video downloads.",
    "login_required": "X requires a login to download this video.",
    "access_denied": "X denied access to the video file.",
    "timeout": "The video download from X timed out.",
    "no_video": "The MP4 from X has no playable video track.",
    "format_unavailable": "X didn’t return an MP4 video.",
    "download_failed": "I couldn’t download a complete MP4 from X.",
    "no_output": "The download from X produced no video file.",
    "validation_failed": "I couldn’t verify that the downloaded MP4 is playable.",
    "media_worker_failed": "The video downloader failed before the Slack upload started.",
    "clip_missing": "FxTwitter didn’t return the original video on this retry.",
    "share_unconfirmed": "I couldn’t verify that Slack posted the video in this thread.",
    "slack_not_in_channel": "Slack says I’m not a member of this channel.",
    "slack_thread_not_found": "Slack couldn’t find the thread for this upload.",
    "slack_missing_scope": "Slack says I’m missing a required file permission.",
}
RETRYABLE = {
    "rate_limited",
    "timeout",
    "download_failed",
    "no_output",
    "no_video",
    "media_worker_failed",
    "clip_missing",
    "socket_timeout",
    "transfer_deadline",
    "connection_failed",
    "media_stream_failed",
    "slack_rate_limited",
    "slack_ratelimited",
    "slack_service_unavailable",
    "slack_internal_error",
}


def _video_error(reason, metrics):
    if reason == "too_large":
        size = metrics.get("file_bytes")
        # Avoid displaying the same rounded size as the limit for a small overage.
        if size and round(size / SLACK_GB, 2) > MAX_BYTES / SLACK_GB:
            return f"The Twitter video is {size / SLACK_GB:,.2f} GB, over Slack’s {MAX_SIZE_LABEL} limit."
        return f"The Twitter video exceeds Slack’s {MAX_SIZE_LABEL} limit."
    if reason in VIDEO_ERRORS:
        return VIDEO_ERRORS[reason]
    status = metrics.get("http_status")
    if status == 429 or reason in {"slack_rate_limited", "slack_ratelimited"}:
        return "Slack is temporarily limiting file uploads."
    if status == 413 or reason in {
        "slack_file_too_large",
        "slack_too_large",
        "slack_file_upload_size_restricted",
    }:
        return "Slack rejected the video because of its file size."
    if reason in {"slack_storage_limit_reached", "slack_file_upload_quota_exceeded"}:
        return "The Slack workspace has reached its file storage or upload limit."
    if reason in {
        "slack_file_uploads_disabled",
        "slack_file_uploads_except_images_disabled",
        "slack_file_type_not_allowed",
        "slack_blocked_file_type",
    }:
        return "This Slack workspace restricts video uploads."
    if reason in {
        "slack_no_permission",
        "slack_access_denied",
        "slack_posting_to_channel_denied",
    }:
        return "Slack denied permission to post the video here."
    if reason == "reply_tracking_failed":
        return "Slack posted the video, but I couldn’t save its confirmation."
    if stage := STAGES.get(metrics.get("failed_stage")):
        if reason == "socket_timeout":
            return f"I timed out while {stage}."
        if type(status) is int and 400 <= status < 600:
            return f"Slack returned HTTP {status} while I was {stage}."
        if reason in CAUSES and reason != "unexpected_upload_error":
            return CAUSES[reason]
        return f"The video upload failed while I was {stage}."
    return "I couldn’t finish processing the Twitter video."


def video_notice(total, issues):
    """One bounded message for the original thread, even for long video lists."""
    pending = any(held for _, _, _, held in issues)
    lines = []
    if total > 1:
        action = "confirm" if pending else "post"
        lines.append(f"I couldn’t {action} {len(issues)} of {total} Twitter videos.")
    # Show distinct causes even if several clips failed the same way.
    causes = {}
    for index, reason, metrics, _ in issues:
        causes.setdefault(_video_error(reason, metrics), []).append(index)
    for explanation, indexes in list(causes.items())[:3]:
        if len(indexes) > 1:
            lines.append(f"{len(indexes)} videos — {explanation}")
        elif total > 1:
            lines.append(f"Video {indexes[0]} — {explanation}")
        else:
            lines.append(explanation)
    retry = any(not held and reason in RETRYABLE for _, reason, _, held in issues)
    if pending:
        lines.append(
            "Retrying checks unconfirmed uploads before sending anything again."
        )
    return "\n".join(lines), pending or retry


AVATAR = re.compile(
    r"https://pbs\.twimg\.com/(?:profile_images/[0-9]{1,20}|sticky/default_profile_images)"
    r"/[a-zA-Z0-9_-]{1,128}\.(?:jpg|png|jpeg|gif)"
)
DELETE = "twitter_delete"
RETRY_THREAD = "twitter_retry_thread"
RETRY_VIDEO = "twitter_retry_video"
OPEN = "twitter_open"
OPEN_XNOTME = "twitter_open_xnotme"


@dataclass(frozen=True)
class Page:
    text: str
    blocks: list
    clips: dict


def _text(value, kind="plain_text"):
    return {"type": kind, "text": value}


def _section(value, kind="plain_text"):
    return {"type": "section", "text": _text(value, kind)}


def _context(*elements):
    return {"type": "context", "elements": list(elements)}


def actions(post_path=None, retry=None):
    def button(label, action, **kwargs):
        return {"type": "button", "action_id": action, "text": _text(label), **kwargs}

    buttons = []
    if post_path:
        buttons.append(button("View on X", OPEN, url=f"https://x.com{post_path}"))
        buttons.append(
            button("View on xnotme", OPEN_XNOTME, url=f"https://xnotme.com{post_path}")
        )
    if retry:
        label = "Retry videos" if retry == RETRY_VIDEO else "Retry thread"
        buttons.append(button(label, retry, style="primary"))
    buttons.append(button("Delete", DELETE, style="danger"))
    return {"type": "actions", "elements": buttons}


def notice(message, hint, *, post_path=None, retry=None):
    return [
        _section(message, "mrkdwn"),
        _context(_text(hint)),
        actions(post_path, retry),
    ]


def _byline(post, number, count, shared, positions):
    author = post["author"]
    handle = author["screen_name"]
    url = f"https://x.com/{handle}/status/{post['id']}"
    elements = []
    avatar = author.get("avatar_url")
    if isinstance(avatar, str) and AVATAR.fullmatch(avatar):
        elements.append(
            {"type": "image", "image_url": avatar, "alt_text": f"@{handle}"}
        )
    name = author.get("name")
    if isinstance(name, str) and name.strip():
        elements.append(_text(" ".join(name.split())[:100]))
    details = [f"*<{url}|@{handle}>*"]
    ts = post.get("created_timestamp")
    if type(ts) is int and 0 < ts < 10000000000:
        fallback = datetime.fromtimestamp(ts, UTC).strftime("%b %d, %Y %H:%M UTC")
        details.append(
            f"<!date^{ts}^{{date_short_pretty}} at {{time}}^{url}|{fallback}>"
        )
    if count > 1:
        details.append(f"{number}/{count}")
        if shared:
            details.append("📌 Shared post")
    elements.append(_text("  ·  ".join(details), "mrkdwn"))
    yield _context(*elements)
    parent = parent_id(post)
    if not parent:
        return
    position, target = positions.get(
        parent, (None, post["replying_to"].get("screen_name"))
    )
    if isinstance(target, str) and HANDLE.fullmatch(target):
        line = f"↳ Replying to <https://x.com/{target}/status/{parent}|@{target}>"
        if position and position != number - 1:
            line += f"  ·  Post {position}"
        yield _context(_text(line, "mrkdwn"))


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
        yield _context(_text("🎬 Video uploads separately in this Slack thread."))
    elif media.get("videos") or (not images and not post["text"].strip()):
        label = "View video on X" if media.get("videos") else "View post on X"
        yield _section(f"<https://x.com/i/status/{post['id']}|{label}>", "mrkdwn")


def without_images(blocks, *, photos=False):
    """Slack validates remote images. Preserve text and original photo links."""
    for block in blocks:
        if block["type"] == "context":
            yield _context(*(e for e in block["elements"] if e["type"] != "image"))
        elif photos and block["type"] == "image":
            yield _section(f"<{block['image_url']}|Open photo>", "mrkdwn")
        else:
            yield block


def messages(posts, post_id, hint, *, upload_videos=True):
    """Keep each post together and reserve space for the header, hint and buttons."""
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

    pages = [[]]
    size = used = anchor_page = 0
    for number, post in enumerate(posts, 1):
        shared = post["id"] == post_id
        byline = list(_byline(post, number, count, shared, positions))
        clips = twitter_videos.labeled(post, number) if upload_videos else {}
        body = post["text"].strip()
        # A long-form post can itself exceed one Slack message.
        for start in range(0, max(1, len(body)), PAGE_CHARS):
            part = body[start : start + PAGE_CHARS]
            blocks = list(byline)
            blocks.extend(
                _section(chunk)
                for offset in range(0, len(part), 3000)
                if (chunk := part[offset : offset + 3000].strip())
            )
            if start + PAGE_CHARS >= len(body):
                blocks.extend(_media(post, number, clips))
            if used and (used + 1 + len(blocks) > 47 or size + len(part) > PAGE_CHARS):
                pages.append([])
                size = used = 0
            if shared and not start:
                anchor_page = len(pages) - 1
            if used:
                used += 1  # divider
            pages[-1].append((blocks, clips))
            used += len(blocks)
            size += len(part)

    start = max(0, anchor_page + 1 - MAX_MESSAGES)
    selected = pages[start : start + MAX_MESSAGES]
    seen = set()
    for index, page in enumerate(selected, 1):
        heading = title
        if len(selected) > 1:
            heading += f"  ·  Part {index}/{len(selected)}"
        blocks = [{"type": "header", "text": _text(heading)}]
        clips = {}
        for group, videos in page:
            if len(blocks) > 1:
                blocks.append({"type": "divider"})
            blocks.extend(group)
            for key, video in videos.items():
                if key not in seen:
                    seen.add(key)
                    clips[key] = video
        footer = hint
        if len(pages) > MAX_MESSAGES and index == len(selected):
            footer = "This thread is too long to show in full here.\n" + hint
        elif index == 1 and parent_id(posts[0]):
            footer = "Some earlier posts were unavailable.\n" + hint
        blocks.extend([_context(_text(footer)), actions(post_path)])
        yield Page(
            f"{heading} · @{handle} · <https://x.com{post_path}|View on X>\n{footer}",
            blocks,
            clips,
        )
