"""No Slack or GitHub access. All HTTP requests must traverse the public-only proxy."""

import http.client
import json
import os
import re
import ssl
from urllib.parse import urljoin

from bleau.links import parse, video_site

from .http_worker import run, serve

MAX_BYTES = 80 * 1024 * 1024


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


def has_video(path):
    # Uppercase V excludes cover art, thumbnails and attached pictures.
    streams = run(
        [
            "ffprobe",
            "-v",
            "error",
            "-protocol_whitelist",
            "file",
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


def download(data, tmp):
    url = parse(data["url"])
    if not url or url.scheme != "https" or not (site := video_site(url)):
        return None
    target = reddit_post(url) if site == "reddit" else url.geturl()
    if not target:
        return None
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
        "!is_live & !is_upcoming",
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
    try:
        run(
            args,
            180,
            env={"HOME": str(tmp), "TMPDIR": str(tmp), "PATH": os.environ["PATH"]},
        )
    except RuntimeError:
        # Includes posts without video, private posts and unavailable formats.
        return None
    path = tmp / "clip.mp4"
    if (
        path.is_symlink()
        or not path.is_file()
        or not 0 < path.stat().st_size <= MAX_BYTES
    ):
        return None
    if has_video(path):
        return path.read_bytes()
    return None


if __name__ == "__main__":
    serve(download, "video/mp4")
