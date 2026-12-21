"""One request at a time, reachable only via the private Compose network."""

import json
import os
import signal
import subprocess
import sys
import tempfile
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path


class Rejected(Exception):
    """A fixed reason code only. Never include worker output."""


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


def serve(handler, content_type):
    class Request(BaseHTTPRequestHandler):
        timeout = 30

        def log_message(self, *args):
            pass  # Never log URLs, prompts, or request bodies.

        def do_GET(self):
            self.send_response(204 if self.path == "/health" else 404)
            self.end_headers()

        def do_POST(self):
            size = int(self.headers.get("Content-Length", "0"))
            if self.path != "/" or not 0 < size <= 512_000:
                return self.send_error(400)
            try:
                data = json.loads(self.rfile.read(size))
                with tempfile.TemporaryDirectory() as tmp:
                    result = handler(data, Path(tmp))
                    if result is None:
                        self.send_response(204)
                        result = b""
                    else:
                        self.send_response(200)
                    self.send_header("Content-Type", content_type)
                    self.send_header("Content-Length", str(len(result)))
                    self.end_headers()
                    self.wfile.write(result)
            except Rejected as exc:
                self.send_response(204)
                self.send_header("X-Bleau-Reason", str(exc))
                self.end_headers()
            except Exception as exc:
                print("Worker failed:", type(exc).__name__, file=sys.stderr)
                self.send_error(502)

    HTTPServer(("0.0.0.0", 8080), Request).serve_forever()
