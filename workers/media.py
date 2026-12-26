"""No Slack or GitHub access. All HTTP requests must traverse the public-only proxy."""

import http.client
import json
import os
import re
import ssl
import subprocess
import tempfile
from urllib.parse import urljoin

from bleau.links import bluesky_post, parse, video_site
from bleau.media_limits import CHUNK, DOWNLOAD_LIMIT, MAX_BYTES, STREAM_WRITE_TIMEOUT

from .http_worker import Rejected, run, serve
from .threads_video import download_mp4


def reddit_post(url):
    # Short and mobile share URLs redirect to /comments/. Never follow off-site.
    for _ in range(4):
        if video_site(url) != "reddit" or url.scheme != "https":
            return None
        if url.netloc == "redd.it":
            return "https://www.reddit.com/comments/" + url.path.split("/")[1]
        if url.netloc != "v.redd.it" and re.search(r"/comments/\w+", url.path):
            return url.geturl()
        conn = http.client.HTTPSConnection(
            "proxy", 8080, timeout=8, context=ssl.create_default_context()
        )
        conn.set_tunnel(url.netloc, port=443)
        try:
            conn.request("GET", url.path, headers={"User-Agent": "Mozilla/5.0"})
            response = conn.getresponse()
            if response.status not in (
                301,
                302,
                303,
                307,
                308,
            ) or not response.getheader("Location"):
                return None
            url = parse(urljoin(url.geturl(), response.getheader("Location")))
            if not url:
                return None
        finally:
            conn.close()
    return None


def has_video(path, *, require_mp4=False):
    # Uppercase V excludes cover art, thumbnails and attached pictures.
    streams = run(
        [
            "ffprobe",
            "-v",
            "error",
            "-protocol_whitelist",
            "file",
            # A CDN can label even a still image video/mp4. Require the MP4 demuxer.
            *(["-f", "mov"] if require_mp4 else []),
            "-select_streams",
            "V:0",
            "-show_entries",
            "stream=codec_type,width,height",
            "-of",
            "json",
            str(path),
        ],
        10,
    )
    return any(
        s.get("codec_type") == "video" and s.get("width") and s.get("height")
        for s in json.loads(streams)["streams"]
    )


def failure_reason(errors):
    errors.seek(0)
    text = errors.read(16384).lower()
    for code, clues in (
        ("rate_limited", (b"http error 429", b"too many requests")),
        (
            "login_required",
            (b"login required", b"log in to", b"sign in to", b"login is required"),
        ),
        ("access_denied", (b"http error 403", b"http error 401")),
        ("timeout", (b"timed out", b"timeout error")),
        ("too_large", (b"larger than max-filesize", b"larger than maximum")),
        (
            "no_video",
            (
                b"no video formats",
                b"does not contain video",
                b"no video could be found",
            ),
        ),
        ("format_unavailable", (b"requested format is not available",)),
    ):
        if any(clue in text for clue in clues):
            return code
    return "download_failed"


def download(data, tmp):
    try:
        source = data.get("source")
        direct_source = source if source in ("threads", "twitter") else None
        raw = data.get("url")
        url = parse(raw) if isinstance(raw, str) else None
        if direct_source or (url and url.netloc == "video.twimg.com"):
            path = tmp / "clip.mp4"
            download_mp4(raw, path, source=direct_source or "twitter")
            return _validated(path, require_mp4=True)
        path = _download(data, tmp)
        if path is None:
            return None
        return _validated(path, require_mp4=False)
    except (subprocess.TimeoutExpired, TimeoutError):
        raise Rejected("timeout") from None


def _download(data, tmp):
    raw = data.get("url")
    url = parse(raw) if isinstance(raw, str) else None
    if not url or url.scheme != "https":
        return None
    filters = "!is_live & !is_upcoming"
    if parts := bluesky_post(url):
        # The Bluesky extractor can also find videos in quotes and external cards.
        # Only accept the native video for the exact account and post we unrolled.
        did, key = parts
        target = f"https://bsky.app/profile/{did}/post/{key}"
        if not did.startswith("did:") or raw != target:
            return None
        extractors = "Bluesky"
        filters += f' & id = "{key}" & channel_id = "{did}"'
    else:
        site = video_site(url)
        if not site:
            return None
        target = reddit_post(url) if site == "reddit" else url.geturl()
        if not target:
            raise Rejected("reddit_resolution_failed")
        # Restrict Reddit to its native extractor, so text/image/external posts stop here.
        extractors = "Reddit" if site == "reddit" else "default,-generic"
    args = [
        "yt-dlp",
        "--ignore-config",
        "--no-plugin-dirs",
        "--no-cache-dir",
        "--proxy",
        "http://proxy:8080",
        "--js-runtimes",
        "node",
        "--no-playlist",
        "--playlist-items",
        "1",
        "--use-extractors",
        extractors,
        "--no-progress",
        "--quiet",
        "--max-filesize",
        str(MAX_BYTES),
        "--socket-timeout",
        "12",
        "--retries",
        "1",
        "--fragment-retries",
        "1",
        "--abort-on-unavailable-fragments",
        "--match-filters",
        filters,
        "-S",
        "res:720,vcodec:h264,acodec:aac",
        "-f",
        "bv*+ba/b/bv",
        "--merge-output-format",
        "mp4",
        "--remux-video",
        "mp4",
        "-o",
        str(tmp / "clip.%(ext)s"),
        "--",
        target,
    ]
    # Unlinked tmpfs file. Only a fixed code can leave the container.
    with tempfile.TemporaryFile(dir=tmp) as errors:
        try:
            run(
                args,
                DOWNLOAD_LIMIT,
                stderr=errors,
                env={"HOME": str(tmp), "TMPDIR": str(tmp), "PATH": os.environ["PATH"]},
            )
        except RuntimeError:
            raise Rejected(failure_reason(errors)) from None
    return tmp / "clip.mp4"


def _validated(path, *, require_mp4):
    if path.is_symlink() or not path.is_file() or not (size := path.stat().st_size):
        raise Rejected("no_output")
    if size > MAX_BYTES:
        raise Rejected("too_large", file_bytes=size)
    try:
        if has_video(path, require_mp4=require_mp4):
            return path
    except (RuntimeError, ValueError, KeyError):
        raise Rejected("validation_failed") from None
    return None


if __name__ == "__main__":
    serve(download, "video/mp4", chunk_size=CHUNK, write_timeout=STREAM_WRITE_TIMEOUT)
