"""Slack channel policy. Neither the question nor Pi can select a wider scope."""

MODIFICATIONS = "slaccbot-bleau-modifications"
TROUBLESHOOTING = "slaccbot-bleau-troubleshooting"


def internal_channel(info):
    return not any(
        info.get(key)
        for key in (
            "is_ext_shared",
            "is_pending_ext_shared",
            "is_archived",
            "is_im",
            "is_mpim",
        )
    )


class Channels:
    def __init__(self, client, modifications_id, troubleshooting_id):
        self.client = client
        self.modifications_id = modifications_id
        self.troubleshooting_id = troubleshooting_id

    def public(self):
        cursor = None
        while True:
            page = self.client.conversations_list(
                types="public_channel", exclude_archived=True, limit=200, cursor=cursor
            )
            yield from page["channels"]
            cursor = page.get("response_metadata", {}).get("next_cursor")
            if not cursor:
                return

    def public_ids(self):
        return [
            item["id"]
            for item in self.public()
            if item.get("is_private") is False and internal_channel(item)
        ]

    def route(self, channel):
        info = self.client.conversations_info(channel=channel)["channel"]
        name = info.get("name")
        if not name or not internal_channel(info):
            return None
        if channel == self.modifications_id or name == MODIFICATIONS:
            if name == MODIFICATIONS and self.modifications_id in ("", channel):
                return "modifications"
            return None
        if channel == self.troubleshooting_id or name == TROUBLESHOOTING:
            if (
                name == TROUBLESHOOTING
                and channel == self.troubleshooting_id
                and info.get("is_private") is False
            ):
                return "workspace"
            return None
        return "local"
