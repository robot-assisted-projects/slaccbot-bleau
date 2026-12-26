"""Explain failed clips together without exposing worker or Slack responses."""

from .diagnosis import CAUSES, STAGES
from .media_limits import MAX_BYTES, MAX_SIZE_LABEL, SLACK_GB
from .uploads import SHARE_REJECTIONS

VIDEO_ERRORS = {
    "rate_limited": "{site} is temporarily limiting video downloads.",
    "login_required": "{site} requires a login to download this video.",
    "access_denied": "{site} denied access to the video file.",
    "timeout": "The video download from {site} timed out.",
    "no_video": "The MP4 from {site} has no playable video track.",
    "format_unavailable": "{site} didn’t return an MP4 video.",
    "download_failed": "I couldn’t download a complete MP4 video from {site}.",
    "no_output": "The download from {site} produced no video file.",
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
    "slack_request_timeout",
    "slack_upload_failed",
    "slack_file_update_failed",
    "dns_failed",
    "tls_failed",
    "socket_timeout",
    "transfer_deadline",
    "connection_failed",
    "media_stream_failed",
    "slack_rate_limited",
    "slack_ratelimited",
    "slack_service_unavailable",
    "slack_internal_error",
}


def _video_error(name, reason, metrics):
    if reason == "too_large":
        size = metrics.get("file_bytes")
        # Avoid displaying the same rounded size as the limit for a small overage.
        if size and round(size / SLACK_GB, 2) > MAX_BYTES / SLACK_GB:
            return f"The {name} video is {size / SLACK_GB:,.2f} GB, over Slack’s {MAX_SIZE_LABEL} limit."
        return f"The {name} video exceeds Slack’s {MAX_SIZE_LABEL} limit."
    if reason in VIDEO_ERRORS:
        return VIDEO_ERRORS[reason].format(site="X" if name == "Twitter" else name)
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
    if reason in {
        "slack_token_expired",
        "slack_token_revoked",
        "slack_invalid_auth",
        "slack_not_authed",
    }:
        return "Slack couldn’t authenticate the bot for file uploads."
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
    return f"I couldn’t finish processing the {name} video."


def _uncertain(reason, metrics):
    return (
        metrics.get("failed_stage") == "sharing"
        and reason.removeprefix("slack_") not in SHARE_REJECTIONS
    )


def _advice(reason, metrics, held):
    status = metrics.get("http_status")
    if held:
        # Only Twitter retains a file ID for a later share check.
        return "", True
    if reason == "reply_tracking_failed":
        return "Don’t retry a posted video.", False
    if _uncertain(reason, metrics):
        return (
            "Slack may have posted it. Check this thread before trying again to avoid a duplicate.",
            False,
        )
    if (
        reason in {"rate_limited", "slack_rate_limited", "slack_ratelimited"}
        or status == 429
    ):
        return "Wait for the rate limit to clear before retrying.", True
    if (
        reason
        in {
            "too_large",
            "slack_file_too_large",
            "slack_too_large",
            "slack_file_upload_size_restricted",
        }
        or status == 413
    ):
        return "Retrying the same file won’t help. Use a smaller video.", False
    if reason in {"login_required", "access_denied"}:
        return "Retry only if public access changes.", False
    if reason in {"slack_storage_limit_reached", "slack_file_upload_quota_exceeded"}:
        return "Retry only after an admin frees space or raises the limit.", False
    if reason == "slack_not_in_channel":
        return "Invite me to the channel before retrying.", False
    if reason in {
        "slack_thread_not_found",
        "slack_channel_not_found",
        "slack_is_archived",
    }:
        return "Retrying here is unlikely to help. Use an active thread.", False
    if reason in {"validation_failed", "format_unavailable", "no_video"}:
        return (
            "Retrying is unlikely to help unless the source video changes.",
            reason in RETRYABLE,
        )
    if reason in RETRYABLE or (type(status) is int and 500 <= status < 600):
        return "Retrying later may help.", True
    if reason.startswith("slack_") and reason != "slack_rejected":
        return "Ask an admin to check Slack permissions before retrying.", False
    return (
        "Check this thread first. If the video is missing, trying again later may help.",
        False,
    )


def video_notice(name, total, issues):
    """Group shared causes and bound the Slack notice even for large galleries."""
    pending = any(held for _, _, _, held in issues)
    uncertain = pending or any(
        _uncertain(reason, metrics) for _, reason, metrics, _ in issues
    )
    lines = []
    if total > 1:
        action = "confirm" if uncertain else "post"
        lines.append(f"I couldn’t {action} {len(issues)} of {total} {name} videos.")
    causes = {}
    retry = False
    for index, reason, metrics, held in issues:
        detail = _video_error(name, reason, metrics)
        advice, can_retry = _advice(reason, metrics, held)
        retry |= can_retry
        causes.setdefault(f"{detail} {advice}".strip(), []).append(index)
    for explanation, indexes in list(causes.items())[:3]:
        if len(indexes) > 1:
            lines.append(f"{len(indexes)} videos — {explanation}")
        elif total > 1:
            lines.append(f"Video {indexes[0]} — {explanation}")
        else:
            lines.append(explanation)
    if len(causes) > 3:
        lines.append(
            "Other clips also failed. Check the original posts before retrying."
        )
    if pending:
        lines.append(
            "Retrying checks unconfirmed uploads before sending anything again."
        )
    elif retry and name != "Twitter":
        lines.append(
            "Sharing the link again repeats the preview and any successful uploads."
        )
    return "\n".join(lines), retry
