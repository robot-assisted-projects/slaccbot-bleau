"""Build public Bluesky conversations and individual Threads embeds."""

from .thread_blocks import (
    Entry,
    button,
    byline,
    context,
    pages,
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


def bluesky(thread, hint):
    posts = thread.posts
    count = len(posts)
    positions = {post.uri: (i, post) for i, post in enumerate(posts, 1)}
    anchor = posts[thread.anchor]
    participants = len({post.did for post in posts})
    title = "Post on Bluesky" if count == 1 else f"🧵 Bluesky thread · {count} posts"
    if participants > 1:
        title = f"🧵 Bluesky conversation · {count} posts · {participants} participants"

    entries = []
    for number, post in enumerate(posts, 1):
        shared = number == thread.anchor + 1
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
            )
        ]
        if post.parent in positions:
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
            caption = (
                f"Bluesky video · <{post.url}|Post {number}/{count} by @{post.handle}>"
            )
            clips[post.video] = post.url, caption
            media.append(
                context(text("🎬 Video uploads separately in this Slack thread."))
            )
        elif not (post.text or media) or post.unavailable:
            media.append(section(f"<{post.url}|View post on Bluesky>", "mrkdwn"))
        entries.append(
            Entry(author, post.text[:3000], media, clips, shared, post.unavailable)
        )

    source = f"@{anchor.handle} · <{anchor.url}|View on Bluesky>"
    yield from pages(
        entries,
        title,
        source,
        actions(),
        hint,
        earlier=posts[0].parent,
        branched=thread.branched,
    )


def threads(embed, hint):
    author = []
    if embed.handle:
        author.append(
            byline(
                embed.permalink,
                embed.handle,
                avatar=embed.avatar,
                ts=timestamp(embed.created),
                date_label=embed.date_label,
            )
        )
    else:
        author.append(context(text(f"<{embed.permalink}|View on Threads>", "mrkdwn")))
    media = []
    clips = {}
    label = f"Post by @{embed.handle}" if embed.handle else "View post on Threads"
    for index, url in enumerate(embed.videos, 1):
        number = f" {index}/{len(embed.videos)}" if len(embed.videos) > 1 else ""
        clips[url] = url, f"Threads video{number} · <{embed.permalink}|{label}>"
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
    entry = Entry(author, embed.text or "", media, clips, True, embed.unavailable)
    source = f"<{embed.url}|Open embed>"
    if embed.handle:
        source = f"@{embed.handle} · {source}"
    yield from pages([entry], "Post on Threads", source, actions(embed=embed.url), hint)
