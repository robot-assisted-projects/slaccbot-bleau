"""Exercise the deployment gate and simulate host actions without a Docker socket."""

import fcntl
import json
import subprocess
import tempfile
import unittest
from contextlib import nullcontext
from pathlib import Path
from threading import Event
from unittest.mock import patch

from bleau import activity
from bleau.bot import Queue
from deploy import deploy as updater


class ActivityTest(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.path = Path(directory) / "work.lock"
        self.enterContext(patch.object(activity, "LOCK", self.path))

    def idle(self):
        with self.path.open("a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return False
            return True

    def test_queued_work_holds_the_gate_before_execution(self):
        queue = Queue(1, 1)
        self.addCleanup(queue.pool.shutdown)
        with patch.object(queue.pool, "submit") as submit:
            with activity.claim():
                self.assertFalse(self.idle())
                self.assertTrue(queue.submit(lambda: None))
            self.assertFalse(self.idle())
            task, work = submit.call_args.args
            task(work)
            self.assertTrue(self.idle())

    def test_preview_handing_off_to_media_keeps_deployment_waiting(self):
        previews, media = Queue(1, 1), Queue(1, 1)
        started, finish = Event(), Event()

        def upload():
            started.set()
            finish.wait(5)

        try:
            previews.submit(media.submit, upload)
            self.assertTrue(started.wait(3))
            previews.pool.shutdown()
            self.assertFalse(self.idle())
        finally:
            finish.set()
            previews.pool.shutdown()
            media.pool.shutdown()
        self.assertTrue(self.idle())

    def test_submission_failure_releases_gate_and_capacity(self):
        queue = Queue(1, 1)
        self.addCleanup(queue.pool.shutdown)
        with patch.object(queue.pool, "submit", side_effect=RuntimeError):
            with self.assertRaises(RuntimeError):
                queue.submit(lambda: None)
        self.assertTrue(self.idle())
        self.assertTrue(queue.submit(lambda: None))


class DeployTest(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(updater, "print", create=True))
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        for name in ("DEPLOYED", "FAILED", "PENDING"):
            self.enterContext(patch.object(updater, name, directory / name))
        updater.record(updater.DEPLOYED, "old")
        for name in ("run", "fetch", "prepare", "hold", "activate", "verify"):
            setattr(self, name, self.enterContext(patch.object(updater, name)))
        self.fetch.return_value = "new"
        self.hold.side_effect = lambda **opts: nullcontext(True)
        self.prepare.return_value = {
            "bot": ("oldbot", "newbot"),
            "media": ("oldmedia", "newmedia"),
        }

    def test_new_main_deploys_changed_images_once(self):
        updater.deploy()
        updater.deploy()
        self.prepare.assert_called_once_with("new")
        self.activate.assert_called_once_with({"bot": "newbot", "media": "newmedia"})
        self.verify.assert_called_once_with({"bot": "newbot", "media": "newmedia"})
        self.assertEqual(updater.current(updater.DEPLOYED), "new")
        self.assertFalse(updater.PENDING.exists())

    def test_busy_before_build_or_before_switch_defers(self):
        self.hold.side_effect = [
            nullcontext(False),
            nullcontext(True),
            nullcontext(False),
        ]
        updater.deploy()
        self.prepare.assert_not_called()
        updater.deploy()
        self.activate.assert_not_called()
        self.assertEqual(updater.current(updater.DEPLOYED), "old")

    def test_failing_tests_and_superseded_revision_leave_live_images_alone(self):
        self.prepare.side_effect = subprocess.CalledProcessError(1, "tests")
        with self.assertRaises(subprocess.CalledProcessError):
            updater.deploy()
        self.prepare.side_effect = None
        self.fetch.side_effect = ["new", "newer"]
        updater.deploy()
        self.activate.assert_not_called()
        self.assertEqual(updater.current(updater.DEPLOYED), "old")

    def test_identical_images_do_not_reconnect_slack(self):
        self.prepare.return_value = {}
        updater.deploy()
        self.activate.assert_not_called()
        self.assertEqual(updater.current(updater.DEPLOYED), "new")

    def test_failed_health_check_rolls_back_and_avoids_a_restart_loop(self):
        self.verify.side_effect = [RuntimeError("disconnected"), None]
        with self.assertRaises(RuntimeError):
            updater.deploy()
        updater.deploy()
        self.assertEqual(self.activate.call_count, 2)
        self.activate.assert_called_with({"bot": "oldbot", "media": "oldmedia"})
        self.assertEqual(updater.current(updater.FAILED), "new")
        self.assertEqual(updater.current(updater.DEPLOYED), "old")
        self.assertFalse(updater.PENDING.exists())

    def test_recover_interrupted_switch(self):
        updater.record(
            updater.PENDING,
            json.dumps({"revision": "new", "images": {"bot": "oldbot"}}),
        )
        updater.deploy()
        self.activate.assert_called_once_with({"bot": "oldbot"})
        self.verify.assert_called_once_with({"bot": "oldbot"}, rollback=True)
        self.assertFalse(updater.PENDING.exists())
        self.prepare.assert_not_called()
