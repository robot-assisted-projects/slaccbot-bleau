"""Slack bookkeeping and bounded diagnostic history in a per-workspace database."""

import sqlite3
import threading
import time

from .diagnostics import DAY, Context, History
from .threads import SupportThreads


class State:
    def __init__(self, path):
        self.lock = threading.Lock()
        self.expanding = set()
        self.db = sqlite3.connect(path, check_same_thread=False)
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
            CREATE TABLE IF NOT EXISTS requests (member TEXT, created INTEGER);
            CREATE TABLE IF NOT EXISTS questions (member TEXT, created INTEGER);
            CREATE TABLE IF NOT EXISTS processed_reviews (id INTEGER PRIMARY KEY);
        """)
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

    def save(self, channel, ts=None, file=None, *, twitter=None, expanded_from=None):
        with self.lock, self.db:
            self.db.execute(
                "INSERT OR IGNORE INTO replies VALUES (?,?,?)", (channel, ts, file)
            )
            if twitter:
                context, post_id = twitter
                self.db.execute(
                    "INSERT OR IGNORE INTO twitter_links VALUES (?,?,?,?,?)",
                    (channel, ts, context.thread, context.public, post_id),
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
