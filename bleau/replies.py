"""Only recorded listener replies accept deletion or expansion reactions."""

import time
from dataclasses import dataclass

from slack_sdk.errors import SlackApiError

from . import bluesky_messages, fxtwitter, twitter_messages, twitter_videos
from .services import MediaFailure, fetch_video
from .uploads import UploadFailed, upload

# Reserve two of Slack's 50 blocks for the post text and deletion hint.
PHOTOS_PER_PAGE = 48
HINT = "react with ❌ to delete this reply"
THREAD_HINT = "react with :thread: to post the Twitter thread to this Slack thread"
TV_HINT = "react with :tv: to download videos from this Twitter thread"


@dataclass(frozen=True)
class Clip:
    source_ts: str
    url: str
    caption: str = ""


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
                    self.client.reactions_add(channel=channel, timestamp=ts, name=name)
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

    def bluesky_thread(self, context, thread, trace):
        def fallback(blocks):
            trace.metrics["images_failed"] += sum(b["type"] == "image" for b in blocks)
            return bluesky_messages.photo_links(blocks)

        trace.step("posting")
        first = None
        clips = []
        for page in bluesky_messages.messages(thread, HINT):
            if first:
                time.sleep(1)
            try:
                reply = self._post_thread_page(
                    context.channel,
                    context.thread,
                    page.text,
                    page.blocks,
                    fallback=fallback,
                )
            except Exception:
                if not first:
                    raise
                # Keep the clips from pages that Slack already accepted.
                trace.metrics["partial_thread"] = True
                break
            ts = reply["ts"]
            self.state.save(context.channel, ts)
            first = first or ts
            trace.metrics["unavailable"] += page.unavailable
            clips.extend(Clip(ts, url, caption) for url, caption in page.videos)
        return first, clips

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
            progress = self.state.twitter_tv_progress(channel, source_ts)
            clips = {}
            # A pending Slack share can be checked without contacting FxTwitter.
            if not progress or any(not done and not file for _, file, done in progress):
                trace.step("fetching_thread")
                posts = fxtwitter.read(post_id)
                if not self.state.lookup(channel, source_ts):
                    trace.step("stopped", "skipped", "source_deleted")
                    return
                if not posts and not progress:
                    self.media_notice(
                        context,
                        "I couldn’t retrieve this Twitter thread. Try removing and "
                        "adding 📺 again later, or use the xnotme link above.",
                    )
                    trace.step("stopped", "failed", "thread_unavailable")
                    return
                clips = twitter_videos.clips(posts or [])
                if not progress and not clips:
                    self.media_notice(
                        context,
                        "I didn't find any downloadable videos in this Twitter thread.",
                    )
                    self.state.consume_twitter_tv(channel, source_ts)
                    trace.step("stopped", "skipped", "no_videos")
                    return
                if not progress:
                    progress = self.state.twitter_tv_progress(channel, source_ts, clips)

            trace.metrics.update(
                videos_requested=len(progress),
                videos_uploaded=sum(done for _, _, done in progress),
            )
            trace.step("posting")
            for index, (clip, outstanding, done) in enumerate(progress, 1):
                if not self.state.lookup(channel, source_ts):
                    trace.step("stopped", "skipped", "source_deleted")
                    return
                if done or (not outstanding and clip not in clips):
                    continue
                child = self.state.history.start(
                    context, "twitter_video", "video.twimg.com"
                )
                child.metrics["video_index"] = index
                try:
                    if outstanding:
                        child.step("checking_share")
                        uploaded = self.client.files_info(file=outstanding)["file"]
                        if uploaded.get("id") != outstanding or not self._share_ts(
                            channel, thread, uploaded
                        ):
                            child.step("stopped", "failed", "share_unconfirmed")
                            continue
                        self._save_upload(
                            channel, thread, uploaded, tv_clip=(source_ts, clip)
                        )
                        file_id = outstanding
                    else:
                        file_id = self.video(
                            channel,
                            thread,
                            clips[clip],
                            child,
                            tv_clip=(source_ts, clip),
                        )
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
                        "checking_share": "share_unconfirmed",
                        "downloading": "media_worker_failed",
                        "shared": "reply_tracking_failed",
                    }.get(child.stage, "listener_failed")
                    child.step("stopped", "failed", reason)
                else:
                    child.step("posted", "success", reply_id=file_id)
                    trace.metrics["videos_uploaded"] += 1
                    trace.progress()
                    first = first or file_id
            self._finish_twitter_tv(context, source_ts, trace, first)
        except Exception:
            trace.step(
                "stopped", "failed", "reply_failed" if not first else "partial_media"
            )
            raise
        finally:
            self.state.release_twitter_tv(channel, source_ts)

    def _finish_twitter_tv(self, context, source_ts, trace, first):
        channel = context.channel
        progress = self.state.twitter_tv_progress(channel, source_ts)
        if not progress:
            trace.step("stopped", "skipped", "source_deleted")
            return
        # A short or empty retry response must never erase an earlier failure.
        failed = sum(not file and not done for _, file, done in progress)
        uncertain = sum(file is not None for _, file, _ in progress)
        if not failed and not uncertain:
            self.state.consume_twitter_tv(channel, source_ts)
            trace.step("posted", "success", reply_id=first)
            return
        messages = []
        if failed:
            messages.append(
                "I couldn't upload the Twitter thread video."
                if len(progress) == 1
                else f"I couldn't upload {failed} of {len(progress)} Twitter thread videos."
            )
        if uncertain:
            messages.append(
                "Slack hasn't confirmed every upload. Check this thread. "
                "I'll check unconfirmed files again without sending another copy."
            )
        messages.append(
            "Remove and re-add 📺 to retry failed videos and check pending uploads."
            if failed
            else "Remove and re-add 📺 to check again."
        )
        self.media_notice(context, " ".join(messages))
        trace.step("incomplete", "failed", "partial_media", reply_id=first)

    def _post_thread_page(self, channel, thread, text, blocks, *, fallback=None):
        try:
            return post(self.client, channel, text, thread, blocks=blocks)
        except SlackApiError as exc:
            # A remote image can disappear before Slack validates it.
            if exc.response["error"] != "invalid_blocks":
                raise
            without_images = [b for b in blocks if b["type"] != "image"]
            if len(without_images) == len(blocks):
                raise
            retry = fallback(blocks) if fallback else without_images
            return post(self.client, channel, text, thread, blocks=retry)

    @staticmethod
    def _share_ts(channel, thread, uploaded):
        shares = uploaded.get("shares") or {}
        entries = (e for group in shares.values() for e in group.get(channel, []))
        return next((e["ts"] for e in entries if e.get("thread_ts") == thread), None)

    def _save_upload(self, channel, thread, uploaded, *, tv_clip=None):
        # Completion may return only a file ID, with shares appearing later.
        ts = self._share_ts(channel, thread, uploaded)
        self.state.save(channel, ts, uploaded["id"], tv_clip=tv_clip)

    def video(
        self, channel, thread, url, trace, *, threads=False, tv_clip=None, caption=""
    ):
        def record_share(file_id):
            self.state.twitter_tv_sharing(channel, *tv_clip, file_id)

        trace.step("downloading")
        stream = fetch_video(url, threads=True) if threads else fetch_video(url)
        with stream as media:
            uploaded = upload(
                self.client,
                media,
                channel,
                thread,
                f"{caption}\n{HINT}" if caption else HINT,
                trace,
                record_share=record_share if tv_clip else None,
            )
        trace.step("shared")
        self._save_upload(channel, thread, uploaded, tv_clip=tv_clip)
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
