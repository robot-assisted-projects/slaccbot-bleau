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

    def link(self, context, url, trace):
        trace.step("posting")
        safe = url.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
        text = f"<{safe}>\n{HINT}"
        reply = post(self.client, context.channel, text, context.thread)
        self.state.save(context.channel, reply["ts"])
        return reply["ts"]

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

    def twitter_progress(self, context, post_id, ts=None):
        message = "⏳ Unrolling the Twitter thread…"
        blocks = twitter_messages.notice(message, HINT)
        text = f"{message}\n{HINT}"
        if ts:
            self.client.chat_update(
                channel=context.channel, ts=ts, text=text, blocks=blocks
            )
        else:
            reply = post(
                self.client, context.channel, text, context.thread, blocks=blocks
            )
            ts = reply["ts"]
            self.state.save(context.channel, ts, twitter=(context, post_id))
        return ts

    def twitter_failure(self, context, ts, post_id, reason):
        if not self.state.lookup(context.channel, ts):
            return
        message = f"{reason} <https://xnotme.com/i/status/{post_id}|Try xnotme>"
        self.client.chat_update(
            channel=context.channel,
            ts=ts,
            text=f"{message}\n{HINT}",
            blocks=twitter_messages.notice(
                message,
                HINT,
                url=f"https://x.com/i/status/{post_id}",
                retry=twitter_messages.RETRY_THREAD,
            ),
        )

    def twitter_thread(self, context, source_ts, post_id, trace, queue_videos=None):
        """Replace progress with page one. Older link reactions post separately."""
        channel = context.channel
        first = None
        uploads = []
        showing_progress = queue_videos is not None
        try:
            if not self.state.lookup(channel, source_ts):
                trace.step("stopped", "skipped", "source_deleted")
                return
            trace.step("fetching_thread")
            posts = fxtwitter.read(post_id)
            if not posts:
                if not self.state.lookup(channel, source_ts):
                    trace.step("stopped", "skipped", "source_deleted")
                    return
                message = "I couldn’t retrieve this Twitter thread."
                if queue_videos is None:
                    self.media_notice(
                        context,
                        f"{message} <https://xnotme.com/i/status/{post_id}|Try xnotme>",
                    )
                else:
                    showing_progress = False
                    self.twitter_failure(context, source_ts, post_id, message)
                trace.step("stopped", "failed", "thread_unavailable")
                return
            trace.step("posting")
            for page in twitter_messages.messages(
                posts, post_id, HINT, upload_videos=queue_videos is not None
            ):
                if first:
                    time.sleep(1)
                if not self.state.lookup(channel, first or source_ts):
                    trace.step("stopped", "skipped", "source_deleted")
                    return
                replace = source_ts if not first and queue_videos else None
                reply = self._post_twitter_page(context, page, replace)
                showing_progress = False
                ts = replace or reply["ts"]
                videos = (
                    (context, post_id, page.clips)
                    if queue_videos and page.clips
                    else None
                )
                if not self.state.save(
                    channel,
                    ts,
                    expanded_from=source_ts if not first else None,
                    twitter_tv=videos,
                ):
                    trace.step("stopped", "skipped", "source_deleted")
                    return
                if videos:
                    uploads.append((ts, page.clips))
                first = first or ts
            trace.step("posted", "success", reply_id=first)
        except Exception as exc:
            if showing_progress:
                if (
                    isinstance(exc, SlackApiError)
                    and exc.response["error"] == "message_not_found"
                ):
                    self.state.forget(channel, source_ts, None)
                    trace.step("stopped", "skipped", "source_deleted")
                    return
                # A failed fetch or rejected first page should not leave a
                # permanent loading indicator. Never post a second copy.
                try:
                    self.twitter_failure(
                        context,
                        source_ts,
                        post_id,
                        "I couldn’t finish unrolling this Twitter thread.",
                    )
                except Exception:
                    trace.step("notice_failed")
            trace.step(
                "stopped", "failed", "reply_failed" if not first else "partial_thread"
            )
            raise
        finally:
            self.state.release_twitter(channel, source_ts)
            for ts, clips in uploads:
                queue_videos(channel, ts, clips)

    def _post_twitter_page(self, context, page, replace):
        # Slack validates all remote images. If an avatar disappears, keep
        # the photos. If a photo fails too, offer its original URL.
        blocks = page.blocks
        for fallback in (None, False, True):
            if fallback is not None:
                retry = list(twitter_messages.without_images(blocks, photos=fallback))
                if retry == blocks:
                    continue
                blocks = retry
            try:
                if replace:
                    return self.client.chat_update(
                        channel=context.channel,
                        ts=replace,
                        text=page.text,
                        blocks=blocks,
                    )
                return post(
                    self.client,
                    context.channel,
                    page.text,
                    context.thread,
                    blocks=blocks,
                )
            except SlackApiError as exc:
                if exc.response["error"] != "invalid_blocks":
                    raise
                error = exc
        raise error

    def twitter_video_notice(
        self, context, source_ts, message, *, retry, notice_ts=None
    ):
        blocks = twitter_messages.notice(
            message, HINT, retry=twitter_messages.RETRY_VIDEO if retry else None
        )
        if notice_ts:
            if self.state.lookup(context.channel, notice_ts):
                self.client.chat_update(
                    channel=context.channel,
                    ts=notice_ts,
                    text=f"{message}\n{HINT}",
                    blocks=blocks,
                )
            return
        result = post(
            self.client,
            context.channel,
            f"{message}\n{HINT}",
            context.thread,
            blocks=blocks,
        )
        self.state.save(
            context.channel, result["ts"], video_retry_of=source_ts if retry else None
        )

    def twitter_tv(
        self, context, source_ts, post_id, trace, clips=None, notice_ts=None
    ):
        channel, thread = context.channel, context.thread
        first = None
        try:
            if not self.state.lookup(channel, source_ts):
                trace.step("stopped", "skipped", "source_deleted")
                return
            progress = self.state.twitter_tv_progress(channel, source_ts)
            # A pending Slack share can be checked without contacting FxTwitter.
            if clips is None and (
                not progress or any(not done and not file for _, file, done in progress)
            ):
                trace.step("fetching_thread")
                posts = fxtwitter.read(post_id, include_context=bool(progress))
                if not self.state.lookup(channel, source_ts):
                    trace.step("stopped", "skipped", "source_deleted")
                    return
                if not posts and not progress:
                    self.media_notice(
                        context,
                        "FxTwitter didn’t return a public thread, so I couldn’t look "
                        "for videos. Remove and re-add 📺 to retry later.",
                    )
                    trace.step("stopped", "failed", "thread_unavailable")
                    return
                clips = {}
                for number, item in enumerate(posts or [], 1):
                    for key, video in twitter_videos.labeled(item, number).items():
                        clips.setdefault(key, video)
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

            clips = clips or {}
            trace.metrics.update(
                videos_requested=len(progress),
                videos_uploaded=sum(done for _, _, done in progress),
            )
            failures = {}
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
                        url, caption = clips[clip]
                        file_id = self.video(
                            channel,
                            thread,
                            url,
                            child,
                            caption=caption,
                            tv_clip=(source_ts, clip),
                        )
                except UploadFailed as exc:
                    child.metrics["failed_stage"] = child.stage
                    reason = str(exc)
                    child.step("stopped", "failed", reason)
                except MediaFailure as exc:
                    reason = exc.reason
                    if exc.file_bytes is not None:
                        child.metrics["file_bytes"] = exc.file_bytes
                    outcome = (
                        "skipped"
                        if reason in {"no_output", "no_video", "too_large"}
                        else "failed"
                    )
                    child.step("stopped", outcome, reason)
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
                    continue
                failures[clip] = (reason, child.metrics)
            self._finish_twitter_tv(
                context, source_ts, trace, first, failures, notice_ts
            )
        except Exception:
            trace.step(
                "stopped", "failed", "reply_failed" if not first else "partial_media"
            )
            raise
        finally:
            self.state.release_twitter_tv(channel, source_ts)

    def _finish_twitter_tv(self, context, source_ts, trace, first, failures, notice_ts):
        channel = context.channel
        progress = self.state.twitter_tv_progress(channel, source_ts)
        if not progress:
            trace.step("stopped", "skipped", "source_deleted")
            return
        # A short or empty retry response must never erase an earlier failure.
        issues = []
        for index, (clip, file, done) in enumerate(progress, 1):
            if done:
                continue
            fallback = "share_unconfirmed" if file else "clip_missing"
            reason, metrics = failures.get(clip, (fallback, {}))
            issues.append((index, reason, metrics, file is not None))
        if not issues:
            self.state.consume_twitter_tv(channel, source_ts)
            if notice_ts:
                try:
                    self.twitter_video_notice(
                        context,
                        source_ts,
                        "Twitter video uploads confirmed.",
                        retry=False,
                        notice_ts=notice_ts,
                    )
                except Exception:
                    trace.step("notice_failed")
            trace.step("posted", "success", reply_id=first)
            return
        message, retry = twitter_messages.video_notice(len(progress), issues)
        self.twitter_video_notice(
            context, source_ts, message, retry=retry, notice_ts=notice_ts
        )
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
        if row:
            self._delete(row)

    def delete_message(self, channel, ts):
        row = self.state.lookup(channel, ts)
        if row and not row[2]:
            self._delete(row)

    def _delete(self, row):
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
