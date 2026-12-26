"""Shared limits for the downloader, its proxy, and the Slack upload path."""

# Slack calls one binary gigabyte "1 GB" in its upload dialog.
SLACK_GB = 1024**3
MAX_BYTES = SLACK_GB
MAX_SIZE_LABEL = f"{MAX_BYTES / SLACK_GB:g} GB"
CHUNK = 256 * 1024
DOWNLOAD_LIMIT = 10 * 60
TRANSFER_LIMIT = 20 * 60
IDLE_LIMIT = 90

# Allow for Reddit redirects and validation around the yt-dlp subprocess.
WORKER_TIMEOUT = DOWNLOAD_LIMIT + 120
# The worker may block while the bot requests a Slack URL or waits on Slack.
STREAM_WRITE_TIMEOUT = 4 * IDLE_LIMIT
