from ..links import domain


def match(url, config):
    if domain(url, "twitter.com") or domain(url, "x.com"):
        return url._replace(scheme="https", netloc="xnotme.com").geturl()
