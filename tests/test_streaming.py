"""Exercise HTTP over a local socket pair. No Slack traffic or external downloads."""

import http.client
import socket
import tempfile
import threading
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

from bleau.media_limits import (
    CHUNK,
    DOWNLOAD_LIMIT,
    MAX_BYTES,
    STREAM_WRITE_TIMEOUT,
    TRANSFER_LIMIT,
    WORKER_TIMEOUT,
)
from bleau.services import MediaFailure, fetch_video
from tests.test_bot import BotFixture
from workers import media
from workers.http_worker import make_handler


def sparse_clip(tmp, size):
    path = tmp / "clip.mp4"
    with path.open("wb") as file:
        file.write(b"HEAD")
        file.seek(size - 4)
        file.write(b"TAIL")
    return path


@contextmanager
def local_worker(handler, **options):
    request = make_handler(
        handler,
        "video/mp4",
        chunk_size=CHUNK,
        write_timeout=STREAM_WRITE_TIMEOUT,
        **options,
    )
    client_socket, server_socket = socket.socketpair()

    def handle_request():
        with server_socket:
            request(server_socket, ("localhost", 8080), None)

    with client_socket:
        client_socket.settimeout(5)
        thread = threading.Thread(target=handle_request, daemon=True)
        thread.start()
        connection = http.client.HTTPConnection("media", 8080)
        connection.sock = client_socket
        try:
            with patch(
                "bleau.services.http.client.HTTPConnection", return_value=connection
            ) as factory:
                yield factory
        finally:
            connection.close()
            thread.join(5)
            if thread.is_alive():
                raise AssertionError("worker did not release stream")


class StreamingTest(BotFixture):
    def test_full_limit_stream_and_cleanup(self):
        self.assertEqual(MAX_BYTES, 1_073_741_824)
        self.assertEqual(TRANSFER_LIMIT, 1200)
        self.assertEqual(DOWNLOAD_LIMIT, 600)
        self.assertGreater(WORKER_TIMEOUT, DOWNLOAD_LIMIT)
        paths = []

        def fake_download(args, timeout, **kwargs):
            self.assertEqual(timeout, DOWNLOAD_LIMIT)
            self.assertEqual(args[args.index("--max-filesize") + 1], str(MAX_BYTES))
            paths.append(sparse_clip(Path(kwargs["env"]["TMPDIR"]), MAX_BYTES))

        sent = 0
        largest = 0
        first = last = None

        def consume(chunk):
            # A recording mock here would retain the entire file.
            nonlocal sent, largest, first, last
            if not sent:
                first = chunk[:4]
            sent += len(chunk)
            largest = max(largest, len(chunk))
            last = chunk[-4:]

        self.connection.send = consume
        with (
            patch("workers.media.run", side_effect=fake_download),
            patch("workers.media.has_video", return_value=True),
            local_worker(media.download) as factory,
        ):
            self.send("https://youtu.be/synthetic")
        factory.assert_called_once_with("media", 8080, timeout=WORKER_TIMEOUT)
        self.assertEqual((first, last), (b"HEAD", b"TAIL"))
        self.assertEqual(sent, MAX_BYTES)
        self.assertEqual(largest, CHUNK)
        self.assertFalse(paths[0].parent.exists())
        self.client.files_getUploadURLExternal.assert_called_once_with(
            filename="video.mp4", length=sent
        )
        self.client.files_completeUploadExternal.assert_called_once()
        self.assertEqual(self.state.history.local("C")["recent"][0]["sent_bytes"], sent)

    def test_larger_than_limit_rejected_before_validation(self):
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch("workers.media.run"),
            patch("workers.media.has_video") as validate,
        ):
            sparse_clip(Path(tmp), MAX_BYTES + 1)
            with self.assertRaisesRegex(media.Rejected, "too_large"):
                media.download({"url": "https://youtu.be/synthetic"}, Path(tmp))
            validate.assert_not_called()

    def test_no_body_read_for_oversize_or_invalid_response(self):
        for size in [str(MAX_BYTES + 1), "0", "-1", "", "5,6"]:
            with (
                self.subTest(size=size),
                patch("bleau.services.http.client.HTTPConnection") as factory,
            ):
                response = (
                    factory.return_value.getresponse.return_value.__enter__.return_value
                )
                response.status = 200
                response.getheader.side_effect = {
                    "Content-Type": "video/mp4",
                    "Content-Length": size,
                }.get
                with self.assertRaises(
                    MediaFailure if size == str(MAX_BYTES + 1) else RuntimeError
                ):
                    with fetch_video("https://youtu.be/synthetic"):
                        self.fail("invalid stream exposed")
                response.read.assert_not_called()
                factory.return_value.close.assert_called_once()

    def test_oversize_reason_survives_missing_or_invalid_worker_size(self):
        for value in ("", "private", str(MAX_BYTES), "9" * 100, "661864904,123"):
            with (
                self.subTest(value=value),
                patch("bleau.services.worker_response") as worker,
            ):
                response = worker.return_value.__enter__.return_value
                response.status = 204
                response.getheader.side_effect = {
                    "X-Bleau-Reason": "too_large",
                    "X-Bleau-File-Bytes": value,
                }.get
                with self.assertRaises(MediaFailure) as error:
                    with fetch_video("https://video.twimg.com/clip.mp4"):
                        self.fail("invalid stream exposed")
                self.assertEqual(error.exception.reason, "too_large")
                self.assertIsNone(error.exception.file_bytes)
                response.read.assert_not_called()

    def test_truncated_stream_never_finalizes(self):
        with patch("bleau.services.http.client.HTTPConnection") as factory:
            response = (
                factory.return_value.getresponse.return_value.__enter__.return_value
            )
            response.status = 200
            response.getheader.side_effect = {
                "Content-Type": "video/mp4",
                "Content-Length": str(CHUNK + 4),
            }.get
            response.read.side_effect = [b"x" * CHUNK, b"end"]
            self.send("https://youtu.be/synthetic")
            self.assertEqual(
                [item.args[0] for item in response.read.call_args_list], [CHUNK, 4]
            )
            factory.return_value.close.assert_called_once()
        self.client.files_completeUploadExternal.assert_not_called()
        self.connection.close.assert_called_once()
        recent = self.state.history.local("C")["recent"][0]
        self.assertEqual(recent["reason"], "media_stream_failed")
        self.assertEqual(recent["sent_bytes"], CHUNK)

    def test_early_slack_failure_releases_worker_tempdir(self):
        paths = []

        def worker(data, tmp):
            paths.append(sparse_clip(tmp, MAX_BYTES))
            return paths[0]

        self.connection.send.side_effect = TimeoutError()
        with local_worker(worker):
            self.send("https://youtu.be/synthetic")
        self.assertFalse(paths[0].parent.exists())
        self.client.files_completeUploadExternal.assert_not_called()
        self.assertEqual(
            self.state.history.local("C")["recent"][0]["reason"], "socket_timeout"
        )
