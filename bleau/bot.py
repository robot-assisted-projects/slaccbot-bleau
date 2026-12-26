"""Dispatch ordinary channel events separately from the proposal workflow."""

import logging
import re
from concurrent.futures import ThreadPoolExecutor
from threading import BoundedSemaphore

from . import activity, threads_preview
from .changes import ApprovalRequired, draft_failure
from .channels import Channels
from .diagnostics import Context
from .listeners import decisions, twitter
from .replies import Replies, post
from .services import MediaFailure
from .troubleshoot import Troubleshooter
from .uploads import UploadFailed

logger = logging.getLogger(__name__)


class Queue:
    """Keep Slack acknowledgements responsive without accumulating unbounded work."""

    def __init__(self, workers, capacity):
        self.pool = ThreadPoolExecutor(max_workers=workers)
        self.slots = BoundedSemaphore(capacity)

    def submit(self, fn, *args):
        if not self.slots.acquire(blocking=False):
            logger.warning("Queue full for %s", fn.__name__)
            return False

        # Claim before submission so queued jobs and transfers between pools
        # are counted even when all worker threads are busy.
        def task(work):
            try:
                fn(*args)
            except Exception as exc:
                logger.error("%s failed (%s)", fn.__name__, type(exc).__name__)
            finally:
                self.slots.release()
                work.close()

        work = None
        try:
            work = activity.claim()
            self.pool.submit(task, work)
        except BaseException:
            if work is not None:
                work.close()
            self.slots.release()
            raise
        return True


