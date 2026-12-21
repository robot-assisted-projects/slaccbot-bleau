"""Fixed worker endpoints. Never follow redirects or forward client credentials."""

import http.client
import json


class MediaFailure(Exception):
    KNOWN = {
        "rate_limited",
        "login_required",
        "access_denied",
        "timeout",
        "too_large",
        "no_video",
        "format_unavailable",
        "download_failed",
        "reddit_resolution_failed",
        "no_output",
        "validation_failed",
    }

    def __init__(self, reason):
        self.reason = reason if reason in self.KNOWN else "download_failed"
        super().__init__(self.reason)


def probe(host):
    client = http.client.HTTPConnection(host, 8080, timeout=1)
    try:
        client.request("GET", "/health")
        return (
            "reachable" if client.getresponse().status == 204 else "unexpected response"
        )
    except (OSError, http.client.HTTPException):
        return "busy or unreachable"
    finally:
        client.close()


def request_worker(host, data, limit, timeout=240):
    client = http.client.HTTPConnection(host, 8080, timeout=timeout)
    try:
        client.request(
            "POST", "/", json.dumps(data).encode(), {"Content-Type": "application/json"}
        )
        response = client.getresponse()
        if response.status == 204:
            if host == "media" and (code := response.getheader("X-Bleau-Reason")):
                raise MediaFailure(code)
            return None
        if (
            response.status != 200
            or not 0 < int(response.getheader("Content-Length", "0")) <= limit
        ):
            raise RuntimeError("invalid worker response")
        return response.read()
    finally:
        client.close()


def fetch_video(url):
    return request_worker("media", {"url": url}, 80 * 1024 * 1024)


def ask_pi(request, sources):
    result = request_worker("pi", {"request": request, "sources": sources}, 128_000)
    return json.loads(result)


def explain(evidence):
    result = request_worker("support", evidence, 16_384, timeout=55)
    return result.decode().strip() if result else ""
