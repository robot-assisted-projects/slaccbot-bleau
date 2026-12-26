from ..links import video_site


def match(url, config):
    host = url.netloc.removeprefix("www.").removeprefix("m.")
    if host != "video.twimg.com" and video_site(url):
        return url._replace(scheme="https", fragment="").geturl()
