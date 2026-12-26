"""Shared Block Kit layout for public posts. Only trusted labels go into mrkdwn."""

from dataclasses import dataclass
from datetime import UTC, datetime

MAX_MESSAGES = 4
PAGE_CHARS = 12000
# Reserve a header, the footer and an actions block.
PAGE_BLOCKS = 47


@dataclass(frozen=True)
class Entry:
    byline: list
    body: str
    media: list
    clips: dict
    shared: bool
    unavailable: int = 0


@dataclass(frozen=True)
class Page:
    text: str
    blocks: list
    clips: dict
    unavailable: int


def text(value, kind="plain_text"):
    return {"type": kind, "text": value}


def section(value, kind="plain_text"):
    return {"type": "section", "text": text(value, kind)}


def context(*elements):
    return {"type": "context", "elements": list(elements)}


def button(label, action, **kwargs):
    return {"type": "button", "action_id": action, "text": text(label), **kwargs}


def timestamp(value):
    """Localize only dates that explicitly identify their time zone."""
    if isinstance(value, str):
        try:
            date = datetime.fromisoformat(value)
            if date.tzinfo is not None:
                return int(date.timestamp())
        except (ValueError, OSError, OverflowError):
            pass


def byline(
    url,
    handle,
    *,
    avatar=None,
    name=None,
    ts=None,
    date_label=None,
    number=1,
    count=1,
    shared=False,
):
    elements = []
    if avatar:
        elements.append(
            {"type": "image", "image_url": avatar, "alt_text": f"@{handle}"}
        )
    if isinstance(name, str) and name.strip():
        elements.append(text(" ".join(name.split())[:100]))
    details = [f"*<{url}|@{handle}>*"]
    if type(ts) is int and 0 < ts < 10000000000:
        fallback = datetime.fromtimestamp(ts, UTC).strftime("%b %d, %Y %H:%M UTC")
        details.append(
            f"<!date^{ts}^{{date_short_pretty}} at {{time}}^{url}|{fallback}>"
        )
    if count > 1:
        details.append(f"{number}/{count}")
        if shared:
            details.append("📌 Shared post")
    elements.append(text("  ·  ".join(details), "mrkdwn"))
    if date_label and not ts:
        elements.append(text(date_label))
    return context(*elements)


def reply_to(url, handle, position, number):
    line = f"↳ Replying to <{url}|@{handle}>"
    if position and position != number - 1:
        line += f"  ·  Post {position}"
    return context(text(line, "mrkdwn"))


def without_images(blocks, *, photos=False, photo_links=True):
    """Remove avatars first. Never copy signed Meta URLs into mrkdwn."""
    for block in blocks:
        if block["type"] == "context":
            yield context(*(e for e in block["elements"] if e["type"] != "image"))
        elif photos and block["type"] == "image":
            if photo_links:
                yield section(f"<{block['image_url']}|Open photo>", "mrkdwn")
        else:
            yield block


def note_on_page(blocks, note):
    """Use a spare block before the buttons, or reuse the footer on full pages."""
    if len(blocks) < 50:
        blocks.insert(-1, context(text(note)))
        return
    footer = blocks[-2]
    blocks[-2] = context(text(note), *footer["elements"])


def _parts(entry):
    body = entry.body.strip()
    for start in range(0, max(1, len(body)), PAGE_CHARS):
        part = body[start : start + PAGE_CHARS]
        blocks = list(entry.byline)
        blocks.extend(
            section(chunk)
            for offset in range(0, len(part), 3000)
            if (chunk := part[offset : offset + 3000].strip())
        )
        if start + PAGE_CHARS >= len(body):
            for item in entry.media:
                if len(blocks) == PAGE_BLOCKS:
                    yield blocks, len(part)
                    blocks = list(entry.byline)
                    part = ""
                blocks.append(item)
        yield blocks, len(part)


def pages(entries, title, source, actions, hint=None, *, earlier=False, final_note=""):
    """Keep posts together, including the one shared, even when the window is cut."""
    groups = [[]]
    size = used = anchor_page = 0
    for entry in entries:
        for index, (blocks, length) in enumerate(_parts(entry)):
            if used and (
                used + 1 + len(blocks) > PAGE_BLOCKS or size + length > PAGE_CHARS
            ):
                groups.append([])
                size = used = 0
            if entry.shared and not index:
                anchor_page = len(groups) - 1
            if used:
                used += 1  # divider
            groups[-1].append(
                (blocks, entry.clips, entry.unavailable if not index else 0)
            )
            used += len(blocks)
            size += length

    start = max(0, anchor_page + 1 - MAX_MESSAGES)
    selected = groups[start : start + MAX_MESSAGES]
    seen = set()
    for index, page in enumerate(selected, 1):
        heading = title
        if len(selected) > 1:
            heading += f"  ·  Part {index}/{len(selected)}"
        blocks = [{"type": "header", "text": text(heading)}]
        clips = {}
        unavailable = 0
        for group, videos, missing in page:
            if len(blocks) > 1:
                blocks.append({"type": "divider"})
            blocks.extend(group)
            unavailable += missing
            for key, video in videos.items():
                if key not in seen:
                    seen.add(key)
                    clips[key] = video
        notes = []
        if index == 1 and earlier:
            notes.append(
                "Some earlier posts were unavailable. Check the original before retrying. Hidden or deleted posts won’t appear."
            )
        if index == len(selected):
            if len(groups) > MAX_MESSAGES:
                notes.append(
                    "This thread is too long to show in full here. Open the original for the rest. Retrying won’t extend the four-message limit."
                )
            if final_note:
                notes.append(final_note)
        if hint:
            notes.append(hint)
        if notes:
            blocks.append(context(text("\n".join(notes))))
        blocks.append(actions)
        summary = "\n".join([f"{heading} · {source}", *notes])
        yield Page(summary, blocks, clips, unavailable)
