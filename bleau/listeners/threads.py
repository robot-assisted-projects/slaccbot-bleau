"""Normalize public post links without doing I/O during event dispatch."""

import re

DOMAINS = ("threads.com", "threads.net")
HOST = "www.threads.com"
HOSTS = {prefix + domain for domain in DOMAINS for prefix in ("", "www.", "m.")}
POST = re.compile(r"/(?:(?:@|%40)\w[\w.]*/post|t)/([\w-]{1,64})/?", re.ASCII)
SHARE = re.compile(r"/share/([\w-]{1,128})/?", re.ASCII)


def embed(url):
    if url.netloc in HOSTS and (post := POST.fullmatch(url.path)):
        # The shortcode identifies the post even if the author changes handles.
        return f"https://{HOST}/t/{post[1]}/embed"


def match(url, config):
    if url.netloc in HOSTS and (share := SHARE.fullmatch(url.path)):
        # Share tokens are different from post shortcodes. Resolve after exclusions.
        return f"https://{HOST}/share/{share[1]}/"
    return embed(url)
