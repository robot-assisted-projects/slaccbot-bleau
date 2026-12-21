"""Read-only operator check, usable without Slack or a model connection."""

import sqlite3
import time
from contextlib import closing
from pathlib import Path

from .diagnostics import DAY


def summary(directory):
    for path in directory.glob("*.sqlite"):
        with closing(sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)) as db:
            # A first start or an upgrade can still be authenticating to Slack.
            if not db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='diagnostics'"
            ).fetchone():
                continue
            yield from db.execute(
                """SELECT datetime(max(created),'unixepoch'),feature,outcome,
                          coalesce(reason,'-'),count(*)
                   FROM diagnostics WHERE created>?
                   GROUP BY feature,outcome,reason ORDER BY max(created) DESC""",
                (time.time() - DAY,),
            )


def main():
    for attempt in range(6):
        if attempt:
            time.sleep(1)
        rows = list(summary(Path("/state")))
        if rows:
            for row in rows:
                print(*row)
            return
    print(
        "No diagnostics in the last 24 hours. Slack startup may still be in progress."
    )


if __name__ == "__main__":
    main()
