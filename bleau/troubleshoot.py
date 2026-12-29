"""Question answering has no access to the PR workflow or Slack history."""

import html
import re

from . import services
from .diagnosis import describe_upload
from .links import LINK, parse
from .listeners import site_label
from .media_limits import (
    DOWNLOAD_LIMIT,
    IDLE_LIMIT,
    MAX_BYTES,
    MAX_SIZE_LABEL,
    TRANSFER_LIMIT,
)

FLOW = f"""Human channel messages only. Ignore bots, edits, retries and DMs.
Ordinary links are deduplicated. Each listener has its own channel and user exclusions.
Archive checks the configured publisher list and a nonempty path, not actual paywall
status. Replies with archive.is/newest, removes query and fragment, never submits.
For Twitter or X post links, Slaccbot posts an Unrolling message before the
preview queue and edits it into the conversation or a retry notice. Deleting
the progress message cancels the unroll. The twitter listener uses FxTwitter,
earliest available post first, and follows replies across authors and their
self-replies until they branch. Up to four Slack messages include bylines,
reply targets, timestamps and available photos. Retry thread replaces a failed
lookup. Other X links still become xnotme.com. Twitter videos from displayed
posts are automatically queued as MP4s in the original Slack thread. twitter_tv
tracks uploads for a page and twitter_video tracks each clip. Retry videos
checks unconfirmed Slack shares and skips successful uploads. Delete removes
one reply and cancels its queued uploads. Older links still support :thread:
(twitter_thread) and :tv: reactions. Buttons need Slack interactivity enabled.
Bluesky bsky.app/profile/.../post/... links show the public conversation across
authors and their connected self-replies until they branch. The bot marks the
shared post and shows bylines, reply targets and inline photos in up to four
Slack replies. One public lookup plus at most one extra for another author's
continuation can miss posts. External cards are skipped. Each
bluesky_video record covers a distinct native clip from a displayed post.
Threads accepts threads.com and threads.net /@handle/post/, /t/ and /share/ links.
fetching_conversation uses FxEmbed or a 30-second cache. conversation_ready
means the shared post was available, possibly with earlier context and self-replies.
The first lookup requests five replies. Follow-ups request ten to check a
single continuation and recover earlier posts by the same author. The four
requests per preview include up to one retry for a temporary service error.
Slack marks unresolved gaps. Branches and side conversations are skipped.
If FxEmbed can’t return the shared post, reading_embed tries its public embed.
For that fallback preview_ready means text or a quote, media_only means photos or videos
without text, and link_only means only the embed link was available.
For both sites the bot replaces a progress message. Delete cancels work.
Use Retry thread for thread_unavailable or Retry preview for embed_unavailable.
Twitter, Bluesky and Threads show one level of embedded public quotes under
the quoting post. Photos and videos use the quoted source. Quotes do not
add replies or trigger another conversation lookup. The Threads HTML fallback
needs a marked quote. Hidden, deleted or omitted quotes may be missing.
On Twitter, Bluesky and Threads, in-thread notices explain failed lookups,
missing context, queue limits, unavailable media and failed video delivery.
lookup_issue or lookup_issues records the public lookup failure. context_issue
means an extra lookup failed. conversation_issue explains a Threads embed
fallback. A successful preview can still lack replies. notice_failed means
the bot couldn't deliver an explanation. A timeout can improve on retry.
Permissions, access restrictions and file limits must change first. Check
the thread before sharing a link again after an uncertain upload. On Bluesky
and Threads this repeats the preview and can duplicate successful uploads.
For rate_limited wait before retrying. Video rate limits stop the remaining
downloads. partial_thread means Slack received only some pages.
Threads photos display inline. Each Threads preview uses one media queue slot
for its videos. The worker downloads direct Meta CDN MP4s and checks size and
video streams. Each threads_video record covers one clip. partial_media means
the preview posted but some media was unavailable or delivery was unconfirmed.
Check the individual clips and images_failed. queue_full can leave only the preview.
A successful reply does not guarantee the post is public or still available.
threads_share_unresolved means no post address could be obtained from the
share link. Check share_issue and suggest the direct post link. Video requires a supported individual
post URL (YouTube, Instagram, TikTok, native Reddit video, Vimeo, Dailymotion,
Streamable, Twitch clips/videos, Facebook). No generic websites or playlists.
One media worker runs yt-dlp for at most {DOWNLOAD_LIMIT}s, no cookies or login, excludes
live/upcoming, prefers 720p, requires MP4 <={MAX_SIZE_LABEL} ({MAX_BYTES:,} bytes) and a real video stream via
ffprobe. Temporary files disappear after transfer. Bot requests an upload URL,
streams the file in chunks ({TRANSFER_LIMIT}s total for sending, up to {IDLE_LIMIT}s per chunk), waits
for a receipt, then shares in the thread. During transfer, sent_bytes is a
lower bound updated every 4 MiB. No automatic repost after a failed upload.
no_output means no usable file, possibly filtered or over limit, not a known cause.
Diagnostics keep stage timings, file size and sent bytes when available, known
Slack and HTTP error codes, and outcomes for 24h. Older failures may lack these
details. Never infer missing measurements from a prior answer.
React with :x: to remove a recorded listener reply. After an answer, the same
member can follow up in that thread without another mention for 24h. The
original diagnostic scope stays in effect. Mentions ask for help, except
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
    return client.chat_postMessage(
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
        self, client, channels, state, settings, queue, use_pi, drafts_enabled, bot_id
    ):
        self.client = client
        self.channels = channels
        self.state = state
        self.settings = settings
        self.queue = queue
        self.use_pi = use_pi
        self.drafts_enabled = drafts_enabled
        self.bot_id = bot_id

    def ask(self, question, route):
        if not question.text or len(question.text) > 1500:
            msg = "Mention me with a troubleshooting question of 1–1,500 characters. Leave out secrets."
        elif not self.state.admit(question.member, question=True):
            msg = "Questions are limited to one every 15 seconds per person and 60 per hour overall."
        elif not self.queue.submit(self.troubleshoot, question, route):
            msg = "The troubleshooting queue is full. Please try again later."
        else:
            return
        respond(self.client, question.context.channel, question.context.thread, msg)

    def answer(self, context, question, report, prior):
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
                    **({"previous_exchange": prior} if prior else {}),
                }
            )
            # Pi can select a prepared explanation from this scoped report only.
            if reply in diagnoses:
                return diagnoses[reply]
            if reply and len(reply) <= 2500 and not reply.startswith("UPLOAD_"):
                return reply
            reason = "invalid_model_answer"
        except TimeoutError:
            reason = "support_timeout"
        except Exception:
            reason = "model_unavailable"
        self.state.history.start(context, "support").step("fallback", "failed", reason)
        return fallback(report)

    def troubleshoot(self, question, route):
        context = question.context
        channel, thread = context.channel, context.thread
        if self.channels.route(channel) != route:
            return
        scope = question.scope(route)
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
                parent = thread if scope == "thread" else None
                report = self.state.history.local(channel, parent)
            prior = None
            if question.previous and self.use_pi:
                pair = question.previous.read(
                    self.client, context, question.member, self.bot_id
                )
                if pair:
                    prior = {
                        role: clean_question(text, self.settings)[:1500]
                        for role, text in pair.items()
                    }
            response = self.answer(context, question.text, report, prior)
        except Exception:
            response = (
                "I couldn’t check that diagnostic history. Please try again later."
            )
        if self.channels.route(channel) == route:
            result = respond(self.client, channel, thread, response)
            if result.get("ts"):
                self.state.threads.remember(
                    context, question.member, scope, question.ts, result["ts"]
                )
