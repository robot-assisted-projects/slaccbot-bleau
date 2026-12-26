"""Dispatch ordinary channel events separately from the proposal workflow."""

import logging
import re
from concurrent.futures import ThreadPoolExecutor
from threading import BoundedSemaphore

from . import activity, bluesky, threads_preview, twitter_messages
from .changes import ApprovalRequired, draft_failure
from .channels import Channels
from .diagnostics import Context
from .listeners import decisions, twitter
from .replies import Clip, Replies, post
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
        slack_bot_id=None,
        modifications_id="",
        troubleshooting_id="",
        support_pi=False,
    ):
        self.client = client
        self.state = state
        self.settings = settings
        self.team = team
        self.bot_id = bot_id
        self.slack_bot_id = slack_bot_id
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
            if event.get("reaction") in ("thread", "tv"):
                self.twitter_reaction(event)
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
            if decision.feature in ("threads", "bluesky"):
                queue = self.previews
            trace.step("queued")
            if not queue.submit(self.deliver, context, decision, trace):
                trace.step("rejected", "failed", "queue_full")

    def handle_action(self, payload, envelope_id):
        """Bind actions to recorded messages, never to a user-supplied target."""
        container = payload.get("container") or {}
        message = payload.get("message") or {}
        user = (payload.get("user") or {}).get("id")
        channel, ts = container.get("channel_id"), container.get("message_ts")
        actions = payload.get("actions") or []
        author = message.get("user")
        owned = (
            author == self.bot_id
            if author
            else self.slack_bot_id and message.get("bot_id") == self.slack_bot_id
        )
        if (
            payload.get("type") != "block_actions"
            or (payload.get("team") or {}).get("id") != self.team
            or container.get("type") != "message"
            or not channel
            or not ts
            or not user
            or user == self.bot_id
            or (payload.get("channel") or {}).get("id") != channel
            or message.get("ts") != ts
            or not owned
            or not isinstance(actions, list)
            or len(actions) != 1
            or not isinstance(actions[0], dict)
            or actions[0].get("type") != "button"
            or not envelope_id
        ):
            return
        action = actions[0].get("action_id")
        if action in (twitter_messages.OPEN, twitter_messages.OPEN_XNOTME):
            return  # Slack opens the URL. Socket Mode has already acknowledged it.
        if self.state.lookup(channel, ts) != (channel, ts, None):
            return
        if not self.state.first("action:" + envelope_id):
            return
        if action == twitter_messages.DELETE:
            self.quick.submit(self.replies.delete_message, channel, ts)
        elif self.twitter_allowed(channel, user):
            if action == twitter_messages.RETRY_THREAD:
                self.request_twitter_thread(channel, ts, retry=True)
            elif action == twitter_messages.RETRY_VIDEO:
                if source := self.state.twitter_video_source(channel, ts):
                    self.queue_twitter_tv(channel, source, notice_ts=ts)

    def twitter_allowed(self, channel, user):
        config = self.settings["twitter"]
        return channel not in config["channels"] and user not in config["users"]

    def twitter_reaction(self, event):
        # Keep the instructions on previously issued link replies functional.
        item = event.get("item") or {}
        channel, ts = item.get("channel"), item.get("ts")
        user = event.get("user")
        if (
            item.get("type") != "message"
            or not channel
            or not ts
            or event.get("item_user", self.bot_id) != self.bot_id
            or not user
            or user == self.bot_id
            or event.get("bot_id")
            or event.get("app_id")
            or not self.twitter_allowed(channel, user)
        ):
            return
        if event["reaction"] == "thread":
            self.request_twitter_thread(channel, ts)
        else:
            self.queue_twitter_tv(channel, ts)

    def request_twitter_thread(self, channel, ts, *, retry=False):
        if source := self.state.claim_twitter(channel, ts):
            context, post_id = source
            trace = self.state.history.start(context, "twitter_thread", "x.com")
            trace.step("queued")
            if retry:
                accepted = self.quick.submit(
                    self.start_twitter, context, post_id, trace, ts
                )
            else:
                # Older 🧵 reactions leave the original link reply intact.
                accepted = self.previews.submit(
                    self.replies.twitter_thread, context, ts, post_id, trace
                )
            if not accepted:
                self.state.release_twitter(channel, ts)
                trace.step("rejected", "failed", "queue_full")

    def start_twitter(self, context, post_id, trace, ts=None):
        """Show progress in the quick pool before waiting for a preview worker."""
        channel = context.channel
        handed_off = False
        try:
            trace.step("unrolling")
            if ts and not self.state.lookup(channel, ts):
                trace.step("stopped", "skipped", "source_deleted")
                return
            loading_ts = self.replies.twitter_progress(context, post_id, ts)
            if not ts and not self.state.claim_twitter(channel, loading_ts):
                trace.step("stopped", "skipped", "source_deleted")
                return
            ts = loading_ts
            trace.step("preview_queued")
            handed_off = self.previews.submit(
                self.replies.twitter_thread,
                context,
                ts,
                post_id,
                trace,
                self.queue_twitter_tv,
            )
            if not handed_off:
                trace.step("rejected", "failed", "queue_full")
                self.replies.twitter_failure(
                    context,
                    ts,
                    post_id,
                    "The preview queue is full. Please try again later.",
                )
        except Exception:
            if trace.stage in ("unrolling", "preview_queued"):
                trace.step("stopped", "failed", "reply_failed")
            raise
        finally:
            if ts and not handed_off:
                self.state.release_twitter(channel, ts)

    def queue_twitter_tv(self, channel, ts, clips=None, *, notice_ts=None):
        if source := self.state.claim_twitter_tv(channel, ts):
            context, post_id = source
            trace = self.state.history.start(context, "twitter_tv", "x.com")
            trace.step("queued")
            if not self.media.submit(
                self.replies.twitter_tv, context, ts, post_id, trace, clips, notice_ts
            ):
                self.state.release_twitter_tv(channel, ts)
                trace.step("rejected", "failed", "queue_full")
                if self.state.lookup(channel, ts):
                    try:
                        self.replies.twitter_video_notice(
                            context,
                            ts,
                            "The video queue is full. Please retry the Twitter videos later.",
                            retry=True,
                            notice_ts=notice_ts,
                        )
                    except Exception:
                        trace.step("notice_failed", "failed", "queue_full")

    def deliver(self, context, decision, trace):
        if decision.upload:
            return self._video(context, decision.target, trace)
        if decision.feature == "twitter" and (
            post_id := twitter.post_id(decision.target)
        ):
            return self.start_twitter(context, post_id, trace)
        try:
            if decision.feature == "bluesky":
                return self._bluesky(context, decision, trace)
            if decision.feature == "threads":
                self._threads(context, decision, trace)
                return
            reply_id = self.replies.link(context, decision.target, trace)
        except Exception:
            reason = "reply_failed" if trace.stage == "posting" else "listener_failed"
            trace.step("stopped", "failed", reason)
            raise
        trace.step("posted", "success", reply_id=reply_id)

    def _bluesky(self, context, decision, trace):
        trace.step("fetching_thread")
        thread = bluesky.read(decision.target)
        if not thread:
            trace.step("posting")
            self.replies.media_notice(
                context,
                f"I couldn’t read this public thread. <{decision.target}|Open on Bluesky>",
            )
            trace.step("stopped", "failed", "thread_unavailable")
            return
        trace.metrics.update(unavailable=0, images_failed=0)
        reply_id, clips = self.replies.bluesky_thread(context, thread, trace)
        self._queue_videos(context, decision, clips, reply_id, trace)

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
        trace.metrics.update(unavailable=embed.unavailable, images_failed=0)
        reply_id = self.replies.threads_post(context, embed, trace)
        clips = [Clip(reply_id, url) for url in embed.videos]
        self._queue_videos(context, decision, clips, reply_id, trace)

    def _queue_videos(self, context, decision, clips, reply_id, trace):
        trace.metrics.update(videos_requested=len(clips), videos_uploaded=0)
        if not clips:
            self._finish_preview(context, decision.feature, reply_id, trace)
            return
        # Hand the whole preview to the media queue in a single slot. Only
        # that job owns the parent trace once submission succeeds.
        trace.step("videos_queued", reply_id=reply_id)
        if not self.media.submit(
            self._preview_videos, context, decision, clips, reply_id, trace
        ):
            self._finish_preview(
                context, decision.feature, reply_id, trace, queue_full=True
            )

    def _preview_videos(self, context, decision, clips, reply_id, trace):
        feature = decision.feature
        for index, clip in enumerate(clips, 1):
            if not self.state.lookup(context.channel, clip.source_ts):
                trace.metrics.setdefault("videos_cancelled", 0)
                trace.metrics["videos_cancelled"] += 1
                continue
            child = self.state.history.start(context, f"{feature}_video", decision.site)
            child.metrics["video_index"] = index
            if self._video(
                context,
                clip.url,
                child,
                threads=feature == "threads",
                caption=clip.caption,
            ):
                trace.metrics["videos_uploaded"] += 1
                trace.progress()
        self._finish_preview(context, feature, reply_id, trace)

    def _finish_preview(self, context, feature, reply_id, trace, *, queue_full=False):
        counts = trace.metrics
        requested = counts["videos_requested"] - counts.get("videos_cancelled", 0)
        if counts.get("videos_cancelled") and not requested:
            trace.step("stopped", "skipped", "source_deleted")
            return
        missing = requested - counts["videos_uploaded"]
        name = "Bluesky" if feature == "bluesky" else "Threads"
        notices = []
        if counts.get("partial_thread"):
            notices.append("I couldn’t post the rest of this Bluesky thread.")
        if counts["unavailable"]:
            notices.append(f"Some media was unavailable in the public {name} post.")
        if counts["images_failed"]:
            notices.append(f"Slack couldn't display some {name} photos.")
        if queue_full:
            notices.append(
                f"The video queue is full, so I couldn't upload the {name} videos."
            )
        elif missing:
            videos = (
                f"the {name} video"
                if requested == 1
                else f"{missing} of {requested} {name} videos"
            )
            notices.append(f"I couldn't confirm delivery of {videos}.")
        if not notices:
            trace.step("posted", "success", reply_id=reply_id)
            return
        reason = "queue_full" if queue_full else "partial_media"
        if counts.get("partial_thread"):
            reason = "partial_thread"
        trace.step("incomplete", "failed", reason, reply_id=reply_id)
        try:
            self.replies.media_notice(context, " ".join(notices))
        except Exception:
            trace.step("notice_failed", "failed", reason, reply_id=reply_id)

    def _video(self, context, url, trace, *, threads=False, caption=""):
        try:
            reply_id = self.replies.video(
                context.channel,
                context.thread,
                url,
                trace,
                threads=threads,
                caption=caption,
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
