"""Build public Bluesky and Threads conversations and single-post previews."""

from .preview_errors import lookup
from .thread_blocks import (
    Entry,
    button,
    byline,
    context,
    pages,
    quote_label,
    reply_to,
    section,
    text,
    timestamp,
)

DELETE = "preview_delete"
OPEN = "preview_open"
RETRY = "preview_retry"


def actions(*, embed=None, retry=None):
    buttons = []
    if embed:
        buttons.append(button("Open embed", OPEN, url=embed))
    if retry:
        label = "Retry thread" if retry.feature == "bluesky" else "Retry preview"
        buttons.append(button(label, RETRY, style="primary", value=retry.target))
    buttons.append(button("Delete", DELETE, style="danger"))
    return {"type": "actions", "elements": buttons}


def notice(message, hint, retry=None):
    return [
        section(message, "mrkdwn"),
        context(text(hint)),
        actions(retry=retry),
    ]


def _bluesky_entry(post, number, positions, shared=False, *, quoted=False):
    count = len(positions)
    author = [
        byline(
            post.url,
            post.handle,
            avatar=post.avatar,
            name=post.name,
            ts=timestamp(post.created),
            number=number,
            count=count,
            shared=shared,
            quoted=quoted,
        )
    ]
    if not quoted and post.parent in positions:
        position, parent = positions[post.parent]
        if position < number:
            author.append(reply_to(parent.url, parent.handle, position, number))
    media = [
        {
            "type": "image",
            "image_url": url,
            "alt_text": alt or f"Photo from Bluesky post {number}",
        }
        for url, alt in post.images
    ]
    clips = {}
    if post.video:
        label = (
            quote_label(post.handle, number)
            if quoted
            else f"Post {number}/{count} by @{post.handle}"
        )
        caption = f"Bluesky video · <{post.url}|{label}>"
        clips[post.video] = post.url, caption
        media.append(context(text("🎬 Video uploads separately in this Slack thread.")))
    elif (
        not (post.text or media or post.quote or post.quote_unavailable)
        or post.unavailable
    ):
        media.append(section(f"<{post.url}|View post on Bluesky>", "mrkdwn"))
    quote = None
    if not quoted and post.quote:
        quote = _bluesky_entry(post.quote, number, positions, quoted=True)
    if post.quote_unavailable:
        media.append(context(text("↳ Quoted post unavailable.")))
    return Entry(
        author, post.text[:3000], media, clips, shared, post.unavailable, quote
    )


def bluesky(thread, hint):
    posts = thread.posts
    count = len(posts)
    positions = {post.uri: (i, post) for i, post in enumerate(posts, 1)}
    anchor = posts[thread.anchor]
    participants = len({post.did for post in posts})
    title = "Post on Bluesky" if count == 1 else f"🧵 Bluesky thread · {count} posts"
    if participants > 1:
        title = f"🧵 Bluesky conversation · {count} posts · {participants} participants"

    entries = (
        _bluesky_entry(post, number, positions, number == thread.anchor + 1)
        for number, post in enumerate(posts, 1)
    )
    notes = []
    if thread.branched:
        notes.append(
            "An author continued in multiple branches on Bluesky. Open the post to choose a branch. Retrying won’t select one."
        )
    if thread.issue:
        notes.append(
            f"I couldn’t check for more replies. {lookup('Bluesky', thread.issue)}"
        )
    source = f"@{anchor.handle} · <{anchor.url}|View on Bluesky>"
    yield from pages(
        entries,
        title,
        source,
        actions(),
        hint,
        earlier=posts[0].parent,
        final_note=" ".join(notes),
    )


def _threads_entry(thread, number, *, quoted=False):
    count = len(thread.posts)
    outer = thread.posts[number - 1]
    embed = outer.quote if quoted else outer
    shared = not quoted and number == thread.anchor + 1
    author = []
    if embed.handle or quoted:
        author.append(
            byline(
                embed.permalink,
                embed.handle,
                avatar=embed.avatar,
                name=embed.name,
                ts=embed.created_timestamp or timestamp(embed.created),
                date_label=embed.date_label,
                number=number,
                count=count,
                shared=shared,
                quoted=quoted,
            )
        )
    else:
        author.append(context(text(f"<{embed.permalink}|View on Threads>", "mrkdwn")))
    if not quoted and thread.gap == number - 1:
        author.append(context(text("Some posts may be missing here.")))
    elif not quoted and number > 1:
        parent = thread.posts[number - 2]
        author.append(reply_to(parent.permalink, parent.handle, number - 1, number))
    media = []
    clips = {}
    label = f"Post by @{embed.handle}" if embed.handle else "View post on Threads"
    if quoted:
        label = quote_label(embed.handle, number)
    elif count > 1:
        label = f"Post {number}/{count} by @{embed.handle}"
    for index, url in enumerate(embed.videos, 1):
        suffix = f" {index}/{len(embed.videos)}" if len(embed.videos) > 1 else ""
        clips.setdefault(
            url.partition("?")[0] if embed.author_id else url,
            (
                url,
                f"Threads video{suffix} · <{embed.permalink or outer.permalink}|{label}>",
            ),
        )
    if clips:
        note = "Video uploads" if len(clips) == 1 else f"{len(clips)} videos upload"
        media.append(context(text(f"🎬 {note} separately in this Slack thread.")))
    for i, url in enumerate(embed.images):
        alt = embed.alt[i] if i < len(embed.alt) else ""
        media.append(
            {
                "type": "image",
                "image_url": url,
                "alt_text": alt or f"Threads photo {i + 1}",
            }
        )
    quote = (
        _threads_entry(thread, number, quoted=True)
        if not quoted and embed.quote
        else None
    )
    if embed.quote_unavailable:
        media.append(context(text("↳ Quoted post unavailable.")))
    return Entry(
        author, embed.text or "", media, clips, shared, embed.unavailable, quote
    )


def threads(thread, hint):
    count = len(thread.posts)
    participants = len({post.author_id for post in thread.posts})
    title = "Post on Threads" if count == 1 else f"🧵 Threads · {count} posts"
    if participants > 1:
        title = f"🧵 Threads conversation · {count} posts · {participants} participants"
    anchor = thread.posts[thread.anchor]
    source = f"<{anchor.url}|Open embed>"
    if anchor.handle:
        source = f"@{anchor.handle} · {source}"
    entries = (_threads_entry(thread, number) for number in range(1, count + 1))
    yield from pages(
        entries,
        title,
        source,
        actions(embed=anchor.url),
        hint,
        earlier=thread.earlier,
        final_note=f"{thread.note} {lookup('FxEmbed', thread.issue)}".strip()
        if thread.issue
        else thread.note,
    )
