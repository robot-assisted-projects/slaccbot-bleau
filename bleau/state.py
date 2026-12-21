"""Slack bookkeeping and bounded diagnostic history in a per-workspace database."""

import sqlite3
import threading
import time

from .diagnostics import DAY, History
from .threads import SupportThreads


class State:
    def __init__(self, path):
        self.lock = threading.Lock()
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.db.executescript("""
            PRAGMA secure_delete=ON;
            CREATE TABLE IF NOT EXISTS events (id TEXT PRIMARY KEY, created INTEGER);
            CREATE INDEX IF NOT EXISTS event_age ON events(created);
            CREATE TABLE IF NOT EXISTS replies (
                channel TEXT, ts TEXT, file TEXT UNIQUE, UNIQUE(channel,ts)
            );
            CREATE TABLE IF NOT EXISTS requests (member TEXT, created INTEGER);
            CREATE TABLE IF NOT EXISTS questions (member TEXT, created INTEGER);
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

    def save(self, channel, ts=None, file=None):
        with self.lock, self.db:
            self.db.execute(
                "INSERT OR IGNORE INTO replies VALUES (?,?,?)", (channel, ts, file)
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
