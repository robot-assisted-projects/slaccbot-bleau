"""Track only the Slack references for a member's last answered support question."""

import time
from dataclasses import dataclass, field

from .diagnostics import DAY, Context
from .links import LINK


@dataclass(frozen=True)
class Exchange:
    scope: str
    question_ts: str
    answer_ts: str
    updated: float

    def read(self, client, context, user, bot_id):
        """Return just the verified pair. Ignore intervening messages and edits."""
        if self.updated <= time.time() - DAY:
            return None
        try:
            page = client.conversations_replies(
                channel=context.channel,
                ts=context.thread,
                oldest=self.question_ts,
                latest=self.answer_ts,
                inclusive=True,
                limit=15,
            )
        except Exception:
            # A missing thread or API failure should not block a fresh report.
            return None
        pair = {}
        for message in page.get("messages", []):
            ts = message.get("ts")
            if (
                message.get("edited")
                or (message.get("thread_ts") or ts) != context.thread
            ):
                continue
            if (
                ts == self.question_ts
                and message.get("user") == user
                and not message.get("bot_id")
            ):
                pair["question"] = message.get("text", "")
            if ts == self.answer_ts and message.get("user") == bot_id:
                pair["answer"] = message.get("text", "")
        return pair if pair.get("question") and pair.get("answer") else None


@dataclass(frozen=True)
class Question:
    context: Context
    member: str
    ts: str
    text: str = field(repr=False)
    mentioned: bool
    previous: Exchange | None

    def scope(self, route):
        if route == "workspace":
            return "workspace"
        # A top-level question creates its own thread. Its follow-ups still
        # concern the original channel, unlike a question under a video.
        if self.previous:
            return self.previous.scope
        return "channel" if self.ts == self.context.thread else "thread"


class SupportThreads:
    def __init__(self, db, lock):
        self.db = db
        self.lock = lock
        db.executescript("""
            CREATE TABLE IF NOT EXISTS support_threads (
                channel TEXT, thread TEXT, member TEXT, public INTEGER, scope TEXT,
                question_ts TEXT, answer_ts TEXT, updated REAL,
                PRIMARY KEY(channel, thread, member)
            );
            CREATE INDEX IF NOT EXISTS support_thread_age ON support_threads(updated);
        """)

    def question(self, context, event, mention):
        text = event.get("text", "")
        mentioned = bool(mention.search(text))
        reply = context.thread != event["ts"]
        # Leave broadcasts, messages to others and bare links to normal listeners.
        if not mentioned and (
            not reply
            or event.get("subtype")
            or "<@" in text
            or not LINK.sub("", text).strip()
        ):
            return None
        user = event["user"]
        previous = self.previous(context, user) if reply else None
        if mentioned or previous:
            return Question(
                context,
                user,
                event["ts"],
                mention.sub("", text).strip(),
                mentioned,
                previous,
            )

    def previous(self, context, member):
        with self.lock:
            row = self.db.execute(
                """SELECT scope,question_ts,answer_ts,updated FROM support_threads
                   WHERE channel=? AND thread=? AND member=? AND public=? AND updated>?""",
                (
                    context.channel,
                    context.thread,
                    member,
                    context.public,
                    time.time() - DAY,
                ),
            ).fetchone()
        return Exchange(*row) if row else None

    def remember(self, context, member, scope, question_ts, answer_ts, *, updated=None):
        if updated is None:
            updated = time.time()
        with self.lock, self.db:
            self.db.execute(
                """INSERT INTO support_threads VALUES (?,?,?,?,?,?,?,?)
                   ON CONFLICT(channel,thread,member) DO UPDATE SET
                       public=excluded.public, scope=excluded.scope,
                       question_ts=excluded.question_ts, answer_ts=excluded.answer_ts,
                       updated=excluded.updated
                   WHERE excluded.updated > support_threads.updated""",
                (
                    context.channel,
                    context.thread,
                    member,
                    context.public,
                    scope,
                    question_ts,
                    answer_ts,
                    updated,
                ),
            )
