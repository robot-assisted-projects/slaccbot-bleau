"""User-facing explanations built only from known outcomes and trusted labels."""

from slack_sdk.errors import SlackApiError

NAMES = {"twitter": "Twitter", "bluesky": "Bluesky", "threads": "Threads"}
QUEUE_FULL = "The preview queue is full. Please try again later."

# Keep guidance next to the cause. Never echo exception text, links, response
# bodies, Slack error strings or user-controlled redirect targets.
LOOKUPS = {
    "timeout": ("timed out", "Retrying later may help."),
    "connection_failed": ("couldn’t be reached", "Retrying later may help."),
    "rate_limited": (
        "is limiting requests",
        "Wait for the rate limit to clear before retrying.",
    ),
    "service_unavailable": ("reported a service error", "Retrying later may help."),
    "access_denied": (
        "denied public access",
        "Retrying won’t help unless access changes.",
    ),
    "not_found": (
        "couldn’t find the post",
        "Check the link. Retrying won’t help if the post was deleted.",
    ),
    "unavailable": (
        "didn’t return a public post",
        "Check the link and retry only if the post is public.",
    ),
    "too_large": (
        "returned more data than I can read",
        "Retrying the same link is unlikely to help.",
    ),
    "redirect": (
        "returned a redirect I can’t follow",
        "Use a direct public post link. Retrying this link is unlikely to help.",
    ),
    "invalid_response": (
        "sent a response I couldn’t read",
        "Trying again later may help.",
    ),
    "wrong_post": (
        "returned a different post or author",
        "Check the link before retrying.",
    ),
    "unlinked": (
        "returned replies I couldn’t connect to this post",
        "Open the original to check the replies. Retrying is unlikely to help.",
    ),
}


def lookup(source, reason):
    if reason == "lookup_limit":
        return f"I reached the four-request limit for {source}. Open the original for the rest. Retrying won’t extend the limit."
    cause, advice = LOOKUPS.get(reason, LOOKUPS["unavailable"])
    return f"{source} {cause}. {advice}"


def share_failure(reason):
    if reason == "invalid_share":
        return (
            "The Threads share link didn’t lead to a public post address. "
            "Retrying this short link is unlikely to help. Paste the direct Threads post link instead."
        )
    return f"I couldn’t resolve the Threads share link. {lookup('Threads', reason)} You can also paste the direct post link."


def twitter_context(issues):
    notes = []
    for reason in dict.fromkeys(issues):
        if reason == "lookup_limit":
            notes.append(
                "I reached the four-request limit. Open X for the rest. Retrying won’t extend the limit."
            )
        elif reason == "branched":
            notes.append(
                "The author continued in multiple branches on X. Open the post to choose a branch. Retrying won’t select one."
            )
        else:
            notes.append(
                f"Some Twitter context may be missing. {lookup('FxTwitter', reason)}"
            )
    return " ".join(notes)


SLACK_FAILURES = {
    "limited": "Slack is limiting messages. Wait before retrying.",
    "layout": "Slack rejected the preview layout. Retrying the same post is unlikely to help.",
    "permission": "Slack denied permission to post here. Retry only after an admin restores access.",
    "destination": "Slack couldn’t use this channel or thread. Retrying here is unlikely to help.",
    "rejected": "Slack couldn’t display this preview. Trying again later may help.",
    "timeout": "Slack didn’t confirm the message before the timeout. Check the thread before retrying.",
    "unconfirmed": "I couldn’t confirm delivery to Slack. Check the thread before retrying.",
}


def slack_issue(exc):
    if isinstance(exc, SlackApiError):
        code = exc.response.get("error")
        if code in ("rate_limited", "ratelimited"):
            return "limited"
        if code in ("invalid_blocks", "msg_too_long", "invalid_blocks_format"):
            return "layout"
        if code in (
            "missing_scope",
            "no_permission",
            "not_in_channel",
            "posting_to_channel_denied",
            "restricted_action",
        ):
            return "permission"
        if code in ("thread_not_found", "channel_not_found", "is_archived"):
            return "destination"
        return "rejected"
    return "timeout" if isinstance(exc, TimeoutError) else "unconfirmed"


def slack_failure(exc):
    return SLACK_FAILURES[slack_issue(exc)]


def image_failure(name, *, links):
    source = "Use the photo links" if links else "Open the Threads embed"
    return f"Slack couldn't display some {name} photos. {source} to see them. Retrying is unlikely to help."


def unavailable_media(name):
    return f"Some media was unavailable in the public {name} post. Open the original to check it. Retrying is unlikely to help."
