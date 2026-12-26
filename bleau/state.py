"""Slack bookkeeping and bounded diagnostic history in a per-workspace database."""

import hashlib
import sqlite3
import threading
import time

from .diagnostics import DAY, Context, History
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
                channel TEXT, ts TEXT, video TEXT,
                PRIMARY KEY(channel,ts,video),
                FOREIGN KEY(channel,ts) REFERENCES twitter_tv_links(channel,ts) ON DELETE CASCADE
            );
            CREATE TABLE IF NOT EXISTS requests (member TEXT, created INTEGER);
            CREATE TABLE IF NOT EXISTS questions (member TEXT, created INTEGER);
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

    def save(self, channel, ts=None, file=None, *, twitter=None, expanded_from=None):
        with self.lock, self.db:
            self.db.execute(
                "INSERT OR IGNORE INTO replies VALUES (?,?,?)", (channel, ts, file)
            )
            if twitter:
                context, post_id = twitter
                values = (channel, ts, context.thread, context.public, post_id)
                self.db.execute(
                    "INSERT OR IGNORE INTO twitter_links VALUES (?,?,?,?,?)", values
                )
                self.db.execute(
                    "INSERT OR IGNORE INTO twitter_tv_links VALUES (?,?,?,?,?)", values
                )
            if expanded_from:
                # Consume the action with the first page, even if the bot
                # restarts before it has finished posting the remaining pages.
                self.db.execute(
                    "DELETE FROM twitter_links WHERE channel=? AND ts=?",
                    (channel, expanded_from),
                )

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

    def release_twitter(self, channel, ts):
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

    @staticmethod
    def _video_digest(url):
        return hashlib.sha256(url.encode("utf-8")).hexdigest()

    def twitter_tv_done(self, channel, ts, url):
        with self.lock:
            return (
                self.db.execute(
                    "SELECT 1 FROM twitter_tv_progress "
                    "WHERE channel=? AND ts=? AND video=?",
                    (channel, ts, self._video_digest(url)),
                ).fetchone()
                is not None
            )

    def mark_twitter_tv(self, channel, ts, url):
        digest = self._video_digest(url)
        with self.lock, self.db:
            self.db.execute(
                "INSERT OR IGNORE INTO twitter_tv_progress "
                "SELECT ?,?,? WHERE EXISTS ("
                "SELECT 1 FROM twitter_tv_links WHERE channel=? AND ts=?)",
                (channel, ts, digest, channel, ts),
            )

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
