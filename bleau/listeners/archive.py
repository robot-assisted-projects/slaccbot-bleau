from ..links import domain


def match(url, config):
    if url.path.strip("/") and any(domain(url, host) for host in config["publishers"]):
        # Avoid sending tokens, tracking parameters or fragments to archive.is.
        clean = url._replace(query="", fragment="").geturl()
        return f"https://archive.is/newest/{clean}"
