"""Translate scoped upload evidence into plain language, also when Pi is offline."""

from .media_limits import IDLE_LIMIT, TRANSFER_LIMIT

STAGES = {
    "uploading": "asking Slack for an upload URL",
    "connecting": "connecting to Slack’s file server",
    "transferring": "sending the file to Slack",
    "awaiting_receipt": "waiting for Slack to acknowledge the bytes",
    "sharing": "asking Slack to share the uploaded file in the thread",
}
CAUSES = {
    "socket_timeout": f"A network operation timed out (limit {IDLE_LIMIT}s).",
    "transfer_deadline": f"The transfer reached its {TRANSFER_LIMIT}s limit.",
    "dns_failed": "The server couldn’t look up Slack’s network address.",
    "tls_failed": "The secure connection to Slack failed.",
    "connection_failed": "The network connection failed.",
    "media_stream_failed": "The media worker’s stream stopped before I received the entire file.",
    "invalid_upload_endpoint": "Slack returned an unexpected upload address, so I stopped.",
    "unexpected_upload_error": "I couldn’t classify the upload error.",
    "reply_tracking_failed": "Slack confirmed the post, but I couldn’t save its deletion record.",
}


def describe_upload(group):
    """A group is already scoped and may represent more than one incident."""
    reason = group["reason"]
    stage = group["failed_stage"]
    size = group["mean_file_mib"]
    download = group["mean_download_seconds"]
    elapsed = group["mean_upload_seconds"]
    site = {"youtube": "YouTube", "reddit": "Reddit"}.get(group["site"], group["site"])
    multiple = group["count"] > 1
    parts = []
    if multiple:
        parts.append(
            f"Across {group['count']} {site} attempts, these times and sizes are averages."
        )
    source = f"{site} video" if size is None else f"{size:g} MiB {site} video"
    if download is not None:
        parts.append(f"I downloaded the {source} in {download:g}s.")
    if reason == "reply_tracking_failed":
        return " ".join([*parts, CAUSES[reason]])
    if not stage:
        parts.append(f"The Slack upload failed after {elapsed:g}s.")
        if reason == "upload_failed" and 90 <= elapsed < 93 and not multiple:
            parts.append(
                "A timeout is likely because the old limit was 90s. The original error code is missing, so I can’t confirm it."
            )
        else:
            parts.append(
                "This older record has no Slack error code or transfer details."
            )
        parts.append("Check the thread before trying the link again.")
        return " ".join(parts)

    parts.append(f"The upload stopped after {elapsed:g}s while {STAGES[stage]}.")
    if stage == "transferring":
        parts.append(f"I sent {group['mean_sent_mib']:g} MiB before the failure.")
    status = group["http_status"]
    if status:
        parts.append(f"Slack returned HTTP {status}.")
    elif reason.startswith("slack_"):
        parts.append(f"Slack returned {reason.removeprefix('slack_')}.")
    elif reason in CAUSES:
        parts.append(CAUSES[reason])

    if reason in {
        "slack_missing_scope",
        "slack_not_authed",
        "slack_invalid_auth",
        "slack_token_expired",
        "slack_token_revoked",
    }:
        parts.append("An admin should check the bot token and files:write permission.")
    elif reason == "slack_not_in_channel":
        parts.append("Invite me to the channel before retrying.")
    elif reason in {"slack_storage_limit_reached", "slack_file_upload_quota_exceeded"}:
        parts.append(
            "An admin should check the workspace’s file storage and upload quota."
        )
    elif reason in {
        "slack_file_uploads_disabled",
        "slack_file_uploads_except_images_disabled",
        "slack_file_type_not_allowed",
        "slack_blocked_file_type",
    }:
        parts.append("An admin should check the workspace’s video upload restrictions.")
    elif status == 429 or reason in {"slack_ratelimited", "slack_rate_limited"}:
        parts.append("Wait for Slack’s rate limit to clear before retrying.")
    elif stage == "sharing" and not reason.startswith("slack_"):
        parts.append(
            "The bytes reached Slack, but I can’t confirm the post. Check the thread before retrying."
        )
    elif (
        status == 413
        or reason
        in {
            "slack_file_too_large",
            "slack_too_large",
            "slack_file_upload_size_restricted",
        }
        or (
            stage == "transferring"
            and reason in {"socket_timeout", "transfer_deadline"}
        )
    ):
        parts.append("A shorter or smaller clip may help.")
    elif stage != "sharing":
        parts.append("I never reached the step that shares the file in the thread.")
    return " ".join(parts)
