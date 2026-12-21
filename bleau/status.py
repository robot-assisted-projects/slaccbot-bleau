"""Read-only operator check, usable without Slack or a model connection."""

import sqlite3
import time
from contextlib import closing
from pathlib import Path

from .diagnostics import DAY


def main():
    for path in Path("/state").glob("*.sqlite"):
        with closing(sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)) as db:
            for row in db.execute(
                """SELECT datetime(max(created),'unixepoch'),feature,outcome,
                          coalesce(reason,'-'),count(*)
                   FROM diagnostics WHERE created>?
                   GROUP BY feature,outcome,reason ORDER BY max(created) DESC""",
                (time.time() - DAY,),
            ):
                print(*row)


if __name__ == "__main__":
    main()
