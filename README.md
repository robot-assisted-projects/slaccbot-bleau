# Slaccbot Bleau

A Slack Socket Mode bot with independent channel listeners and an optional, review-only Pi workflow. No inbound web server is required.

## Using the bot

| Trigger | Response in the original thread |
| --- | --- |
| Article on a configured publisher domain | Link to the newest available archive.is snapshot. The bot drops query strings and fragments and never submits a page to be archived. |
| Twitter or X post | The public conversation appears automatically, with inline photos and separate MP4 uploads in the same Slack thread. |
| Public Bluesky post | The public conversation appears with author bylines, reply targets, inline photos and separate MP4 uploads. |
| Public Threads post | The available conversation with inline photos and separate video uploads, or a preview of the shared post if the conversation is unavailable. |
| Supported video post | An MP4 file uploaded directly to Slack. Reddit posts must contain Reddit-hosted video. |

Twitter, Bluesky and Threads previews show a public **↳ Quoted post** beneath the commentary when the source includes one. The quote has its own author, timestamp, indented text and photos when available. Quoted videos upload in the same Slack thread with a source caption. The bot shows one level of quotes without fetching another conversation or changing the reply order and post count. Hidden or deleted quotes may be unavailable. The Threads HTML fallback shows a quote only when the embed marks it separately.

### Twitter and X

Paste a Twitter/X post link to read the conversation in Slack. Slaccbot immediately replies **⏳ Unrolling the Twitter thread…** and replaces that reply with the conversation or a retry notice. Delete the progress reply to cancel. Additional pages and videos follow in the same thread, so you can read the posts while videos download. No reaction is needed.

