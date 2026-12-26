"""Slack's three-stage external upload. Only fixed codes and measurements survive."""

import http.client
import socket
import ssl
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit

from slack_sdk.errors import SlackApiError

from .media_limits import CHUNK, IDLE_LIMIT, TRANSFER_LIMIT
from .services import VideoStream

# A definitive refusal means Slack did not share the file. A timeout or
# unknown error keeps the ticket pending for reconciliation on the next click.
SHARE_REJECTIONS = {
    "access_denied",
    "accesslimited",
    "account_inactive",
    "blocked_file_type",
    "channel_not_found",
    "ekm_access_denied",
    "file_not_found",
    "file_upload_size_restricted",
    "file_upload_quota_exceeded",
    "file_uploads_disabled",
    "file_uploads_except_images_disabled",
    "file_type_not_allowed",
    "file_too_large",
    "invalid_arguments",
    "invalid_auth",
    "invalid_channel",
    "invalid_thread_ts",
    "is_archived",
    "missing_scope",
    "no_permission",
    "not_authed",
    "not_in_channel",
    "posting_to_channel_denied",
    "rate_limited",
    "ratelimited",
    "restricted_action",
    "storage_limit_reached",
    "thread_not_found",
    "token_expired",
    "token_revoked",
    "too_large",
}


SLACK_ERRORS = SHARE_REJECTIONS | {
    "file_update_failed",
    "internal_error",
    "request_timeout",
    "service_unavailable",
    "upload_failed",
}


class UploadFailed(Exception):
    """Never propagate a signed upload URL, a response body or arbitrary error text."""


def classify(exc, metrics):
    if isinstance(exc, SlackApiError):
        code = exc.response.get("error")
        if isinstance(code, str) and code in SLACK_ERRORS:
            return "slack_" + code
        status = getattr(exc.response, "status_code", None)
        if isinstance(status, int) and 400 <= status < 600:
            metrics["http_status"] = status
        return "slack_rejected"
    if isinstance(exc, HTTPError):
        metrics["http_status"] = exc.code
        return "http_error"
    if isinstance(exc, URLError):
        exc = exc.reason
    if isinstance(exc, TimeoutError):
        return "socket_timeout"
    if isinstance(exc, socket.gaierror):
        return "dns_failed"
    if isinstance(exc, ssl.SSLError):
        return "tls_failed"
    if isinstance(exc, (ConnectionError, http.client.HTTPException, OSError)):
        return "connection_failed"
    return "unexpected_upload_error"


def transfer(url, media: VideoStream, trace):
    # Send only the bytes to Slack's file host, never a bot token or redirects.
    target = urlsplit(url)
    if (
        target.scheme != "https"
        or target.netloc != "files.slack.com"
        or not target.path.startswith("/upload/")
    ):
        raise UploadFailed("invalid_upload_endpoint")
    path = target._replace(scheme="", netloc="", fragment="").geturl()
    conn = http.client.HTTPSConnection("files.slack.com", timeout=IDLE_LIMIT)
    try:
        conn.putrequest("POST", path)
        conn.putheader("Content-Type", "application/octet-stream")
        conn.putheader("Content-Length", str(media.size))
        conn.endheaders()
        trace.step("transferring")
        # urllib's single sendall can time out after 90s even while making progress.
        deadline = time.monotonic() + TRANSFER_LIMIT
        for offset in range(0, media.size, CHUNK):
            expected = min(CHUNK, media.size - offset)
            try:
                chunk = media.body.read(expected)
            except (OSError, http.client.HTTPException):
                raise UploadFailed("media_stream_failed") from None
            if len(chunk) != expected:
                raise UploadFailed("media_stream_failed")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise UploadFailed("transfer_deadline")
            conn.sock.settimeout(min(remaining, IDLE_LIMIT))
            try:
                conn.send(chunk)
            except TimeoutError:
                if remaining <= IDLE_LIMIT:
                    raise UploadFailed("transfer_deadline") from None
                raise
            trace.metrics["sent_bytes"] = offset + len(chunk)
            if trace.metrics["sent_bytes"] % (4 * 1024 * 1024) == 0:
                trace.progress()
        trace.step("awaiting_receipt")
        conn.sock.settimeout(IDLE_LIMIT)
        with conn.getresponse() as response:
            if response.status != 200:
                trace.metrics["http_status"] = response.status
                raise UploadFailed("http_error")
    finally:
        conn.close()


def upload(
    client, media: VideoStream, channel, thread, hint, trace, *, record_share=None
):
    trace.metrics.update(file_bytes=media.size, sent_bytes=0)
    trace.step("uploading")
    try:
        ticket = client.files_getUploadURLExternal(
            filename="video.mp4", length=media.size
        )
        trace.step("connecting")
        transfer(ticket["upload_url"], media, trace)
        trace.step("sharing")
        if record_share:
            record_share(ticket["file_id"])
        try:
            result = client.files_completeUploadExternal(
                files=[{"id": ticket["file_id"], "title": "Video"}],
                channel_id=channel,
                thread_ts=thread,
                initial_comment=hint,
            )
        except SlackApiError as exc:
            if record_share and exc.response.get("error") in SHARE_REJECTIONS:
                record_share(None)
            raise
        if record_share and result["files"][0]["id"] != ticket["file_id"]:
            raise UploadFailed("unexpected_upload_error")
        return result["files"][0]
    except UploadFailed:
        raise
    except Exception as exc:
        raise UploadFailed(classify(exc, trace.metrics)) from None
