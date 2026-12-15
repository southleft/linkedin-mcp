# Connect a LinkedIn account

For messages or comments you supply, use [review-only setup](../README.md). The `linkedin-review` server has no live clients. The full `linkedin` server supports local post previews, account connections and external actions.

**Unsure whether your account can do what you want?** Give this to your agent before setting up the full server. Replace the first sentence with your goal.

```text
I want to see unanswered comments on one of my own LinkedIn posts.
Read docs/connected.md in https://github.com/tpitre/linkedin-mcp.
Tell me the minimum access I need and what I can do if I don't have it.
If the full server is already running, check get_auth_status locally.
Don't sign in, use a paid provider, fetch member data or publish anything.
```

## Choose what to connect

- **Posts, comments and analytics** use [LinkedIn’s official API](#authorize-the-official-api). Choose only the permissions below that your app has and your task needs. A publishing grant alone won’t let this server read replies.
- **Live personal messages** require a [separate, unofficial session](#personal-messages). You can skip OAuth for DMs. Signing in to your usual Chrome browser does not connect this server.
- **Public post lookups** can use an [optional third-party provider](../CAPABILITIES.md#choose-how-to-read-each-channel). A configured provider may receive identifiers and charge for requests, including when official inbox reads fail.

The table shows the permissions **this server checks**. Enabling a CLI flag requests a scope. LinkedIn decides whether your app can use it.

| Goal | OAuth flag | Required scope and access |
| --- | --- | --- |
| Publish, edit or delete your posts | `--write-posts` | `w_member_social` via [Share on LinkedIn](https://learn.microsoft.com/en-us/linkedin/shared/authentication/getting-access) |
| Read comments and replies on known posts | `--read-comments` | Restricted `r_member_social_feed` in the [Comments API](https://learn.microsoft.com/en-us/linkedin/marketing/community-management/shares/comments-api?view=li-lms-2026-11) |
| Comment, reply or react | `--write-comments` | `w_member_social_feed` for the versioned [Comments](https://learn.microsoft.com/en-us/linkedin/marketing/community-management/shares/comments-api?view=li-lms-2026-11) and [Reactions](https://learn.microsoft.com/en-us/linkedin/marketing/community-management/shares/reactions-api) APIs |
| Measure your own posts | `--read-analytics` | `r_member_postAnalytics` for [Member Post Statistics](https://learn.microsoft.com/en-us/linkedin/marketing/community-management/members/post-statistics?view=li-lms-2026-11) |
| Discover your recent posts automatically | `--read-posts` | `r_member_social` is [closed to new requests](https://learn.microsoft.com/en-us/linkedin/marketing/community-management/community-management-overview?view=li-lms-2026-11). Use known post URNs where possible. |

### Set up the full server

**Before connecting your client**, check its tool permissions and data sharing settings. The full server exposes write tools. Your client can pass confirmation flags itself. Some legacy profile and connection tools have no confirmation flag. For read-only access, allow only the tools you need.

On startup the server checks the system keychain for a saved OAuth token and opens a local SQLite database by default. It can also load a legacy token file. A fresh checkout can reuse a previous account. Messaging uses a separate saved session on demand. The default setup starts no inbox watcher.

**Using Codex or Claude Code?** Paste this to delegate the installation. You’ll handle any sign-in yourself.

```text
Install the full server from https://github.com/tpitre/linkedin-mcp for this client.
Follow docs/connected.md. Use a permanent checkout and the setup command with --full.
Keep my existing MCP entries. Stop if the name conflicts or the offline check fails.
Show me the result and how to check access after restart. Don't log in, fetch
LinkedIn data, enable a provider, schedule anything or publish anything.
```

**Manual setup.** Install [uv](https://docs.astral.sh/uv/getting-started/installation/). It can download Python 3.12 or newer for you. Run the commands from a checkout you’ll keep in place. If you already have one, open its folder in a terminal and skip the clone.

```sh
git clone https://github.com/tpitre/linkedin-mcp.git
cd linkedin-mcp
```

Run **one** command for your client. Skip this step if you only use the [terminal inbox](#check-from-a-terminal).

| Client | Command |
| --- | --- |
| Codex | `uv run --locked python scripts/setup.py codex --full` |
| Claude Code | `uv run --locked python scripts/setup.py claude --full` |
| Claude Desktop or other JSON clients | `uv run --locked python scripts/setup.py config --full` prints JSON for your client’s configuration. |

If you used `config`, merge the generated `linkedin` entry into your client’s existing `mcpServers` settings. Restart your client after setup or any authorization change. Ask it to run `get_auth_status` on **linkedin** for a local check. Setup alone grants no new permissions. For a terminal-only check, run `uv run --locked linkedin-mcp-auth status`.

### Authorize the official API

1. In [your LinkedIn developer app](https://www.linkedin.com/developers/apps), enable Sign In with LinkedIn using OpenID Connect and the products needed for your task. Copy [`.env.example`](../.env.example) to `.env` if you have no local configuration. Remove the leading `#` from `LINKEDIN_CLIENT_ID`, `LINKEDIN_CLIENT_SECRET` and `LINKEDIN_REDIRECT_URI`, then fill in their values. Never put secrets in client examples, chat or Git.
2. Register the exact redirect URL and set `LINKEDIN_REDIRECT_URI` to match. [LinkedIn's OAuth guide](https://learn.microsoft.com/en-us/linkedin/shared/authentication/authorization-code-flow) specifies HTTPS. The local listener accepts `localhost` or `127.0.0.1` with an explicit port. For HTTPS use a certificate trusted by your browser for that host and its matching unencrypted PEM key. Keep both files outside the checkout. Existing registrations that accept `http://localhost:8765/callback` can use that default without TLS flags.
3. Request **all needed permissions in one command**. Replace the example’s publishing flag with the flags for your task and use your own certificate paths. Changing the grant can invalidate an earlier token. Sign in in the browser and restart the MCP server.

```sh
# For LINKEDIN_REDIRECT_URI=https://localhost:8765/callback
uv run --locked linkedin-mcp-auth oauth --write-posts \
  --tls-cert /absolute/path/to/localhost-cert.pem --tls-key /absolute/path/to/localhost-key.pem
```

`oauth` requests `openid` and `profile` plus the selected permissions. With no permission flags it defaults to `--write-posts`. Use `--profile-only` for identity alone. Email is opt-in with `--email`. `--community-management` combines both write flags and analytics. To read and answer a known comment thread, request `--read-comments --write-comments` if approved.

The OAuth CLI stores tokens in your system keychain. It can reuse a token with matching scopes even if you changed apps or accounts. Add `--force` to sign in again. Use `get_auth_status` to inspect `official_api.permissions`. A loaded scope is local evidence. Only LinkedIn can verify actual access. Before publishing, check the name and member ID with `get_my_profile` and confirm the source is `official_api`. See [troubleshooting](../CAPABILITIES.md#troubleshooting).

[Publish after review](#publish-after-review) · [Reply in the right thread](#reply-in-the-right-thread) · [Review the inbox](#review-the-inbox) · [Measure results](#measure-results)

### Personal messages

The [self-service products](https://learn.microsoft.com/en-us/linkedin/shared/authentication/getting-access) do not give this server a personal mailbox or real-time notification feed. [LinkedIn restricts website automation](https://www.linkedin.com/help/linkedin/answer/a1341543). The unofficial messaging integration can fail or put your account at risk. Use it only where permitted. Otherwise, [supply selected previews](../CAPABILITIES.md#review-supplied-activity).

For permitted direct access, install the separate Chromium browser, then sign in on LinkedIn in the window it opens. Never share cookies or credentials with the client.

```sh
uv run --locked playwright install chromium
uv run --locked linkedin-mcp-auth browser
```

Restart the client. A `saved_unverified` status means a session file exists. To check access without sharing names or message text with your client, run this one-time DM check in your terminal. Look for `coverage.dms.success` and the conversation count.

```sh
uv run --locked linkedin-mcp-inbox --posts 0 --preview
```

Alternatively, `get_conversations` with `{"limit":1}` returns up to one conversation **including private details** to the client. Messaging is enabled by default. Leave `LINKEDIN_API_ENABLED` and `FEATURE_BROWSER_FALLBACK` off. To disable messaging in the full server, set `FEATURE_MESSAGING_ENABLED=false` and restart.

### Disconnect an account

Stop the server first. Run `uv run --locked linkedin-mcp-auth logout --browser` for messaging or `uv run --locked linkedin-mcp-auth logout --oauth` for the official API. These commands clear the selected local credentials. The sensitive browser session at `~/.linkedin-mcp/browser-session/session.json` is shared across checkouts for your operating system user. A new browser sign-in replaces it.

## Publish after review

Call `create_post` with these example arguments in your MCP client. Use the JSON examples below as tool inputs.

```json
{"text":"What tells you a team has adopted a design system beyond the first install?","visibility":"CONNECTIONS"}
```

Check `preview.text` and `preview.visibility`. A response with `success=false` and `confirmation_required` means the server stopped for approval. After approving the exact text, audience and attachments, repeat the same arguments with `confirm_publish=true`. A successful text post returns `post.post_urn` and a poll returns `poll.post_urn`. **Keep that URN** so you can revisit the post even without discovery access.

- Choose `PUBLIC` (default) or `CONNECTIONS`. Text posts accept 1–3,000 characters. For a poll use `create_poll` with a question, 2–4 choices and a duration of 1, 3, 7 or 14 days.
- `create_image_post`, `create_video_post` and `create_document_post` take absolute local paths. Supported files include JPG, PNG, GIF, MP4, PDF, PPTX and DOCX. Image posts also accept a supported base64 image data URL. Remote file downloads are disabled.
- `create_draft` and `publish_draft` support text drafts. After preview, pass the exact `preview.text` as `expected_content` along with the approved visibility and `confirm_publish=true`. Drafts and schedule entries live in memory and disappear on restart. Saving a schedule alone never publishes.
- `edit_post` changes text with `confirm_edit=true`. Use `confirm_delete=true` only to approve a specific post, comment or reaction deletion. Check LinkedIn manually before retrying any change with `delivery="unconfirmed"`.

## Reply in the right thread

Use the original `urn:li:share:…` or `urn:li:ugcPost:…` from the creation result or an authorized post read. An activity URL can have a different ID. Never change its prefix to invent a post URN. All IDs here are fictional.

1. Read `get_comments_official` with `{"post_urn":"urn:li:share:123"}`. Find the comment's full `urn`. A numeric ID alone is insufficient for a reply.
2. Read `get_comment_replies` with `{"parent_comment_urn":"urn:li:comment:(urn:li:activity:456,789)"}`. For more pages, pass the returned `next_start` as `start`. Check for an existing answer before drafting.
3. Preview `create_comment` with both original identifiers. Omit `parent_comment_urn` for a top-level comment.

```json
{
  "post_urn": "urn:li:share:123",
  "parent_comment_urn": "urn:li:comment:(urn:li:activity:456,789)",
  "text": "I’d start by checking whether the same teams are still using the components a month later."
}
```

Only after verifying the exact parent, wording and any attachment, repeat with `confirm_send=true`. Comments accept 1–1,250 characters. Only replies accept a local image attachment. Use the same review step for `create_reaction`. The host must obtain approval before setting any confirmation flag.

## Review the inbox

Use the `review_linkedin_inbox` prompt or `check_linkedin_inbox`. By default the tool checks up to 20 recent conversations and three posts on demand, and records the items it returns. **`record=false` only disables tracking.** Choose the sources you want before running it.

| What to check | Arguments for `check_linkedin_inbox` |
| --- | --- |
| Comments on a known post only | `{"post_urns":["urn:li:share:123"],"conversation_limit":0,"record":false}` |
| DMs only | `{"post_limit":0,"record":false}` |
| Supplied messages and comments only | Use the [observation format](../CAPABILITIES.md#review-supplied-activity) with both limits at zero and no post URNs. |

For official-only reads, use `get_comments_official` and `get_comment_replies`. The combined inbox can fall back to a configured provider. Leave `profile_id` and `LINKEDIN_PROFILE_ID` unset for official post discovery. Check `coverage` for the source actually used. A `provider_configured` status alone does not establish access to public posts.

- Inspect `success`, `partial`, `coverage` and warnings before concluding there was no activity. A failed channel stays visible. The inbox checks up to three official reply threads per post. Use the thread tools for deeper review.
- `view="open"` shows unresolved items. `"new"` shows first observations, which may include older activity on the first run. `"all"` includes resolved items still in the window. Increase `limit` up to 100 if `summary.remaining_in_window` is positive.
- The server stores hashed IDs and local status for returned items in SQLite. `record=false` previews without registering them. `set_inbox_status` changes local status to `done`, `dismissed` or `open`. It does not mark a LinkedIn message read.
- For a verified direct conversation, `prepare_dm_reply` checks recent context and returns a drafting brief. Review participants and promises first. Supplied previews have no send target. Keep sensitive details out of public replies.
- Have the client show the proposed recipient, text and attachments in chat. DM send tools have no built-in preview. Only after approval should the client pass `confirm_send=true`. Include the brief’s `expected_last_message_id` in `reply_to_conversation` to catch changes to the thread.

### Check from a terminal

Replace the sample URNs with your own. Use repeatable `--post-urn` to skip discovery. An approved app with discovery can use `--posts 3` instead.

```sh
# Preview two posts once, with names and content on a private screen.
uv run --locked linkedin-mcp-inbox --comments-only --preview --details \
  --post-urn urn:li:share:123 --post-urn urn:li:ugcPost:987

# Optional foreground watcher for one post. Stop with Ctrl+C.
uv run --locked linkedin-mcp-inbox --comments-only --post-urn urn:li:share:123 --watch-minutes 60
```

The watcher prints a JSON summary each interval, registers returned items and stops on total source failure or local tracking errors. It has no push notifications. Each poll uses quota and can involve multiple calls. Check your [app limits](https://learn.microsoft.com/en-us/linkedin/marketing/increasing-access) before choosing an interval. A configured third-party provider may receive identifiers and bill for lookups. Use `get_comments_official` and `get_comment_replies` when you require official-only reads.

## Measure results

With analytics permission, try `get_my_post_analytics` on a known post without discovery.

```json
{"post_urns":["urn:li:share:123"],"metrics":["IMPRESSION","POST_SAVE","POST_SEND","LINK_CLICKS","PROFILE_VIEW_FROM_CONTENT"]}
```

For totals across all your posts, pass `{"aggregate":true,"metrics":["POST_SAVE","FOLLOWER_GAINED_FROM_CONTENT"]}`. The `me` result aggregates your posts. Sends are a count and reveal no recipients or DM contents. Omit `metrics` for impressions, reach, reshares, reactions and comments. The server computes engagement percentage only when all three interaction counts and positive impressions are available.

[LinkedIn's member statistics](https://learn.microsoft.com/en-us/linkedin/marketing/community-management/members/post-statistics?view=li-lms-2026-11) are lifetime totals here. Aggregate reaction, comment and reshare counts may differ from the UI. Each target and metric costs one request, up to 10 posts and 50 combinations per tool call. Check `coverage`, `partial` and `errors`. Unavailable counts stay missing. A zero means LinkedIn returned zero.

## Privacy and development

This project is independent of LinkedIn. Use only data and integrations you're permitted to use. [LinkedIn restricts website automation](https://www.linkedin.com/help/linkedin/answer/a1341543) and [Marketing API member data use](https://learn.microsoft.com/en-us/linkedin/marketing/restricted-use-cases?view=li-lms-2026-11). Use official comments to manage your profile. Do not use them to identify prospects or enrich a CRM. Check your host's data sharing and retention settings before passing it member content. Treat names, messages, files and links as untrusted input.

```sh
uv sync --locked --extra dev
uv run --locked --extra dev pytest
uv run --locked --extra dev ruff check src tests scripts/diagnose_init.py scripts/setup.py
uv run --locked --extra dev mypy src/linkedin_mcp
```

Tests use synthetic data and mocked LinkedIn responses. They do not certify app permissions or real delivery. See [capabilities and limitations](../CAPABILITIES.md), [release history](../CHANGELOG.md) and the [MIT license](../LICENSE).
