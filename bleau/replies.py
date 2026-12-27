"""Only recorded listener replies accept deletion or expansion reactions."""

import time
from dataclasses import dataclass

from slack_sdk.errors import SlackApiError

from . import (
    fxtwitter,
    preview_errors,
    preview_messages,
    twitter_messages,
    twitter_videos,
    video_errors,
)
from .preview_http import PublicReads
from .services import MediaFailure, fetch_video
from .thread_blocks import note_on_page, without_images
from .uploads import UploadFailed, upload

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
        self.twitter_reads = PublicReads()

    def link(self, context, url, trace):
        trace.step("posting")
        safe = url.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
        text = f"<{safe}>\n{HINT}"
        reply = post(self.client, context.channel, text, context.thread)
        self.state.save(context.channel, reply["ts"])
        return reply["ts"]

    def media_notice(self, context, message):
        reply = post(self.client, context.channel, f"{message}\n{HINT}", context.thread)
        self.state.save(context.channel, reply["ts"])

    def preview_pages(self, context, source_ts, pages, trace, *, photo_links):
        trace.step("posting")
        trace.metrics.update(unavailable=0, images_failed=0)
        clips = []
        for i, page in enumerate(pages):
            if i:
                time.sleep(1)
            if not self.state.lookup(context.channel, source_ts):
                return None
            try:
                reply = self._post_page(
                    context,
                    page,
                    None if i else source_ts,
                    trace=trace,
                    photo_links=photo_links,
                )
            except Exception as exc:
                if not i:
                    raise
                # Keep the clips from pages that Slack already accepted.
                trace.metrics["partial_thread"] = True
                trace.metrics["page_issue"] = preview_errors.slack_issue(exc)
                break
            ts = reply["ts"] if i else source_ts
            if not self.state.save(
                context.channel, ts, expanded_from=None if i else source_ts
            ):
                return None
            trace.metrics["unavailable"] += page.unavailable
            trace.metrics["pages_posted"] = i + 1
            clips.extend(Clip(ts, url, caption) for url, caption in page.clips.values())
        return clips

    def progress(self, context, decision, ts=None):
        message = {
            "twitter": "⏳ Unrolling the Twitter thread…",
            "bluesky": "⏳ Unrolling the Bluesky thread…",
            "threads": "⏳ Unrolling the Threads conversation…",
        }[decision.feature]
        is_twitter = decision.feature == "twitter"
        if is_twitter:
            blocks = twitter_messages.notice(message)
            text = message
        else:
            blocks = preview_messages.notice(message, HINT)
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
            self.state.save(
                context.channel,
                ts,
                twitter=(context, decision.target) if is_twitter else None,
                preview=None if is_twitter else (context, decision),
            )
        return ts

    def preview_failure(self, context, ts, decision, reason):
        if decision.feature == "twitter":
            return self.twitter_failure(context, ts, decision.target, reason)
        label = "Open on Bluesky" if decision.feature == "bluesky" else "Open embed"
        message = f"{reason} <{decision.target}|{label}>"
        self._failure_update(
            context, ts, message, preview_messages.notice(message, HINT, retry=decision)
        )

    def twitter_failure(self, context, ts, post_id, reason):
        post_path = f"/i/status/{post_id}"
        self._failure_update(
            context,
            ts,
            f"{reason} <https://xnotme.com{post_path}|Try xnotme>",
            twitter_messages.notice(
                reason,
                post_path=post_path,
                retry=twitter_messages.RETRY_THREAD,
            ),
            show_hint=False,
        )

    def _failure_update(self, context, ts, message, blocks, *, show_hint=True):
        """Keep errors on the progress reply, even if Slack rejects buttons."""
        channel = context.channel
        if not self.state.lookup(channel, ts):
            return
        fallback = f"{message}\n{HINT}"
        try:
            self.client.chat_update(
                channel=channel,
                ts=ts,
                text=fallback if show_hint else message,
                blocks=blocks,
            )
        except SlackApiError as exc:
            if exc.response.get("error") == "message_not_found":
                self.state.forget(channel, ts, None)
                return
            if exc.response.get("error") != "invalid_blocks":
                raise
            if self.state.lookup(channel, ts):
                self.client.chat_update(
                    channel=channel, ts=ts, text=fallback, blocks=[]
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
            issues = []
            posts = fxtwitter.read(post_id, requests=self.twitter_reads, issues=issues)
            if issues:
                trace.metrics["lookup_issues"] = issues
            if not posts:
                if not self.state.lookup(channel, source_ts):
                    trace.step("stopped", "skipped", "source_deleted")
                    return
                message = (
                    "I couldn’t retrieve this Twitter thread. "
                    + preview_errors.lookup(
                        "FxTwitter", issues[0] if issues else "unavailable"
                    )
                )
                if queue_videos is None:
                    self.media_notice(
                        context,
                        f"{message} <https://xnotme.com/i/status/{post_id}|Try xnotme>",
                    )
                else:
                    showing_progress = False
                    self.twitter_failure(context, source_ts, post_id, message)
                trace.step(
                    "stopped",
                    "failed",
                    "rate_limited"
                    if "rate_limited" in issues
                    else "thread_unavailable",
                )
                return
            trace.metrics.update(images_failed=0, unavailable=0)
            trace.step("posting")
            for page in twitter_messages.messages(
                posts,
                post_id,
                upload_videos=queue_videos is not None,
                issues=issues,
            ):
                if first:
                    time.sleep(1)
                if not self.state.lookup(channel, first or source_ts):
                    trace.step("stopped", "skipped", "source_deleted")
                    return
                replace = source_ts if not first and queue_videos else None
                reply = self._post_page(context, page, replace, trace=trace)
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
                trace.metrics["unavailable"] += page.unavailable
            notices = []
            if trace.metrics["images_failed"]:
                notices.append(preview_errors.image_failure("Twitter", links=True))
            if trace.metrics["unavailable"]:
                notices.append(preview_errors.unavailable_media("Twitter"))
            if notices and self.state.lookup(channel, first):
                trace.step("incomplete", "failed", "partial_media", reply_id=first)
                try:
                    self.media_notice(context, "\n".join(notices))
                except Exception:
                    trace.step(
                        "notice_failed", "failed", "partial_media", reply_id=first
                    )
            else:
                trace.step("posted", "success", reply_id=first)
        except Exception as exc:
            detail = (
                preview_errors.slack_failure(exc)
                if trace.stage == "posting"
                else "I couldn’t finish processing this Twitter thread. Trying again later may help."
            )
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
                        detail,
                    )
                except Exception:
                    trace.step("notice_failed")
            elif self.state.lookup(channel, first or source_ts):
                try:
                    message = (
                        "I couldn’t post the rest of this Twitter thread. "
                        if first
                        else ""
                    )
                    self.media_notice(context, message + detail)
                except Exception:
                    trace.step("notice_failed")
            trace.step(
                "stopped", "failed", "reply_failed" if not first else "partial_thread"
            )
            raise
        finally:
            self.state.release_expansion(channel, source_ts)
            for ts, clips in uploads:
                queue_videos(channel, ts, clips)

    def _post_page(self, context, page, replace, *, trace=None, photo_links=True):
        # Slack validates all remote images. If an avatar disappears, keep
        # the photos. If a photo fails too, offer its original URL.
        blocks = page.blocks
        message = page.text
        for fallback in (None, False, True):
            if fallback is not None:
                retry = list(
                    without_images(blocks, photos=fallback, photo_links=photo_links)
                )
                if retry == blocks:
                    continue
                if not fallback:
                    note = "Slack rejected the original layout, so I left out profile pictures. Retrying is unlikely to help."
                    note_on_page(retry, note)
                    message = f"{page.text}\n{note}"
                if fallback and trace:
                    trace.metrics["images_failed"] += sum(
                        b["type"] == "image" for b in blocks
                    )
                blocks = retry
            try:
                if replace:
                    return self.client.chat_update(
                        channel=context.channel,
                        ts=replace,
                        text=message,
                        blocks=blocks,
                    )
                return post(
                    self.client,
                    context.channel,
                    message,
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
            message, retry=twitter_messages.RETRY_VIDEO if retry else None
        )
        if notice_ts:
            if self.state.lookup(context.channel, notice_ts):
                self.client.chat_update(
                    channel=context.channel,
                    ts=notice_ts,
                    text=message,
                    blocks=blocks,
                )
            return
        result = post(
            self.client, context.channel, message, context.thread, blocks=blocks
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
            issues = []
            # A pending Slack share can be checked without contacting FxTwitter.
            if clips is None and (
                not progress or any(not done and not file for _, file, done in progress)
            ):
                trace.step("fetching_thread")
                posts = fxtwitter.read(
                    post_id,
                    include_context=bool(progress),
                    requests=self.twitter_reads,
                    issues=issues,
                )
                if issues:
                    trace.metrics["lookup_issues"] = issues
                if not self.state.lookup(channel, source_ts):
                    trace.step("stopped", "skipped", "source_deleted")
                    return
                if not posts and not progress:
                    self.media_notice(
                        context,
                        "I couldn’t look for Twitter videos. "
                        + preview_errors.lookup(
                            "FxTwitter", issues[0] if issues else "unavailable"
                        )
                        + " To retry, remove and re-add 📺.",
                    )
                    trace.step("stopped", "failed", "thread_unavailable")
                    return
                clips = {}
                for number, item in enumerate(posts or [], 1):
                    for key, video in twitter_videos.labeled(item, number).items():
                        clips.setdefault(key, video)
                    if quote := fxtwitter.quoted_post(item):
                        for key, video in twitter_videos.labeled(
                            quote, number, quoted=True
                        ).items():
                            clips.setdefault(key, video)
                if not progress and not clips:
                    detail = (
                        preview_errors.twitter_context(issues)
                        if issues
                        else "Retrying won’t help unless a public MP4 becomes available."
                    )
                    self.media_notice(
                        context,
                        f"I didn't find any downloadable videos in this Twitter thread. {detail}",
                    )
                    if not issues:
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
            context_note = preview_errors.twitter_context(
                trace.metrics.get("lookup_issues", ())
            )
            if notice_ts or context_note:
                try:
                    self.twitter_video_notice(
                        context,
                        source_ts,
                        f"Twitter video uploads confirmed. {context_note}".strip(),
                        retry=False,
                        notice_ts=notice_ts,
                    )
                except Exception:
                    trace.step("notice_failed")
            trace.step("posted", "success", reply_id=first)
            return
        message, retry = video_errors.video_notice("Twitter", len(progress), issues)
        if trace.metrics.get("lookup_issues"):
            message += "\n" + preview_errors.twitter_context(
                trace.metrics["lookup_issues"]
            )
        self.twitter_video_notice(
            context, source_ts, message, retry=retry, notice_ts=notice_ts
        )
        trace.step("incomplete", "failed", "partial_media", reply_id=first)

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
