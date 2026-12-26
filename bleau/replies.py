"""Only recorded listener replies accept deletion or expansion reactions."""

import time

from slack_sdk.errors import SlackApiError

from . import fxtwitter, twitter_messages, twitter_videos
from .services import MediaFailure, fetch_video
from .uploads import UploadFailed, upload

# Reserve two of Slack's 50 blocks for the post text and deletion hint.
PHOTOS_PER_PAGE = 48
HINT = "react with ❌ to delete this reply"
THREAD_HINT = "react with :thread: to post the Twitter thread to this Slack thread"
TV_HINT = "react with :tv: to download videos from this Twitter thread"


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

    def link(self, context, url, trace, post_id=None):
        trace.step("posting")
        safe = url.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
        text = f"<{safe}>\n{HINT}"
        if post_id:
            text += f"\n{THREAD_HINT}\n{TV_HINT}"
        channel = context.channel
        reply = post(self.client, channel, text, context.thread)
        ts = reply["ts"]
        self.state.save(channel, ts, twitter=(context, post_id) if post_id else None)
        if post_id:
            for name, stage in (
                ("thread", "reaction_failed"),
                ("tv", "tv_reaction_failed"),
            ):
                try:
                    self.client.reactions_add(
                        channel=channel, timestamp=ts, name=name
                    )
                except Exception:
                    # The link is already live and members can still react manually.
                    trace.step(stage)
        return ts

    def threads_post(self, context, embed, trace):
        trace.step("posting")
        text = f"<{embed.url}>\n{HINT}"
        first = None
        for start in range(0, max(1, len(embed.images)), PHOTOS_PER_PAGE):
            if start:
                time.sleep(1)
            photos = embed.images[start : start + PHOTOS_PER_PAGE]
            blocks = []
            if not start and embed.text:
                blocks.append(
                    {
                        "type": "section",
                        "text": {"type": "plain_text", "text": embed.text},
                    }
                )
            blocks.extend(
                {"type": "image", "image_url": url, "alt_text": f"Threads photo {i}"}
                for i, url in enumerate(photos, start + 1)
            )
            if blocks:
                blocks.append(
                    {"type": "section", "text": {"type": "mrkdwn", "text": text}}
                )
            try:
                reply = post(
                    self.client, context.channel, text, context.thread, blocks=blocks
                )
            except SlackApiError as exc:
                if not photos or exc.response["error"] != "invalid_blocks":
                    raise
                trace.metrics["images_failed"] += len(photos)
                if start:
                    continue
                # Preserve the original text and link when Slack rejects a photo.
                fallback = [b for b in blocks if b["type"] != "image"]
                reply = post(
                    self.client, context.channel, text, context.thread, blocks=fallback
                )
            self.state.save(context.channel, reply["ts"])
            first = first or reply["ts"]
        return first

    def media_notice(self, context, message):
        reply = post(self.client, context.channel, f"{message}\n{HINT}", context.thread)
        self.state.save(context.channel, reply["ts"])

    def twitter_thread(self, context, source_ts, post_id, trace):
        channel, thread = context.channel, context.thread
        first = None
        try:
            if not self.state.lookup(channel, source_ts):
                trace.step("stopped", "skipped", "source_deleted")
                return
            trace.step("fetching_thread")
            posts = fxtwitter.read(post_id)
            if not posts:
                if self.state.lookup(channel, source_ts):
                    text = (
                        "I couldn’t retrieve this Twitter thread. Try removing and "
                        "adding 🧵 again later, or use the xnotme link above."
                    )
                    reply = post(self.client, channel, f"{text}\n{HINT}", thread)
                    self.state.save(channel, reply["ts"])
                trace.step("stopped", "failed", "thread_unavailable")
                return
            trace.step("posting")
            for text, blocks in twitter_messages.messages(posts, post_id, HINT):
                if first:
                    time.sleep(1)  # Pace successive replies to the same channel.
                if not self.state.lookup(channel, source_ts):
                    trace.step("stopped", "skipped", "source_deleted")
                    return
                reply = self._post_thread_page(channel, thread, text, blocks)
                self.state.save(
                    channel, reply["ts"], expanded_from=source_ts if not first else None
                )
                first = first or reply["ts"]
            trace.step("posted", "success", reply_id=first)
        except Exception:
            trace.step(
                "stopped", "failed", "reply_failed" if not first else "partial_thread"
            )
            raise
        finally:
            self.state.release_twitter(channel, source_ts)

    def twitter_tv(self, context, source_ts, post_id, trace):
        channel, thread = context.channel, context.thread
        first = None
        try:
            if not self.state.lookup(channel, source_ts):
                trace.step("stopped", "skipped", "source_deleted")
                return
            trace.step("fetching_thread")
            posts = fxtwitter.read(post_id)
            if not posts:
                if self.state.lookup(channel, source_ts):
                    text = (
                        "I couldn’t retrieve this Twitter thread. Try removing and "
                        "adding 📺 again later, or use the xnotme link above."
                    )
                    reply = post(self.client, channel, f"{text}\n{HINT}", thread)
                    self.state.save(channel, reply["ts"])
                trace.step("stopped", "failed", "thread_unavailable")
                return
            videos = twitter_videos.urls(posts)
            completed = sum(
                self.state.twitter_tv_done(channel, source_ts, url) for url in videos
            )
            trace.metrics.update(
                videos_requested=len(videos),
                videos_uploaded=completed,
            )
            if not videos:
                if not self.state.lookup(channel, source_ts):
                    trace.step("stopped", "skipped", "source_deleted")
                    return
                reply = post(
                    self.client,
                    channel,
                    "I didn't find any downloadable videos in this Twitter thread.\n"
                    + HINT,
                    thread,
                )
                self.state.save(channel, reply["ts"])
                self.state.consume_twitter_tv(channel, source_ts)
                trace.step("stopped", "skipped", "no_videos")
                return
            trace.step("posting")
            uploaded = 0
            for index, url in enumerate(videos, 1):
                if not self.state.lookup(channel, source_ts):
                    trace.step("stopped", "skipped", "source_deleted")
                    return
                if self.state.twitter_tv_done(channel, source_ts, url):
                    continue
                child = self.state.history.start(
                    context, "twitter_video", "video.twimg.com"
                )
                child.metrics["video_index"] = index
                try:
                    file_id = self.video(channel, thread, url, child)
                except UploadFailed as exc:
                    child.metrics["failed_stage"] = child.stage
                    child.step("stopped", "failed", str(exc))
                except MediaFailure as exc:
                    outcome = (
                        "skipped"
                        if exc.reason in {"no_output", "no_video", "too_large"}
                        else "failed"
                    )
                    child.step("stopped", outcome, exc.reason)
                except Exception:
                    reason = {
                        "downloading": "media_worker_failed",
                        "shared": "reply_tracking_failed",
                    }.get(child.stage, "listener_failed")
                    child.step("stopped", "failed", reason)
                else:
                    child.step("posted", "success", reply_id=file_id)
                    self.state.mark_twitter_tv(channel, source_ts, url)
                    uploaded += 1
                    trace.metrics["videos_uploaded"] = completed + uploaded
                    trace.progress()
                    first = first or file_id
            missing = len(videos) - completed - uploaded
            if missing:
                if len(videos) == 1:
                    notice = "I couldn't upload the Twitter thread video."
                else:
                    notice = (
                        f"I couldn't upload {missing} of {len(videos)} "
                        "Twitter thread videos."
                    )
                notice += (
                    " Remove and re-add the 📺 reaction to retry the failed videos."
                )
                if self.state.lookup(channel, source_ts):
                    reply = post(self.client, channel, f"{notice}\n{HINT}", thread)
                    self.state.save(channel, reply["ts"])
                trace.step("incomplete", "failed", "partial_media", reply_id=first)
            else:
                self.state.consume_twitter_tv(channel, source_ts)
                trace.step("posted", "success", reply_id=first)
        except Exception:
            trace.step(
                "stopped", "failed", "reply_failed" if not first else "partial_media"
            )
            raise
        finally:
            self.state.release_twitter_tv(channel, source_ts)

    def _post_thread_page(self, channel, thread, text, blocks):
        try:
            return post(self.client, channel, text, thread, blocks=blocks)
        except SlackApiError as exc:
            # A remote image can disappear before Slack validates it.
            if exc.response["error"] != "invalid_blocks":
                raise
            without_images = [b for b in blocks if b["type"] != "image"]
            if len(without_images) == len(blocks):
                raise
            return post(self.client, channel, text, thread, blocks=without_images)

    def _save_upload(self, channel, thread, uploaded):
        # Completion may return only a file ID, with shares appearing later.
        shares = uploaded.get("shares") or {}
        entries = [e for group in shares.values() for e in group.get(channel, [])]
        ts = next((e["ts"] for e in entries if e.get("thread_ts") == thread), None)
        self.state.save(channel, ts, uploaded["id"])

    def video(self, channel, thread, url, trace, *, threads=False):
        trace.step("downloading")
        stream = fetch_video(url, threads=True) if threads else fetch_video(url)
        with stream as media:
            uploaded = upload(self.client, media, channel, thread, HINT, trace)
        trace.step("shared")
        self._save_upload(channel, thread, uploaded)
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
