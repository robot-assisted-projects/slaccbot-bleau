"""Dispatch ordinary channel events separately from the proposal workflow."""

import logging
import re
from concurrent.futures import ThreadPoolExecutor
from threading import BoundedSemaphore

from .changes import ApprovalRequired
from .listeners import actions
from .replies import Replies, post

logger = logging.getLogger(__name__)
MODIFICATIONS = "slaccbot-bleau-modifications"


class Queue:
    """Keep Slack acknowledgements responsive without accumulating unbounded work."""

    def __init__(self, workers, capacity):
        self.pool = ThreadPoolExecutor(max_workers=workers)
        self.slots = BoundedSemaphore(capacity)

    def submit(self, fn, *args):
        if not self.slots.acquire(blocking=False):
            logger.warning("Queue full for %s", fn.__name__)
            return False

        def task():
            try:
                fn(*args)
            except Exception as exc:
                logger.error("%s failed (%s)", fn.__name__, type(exc).__name__)
            finally:
                self.slots.release()

        self.pool.submit(task)
        return True


class Bot:
    def __init__(self, client, state, settings, team, bot_id, github=None):
        self.client = client
        self.state = state
        self.settings = settings
        self.team = team
        self.bot_id = bot_id
        self.mention = re.compile(r"<@" + re.escape(bot_id) + r"(?:\|[^>]+)?>")
        self.github = github
        self.replies = Replies(client, state, bot_id)
        self.quick = Queue(3, 100)
        self.media = Queue(1, 10)
        self.proposals = Queue(1, 4)

    def subscribe(self):
        cursor = None
        while True:
            page = self.client.conversations_list(
                types="public_channel", exclude_archived=True, limit=200, cursor=cursor
            )
            for channel in page["channels"]:
                if not channel.get("is_member"):
                    self.join(channel)
            cursor = page.get("response_metadata", {}).get("next_cursor")
            if not cursor:
                return

    def join(self, channel):
        if not channel.get("is_private") and not channel.get("is_archived"):
            try:
                self.client.conversations_join(channel=channel["id"])
            except Exception as exc:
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
        text = event.get("text", "")
        if (
            self.mention.search(text)
            and not payload.get("is_ext_shared_channel")
            and event.get("user_team", self.team) == self.team
            and event.get("team", self.team) == self.team
        ):
            self.quick.submit(self.request_change, channel, thread, event["user"], text)
        for listener, url in actions(event, self.settings):
            if listener.upload:
                self.media.submit(self.replies.video, channel, thread, url)
            else:
                self.quick.submit(self.replies.link, channel, thread, url)

    def direct_message(self, event):
        """Reserved for future DM features. Never dispatch channel listeners here."""

    def authorized_channel(self, channel):
        info = self.client.conversations_info(channel=channel)["channel"]
        return (
            info.get("name") == MODIFICATIONS
            and not info.get("is_ext_shared")
            and not info.get("is_pending_ext_shared")
            and not info.get("is_archived")
        )

    def request_change(self, channel, thread, user, text):
        if not self.authorized_channel(channel):
            return
        request = self.mention.sub("", text).strip()
        if not request or len(request) > 3000:
            msg = "Mention me with a change request of 1–3,000 characters. Keep secrets out of public PRs."
        elif not self.github:
            msg = "Drafting is offline until GitHub and Pi are configured."
        elif not self.state.admit(user):
            msg = "Change requests are limited to one per person every five minutes and twelve per hour overall."
        elif not self.proposals.submit(self.draft, channel, thread, request):
            msg = "The drafting queue is full. Please try again later."
        else:
            msg = "I’ll ask Pi for a draft PR. Proposed code will be public on GitHub."
        post(self.client, channel, msg, thread)

    def draft(self, channel, thread, request):
        try:
            link = self.github.draft(request)
        except ApprovalRequired:
            post(
                self.client,
                channel,
                "Drafting paused. Verify the robot account, main branch and required @fine-fiddle review.",
                thread,
            )
            return
        except Exception as exc:
            logger.error("Draft failed (%s)", type(exc).__name__)
            post(
                self.client,
                channel,
                "I couldn’t prepare this draft. No changes were deployed.",
                thread,
            )
            return
        if self.authorized_channel(channel):
            post(self.client, channel, f"Draft PR for review by @fine-fiddle: <{link}>")
