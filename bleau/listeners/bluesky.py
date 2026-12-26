from ..links import bluesky_post


def match(url, config):
    if parts := bluesky_post(url):
        actor, key = parts
        return f"https://bsky.app/profile/{actor}/post/{key}"
