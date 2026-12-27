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
    quote: "Entry | None" = None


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


def quote_text(value):
    # Slack indents the quote. A literal text element keeps mentions inert.
    return {
        "type": "rich_text",
        "elements": [{"type": "rich_text_quote", "elements": [text(value, "text")]}],
    }


def quote_label(handle, number):
    author = f" by @{handle}" if handle else ""
    return f"Quoted post{author} (in post {number})"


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
    quoted=False,
):
    elements = [text("↳ Quoted post")] if quoted else []
    if avatar:
        elements.append(
            {"type": "image", "image_url": avatar, "alt_text": f"@{handle}"}
        )
    if isinstance(name, str) and name.strip():
        elements.append(text(" ".join(name.split())[:100]))
    details = []
    if handle and url:
        details.append(f"*<{url}|@{handle}>*")
    elif handle:
        elements.append(text(f"@{handle}"))
    elif url:
        details.append(f"<{url}|View post>")
    if type(ts) is int and 0 < ts < 10000000000:
        fallback = datetime.fromtimestamp(ts, UTC).strftime("%b %d, %Y %H:%M UTC")
        link = f"^{url}" if url else ""
        details.append(
            f"<!date^{ts}^{{date_short_pretty}} at {{time}}{link}|{fallback}>"
        )
    if count > 1 and not quoted:
        details.append(f"{number}/{count}")
        if shared:
            details.append("📌 Shared post")
    if details:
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


def _parts(entry, *, quoted=False):
    body = entry.body.strip()
    for start in range(0, max(1, len(body)), PAGE_CHARS):
        part = body[start : start + PAGE_CHARS]
        blocks = list(entry.byline)
        blocks.extend(
            quote_text(chunk) if quoted else section(chunk)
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


def _entry_parts(entry):
    """Keep a quote with its post if it fits. Count and queue only visible media."""
    parts = [
        (blocks, size, entry.clips, entry.unavailable if not i else 0)
        for i, (blocks, size) in enumerate(_parts(entry))
    ]
    if quote := entry.quote:
        for i, (blocks, size) in enumerate(_parts(quote, quoted=True)):
            outer, length, clips, missing = parts[-1]
            if (
                not i
                and len(outer) + len(blocks) <= PAGE_BLOCKS
                and length + size <= PAGE_CHARS
            ):
                combined = clips.copy()
                for key, video in quote.clips.items():
                    combined.setdefault(key, video)
                parts[-1] = (
                    outer + blocks,
                    length + size,
                    combined,
                    missing + quote.unavailable,
                )
            else:
                parts.append(
                    (blocks, size, quote.clips, quote.unavailable if not i else 0)
                )
    return parts


def pages(entries, title, source, actions, hint=None, *, earlier=False, final_note=""):
    """Keep posts together, including the one shared, even when the window is cut."""
    groups = [[]]
    size = used = anchor_start = anchor_end = 0
    for entry in entries:
        for index, (blocks, length, clips, missing) in enumerate(_entry_parts(entry)):
            if used and (
                used + 1 + len(blocks) > PAGE_BLOCKS or size + length > PAGE_CHARS
            ):
                groups.append([])
                size = used = 0
            if entry.shared:
                anchor_end = len(groups) - 1
                if not index:
                    anchor_start = anchor_end
            if used:
                used += 1  # divider
            groups[-1].append((blocks, clips, missing))
            used += len(blocks)
            size += length

    # Make room for a split quote before filling the window with ancestors.
    start = min(anchor_start, max(0, anchor_end + 1 - MAX_MESSAGES))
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
