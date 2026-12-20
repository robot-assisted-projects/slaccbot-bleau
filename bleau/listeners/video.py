from ..links import video_site


def match(url, config):
    if video_site(url):
        return url._replace(scheme="https", fragment="").geturl()
