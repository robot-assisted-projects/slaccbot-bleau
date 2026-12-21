# Slaccbot Bleau

A Slack Socket Mode bot with independent channel listeners and an optional, review-only Pi workflow. No inbound web server is required.

## Using the bot

| Trigger | Response in the original thread |
| --- | --- |
| Article on a configured publisher domain | Link to the newest available archive.is snapshot. The bot drops query strings and fragments and never submits a page to be archived. |
| Twitter or X link | The corresponding xnotme.com URL. |
| Supported video post | An MP4 file uploaded directly to Slack. Reddit posts must contain Reddit-hosted video. |

Each listener reply includes “react with ❌ to delete this reply”. Anyone can react with that `:x:` emoji. The bot only deletes messages and files it recorded as listener replies. PR announcements and user messages are excluded.

Any workspace member can mention **@Slaccbot Bleau** in **#slaccbot-bleau-modifications** with a request such as “Add another publisher to the archive listener”. Use a real Slack mention. The bot acknowledges in the thread and posts the resulting draft PR link in the same channel. **Do not send secrets.** Pi sends the request and selected repository files to DeepSeek. Proposed code is public. DMs are reserved for future use and currently do nothing.

## Install the Slack app

1. Open [Slack apps](https://api.slack.com/apps), choose **Create New App → From a manifest**, select the workspace and paste [slack-manifest.json](slack-manifest.json). For an existing app, update **App Manifest** and reinstall to grant changed scopes.
2. Install the app to the workspace. Save the bot token (`xoxb-`) and create an app-level token (`xapp-`) with `connections:write` under **Basic Information**. See the [Slack Socket Mode guide](https://docs.slack.dev/tools/python-slack-sdk/socket-mode/).
3. Create or confirm **#slaccbot-bleau-modifications** as an internal workspace channel. The bot joins visible public channels at startup, every hour and when created. Invite it to [private channels](https://docs.slack.dev/reference/scopes/groups.history/) and any [public channels](https://docs.slack.dev/reference/scopes/channels.history/) where automatic joining is restricted. Only channels the app has joined deliver messages.
4. On the Linux host, use Docker Engine and Compose with support for isolated internal bridge networks and `!override`. Tested with Engine 29 and Compose 5. Copy `.env.example` to `.env` if absent. Set `SLACK_DOMAIN` to just the workspace subdomain. Startup checks the domain against Slack's response.
5. From the project directory run the following commands. The prompts are hidden. Press Enter to skip the two optional proposal credentials.

```sh
python3 scripts/set-secrets.py
docker compose up -d --build
docker compose logs --tail 30 bot
```

The helper writes individual Compose secret files inside a private, Git-ignored `secrets/` directory. Keep that directory mode 0700. Files are readable by the unprivileged container UID via individual read-only mounts. Recreate the affected services after rotating credentials. The base stack runs all three listeners without Pi or GitHub.

### Slack permissions

The manifest uses bot scopes only. Channels and private groups provide message events and channel metadata. The bot also uses public channel joining, chat posting and deletion, file uploads and deletion, reactions, and DM events. It recognizes mentions in ordinary channel message events to avoid double processing.

The following extra permissions are reserved for future features. Granting a scope authorizes the bot to use it now, even before a feature is written. Register any new slash commands or events separately in the manifest.

| Scopes | Capability |
| --- | --- |
| `app_mentions:read`, `commands` | Dedicated mention events, shortcuts and slash commands |
| `im:read`, `im:write` | Inspect DM conversation metadata and open DMs |
| `users:read`, `emoji:read` | Look up workspace profiles and custom emoji |
| `reactions:write` | Add and remove the bot's reactions |
| `files:read` | Read files in conversations the app can access |
| `pins:read`, `bookmarks:read` | Retrieve pins and channel bookmarks |

## Enable change proposals

1. From [repository rulesets](https://github.com/robot-assisted-projects/slaccbot-bleau/settings/rules), import [owner-ruleset.json](owner-ruleset.json). Verify **Active**, target `main`, an empty bypass list, required code owner review and dismissal of stale approvals. Alternatively, run the following **once as a repository administrator** from a trusted checkout.

```sh
gh api --method POST repos/robot-assisted-projects/slaccbot-bleau/rulesets --input owner-ruleset.json
```

2. Keep [CODEOWNERS](.github/CODEOWNERS) on `main` with only `* @fine-fiddle`. That account must retain write access. Other reviewers can comment or submit reviews, but only @fine-fiddle can satisfy the [required owner approval](https://docs.github.com/en/repositories/managing-your-repositorys-settings-and-features/customizing-your-repository/about-code-owners). Mark the draft ready for review before approval. Admins can change repository settings.
3. As **robot-assistant**, issue a fine-grained GitHub token restricted to this repository with **Contents** and **Pull requests** read/write, plus default metadata read. Do not grant administration or workflow permissions. Create a dedicated DeepSeek API key for Pi. Pi uses the [DeepSeek API](https://api-docs.deepseek.com/quick_start/pricing/) with high reasoning and defaults to `deepseek-flash`. This alias follows the current Flash release.
4. Enter the two new secrets, skipping existing values. Start the combined stack.

```sh
python3 scripts/set-secrets.py
docker compose -f compose.yaml -f compose.pi.yaml up -d --build --force-recreate
```

To switch models later, set `PI_MODEL` in `.env` to another DeepSeek model ID supported by Pi, such as `deepseek-v4-pro`. Recreate just Pi to apply the change. Keep the API key in `secrets/model_key`.

```sh
docker compose -f compose.yaml -f compose.pi.yaml up -d --no-deps --force-recreate pi
```

The bot checks the robot identity, owner file, owner access and [active rules on main](https://docs.github.com/en/rest/repos/rules#get-rules-for-a-branch) before asking Pi and again before publishing. It pauses if GitHub hides the bypass list, if the robot has an exception or if an unrecognized exception is present. The bot creates a fresh `bleau/` branch and a draft PR. It never approves, merges, restarts or deploys proposals. Requests are limited to 3,000 characters, one per member every five minutes and twelve per hour overall.

### Optional direct pushes from the trusted host

Keep the default rules above until you have a separate credential for direct maintenance. Slack proposals always go through a draft PR and require @fine-fiddle to review. Never give `robot-assistant`, a team, a repository role or the Slack token a bypass.

1. Install the version of the bot that understands the deploy-key exception. Import [main-history-ruleset.json](main-history-ruleset.json) as a second active ruleset with no bypass entries. This always blocks force pushes and deletion of `main`, even for the maintenance key.
2. Check [Deploy keys](https://github.com/robot-assisted-projects/slaccbot-bleau/settings/keys) before granting an exception. GitHub grants the exception to the [deploy key actor type](https://docs.github.com/en/rest/repos/rules), so **every writable deploy key on this repository** could push directly. Use this option only when the trusted host has the sole writable key.
3. Keep a unique SSH private key outside the checkout, containers and build contexts. Register its public key on this repository alone with write access. In the **Slaccbot Bleau owner approval** ruleset, add only **Deploy keys** with **Always allow**. Leave the branch history ruleset unchanged.
4. Use that key only for ordinary fast-forward pushes of work requested directly by the owner. Keep the commit author as `robot-assistant`. Never use the key to publish Slack suggestions or merge their branches. Anyone with the private key can push, so protect access to the host.

To revoke direct pushes, remove the deploy key exception and delete the maintenance key from GitHub. The original Slack review workflow continues with an empty bypass list.

## Operating limits and isolation

- [listeners.toml](listeners.toml) contains separate, initially empty `channels` and `users` exclusion lists for each listener. Use Slack IDs. Rebuild the bot after changes. The publisher list is a heuristic. Free articles can match, unknown publishers can be missed, and a snapshot may not exist.
- Video sources include Instagram, YouTube, TikTok, Reddit, Vimeo, Dailymotion, Streamable, Twitch and Facebook. The media service accepts individual post URLs, uses yt-dlp with Node and FFmpeg, and checks the result with ffprobe. It considers the first item, prefers 720p, limits the final file to 80 MiB and times out yt-dlp after 180 seconds. Private, blocked, unsupported or oversized media can be skipped. No site cookies are stored.
- Downloads and partial files are cleaned up in a temporary directory on success or failure. Only the bytes enter the Slack process. There is no persistent media volume. Linux [tmpfs may use swap](https://docs.docker.com/engine/storage/tmpfs/). SQLite retains reply identifiers for deletion, event IDs for 24 hours and recent request timestamps for rate limiting. Work queues are bounded and in memory, so overload or restart can drop work.
- The media and Pi workers run as non-root with separate internal networks, read-only roots, resource limits and temporary scratch space. The media proxy accepts only HTTPS tunnels to public IPv4 addresses. Pi's proxy restricts connections to the DeepSeek API. Neither worker has production secrets, a Docker socket or a mounted checkout. Pi gets only its model key.
- [Pi](https://pi.dev/) runs in print mode with tools, MCP, extensions, skills and session persistence disabled. It returns file contents as JSON. The bot checks paths, size and syntax without executing proposed code. Only Python in `bleau/` and `tests/`, this README and `listeners.toml` can change. Review the complete diff, including tests and any changes to the bot's own checks. Containers share the host kernel. Use a disposable VM for higher-risk reviews.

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

The script streams a Git archive into an unprivileged container with [networking disabled](https://docs.docker.com/engine/network/drivers/none/), a temporary filesystem, no host mounts and a 60-second timeout. Treat test results from untrusted code as advisory. Deployment is a separate manual rebuild from reviewed `main`.

To add a listener, put its URL matcher in [bleau/listeners](bleau/listeners), register it in [the listener list](bleau/listeners/__init__.py), add its exclusions in [listeners.toml](listeners.toml) and test it. Slack transport, deletion, download processing and PR publishing live in separate modules.
