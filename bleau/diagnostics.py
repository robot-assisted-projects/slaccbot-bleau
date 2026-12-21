"""Short-lived diagnostic records. Never store free text, URLs or member IDs."""

import json
import time
from dataclasses import dataclass

DAY = 24 * 60 * 60
SCHEMA = """
CREATE TABLE IF NOT EXISTS diagnostics (
    id INTEGER PRIMARY KEY AUTOINCREMENT, created REAL, channel TEXT, thread TEXT,
    public INTEGER, feature TEXT, site TEXT, steps TEXT, outcome TEXT, reason TEXT,
    reply_id TEXT, metrics TEXT
);
CREATE INDEX IF NOT EXISTS diagnostic_age ON diagnostics(created);
CREATE INDEX IF NOT EXISTS diagnostic_scope ON diagnostics(channel,thread,created);
"""


@dataclass(frozen=True)
class Context:
    channel: str
    thread: str
    public: bool


class Trace:
    """One job, including queue wait. Step times are cumulative milliseconds."""

    def __init__(self, history, key, started):
        self.history = history
        self.key = key
        self.started = started
        self.steps = {"received": 0}
        self.metrics = {}

    @property
    def stage(self):
        return next(reversed(self.steps))

    def progress(self):
        """Checkpoint large transfers without moving the start of the stage."""
        with self.history.lock, self.history.db:
            self.history.db.execute(
                "UPDATE diagnostics SET metrics=? WHERE id=? AND outcome='pending'",
                (json.dumps(self.metrics), self.key),
            )

    def step(self, stage, outcome="pending", reason=None, *, reply_id=None):
        self.steps[stage] = max(0, round(1000 * (time.time() - self.started)))
        with self.history.lock, self.history.db:
            self.history.db.execute(
                "UPDATE diagnostics SET steps=?, outcome=?, reason=?, reply_id=?, metrics=? WHERE id=?",
                (
                    json.dumps(self.steps),
                    outcome,
                    reason,
                    reply_id,
                    json.dumps(self.metrics) if self.metrics else None,
                    self.key,
                ),
            )


def totals(rows):
    counts = dict.fromkeys(("success", "failed", "skipped", "pending"), 0)
    for row in rows:
        counts[row["outcome"]] += row["count"]
    completed = counts["success"] + counts["failed"]
    if completed:
        counts["failure_percent_of_completed"] = round(
            100 * counts["failed"] / completed, 1
        )
    return counts


class History:
    def __init__(self, db, lock):
        self.db = db
        self.lock = lock
        db.executescript(SCHEMA)
        with db:
            if "metrics" not in {
                row[1] for row in db.execute("PRAGMA table_info(diagnostics)")
            }:
                db.execute("ALTER TABLE diagnostics ADD COLUMN metrics TEXT")
            db.execute(
                "UPDATE diagnostics SET outcome='failed', reason='interrupted' "
                "WHERE outcome='pending'"
            )

    def start(self, context, feature, site=None):
        now = time.time()
        with self.lock, self.db:
            key = self.db.execute(
                "INSERT INTO diagnostics (created,channel,thread,public,feature,site,steps,outcome) "
                "VALUES (?,?,?,?,?,?,?,'pending')",
                (
                    now,
                    context.channel,
                    context.thread,
                    context.public,
                    feature,
                    site,
                    '{"received":0}',
                ),
            ).lastrowid
        return Trace(self, key, now)

    def removed(self, channel, reply_id):
        # Only link a deletion while the original trace is still within retention.
        now = time.time()
        with self.lock, self.db:
            self.db.execute(
                """UPDATE diagnostics SET steps=json_set(steps, '$.removed',
                        CAST(1000 * (? - created) AS INTEGER)), reason='deleted_by_reaction'
                    WHERE channel=? AND reply_id=? AND created>?""",
                (now, channel, reply_id, now - DAY),
            )

    def service(self, operation, outcome):
        self.start(Context("", "", True), "service").step(operation, outcome, operation)

    def local(self, channel, thread=None):
        if not channel:
            raise ValueError("channel required")
        if thread:
            return self._report("thread", "channel=? AND thread=?", [channel, thread])
        return self._report("channel", "channel=?", [channel])

    def workspace(self, public_channels):
        # Require public status both when received and when queried. The empty
        # channel is reserved for bot-level health events.
        allowed = ["", *public_channels]
        placeholders = ",".join("?" for _ in allowed)
        return self._report(
            "public workspace", f"public=1 AND channel IN ({placeholders})", allowed
        )

    def _report(self, scope, where, params):
        now = time.time()
        where += " AND created>?"
        params.append(now - DAY)
        with self.lock:
            grouped = self.db.execute(
                f"""SELECT feature,site,outcome,reason,count(*),sum(created>?),max(created),
                           json_extract(metrics,'$.failed_stage') AS failed_stage,
                           json_extract(metrics,'$.http_status') AS http_status,
                           avg(json_extract(steps,'$.uploading') - json_extract(steps,'$.downloading')),
                           avg(json_extract(steps,'$.stopped') - json_extract(steps,'$.uploading')),
                           avg(json_extract(metrics,'$.file_bytes')), avg(json_extract(metrics,'$.sent_bytes'))
                    FROM diagnostics WHERE {where}
                    GROUP BY feature,site,outcome,reason,failed_stage,http_status ORDER BY count(*) DESC""",
                [now - 3600, *params],
            ).fetchall()
            recent = []
            if scope != "public workspace":
                recent = self.db.execute(
                    f"""SELECT created,feature,site,outcome,reason,steps,metrics
                        FROM diagnostics WHERE {where} ORDER BY id DESC LIMIT 12""",
                    params,
                ).fetchall()

        rows = []
        for (
            feature,
            site,
            outcome,
            reason,
            count,
            hour,
            last,
            stage,
            status,
            download,
            upload,
            size,
            sent,
        ) in grouped:
            row = dict(
                feature=feature,
                site=site,
                outcome=outcome,
                reason=reason,
                count=count,
                last_hour=hour,
                latest_minutes_ago=int((now - last) / 60),
            )
            if upload is not None and outcome == "failed":
                row.update(
                    failed_stage=stage,
                    http_status=status,
                    mean_download_seconds=round(download / 1000, 1)
                    if download is not None
                    else None,
                    mean_upload_seconds=round(upload / 1000, 1),
                    mean_file_mib=round(size / 2**20, 1) if size is not None else None,
                    mean_sent_mib=round(sent / 2**20, 1) if sent is not None else None,
                )
            rows.append(row)
        features = sorted({row["feature"] for row in rows})
        report = {
            "scope": scope,
            "window_hours": 24,
            "by_feature": {
                key: totals(r for r in rows if r["feature"] == key) for key in features
            },
            "groups": rows[:80],
            "omitted_groups": max(0, len(rows) - 80),
        }
        if scope != "public workspace":
            report["recent"] = [
                dict(
                    minutes_ago=int((now - created) / 60),
                    feature=feature,
                    site=site,
                    outcome=outcome,
                    reason=reason,
                    steps_ms=json.loads(steps),
                    **json.loads(metrics or "{}"),
                )
                for created, feature, site, outcome, reason, steps, metrics in recent
            ]
        return report
