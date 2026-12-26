"""One request at a time, reachable only via the private Compose network."""

import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path


class Rejected(Exception):
    """A fixed reason code and optional byte count. Never include worker output."""

    def __init__(self, reason, *, file_bytes=None):
        super().__init__(reason)
        self.file_bytes = file_bytes


def run(args, timeout, *, stdin=None, env=None, stderr=subprocess.DEVNULL):
    # Kill the whole process group on timeout, including ffmpeg/JS children.
    with subprocess.Popen(
        args,
        start_new_session=True,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=stderr,
        env=env,
    ) as process:
        try:
            output, _ = process.communicate(stdin, timeout=timeout)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            raise
        if process.returncode:
            raise RuntimeError(f"worker exit code {process.returncode}")
        return output


def make_handler(
    handler,
    content_type,
    *,
    chunk_size=64 * 1024,
    write_timeout=30,
    max_request_bytes=512_000,
):
    class Request(BaseHTTPRequestHandler):
        timeout = 30

        def log_message(self, *args):
            pass  # Never log URLs, prompts, or request bodies.

        def do_GET(self):
            self.send_response(204 if self.path == "/health" else 404)
            self.end_headers()

        def headers_for_body(self, length):
            self.send_response(200)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(length))
            self.end_headers()

        def do_POST(self):
            size = int(self.headers.get("Content-Length", "0"))
            if self.path != "/" or not 0 < size <= max_request_bytes:
                return self.send_error(400)
            started = False
            try:
                data = json.loads(self.rfile.read(size))
                with tempfile.TemporaryDirectory() as tmp:
                    result = handler(data, Path(tmp))
                    if result is None:
                        self.send_response(204)
                        self.end_headers()
                    elif isinstance(result, Path):
                        # Keep the temporary directory alive until the stream
                        # finishes or the consumer disconnects.
                        with result.open("rb") as source:
                            length = os.fstat(source.fileno()).st_size
                            self.connection.settimeout(write_timeout)
                            started = True
                            self.headers_for_body(length)
                            shutil.copyfileobj(source, self.wfile, length=chunk_size)
                    else:
                        started = True
                        self.headers_for_body(len(result))
                        self.wfile.write(result)
            except Rejected as exc:
                self.send_response(204)
                self.send_header("X-Bleau-Reason", str(exc))
                if str(exc) == "too_large" and type(exc.file_bytes) is int:
                    self.send_header("X-Bleau-File-Bytes", str(exc.file_bytes))
                self.end_headers()
            except Exception as exc:
                # A Slack rejection can cause the bot to close the stream early.
                if not started or not isinstance(
                    exc, (BrokenPipeError, ConnectionResetError)
                ):
                    print("Worker failed:", type(exc).__name__, file=sys.stderr)
                # A second HTTP response would corrupt a partially sent video.
                if started:
                    self.close_connection = True
                else:
                    self.send_error(502)

    return Request


def serve(handler, content_type, **options):
    request = make_handler(handler, content_type, **options)
    HTTPServer(("0.0.0.0", 8080), request).serve_forever()
