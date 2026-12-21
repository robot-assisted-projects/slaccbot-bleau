"""Shared limits for the downloader, its proxy, and the Slack upload path."""

MAX_BYTES = 500_000_000  # decimal MB
CHUNK = 256 * 1024
DOWNLOAD_LIMIT = 10 * 60
TRANSFER_LIMIT = 20 * 60
IDLE_LIMIT = 90

# Allow for Reddit redirects and validation around the yt-dlp subprocess.
WORKER_TIMEOUT = DOWNLOAD_LIMIT + 120
# The worker may block while the bot requests a Slack URL or waits on Slack.
STREAM_WRITE_TIMEOUT = 4 * IDLE_LIMIT
