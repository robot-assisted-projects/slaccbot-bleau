"""Only Slack IDs and timestamps are retained, never message content or media."""

import sqlite3
import threading
import time


class State:
    def __init__(self, path):
        self.lock = threading.Lock()
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS events (id TEXT PRIMARY KEY, created INTEGER);
            CREATE INDEX IF NOT EXISTS event_age ON events(created);
            CREATE TABLE IF NOT EXISTS replies (
                channel TEXT, ts TEXT, file TEXT UNIQUE, UNIQUE(channel,ts)
            );
            CREATE TABLE IF NOT EXISTS requests (member TEXT, created INTEGER);
        """)

    def first(self, event_id):
        with self.lock, self.db:
            now = int(time.time())
            self.db.execute("DELETE FROM events WHERE created < ?", (now - 86400,))
            return (
                self.db.execute(
                    "INSERT OR IGNORE INTO events VALUES (?,?)", (event_id, now)
                ).rowcount
                == 1
            )

    def admit(self, user):
        with self.lock, self.db:
            now = int(time.time())
            self.db.execute("DELETE FROM requests WHERE created < ?", (now - 3600,))
            count, last = self.db.execute(
                "SELECT count(*),max(CASE WHEN member=? THEN created END) FROM requests",
                (user,),
            ).fetchone()
            if count >= 12 or (last and last > now - 300):
                return False
            self.db.execute("INSERT INTO requests VALUES (?,?)", (user, now))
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
