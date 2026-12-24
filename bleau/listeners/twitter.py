import re
from urllib.parse import urlsplit

from ..links import domain

POST = re.compile(
    r"/(?:(?:[a-z0-9_]{1,15}|i/web)/)?status(?:es)?/([1-9][0-9]{0,19})"
    r"(?:/(?:photo|video)/[1-4])?/?",
    re.ASCII | re.IGNORECASE,
)


def post_id(target):
    """Extract only the numeric post ID from a matched Twitter link."""
    if match := POST.fullmatch(urlsplit(target).path):
        return match[1]


def match(url, config):
    if domain(url, "twitter.com") or domain(url, "x.com"):
        return url._replace(scheme="https", netloc="xnotme.com").geturl()
