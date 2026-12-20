import logging
import os
import threading
import tomllib
from pathlib import Path
from urllib.parse import urlsplit

from slack_sdk import WebClient
from slack_sdk.http_retry.builtin_handlers import RateLimitErrorRetryHandler
from slack_sdk.socket_mode import SocketModeClient
from slack_sdk.socket_mode.response import SocketModeResponse

from .bot import Bot
from .changes import GitHub
from .state import State

logger = logging.getLogger(__name__)


def secret(name):
    return (Path("/run/secrets") / name).read_text().strip()


def main():
    logging.basicConfig(level=logging.INFO)
    client = WebClient(token=secret("slack_bot"), timeout=90)
    client.retry_handlers.append(RateLimitErrorRetryHandler(max_retry_count=2))
    auth = client.auth_test()
    if urlsplit(auth["url"]).hostname != os.environ["SLACK_DOMAIN"] + ".slack.com":
        raise RuntimeError("Unexpected Slack workspace")
    team = auth["team_id"]
    settings = tomllib.loads(Path("listeners.toml").read_text())
    github = GitHub(secret("github")) if os.getenv("DRAFTS") == "1" else None
    bot = Bot(
        client, State(f"/state/{team}.sqlite"), settings, team, auth["user_id"], github
    )
    socket = SocketModeClient(app_token=secret("slack_app"), web_client=client)

    def receive(connection, request):
        connection.send_socket_mode_response(
            SocketModeResponse(envelope_id=request.envelope_id)
        )
        if request.type == "events_api":
            bot.handle(request.payload)

    socket.socket_mode_request_listeners.append(receive)
    socket.connect()
    logger.info("Connected to Slack Socket Mode")
    while True:
        try:
            bot.subscribe()
        except Exception as exc:
            logger.warning("Channel sync failed (%s)", type(exc).__name__)
        threading.Event().wait(3600)


if __name__ == "__main__":
    main()
