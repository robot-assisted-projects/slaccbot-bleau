import logging
import os
import threading
import time
import tomllib
from pathlib import Path
from urllib.parse import urlsplit

from slack_sdk import WebClient
from slack_sdk.http_retry.builtin_handlers import RateLimitErrorRetryHandler
from slack_sdk.socket_mode import SocketModeClient
from slack_sdk.socket_mode.response import SocketModeResponse

from . import activity
from .bot import Bot
from .changes import GitHub
from .reviews import ReviewPoller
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
    state = State(f"/state/{team}.sqlite")
    threading.Thread(target=state.maintain, daemon=True).start()
    bot = Bot(
        client,
        state,
        settings,
        team,
        auth["user_id"],
        github,
        slack_bot_id=auth.get("bot_id"),
        modifications_id=os.getenv("MODIFICATIONS_CHANNEL_ID", ""),
        troubleshooting_id=os.getenv("TROUBLESHOOTING_CHANNEL_ID", ""),
        support_pi=os.getenv("SUPPORT_PI") == "1",
    )
    socket = SocketModeClient(app_token=secret("slack_app"), web_client=client)

    def receive(connection, request):
        # A deployer that already holds the exclusive lock must not see a
        # freshly acknowledged event disappear during container replacement.
        with activity.claim():
            connection.send_socket_mode_response(
                SocketModeResponse(envelope_id=request.envelope_id)
            )
            try:
                if request.type == "events_api":
                    bot.handle(request.payload)
                elif request.type == "interactive":
                    bot.handle_action(request.payload, request.envelope_id)
            except Exception:
                state.history.service("event_dispatch", "failed")
                raise

    socket.socket_mode_request_listeners.append(receive)
    activity.connected(False)
    socket.connect()
    state.history.service("socket_connected", "success")
    logger.info("Connected to Slack Socket Mode")
    connected = True
    reviews = ReviewPoller(github, state) if github else None
    next_sync = 0
    while True:
        current = socket.is_connected()
        activity.connected(current)
        if current != connected:
            state.history.service(
                "socket_connected", "success" if current else "failed"
            )
            connected = current
        if reviews:
            reviews.schedule(bot.proposals)
        if time.monotonic() >= next_sync:
            try:
                with activity.claim():
                    bot.subscribe()
                state.history.service("channel_sync", "success")
            except Exception as exc:
                state.history.service("channel_sync", "failed")
                logger.warning("Channel sync failed (%s)", type(exc).__name__)
            next_sync = time.monotonic() + 3600
        time.sleep(60)


if __name__ == "__main__":
    main()
