from ..slack_links import parse_permalink


def match(url, config):
    if parsed := parse_permalink(url):
        channel, ts, thread_ts = parsed
        return f"{channel}:{ts}:{thread_ts}"
