"""Fixed worker endpoints. Never follow redirects or forward client credentials."""

import http.client
import json


def request_worker(host, data, limit):
    client = http.client.HTTPConnection(host, 8080, timeout=240)
    try:
        client.request(
            "POST", "/", json.dumps(data).encode(), {"Content-Type": "application/json"}
        )
        response = client.getresponse()
        if response.status == 204:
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
