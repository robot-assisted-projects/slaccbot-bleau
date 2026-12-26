"""Slack bookkeeping and bounded diagnostic history in a per-workspace database."""

import hashlib
import sqlite3
import threading
import time

from .diagnostics import DAY, Context, History
from .listeners import Decision
from .threads import SupportThreads


class State:
    def __init__(self, path):
        self.lock = threading.Lock()
        self.expanding = set()
        self.expanding_tv = set()
        self.db = sqlite3.connect(path, check_same_thread=False)
        new_tv_table = not self.db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='twitter_tv_links'"
        ).fetchone()
        self.db.executescript("""
            PRAGMA secure_delete=ON;
            PRAGMA foreign_keys=ON;
            CREATE TABLE IF NOT EXISTS events (id TEXT PRIMARY KEY, created INTEGER);
            CREATE INDEX IF NOT EXISTS event_age ON events(created);
            CREATE TABLE IF NOT EXISTS replies (
                channel TEXT, ts TEXT, file TEXT UNIQUE, UNIQUE(channel,ts)
            );
            CREATE TABLE IF NOT EXISTS preview_retries (
                channel TEXT, ts TEXT, thread TEXT, public INTEGER,
                feature TEXT, site TEXT, target_hash TEXT,
                PRIMARY KEY(channel,ts),
                FOREIGN KEY(channel,ts) REFERENCES replies(channel,ts) ON DELETE CASCADE
            );
            CREATE TABLE IF NOT EXISTS twitter_links (
                channel TEXT, ts TEXT, thread TEXT, public INTEGER, post_id TEXT,
                PRIMARY KEY(channel,ts),
                FOREIGN KEY(channel,ts) REFERENCES replies(channel,ts) ON DELETE CASCADE
            );
            CREATE TABLE IF NOT EXISTS twitter_tv_links (
                channel TEXT, ts TEXT, thread TEXT, public INTEGER, post_id TEXT,
                PRIMARY KEY(channel,ts),
                FOREIGN KEY(channel,ts) REFERENCES replies(channel,ts) ON DELETE CASCADE
            );
            CREATE TABLE IF NOT EXISTS twitter_tv_progress (
                channel TEXT, ts TEXT, video TEXT, file TEXT, done INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY(channel,ts,video),
                FOREIGN KEY(channel,ts) REFERENCES twitter_tv_links(channel,ts) ON DELETE CASCADE
            );
            CREATE TABLE IF NOT EXISTS twitter_video_notices (
                channel TEXT, ts TEXT, source_ts TEXT, PRIMARY KEY(channel,ts),
                FOREIGN KEY(channel,ts) REFERENCES replies(channel,ts) ON DELETE CASCADE,
                FOREIGN KEY(channel,source_ts) REFERENCES twitter_tv_links(channel,ts) ON DELETE CASCADE
            );
            CREATE TABLE IF NOT EXISTS requests (member TEXT, created INTEGER);
            CREATE TABLE IF NOT EXISTS questions (member TEXT, created INTEGER);
            CREATE TABLE IF NOT EXISTS processed_reviews (id INTEGER PRIMARY KEY);
        """)
        if new_tv_table:
            with self.lock, self.db:
                self.db.execute(
                    "INSERT OR IGNORE INTO twitter_tv_links "
                    "SELECT channel, ts, thread, public, post_id FROM twitter_links"
                )
        self.history = History(self.db, self.lock)
        self.threads = SupportThreads(self.db, self.lock)
        self.purge()

    def purge(self):
        now = time.time()
        with self.lock, self.db:
            self.db.execute("DELETE FROM diagnostics WHERE created<=?", (now - DAY,))
            self.db.execute(
                "DELETE FROM support_threads WHERE updated<=?", (now - DAY,)
            )
            self.db.execute("DELETE FROM events WHERE created<=?", (now - DAY,))
            self.db.execute("DELETE FROM requests WHERE created<=?", (now - 3600,))
            self.db.execute("DELETE FROM questions WHERE created<=?", (now - 3600,))

    def maintain(self):
        while True:
            time.sleep(60)
            try:
                self.purge()
            except sqlite3.OperationalError:
                continue  # Retry even if storage is temporarily busy.

    def first(self, event_id):
        with self.lock, self.db:
            now = int(time.time())
            self.db.execute(
                "DELETE FROM events WHERE id=? AND created<=?", (event_id, now - DAY)
            )
            return (
                self.db.execute(
                    "INSERT OR IGNORE INTO events VALUES (?,?)", (event_id, now)
                ).rowcount
                == 1
            )

    def review_processed(self, review_id):
        with self.lock:
            return (
                self.db.execute(
                    "SELECT 1 FROM processed_reviews WHERE id=?", (review_id,)
                ).fetchone()
                is not None
            )

    def finish_reviews(self, review_ids):
        # Reviews remain visible indefinitely. Retain IDs only, never their text.
        with self.lock, self.db:
            self.db.executemany(
                "INSERT OR IGNORE INTO processed_reviews VALUES (?)",
                [(key,) for key in review_ids],
            )

    def admit(self, user, *, question=False):
        table, limit, cooldown = (
            ("questions", 60, 15) if question else ("requests", 12, 300)
        )
        with self.lock, self.db:
            now = int(time.time())
            self.db.execute(f"DELETE FROM {table} WHERE created<=?", (now - 3600,))
            count, last = self.db.execute(
                f"SELECT count(*),max(CASE WHEN member=? THEN created END) FROM {table}",
                (user,),
            ).fetchone()
            if count >= limit or (last is not None and last > now - cooldown):
                return False
            self.db.execute(f"INSERT INTO {table} VALUES (?,?)", (user, now))
            return True

    def save(
        self,
        channel,
        ts=None,
        file=None,
        *,
        preview=None,
        twitter=None,
        twitter_tv=None,
        video_retry_of=None,
        expanded_from=None,
        tv_clip=None,
    ):
        with self.lock, self.db:
            if expanded_from and expanded_from == ts:
                # A delete can finish while chat.update is in flight. Never
                # recreate its record or schedule media for a removed message.
                if not self.db.execute(
                    "SELECT 1 FROM replies WHERE channel=? AND ts=?", (channel, ts)
                ).fetchone():
                    return False
            else:
                self.db.execute(
                    "INSERT OR IGNORE INTO replies VALUES (?,?,?)", (channel, ts, file)
                )
            if tv_clip:
                # Keep the deletion record and confirmed progress together.
                source_ts, clip = tv_clip
                self.db.execute(
                    "UPDATE twitter_tv_progress SET done=1, file=NULL "
                    "WHERE channel=? AND ts=? AND video=? AND file=?",
                    (channel, source_ts, clip, file),
                )
            if preview:
                context, decision = preview
                self.db.execute(
                    "INSERT OR IGNORE INTO preview_retries VALUES (?,?,?,?,?,?,?)",
                    (
                        channel,
                        ts,
                        context.thread,
                        context.public,
                        decision.feature,
                        decision.site,
                        hashlib.sha256(decision.target.encode()).hexdigest(),
                    ),
                )
            if twitter:
                context, post_id = twitter
                self.db.execute(
                    "INSERT OR IGNORE INTO twitter_links VALUES (?,?,?,?,?)",
                    (channel, ts, context.thread, context.public, post_id),
                )
            if twitter_tv:
                context, post_id, clips = twitter_tv
                self.db.execute(
                    "INSERT OR IGNORE INTO twitter_tv_links VALUES (?,?,?,?,?)",
                    (channel, ts, context.thread, context.public, post_id),
                )
                # Save only the clip hashes belonging to this page before queuing.
                self.db.executemany(
                    "INSERT OR IGNORE INTO twitter_tv_progress (channel,ts,video) VALUES (?,?,?)",
                    ((channel, ts, key) for key in clips),
                )
            if video_retry_of:
                self.db.execute(
                    "INSERT OR IGNORE INTO twitter_video_notices "
                    "SELECT channel, ?, ts FROM twitter_tv_links WHERE channel=? AND ts=?",
                    (ts, channel, video_retry_of),
                )
            if expanded_from:
                # Consume the action with the first page, even if the bot
                # restarts before it has finished posting the remaining pages.
                self.db.execute(
                    "DELETE FROM twitter_links WHERE channel=? AND ts=?",
                    (channel, expanded_from),
                )
                self.db.execute(
                    "DELETE FROM preview_retries WHERE channel=? AND ts=?",
                    (channel, expanded_from),
                )
            return True

    def claim_preview(self, channel, ts, target):
        """Bind Slack's button value to the normalized link without storing the URL."""
        if not isinstance(target, str) or not target.isascii() or len(target) > 2048:
            return None
        with self.lock:
            if (channel, ts) in self.expanding:
                return None
            row = self.db.execute(
                "SELECT thread,public,feature,site FROM preview_retries "
                "WHERE channel=? AND ts=? AND target_hash=?",
                (channel, ts, hashlib.sha256(target.encode()).hexdigest()),
            ).fetchone()
            if row:
                self.expanding.add((channel, ts))
                return Context(channel, row[0], bool(row[1])), Decision(
                    row[2], row[3], target
                )

    def twitter_video_source(self, channel, ts):
        with self.lock:
            row = self.db.execute(
                "SELECT source_ts FROM twitter_video_notices WHERE channel=? AND ts=?",
                (channel, ts),
            ).fetchone()
            return row[0] if row else None

    def claim_twitter(self, channel, ts):
        """Only one queued or running expansion per bot reply."""
        with self.lock:
            if (channel, ts) in self.expanding:
                return None
            row = self.db.execute(
                "SELECT thread,public,post_id FROM twitter_links WHERE channel=? AND ts=?",
                (channel, ts),
            ).fetchone()
            if row:
                self.expanding.add((channel, ts))
                return Context(channel, row[0], bool(row[1])), row[2]

    def release_expansion(self, channel, ts):
        with self.lock:
            self.expanding.discard((channel, ts))

    def consume_twitter_tv(self, channel, ts):
        with self.lock, self.db:
            self.db.execute(
                "DELETE FROM twitter_tv_links WHERE channel=? AND ts=?",
                (channel, ts),
            )

    def claim_twitter_tv(self, channel, ts):
        """Only one queued or running video expansion per bot reply."""
        with self.lock:
            if (channel, ts) in self.expanding_tv:
                return None
            row = self.db.execute(
                "SELECT thread,public,post_id FROM twitter_tv_links "
                "WHERE channel=? AND ts=?",
                (channel, ts),
            ).fetchone()
            if row:
                self.expanding_tv.add((channel, ts))
                return Context(channel, row[0], bool(row[1])), row[2]

    def release_twitter_tv(self, channel, ts):
        with self.lock:
            self.expanding_tv.discard((channel, ts))

    def twitter_tv_progress(self, channel, ts, clips=()):
        """Freeze the first set of clip IDs. Never persist a CDN URL."""
        query = (
            "SELECT video, file, done FROM twitter_tv_progress "
            "WHERE channel=? AND ts=? ORDER BY rowid"
        )
        with self.lock, self.db:
            rows = self.db.execute(query, (channel, ts)).fetchall()
            if not rows and clips:
                self.db.executemany(
                    "INSERT INTO twitter_tv_progress (channel, ts, video) "
                    "SELECT channel, ts, ? FROM twitter_tv_links WHERE channel=? AND ts=?",
                    ((clip, channel, ts) for clip in clips),
                )
                rows = self.db.execute(query, (channel, ts)).fetchall()
            return rows

    def twitter_tv_sharing(self, channel, ts, clip, file_id):
        """Persist Slack's ticket before sharing, even if the response is lost."""
        with self.lock, self.db:
            updated = self.db.execute(
                "UPDATE twitter_tv_progress SET file=? "
                "WHERE channel=? AND ts=? AND video=? AND done=0 "
                "AND (file IS NULL OR ? IS NULL)",
                (file_id, channel, ts, clip, file_id),
            )
            if not updated.rowcount:
                raise RuntimeError("clip no longer pending")

    def lookup(self, channel=None, ts=None, file=None):
        with self.lock:
            return self.db.execute(
                "SELECT channel,ts,file FROM replies WHERE (channel=? AND ts=?) OR file=?",
                (channel, ts, file),
            ).fetchone()

    def forget(self, channel, ts, file):
        with self.lock, self.db:
            self.db.execute(
                "DELETE FROM replies WHERE (channel=? AND ts=?) OR file=?",
                (channel, ts, file),
            )
