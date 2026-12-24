"""The deletion capability is restricted to recorded listener replies."""

from slack_sdk.errors import SlackApiError

from .services import fetch_video
from .uploads import upload

HINT = "react with ❌ to delete this reply"


def post(client, channel, text, thread=None, *, blocks=None):
    return client.chat_postMessage(
        channel=channel,
        text=text,
        thread_ts=thread,
        unfurl_links=False,
        unfurl_media=False,
        **({"blocks": blocks} if blocks else {}),
    )


class Replies:
    def __init__(self, client, state, bot_id):
        self.client = client
        self.state = state
        self.bot_id = bot_id

    def link(self, channel, thread, url, trace, preview=None):
        trace.step("posting")
        safe = url.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
        text = f"<{safe}>\n{HINT}"
        blocks = None
        if preview:
            # Keep arbitrary post text out of mrkdwn and notification fallbacks.
            blocks = [
                {"type": "section", "text": {"type": "plain_text", "text": preview}},
                {"type": "section", "text": {"type": "mrkdwn", "text": text}},
            ]
        reply = post(self.client, channel, text, thread, blocks=blocks)
        self.state.save(channel, reply["ts"])
        return reply["ts"]

    def video(self, channel, thread, url, trace):
        trace.step("downloading")
        with fetch_video(url) as media:
            uploaded = upload(self.client, media, channel, thread, HINT, trace)
        trace.step("shared")
        # Completion may return only a file ID, with shares appearing later.
        shares = uploaded.get("shares") or {}
        entries = [e for group in shares.values() for e in group.get(channel, [])]
        ts = next((e["ts"] for e in entries if e.get("thread_ts") == thread), None)
        self.state.save(channel, ts, uploaded["id"])
        return uploaded["id"]

    def _find(self, item):
        if item.get("type") == "file":
            return self.state.lookup(file=item.get("file"))
        if item.get("type") != "message":
            return None
        channel, ts = item["channel"], item["ts"]
        if row := self.state.lookup(channel, ts):
            return row
        message = self.client.reactions_get(channel=channel, timestamp=ts).get(
            "message", {}
        )
        if message.get("user") != self.bot_id:
            return None
        for file in message.get("files", []):
            row = self.state.lookup(file=file["id"])
            if row and row[0] == channel and row[1] in (None, ts):
                return channel, ts, row[2]
        return None

    def delete(self, event):
        if (
            event.get("reaction") != "x"
            or event.get("item_user", self.bot_id) != self.bot_id
        ):
            return
        row = self._find(event["item"])
        if not row:
            return
        channel, ts, file = row
        if file:
            try:
                self.client.files_delete(file=file)
            except SlackApiError as exc:
                if exc.response["error"] != "file_not_found":
                    raise
        if ts:
            try:
                self.client.chat_delete(channel=channel, ts=ts)
            except SlackApiError as exc:
                if exc.response["error"] != "message_not_found":
                    raise
        self.state.forget(*row)
        self.state.history.removed(channel, file or ts)
