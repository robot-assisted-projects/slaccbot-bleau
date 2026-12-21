"""Question answering has no access to the PR workflow or Slack history."""

import html
import re

from . import services
from .diagnosis import describe_upload
from .links import LINK, parse
from .listeners import site_label
from .media_limits import DOWNLOAD_LIMIT, IDLE_LIMIT, MAX_BYTES, TRANSFER_LIMIT

FLOW = f"""Human channel messages only. Ignore bots, edits, retries and DMs.
Ordinary links are deduplicated. Each listener has its own channel and user exclusions.
Archive checks the configured publisher list and a nonempty path, not actual paywall
status. Replies with archive.is/newest, removes query and fragment, never submits.
Twitter or X domains become xnotme.com. Video requires a supported individual
post URL (YouTube, Instagram, TikTok, native Reddit video, Vimeo, Dailymotion,
Streamable, Twitch clips/videos, Facebook). No generic websites or playlists.
One media worker runs yt-dlp for at most {DOWNLOAD_LIMIT}s, no cookies or login, excludes
live/upcoming, prefers 720p, requires MP4 <={MAX_BYTES // 1_000_000} MB ({MAX_BYTES:,} bytes) and a real video stream via
ffprobe. Temporary files disappear after transfer. Bot requests an upload URL,
streams the file in chunks ({TRANSFER_LIMIT}s total for sending, up to {IDLE_LIMIT}s per chunk), waits
for a receipt, then shares in the thread. During transfer, sent_bytes is a
lower bound updated every 4 MiB. No automatic repost after a failed upload.
no_output means no usable file, possibly filtered or over limit, not a known cause.
React with :x: to remove a recorded listener reply. Mentions ask for help, except
in #slaccbot-bleau-modifications where they ask Pi for a public draft PR needing
@fine-fiddle review. No automatic deployment. No changes via support or DMs."""


def clean_question(text, settings):
    # Retain a known service name for relevance, never a link or Slack identifier.
    def label(match):
        return " [" + site_label(parse(match[1] or match[2]), settings) + "] "

    text = LINK.sub(label, text)
    text = re.sub(r"(?i)\b(?:https?://|www\.)\S+", "[link]", text)
    text = re.sub(r"<[^>]*>|\b[CDGUW][A-Z0-9]{8,}\b", "[reference]", text)
    text = re.sub(
        r"(?i)\b(?:xox[a-z]-|xapp-|sk-|gh[pousr]_|github_pat_)\S+", "[redacted]", text
    )
    return re.sub(r"(?i)\b[\w.+-]+@[\w.-]+\.[a-z]+\b", "[email]", text)


def fallback(report):
    scope = report["scope"]
    lines = [f"Last 24 hours in this {scope} (automatic summary)."]
    if not report["groups"]:
        lines.append(
            "I have no recorded activity here. I can’t determine what happened."
        )
    for feature, counts in report["by_feature"].items():
        lines.append(
            f"{feature.capitalize()} — {counts['success']} succeeded, "
            f"{counts['failed']} failed, {counts['skipped']} skipped, "
            f"{counts['pending']} in progress."
        )
    for row in report.get("recent", report["groups"])[:4]:
        details = " ".join(
            str(row[key])
            for key in ("site", "feature", "outcome", "reason")
            if row[key]
        )
        lines.append(
            details.replace("_", " ") + (f" ({row['count']})" if "count" in row else "")
        )
    failures = [row for row in report["groups"] if "diagnosis" in row]
    if failures:
        lines.append(min(failures, key=lambda r: r["latest_minutes_ago"])["diagnosis"])
    for name, check in report.get("worker_checks", {}).items():
        lines.append(f"{name} worker — {check}")
    if scope == "channel":
        lines.append("Mention me in the original thread to narrow this down.")
    return "\n".join(lines)


def respond(client, channel, thread, text):
    # A Slack plain_text block prevents model output from creating mentions or links.
    client.chat_postMessage(
        channel=channel,
        thread_ts=thread,
        mrkdwn=False,
        parse="none",
        unfurl_links=False,
        unfurl_media=False,
        text=html.escape(text, quote=False),
        blocks=[{"type": "section", "text": {"type": "plain_text", "text": text}}],
    )


class Troubleshooter:
    def __init__(
        self, client, channels, state, settings, queue, use_pi, drafts_enabled
    ):
        self.client = client
        self.channels = channels
        self.state = state
        self.settings = settings
        self.queue = queue
        self.use_pi = use_pi
        self.drafts_enabled = drafts_enabled

    def ask(self, context, user, request, parent, route):
        channel, thread = context.channel, context.thread
        if not request or len(request) > 1500:
            msg = "Mention me with a troubleshooting question of 1–1,500 characters. Leave out secrets."
        elif not self.state.admit(user, question=True):
            msg = "Questions are limited to one every 15 seconds per person and 60 per hour overall."
        elif not self.queue.submit(self.troubleshoot, context, parent, request, route):
            msg = "The troubleshooting queue is full. Please try again later."
        else:
            return
        respond(self.client, channel, thread, msg)

    def answer(self, context, question, report):
        diagnoses = {}
        for row in report["groups"]:
            if "mean_upload_seconds" in row:
                key = f"UPLOAD_{len(diagnoses) + 1}"
                row["answer_key"] = key
                row["diagnosis"] = describe_upload(row)
                diagnoses[key] = row["diagnosis"]
        if not self.use_pi:
            return fallback(report)
        try:
            reply = services.explain(
                {
                    "question": clean_question(question, self.settings),
                    "flow": FLOW,
                    "archive_publishers": self.settings["archive"]["publishers"],
                    "evidence": report,
                }
            )
            # Pi can select a prepared explanation from this scoped report only.
            if reply in diagnoses:
                return diagnoses[reply]
            if reply and len(reply) <= 2500 and not reply.startswith("UPLOAD_"):
                return reply
            reason = "invalid_model_answer"
        except Exception:
            reason = "model_unavailable"
        self.state.history.start(context, "support").step("fallback", "failed", reason)
        return fallback(report)

    def troubleshoot(self, context, parent, question, route):
        channel, thread = context.channel, context.thread
        if self.channels.route(channel) != route:
            return
        try:
            if route == "workspace":
                report = self.state.history.workspace(self.channels.public_ids())
                workers = ["media"]
                if self.drafts_enabled:
                    workers.append("pi")
                if self.use_pi:
                    workers.append("support")
                report["worker_checks"] = {
                    name: services.probe(name) for name in workers
                }
            else:
                report = self.state.history.local(channel, parent)
            response = self.answer(context, question, report)
        except Exception:
            response = (
                "I couldn’t check that diagnostic history. Please try again later."
            )
        if self.channels.route(channel) == route:
            respond(self.client, channel, thread, response)
