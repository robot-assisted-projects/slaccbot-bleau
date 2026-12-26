"""Render FxTwitter data as Slack blocks. Only trusted labels go into mrkdwn."""

import re

from .diagnosis import CAUSES, STAGES
from .fxtwitter import parent_id
from .media_limits import MAX_BYTES, MAX_SIZE_LABEL, SLACK_GB

PHOTO = re.compile(
    r"https://pbs\.twimg\.com/media/[a-zA-Z0-9_-]{1,128}\.(?:jpg|png|jpeg|gif)"
    r"(?:\?name=(?:orig|large|medium|small))?"
)
MAX_MESSAGES = 4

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
        action = "retry failed videos and " if retry else ""
        lines.append(
            f"Remove and re-add 📺 to {action}check unconfirmed uploads without posting duplicates."
        )
    elif retry:
        lines.append("Remove and re-add 📺 to retry later.")
    return "\n".join(lines)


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


def _byline(post, positions, post_id):
    handle = post["author"]["screen_name"]
    number = positions[post["id"]]
    url = f"https://x.com/{handle}/status/{post['id']}"
    title = f"*<{url}|@{handle}>*  ·  {number}/{len(positions)}"
    parent = positions.get(parent_id(post))
    if parent and parent != number - 1:
        title += f"  ·  Reply to post {parent}"
    if post["id"] == post_id:
        title += "  ·  Shared post"
    return _section(title, "mrkdwn")


def messages(posts, post_id, hint):
    """Keep the shared post visible even when its ancestors fill several pages."""
    positions = {post["id"]: i for i, post in enumerate(posts, 1)}
    handle = posts[positions[post_id] - 1]["author"]["screen_name"]
    mixed = len({post["author"]["id"] for post in posts}) > 1
    title = "Twitter conversation" if mixed else f"<https://x.com/{handle}|@{handle}>"
    label = f"{len(posts)} posts" if len(posts) > 1 else "1 post"
    header = f"🧵 *{title}*  ·  {label}  ·  <https://x.com/{handle}/status/{post_id}|View on X>"
    pages = [[]]
    size = 0
    anchor_page = 0
    for i, post in enumerate(posts, 1):
        blocks = list(_blocks(post, i, 1 if mixed else len(posts)))
        if mixed:
            blocks.insert(0, _byline(post, positions, post_id))
        # Keep each byline, body and photos together when they fit on one page.
        length = sum(len(b.get("text", {}).get("text", "")) for b in blocks)
        if pages[-1] and (len(pages[-1]) + len(blocks) > 48 or size + length > 12000):
            pages.append([])
            size = 0
        if post["id"] == post_id:
            anchor_page = len(pages) - 1
        for block in blocks:
            length = len(block.get("text", {}).get("text", ""))
            if len(pages[-1]) >= 48 or size + length > 12000:
                pages.append([])
                size = 0
            pages[-1].append(block)
            size += length

    start = max(0, anchor_page + 1 - MAX_MESSAGES)
    selected = pages[start : start + MAX_MESSAGES]
    for index, page in enumerate(selected, 1):
        title = header
        if len(selected) > 1:
            title += f"  ·  Part {index}/{len(selected)}"
        footer = hint
        if len(pages) > MAX_MESSAGES and index == len(selected):
            footer = "This thread is too long to show in full here.\n" + hint
        elif index == 1 and parent_id(posts[0]):
            footer = "Some earlier posts were unavailable.\n" + hint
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