Slaccbot sends numeric post IDs to [FxTwitter](https://docs.fxembed.com/api/twitter/operations/2threadid/). It displays each author’s available profile picture, name, handle and local post time. Replies identify the person they address. Dividers separate the posts and **Shared post** marks the link you pasted. Each author’s handle links to that post on X. **View on xnotme** opens the shared post on xnotme.com. **Delete** removes just that Slack reply and cancels its queued videos. Already uploaded files can be removed individually with ❌.

For a reply, Slaccbot starts with the earliest available post and includes the connected threads of the authors in the exchange. It skips other people’s side conversations and stops where an author’s self-replies branch. Each unroll uses at most four FxTwitter requests and four Slack messages for the text and photos. If the conversation is too long, the bot keeps the shared post in view and flags the cutoff. The Slack copy is a snapshot and does not follow later edits or deletions on X.

The bot automatically uploads distinct videos from the displayed posts, including earlier replies, with a caption linking each clip to its source. It uses the same FxTwitter data for text and video. The media worker accepts direct MP4s from video.twimg.com, enforces a 1 GB limit and a 10-minute download limit, and checks for a video stream with ffprobe. Private, deleted or unavailable posts and unsupported media may be missing.

If FxTwitter cannot retrieve the conversation, the bot offers **Retry thread** and a fallback xnotme link. Non-post X links still get the xnotme link. Video failures are explained in the thread. **Retry videos** appears for temporary failures or an unconfirmed Slack upload. The bot checks the saved Slack file ID before retrying an uncertain upload, skips successful clips and keeps the original list even if a later response omits a clip. Existing 🧵 and 📺 controls on older link replies continue to work.

### Bluesky

Paste a `bsky.app/profile/…/post/…` link, including one from the middle of an exchange. Slaccbot replaces **⏳ Unrolling the Bluesky thread…** with the conversation or a link and **Retry thread**. The earliest available post comes first. Each byline links to its post and shows the author’s available name, avatar and local post time. Reply labels identify the parent, including its number when another post comes between them. **Shared post** marks the link you pasted.

Slaccbot follows the [public reply chain](https://bsky.network/docs/bluesky-api/viewing-threads/) across authors and includes connected self-replies until they branch. It skips side conversations and external video cards. Deleted or hidden posts can interrupt the chain. The bot keeps the shared post in view across up to four Slack messages. If Slack rejects a photo, the bot offers a link to it. Each distinct native video from a displayed post gets a separate upload with the post number and author.

The bot uses [Bluesky’s cached public API](https://bsky.network/docs/rate-limits/) without signing in. One request usually supplies the conversation. If an earlier author received multiple replies and the response omitted them, the bot can make one smaller request at the nearest such exchange to look for that author’s continuation. It keeps the original conversation if that check fails. Video downloads use yt-dlp’s Bluesky extractor through the proxy and make separate requests.

### Threads

The bot accepts `/@handle/post/…`, `/t/…` and `/share/…` links on threads.com and threads.net. It strips tracking parameters. A short share link needs one HEAD request to identify the post first. If that fails, the bot explains why and suggests a direct post link without repeating the share token or redirect destination. It replaces **⏳ Unrolling the Threads conversation…** with the available posts, earliest first. Bylines link to each post, reply labels identify the parent and **Shared post** marks the link you pasted. **Open embed** opens the public preview.

Slaccbot sends the post shortcode to [FxEmbed’s conversation API](https://api.fxembed.com/2/openapi.json) without cookies or credentials. The first request asks for earlier context and up to five replies. FxEmbed can show the last post in a series as a reply to the first. When there’s a single continuation by the same author, Slaccbot checks its parents and works backward to recover missing posts. It also looks for earlier posts when you share a link from the middle of a series.

Each conversation gets up to four FxEmbed requests in total, including one possible retry after a temporary service error. Follow-ups ask for up to ten replies for more context. Slaccbot skips side conversations and extra result pages, and stops where the author’s replies branch. If it can’t connect the sequence, it keeps the available posts and marks the gap. It reuses previews for 30 seconds in memory.

If the bot can’t get the shared post from FxEmbed, it tries the public Threads embed once and explains why only that post is shown. Each service has its own cooldown. If neither source works, the bot explains both failures and offers an embed link and **Retry preview**.

Photos appear inline with available alt text. The bot keeps the shared post in view across up to four Slack messages. The media worker downloads distinct MP4s from displayed posts separately through the proxy, accepting only cdninstagram.com or fbcdn.net. Captions link to each source post. Signed media links can expire.

### Preview controls and limits

Twitter, Bluesky and Threads explain failures in the original Slack thread. A failed lookup normally replaces the progress message. A partial result keeps the available posts and explains what is missing. A timeout or a busy queue may clear on its own. For rate limits, wait before retrying. Restricted posts, file size limits and missing Slack permissions usually require a change before retrying will help. If Slack can’t accept a notice or the notification queue is full, the failure is recorded in diagnostics.

Video notices group similar problems and identify affected clips. Check the thread before retrying an upload that Slack hasn’t confirmed. **Retry videos** on Twitter checks previous uploads. On Bluesky and Threads, sharing the link again starts a new preview and can duplicate successful uploads. A download rate limit on either site stops the remaining clips and pauses downloads from that service for a minute. Other video failures leave the preview in place while the bot tries the remaining clips. Videos follow the usual 1 GB limit and ffprobe checks.

**Delete** or ❌ cancels a pending preview or removes one reply and cancels its queued clips. For public lookups on all three sites, the bot shares simultaneous requests for the same resource, respects **Retry-After** on rate limits and pauses for a minute if a 429 response gives no delay. Retries are manual.

Anyone can react with ❌ (`:x:`) to delete a listener reply. Twitter replies with a **Delete** button omit the reaction hint. Uploaded files and plain-text replies still include it. The bot only deletes messages and files it recorded as listener replies. PR announcements and user messages are excluded.

Any workspace member can mention **@Slaccbot Bleau** in **#slaccbot-bleau-modifications** with a request such as “Add another publisher to the archive listener”. Use a real Slack mention. The bot acknowledges in the thread and posts the resulting draft PR link in the same channel. **Do not send secrets.** Pi sends the request and selected repository files to DeepSeek. Proposed code is public. DMs are reserved for future use and currently do nothing.

### Ask Pi to revise a pull request

Members of **robot-assisted-projects** can open a Slaccbot PR on GitHub, choose **Files changed → Review changes → Request changes** and submit a summary, inline comments or both. Review the latest commit. Pi receives the reviewer's feedback and the editable files at that commit through DeepSeek. Keep secrets out of reviews. Ordinary comments, approvals and reviews from outside the organization do not trigger Pi.

Slaccbot checks about once a minute when the proposal queue is available. It groups pending requests for the same commit. Look for a new commit on the **same PR**. Slaccbot sends no extra Slack message. To iterate, submit a new change request on the updated commit. Only @fine-fiddle can give the required owner approval.

### Ask what happened

Mention **@Slaccbot Bleau** in an internal channel the bot has joined. A mention goes to a single handler, so links in a question won't trigger another download. Answers appear in the thread.

After Slaccbot answers, **the same member can reply in that thread without tagging it again** for 24 hours after the latest answer. The original scope carries forward, so a channel-wide question stays channel-wide in its reply thread. Other members can start their own exchange with a mention. Messages addressed to someone else, broadcasts and bare links do not trigger automatic follow-ups. Ordinary listener replies and PR acknowledgements never open a troubleshooting conversation. Code requests still require an explicit mention in **#slaccbot-bleau-modifications**.

| Where you ask | What the bot can use | Example question |
| --- | --- | --- |
| In a thread in an ordinary channel | That thread's recorded activity | Why didn't this video upload? |
| At the top level in an ordinary channel, including a private one | Recent activity in that channel alone | Have Instagram downloads failed here lately? |
| **#slaccbot-bleau-troubleshooting** | Aggregates across internal public channels and worker connectivity checks | What percentage of video attempts failed over the last 24 hours? |
| **#slaccbot-bleau-modifications** | Draft PR workflow only | Use the troubleshooting channel for questions. |

The bot chooses scope before calling Pi and checks the channel again before posting. Global reports omit per-message traces, channel names, identifiers, private and externally shared activity. They include service events, such as a failed channel sync. Checks indicate whether a worker responds locally. A busy worker may time out, and a responsive worker can still encounter a blocked website.

With the Pi overlay, a separate tool-free worker sends DeepSeek the current question, bot behavior, configured publisher domains and a bounded report. It has no checkout, Slack or GitHub credentials, database, or access to the proposal worker. The bot replaces Slack references, HTTP links and common token formats in questions. **Leave out secrets and sensitive content.** For a follow-up, Slaccbot requests the thread segment containing that member’s previous question and the bot’s answer. Only that pair, matched by author and exact timestamps and sanitized again, can go to the model. It skips edited or missing pairs and ignores intervening messages. Reports include up to 80 groups and, for local questions, the latest 12 traces. Feature totals cover the full available window. Failure percentages exclude skips and pending jobs. When Pi is disabled or unavailable, the bot returns a local summary. Questions have a separate limit of 1,500 characters, one per member every 15 seconds and 60 per workspace per hour.

### Diagnostic retention

SQLite records channel and thread keys, known site labels, listener decisions, step timings, outcomes and fixed reason codes. For example, a video trace can show the wait for the download worker, the transfer to Slack and a later deletion by reaction. Unknown sites use a generic label. The history excludes message bodies, full URLs, usernames, questions, answers, media, raw worker output and exception text.

For uploads, a trace distinguishes getting an upload URL, connecting, sending the bytes, waiting for Slack’s receipt and sharing the file in the thread. It records file size, progress every 4 MiB, and recognized Slack or HTTP errors. A transfer has up to 20 minutes to send the file, with a 90-second limit per 256 KiB chunk. Sent bytes measure progress on the server. Only Slack can confirm the post. A timeout during the final share can leave the result uncertain, so the bot avoids automatic reposts. Global failure reports contain grouped averages. Earlier records without error codes can support a likely explanation based on timing alone.

Queries exclude records exactly 24 hours after arrival. Startup and a once-per-minute cleanup remove expired rows even during idle periods. No older messages are backfilled. Separate bookkeeping keeps event IDs for 24 hours, rate-limit entries for one hour, and listener reply identifiers until deletion so ❌ still works later. To recognize follow-ups across restarts, the bot keeps the channel, thread, member, scope and last question and answer timestamps for 24 hours after the latest answer. It stores no conversation text. The 24-hour window applies to this installation's diagnostics. Slack posts and data sent to DeepSeek have their own retention policies.

For a pending Bluesky or Threads preview, the bot keeps the Slack reply and parent identifiers, public reporting flag, listener and site labels, and a hash of the normalized target. A retry button can request only that target. The bot clears the retry record when it delivers the first page or deletes the reply.

For Twitter retries, Slaccbot keeps the post ID, Slack reply and parent identifiers, public reporting flag and any retry notice identifier. Video bookkeeping includes hashes of the original clip paths, completion status and Slack file IDs awaiting confirmation. Pending actions survive restarts until completed or the source reply is deleted by the bot. SQLite stores no tweet text, profile names, media URLs or media.

The Compose stack disables Docker's separate container logs. Use `docker compose exec bot python -m bleau.status` for a read-only summary grouped by feature, outcome and reason, with last occurrence in UTC and count. Use `docker compose ps` for container state.

## Install the Slack app

1. Open [Slack apps](https://api.slack.com/apps), choose **Create New App → From a manifest**, select the workspace and paste [slack-manifest.json](slack-manifest.json). For an existing app, update **App Manifest** and reinstall to grant changed scopes.
2. Install the app to the workspace. Save the bot token (`xoxb-`) and create an app-level token (`xapp-`) with `connections:write` under **Basic Information**. See the [Slack Socket Mode guide](https://docs.slack.dev/tools/python-slack-sdk/socket-mode/).
3. Create **#slaccbot-bleau-modifications** and **#slaccbot-bleau-troubleshooting** as internal public channels. The bot joins visible public channels at startup, every hour and when created. Invite it to [private channels](https://docs.slack.dev/reference/scopes/groups.history/) and any [public channels](https://docs.slack.dev/reference/scopes/channels.history/) where automatic joining is restricted. Only channels the app has joined deliver messages.
4. On the Linux host, use Docker Engine and Compose with support for isolated internal bridge networks and `!override`. Tested with Engine 29 and Compose 5. Copy `.env.example` to `.env` if absent. Set `SLACK_DOMAIN` to just the workspace subdomain. Startup checks the domain against Slack's response. Copy each channel ID from Slack's channel details into `MODIFICATIONS_CHANNEL_ID` and `TROUBLESHOOTING_CHANNEL_ID`. Keep the names above. Global reports require both the ID and name to match. Older installs with no modifications ID keep the original name check for PRs.
5. From the project directory run the following commands. The prompts are hidden. Press Enter to skip the two optional proposal credentials.

```sh
python3 scripts/set-secrets.py
docker compose up -d --build
docker compose exec bot python -m bleau.status
```

The helper writes individual Compose secret files inside a private, Git-ignored `secrets/` directory. Keep that directory mode 0700. Files are readable by the unprivileged container UID via individual read-only mounts. Recreate the affected services after rotating credentials. The base stack runs all five listeners without Pi or GitHub.

### Slack permissions

For an existing installation, keep **Socket Mode** enabled and turn on **Interactivity** under **Interactivity & Shortcuts** in the [Slack app settings](https://api.slack.com/apps). Save the change. Socket Mode receives button clicks without a public Request URL. Automatic unrolling and uploads work independently of the buttons.

The manifest uses bot scopes only. Channels and private groups provide message events and channel metadata. The bot also uses public channel joining, chat posting and deletion, file uploads and deletion, and DM events. It uses `reactions:read` for member reactions. It uses `files:read` to [check uncertain video shares](https://docs.slack.dev/reference/methods/files.info/) by file ID. It recognizes mentions in ordinary channel message events to avoid double processing.

The following extra permissions are reserved for future features. Granting a scope authorizes the bot to use it now, even before a feature is written. Register any new slash commands or events separately in the manifest.

| Scopes | Capability |
| --- | --- |
| `app_mentions:read`, `commands` | Dedicated mention events, shortcuts and slash commands |
| `im:read`, `im:write` | Inspect DM conversation metadata and open DMs |
| `users:read`, `emoji:read` | Look up workspace profiles and custom emoji |
| `reactions:write` | Add or remove bot reactions |
| `pins:read`, `bookmarks:read` | Retrieve pins and channel bookmarks |

## Enable Pi for change proposals and troubleshooting

1. From [repository rulesets](https://github.com/robot-assisted-projects/slaccbot-bleau/settings/rules), import [owner-ruleset.json](owner-ruleset.json). Verify **Active**, target `main`, an empty bypass list, required code owner review and dismissal of stale approvals. Alternatively, run the following **once as a repository administrator** from a trusted checkout.

```sh
gh api --method POST repos/robot-assisted-projects/slaccbot-bleau/rulesets --input owner-ruleset.json
```

2. Keep [CODEOWNERS](.github/CODEOWNERS) on `main` with only `* @fine-fiddle`. That account must retain write access. Other reviewers can comment or submit reviews, but only @fine-fiddle can satisfy the [required owner approval](https://docs.github.com/en/repositories/managing-your-repositorys-settings-and-features/customizing-your-repository/about-code-owners). Mark the draft ready for review before approval. Admins can change repository settings.
3. As **robot-assistant**, issue a fine-grained GitHub token restricted to this repository with **Contents** and **Pull requests** read/write, plus default metadata read. Do not grant administration or workflow permissions. Create a dedicated DeepSeek API key for Pi. The Pi workers use the [DeepSeek API](https://api-docs.deepseek.com/quick_start/pricing/) and default to `deepseek-flash`. This alias follows the current Flash release. Both proposals and troubleshooting use high reasoning.
4. Enter the two new secrets, skipping existing values. Start the combined stack.

```sh
python3 scripts/set-secrets.py
docker compose -f compose.yaml -f compose.pi.yaml up -d --build --force-recreate
```

To switch models later, set `PI_MODEL` in `.env` to another DeepSeek model ID supported by Pi, such as `deepseek-v4-pro`. Recreate both Pi workers to apply the change. Keep the API key in `secrets/model_key`.

```sh
docker compose -f compose.yaml -f compose.pi.yaml up -d --no-deps --force-recreate pi support
```

The bot checks the robot identity, owner file, owner access and [active rules on main](https://docs.github.com/en/rest/repos/rules#get-rules-for-a-branch) before asking Pi and again before publishing. It pauses if GitHub hides the bypass list, if the robot has an exception or if an unrecognized exception is present. The bot creates a fresh `bleau/` branch and a draft PR. It never approves, merges, restarts or deploys proposals. Requests are limited to 3,000 characters, one per member every five minutes and twelve per hour overall.

Pi has up to one hour to generate each proposal, in addition to queue time and GitHub checks. It handles one proposal at a time. The bot accepts up to 80 editable source files totaling 1 MB (1,000,000 UTF-8 bytes) per draft or revision, before JSON encoding. If drafting fails, Slack reports the failed step. Diagnostics record stage timings and a fixed reason without storing the request or generated code. If publication is uncertain, check GitHub before retrying.

A separate troubleshooting worker handles one question at a time. It has up to ten minutes per answer once generation starts. If it times out, the bot returns a local summary and records `support_timeout`.

### How revisions work

The same Pi configuration enables review polling. No inbound webhook or organization directory access is needed. Slaccbot accepts only submitted `CHANGES_REQUESTED` reviews that GitHub identifies as [organization member reviews](https://docs.github.com/en/graphql/reference/issues#commentauthorassociation) (`MEMBER`). It checks open PRs by `robot-assistant` from its generated `bleau/` branches in this repository targeting `main`, including existing drafts. It reads [inline comments belonging to the review](https://docs.github.com/en/rest/pulls/reviews#list-comments-for-a-pull-request-review) from that reviewer alone. Combined feedback is limited to 32,000 bytes of JSON.

Revisions use the same editable paths and validation as new drafts. Slaccbot rechecks the review, membership designation, PR and branch protections before publishing. If someone edits or dismisses a pending review, the bot discards work based on the old feedback. A [conditional commit](https://docs.github.com/en/graphql/reference/commits#createcommitonbranch) requires the reviewed commit to still be the branch tip. Pi cannot approve, merge or push to `main`.

SQLite retains completed review IDs across restarts to prevent duplicate work. The status command reports `review_poll` health on startup, hourly and on failures, plus a `revision` outcome for each attempt. If Pi returns no usable edits or publication fails, check the PR and submit a fresh review to retry. The bot stores no review text.

### Optional direct pushes from the trusted host

Keep the default rules above until you have a separate credential for direct maintenance. Slack proposals always go through a draft PR and require @fine-fiddle to review. Never give `robot-assistant`, a team, a repository role or the Slack token a bypass.

1. Install the version of the bot that understands the deploy-key exception. Import [main-history-ruleset.json](main-history-ruleset.json) as a second active ruleset with no bypass entries. This always blocks force pushes and deletion of `main`, even for the maintenance key.
2. Check [Deploy keys](https://github.com/robot-assisted-projects/slaccbot-bleau/settings/keys) before granting an exception. GitHub grants the exception to the [deploy key actor type](https://docs.github.com/en/rest/repos/rules), so **every writable deploy key on this repository** could push directly. Use this option only when the trusted host has the sole writable key.
3. Keep a unique SSH private key outside the checkout, containers and build contexts. Register its public key on this repository alone with write access. In the **Slaccbot Bleau owner approval** ruleset, add only **Deploy keys** with **Always allow**. Leave the branch history ruleset unchanged.
4. Use that key only for ordinary fast-forward pushes of work requested directly by the owner. Keep the commit author as `robot-assistant`. Never use the key to publish Slack suggestions or merge their branches. Anyone with the private key can push, so protect access to the host.

To revoke direct pushes, remove the deploy key exception and delete the maintenance key from GitHub. The original Slack review workflow continues with an empty bypass list.

## Automatic deployment on the trusted server

Once enabled, merging into `main` is the last manual step for an approved PR. Direct pushes to `main` also trigger deployment. Drafts, reviews and pushes to other branches have no effect. Only the newest tip is needed if several pushes arrive together.

The systemd timer checks the public repository every minute using a separate bare repository. It builds from a Git archive and tests the candidate in a disposable container with no network, host mounts or credentials. It checks for a newer tip before switching. Only services whose image IDs changed are replaced. A failed build or test leaves the running containers alone.

The bot holds a shared lock for event dispatch and for each queued or active job, including Pi requests and uploads. The updater waits for a quiet interval and takes an exclusive lock for the switch. On the first upgrade from an older bot, it checks recent activity, pending diagnostics and worker availability. Replacing the bot briefly reconnects Slack. After a switch, the updater checks the running images, Slack connection and worker ports. A failed switch restores the previous images and holds that revision to avoid a restart loop. Image rollback preserves the state volume and does not reverse database schema changes.

### Install or update the timer

This service targets the existing six-service Compose installation in `/home/codex/slaccbot_blue`. It uses the existing `.env` and secret files. Review the updater, unit files and Compose permissions before installing them as root. Those host files stay pinned to their installed copies. Reinstall them explicitly when changing the deployment service or Compose configuration. The bot has no Docker socket or deployment key.

```sh
sudo install -d -m 0755 /usr/local/libexec/slaccbot-bleau
sudo install -m 0644 deploy/deploy.py compose.yaml compose.pi.yaml /usr/local/libexec/slaccbot-bleau/
sudo install -m 0644 deploy/slaccbot-bleau-deploy.service deploy/slaccbot-bleau-deploy.timer /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now slaccbot-bleau-deploy.timer
```

Inspect the last deployment or check for updates immediately with the following commands.

```sh
sudo systemctl list-timers slaccbot-bleau-deploy.timer
sudo journalctl -u slaccbot-bleau-deploy.service -n 40 --no-pager
sudo cat /var/lib/slaccbot-bleau-deploy/deployed
sudo systemctl start slaccbot-bleau-deploy.service
```

To pause future checks, run `sudo systemctl disable --now slaccbot-bleau-deploy.timer` and let any in-progress service finish. A new commit retries after a rollback. To retry the same revision after correcting an external problem, move the `failed` file out of `/var/lib/slaccbot-bleau-deploy/` while the timer is paused, then enable the timer again.

## Operating limits and isolation

- [listeners.toml](listeners.toml) contains separate, initially empty `channels` and `users` exclusion lists for each listener. Use Slack IDs. Rebuild the bot after changes. The publisher list is a heuristic. Free articles can match, unknown publishers can be missed, and a snapshot may not exist.
- Video sources include Instagram, YouTube, TikTok, Reddit, Vimeo, Dailymotion, Streamable, Twitch and Facebook. The media service accepts individual post URLs, uses yt-dlp with Node and FFmpeg, and checks the result with ffprobe. It considers the first item, prefers 720p, limits the final MP4 to [Slack’s 1 GB per file](https://slack.com/help/articles/201330736-Add-files-to-Slack) ([1,073,741,824 bytes](https://slack.green/en/blog/slack-file-size-limit)) and allows yt-dlp up to 10 minutes. Private, blocked, unsupported or oversized media can be skipped. No site cookies are stored. Direct video.twimg.com clips from the 📺 reaction use a bounded direct HTTPS downloader through the same proxy instead of yt-dlp, while yt-dlp keeps the generic extractor disabled.
- One video runs at a time. The downloader has 3 GiB of temporary storage for source tracks, merging and the final MP4. After validation, the worker streams the file through the bot to Slack in 256 KiB chunks. The bot never buffers the whole file. Temporary files are removed on success, failure or disconnect. There is no persistent media volume. Linux [tmpfs may use swap](https://docs.docker.com/engine/storage/tmpfs/). SQLite retains reply identifiers for deletion, event IDs for 24 hours and recent request timestamps for rate limiting. Work queues are bounded and in memory, so overload or restart can drop work.
- The media and Pi workers run as non-root with separate internal networks, read-only roots, resource limits and temporary scratch space. The media proxy accepts only HTTPS tunnels to public IPv4 addresses. Pi's proxy restricts connections to the DeepSeek API. No worker has Slack or GitHub credentials, a Docker socket or a mounted checkout. Each Pi worker gets only its model key.
- [Pi](https://pi.dev/) runs in print mode with tools, MCP, extensions, skills and session persistence disabled. The proposal worker returns file contents as JSON. The bot checks paths, size and syntax without executing proposed code. Both drafts and revisions can change Python in `bleau/` and `tests/`, this README, `listeners.toml` and the two media download modules `workers/media.py` and `workers/threads_video.py`. Review the complete diff, including tests and any changes to the bot's own checks. Containers share the host kernel. Use a disposable VM for higher-risk reviews.
- Pi receives the two downloader modules so it can trace a URL from the listener through download and validation. The proxy, shared HTTP server, Pi runner, container configuration and deployment scripts stay outside the editable files. When reviewing media changes, check destination restrictions, proxy use, byte and time limits and ffprobe validation. The media image includes only the modules listed in its [Dockerfile stage](Dockerfile).

## Development

Use Python 3.13. From a trusted checkout run the offline suite with mocked Slack, GitHub, Pi and download operations.

```sh
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python -m unittest discover -v
```

To review a proposal on the server, keep the checkout and test script on trusted `main`. Build the test image from trusted code only. Replace 42 with the PR number.

```sh
docker compose build bot
git fetch origin refs/pull/42/head
bash scripts/test-proposal.sh FETCH_HEAD
```

The script streams a Git archive into an unprivileged container with [networking disabled](https://docs.docker.com/engine/network/drivers/none/), a temporary filesystem, no host mounts and a 60-second timeout. Treat test results from untrusted code as advisory. On servers with the automatic deployment timer, merging into `main` schedules a deployment. Other installations require a manual rebuild.

To add a listener, put its URL matcher in [bleau/listeners](bleau/listeners), register it in [the listener list](bleau/listeners/__init__.py), add its exclusions in [listeners.toml](listeners.toml) and test it. Slack transport, deletion, download processing and PR publishing live in separate modules.