class Bot:
    def __init__(
        self,
        client,
        state,
        settings,
        team,
        bot_id,
        github=None,
        *,
        modifications_id="",
        troubleshooting_id="",
        support_pi=False,
    ):
        self.client = client
        self.state = state
        self.settings = settings
        self.team = team
        self.bot_id = bot_id
        self.mention = re.compile(r"<@" + re.escape(bot_id) + r"(?:\|[^>]+)?>")
        self.github = github
        self.channels = Channels(client, modifications_id, troubleshooting_id)
        self.support = Troubleshooter(
            client,
            self.channels,
            state,
            settings,
            Queue(1, 8),
            support_pi,
            github is not None,
            bot_id,
        )
        self.replies = Replies(client, state, bot_id)
        self.quick = Queue(3, 100)
        self.previews = Queue(2, 10)
        self.media = Queue(1, 10)
        self.proposals = Queue(1, 4)

    def subscribe(self):
        for channel in self.channels.public():
            if not channel.get("is_member"):
                self.join(channel)

    def join(self, channel):
        if not channel.get("is_private") and not channel.get("is_archived"):
            try:
                self.client.conversations_join(channel=channel["id"])
            except Exception as exc:
                self.state.history.service("channel_join", "failed")
                logger.warning(
                    "Could not join %s (%s)", channel["id"], type(exc).__name__
                )

    def handle(self, payload):
        if payload.get("team_id") != self.team or not payload.get("event_id"):
            return
        event = payload.get("event", {})
        kind = event.get("type")
        if kind not in ("reaction_added", "channel_created", "message"):
            return
        if not self.state.first(payload["event_id"]):
            return
        if kind == "channel_created":
            self.quick.submit(self.join, event["channel"])
            return
        if kind == "reaction_added":
            if event.get("reaction") == "thread":
                self.request_twitter_thread(event)
            elif event.get("reaction") == "tv":
                self.request_twitter_tv(event)
            elif event.get("reaction") == "x":
                self.quick.submit(self.replies.delete, event)
            return
        if (
            event.get("subtype")
            not in (None, "file_share", "thread_broadcast", "me_message")
            or event.get("bot_id")
            or event.get("app_id")
            or not event.get("user")
            or event["user"] == self.bot_id
        ):
            return
        if event.get("channel_type") == "im":
            self.direct_message(event)
            return
        if event.get("channel_type") not in ("channel", "group"):
            return
        channel = event["channel"]
        thread = event.get("thread_ts") or event["ts"]
        internal = (
            not payload.get("is_ext_shared_channel")
            and event.get("user_team", self.team) == self.team
            and event.get("team", self.team) == self.team
        )
        context = Context(
            channel, thread, internal and event["channel_type"] == "channel"
        )
        if internal and (
            question := self.state.threads.question(context, event, self.mention)
        ):
            self.quick.submit(self.route_question, question)
            return
        for decision in decisions(event, self.settings):
            trace = self.state.history.start(context, decision.feature, decision.site)
            if decision.skip:
                trace.step(
                    "matched" if decision.target else "checked",
                    "skipped",
                    decision.skip,
                )
                continue
            queue = self.media if decision.upload else self.quick
            if decision.feature == "threads":
                queue = self.previews
            trace.step("queued")
            if not queue.submit(self.deliver, context, decision, trace):
                trace.step("rejected", "failed", "queue_full")

    def request_twitter_thread(self, event):
        item = event.get("item") or {}
        channel, ts = item.get("channel"), item.get("ts")
        user = event.get("user")
        config = self.settings["twitter"]
        if (
            item.get("type") != "message"
            or not channel
            or not ts
            or event.get("item_user", self.bot_id) != self.bot_id
            or not user
            or user == self.bot_id
            or event.get("bot_id")
            or event.get("app_id")
            or channel in config["channels"]
            or user in config["users"]
        ):
            return
        if source := self.state.claim_twitter(channel, ts):
            context, post_id = source
            trace = self.state.history.start(context, "twitter_thread", "x.com")
            trace.step("queued")
            if not self.previews.submit(
                self.replies.twitter_thread, context, ts, post_id, trace
            ):
                self.state.release_twitter(channel, ts)
                trace.step("rejected", "failed", "queue_full")

    def request_twitter_tv(self, event):
        item = event.get("item") or {}
        channel, ts = item.get("channel"), item.get("ts")
        user = event.get("user")
        config = self.settings["twitter"]
        if (
            item.get("type") != "message"
            or not channel
            or not ts
            or event.get("item_user", self.bot_id) != self.bot_id
            or not user
            or user == self.bot_id
            or event.get("bot_id")
            or event.get("app_id")
            or channel in config["channels"]
            or user in config["users"]
        ):
            return
        if source := self.state.claim_twitter_tv(channel, ts):
            context, post_id = source
            trace = self.state.history.start(context, "twitter_tv", "x.com")
            trace.step("queued")
            if not self.media.submit(
                self.replies.twitter_tv, context, ts, post_id, trace
            ):
                self.state.release_twitter_tv(channel, ts)
                trace.step("rejected", "failed", "queue_full")
                if self.state.lookup(channel, ts):
                    try:
                        self.replies.media_notice(
                            context,
                            "The video queue is full, so I couldn't download the "
                            "Twitter thread videos. Remove and re-add the 📺 reaction "
                            "to try again later.",
                        )
                    except Exception:
                        trace.step("notice_failed", "failed", "queue_full")

    def deliver(self, context, decision, trace):
        if decision.upload:
            return self._video(context, decision.target, trace)
        try:
            if decision.feature == "threads":
                self._threads(context, decision, trace)
                return
            post_id = (
                twitter.post_id(decision.target)
                if decision.feature == "twitter"
                else None
            )
            reply_id = self.replies.link(context, decision.target, trace, post_id)
        except Exception:
            reason = "reply_failed" if trace.stage == "posting" else "listener_failed"
            trace.step("stopped", "failed", reason)
            raise
        trace.step("posted", "success", reply_id=reply_id)

    def _threads(self, context, decision, trace):
        trace.step("reading_embed")
        embed = threads_preview.read_post(decision.target)
        if not embed:
            trace.step("stopped", "failed", "threads_share_unresolved")
            return
        if embed.text:
            trace.step("preview_ready")
        elif embed.images or embed.videos:
            trace.step("media_only")
        else:
            trace.step("link_only")
        trace.metrics.update(
            unavailable=embed.unavailable,
            images_failed=0,
            videos_requested=len(embed.videos),
            videos_uploaded=0,
        )
        reply_id = self.replies.threads_post(context, embed, trace)
        if not embed.videos:
            self._finish_threads(context, reply_id, trace)
            return
        # Hand the whole carousel to the media queue in a single slot. Only
        # that job owns the parent trace once submission succeeds.
        trace.step("videos_queued", reply_id=reply_id)
        if not self.media.submit(
            self._threads_videos, context, decision.site, embed.videos, reply_id, trace
        ):
            self._finish_threads(context, reply_id, trace, queue_full=True)

    def _threads_videos(self, context, site, videos, reply_id, trace):
        for index, url in enumerate(videos, 1):
            if not self.state.lookup(context.channel, reply_id):
                trace.step("stopped", "skipped", "source_deleted")
                return
            child = self.state.history.start(context, "threads_video", site)
            child.metrics["video_index"] = index
            if self._video(context, url, child, threads=True):
                trace.metrics["videos_uploaded"] += 1
                trace.progress()
        self._finish_threads(context, reply_id, trace)

    def _finish_threads(self, context, reply_id, trace, *, queue_full=False):
        counts = trace.metrics
        requested = counts["videos_requested"]
        missing = requested - counts["videos_uploaded"]
        notices = []
        if counts["unavailable"]:
            notices.append("Some media was unavailable in the public Threads embed.")
        if counts["images_failed"]:
            notices.append("Slack couldn't display some Threads photos.")
        if queue_full:
            notices.append(
                "The video queue is full, so I couldn't upload the Threads videos."
            )
        elif missing:
            videos = (
                "the Threads video"
                if requested == 1
                else f"{missing} of {requested} Threads videos"
            )
            notices.append(f"I couldn't confirm delivery of {videos}.")
        if not notices:
            trace.step("posted", "success", reply_id=reply_id)
            return
        reason = "queue_full" if queue_full else "partial_media"
        trace.step("incomplete", "failed", reason, reply_id=reply_id)
        try:
            self.replies.media_notice(context, " ".join(notices))
        except Exception:
            trace.step("notice_failed", "failed", reason, reply_id=reply_id)

    def _video(self, context, url, trace, *, threads=False):
        try:
            reply_id = self.replies.video(
                context.channel, context.thread, url, trace, threads=threads
            )
        except UploadFailed as exc:
            trace.metrics["failed_stage"] = trace.stage
            trace.step("stopped", "failed", str(exc))
        except MediaFailure as exc:
            outcome = (
                "skipped"
                if exc.reason in {"no_output", "no_video", "too_large"}
                else "failed"
            )
            trace.step("stopped", outcome, exc.reason)
        except Exception as exc:
            reason = {
                "downloading": "media_worker_failed",
                "shared": "reply_tracking_failed",
            }.get(trace.stage, "listener_failed")
            trace.step("stopped", "failed", reason)
            logger.error("Video delivery failed (%s)", type(exc).__name__)
        else:
            trace.step("posted", "success", reply_id=reply_id)
            return True
        return False

    def direct_message(self, event):
        """Reserved for future DM features. Never dispatch channel listeners here."""

    def route_question(self, question):
        route = self.channels.route(question.context.channel)
        if route == "modifications":
            if question.mentioned:
                self.request_change(question.context, question.member, question.text)
        elif route == "local" or (route == "workspace" and question.context.public):
            if question.previous and (question.previous.scope == "workspace") != (
                route == "workspace"
            ):
                return
            self.support.ask(question, route)

    def request_change(self, context, user, request):
        channel, thread = context.channel, context.thread
        if not request or len(request) > 3000:
            msg = "Mention me with a change request of 1–3,000 characters. Keep secrets out of public PRs."
        elif not self.github:
            msg = "Drafting is offline until GitHub and Pi are configured."
        elif not self.state.admit(user):
            msg = "Change requests are limited to one per person every five minutes and twelve per hour overall."
        else:
            trace = self.state.history.start(context, "proposal")
            trace.step("queued")
            if self.proposals.submit(self.draft, channel, thread, request, trace):
                msg = "I’ll ask Pi for a draft PR. Proposed code will be public on GitHub."
            else:
                trace.step("rejected", "failed", "queue_full")
                msg = "The drafting queue is full. Please try again later."
        post(self.client, channel, msg, thread)

    def draft(self, channel, thread, request, trace):
        trace.step("drafting")
        try:
            link = self.github.draft(request, step=trace.step)
        except ApprovalRequired:
            trace.step("stopped", "failed", "approval_check_failed")
            post(
                self.client,
                channel,
                "Drafting paused. Verify the robot account, main branch and required @fine-fiddle review.",
                thread,
            )
            return
        except Exception as exc:
            reason, message = draft_failure(trace.stage, exc)
            trace.step("stopped", "failed", reason)
            logger.error("Draft failed (%s)", type(exc).__name__)
            post(
                self.client,
                channel,
                f"{message} No changes were deployed.",
                thread,
            )
            return
        trace.step("drafted", "success")
        if self.channels.route(channel) == "modifications":
            post(self.client, channel, f"Draft PR for review by @fine-fiddle: <{link}>")
