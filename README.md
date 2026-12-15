# LinkedIn MCP

Review incoming questions, prepare replies in the right comment thread, and publish from an MCP client. This open-source Python server runs locally over stdio. It shows what it checked, what it missed, and the exact change it would make before you approve a post or reply.

**[Try the demo](#try-it-without-an-account)** · [Connect a client](#connect-an-mcp-client) · [Choose permissions](#choose-what-to-connect) · [Review a thread](#reply-in-the-right-thread) · [All tools](CAPABILITIES.md) · [Changes in 0.4](CHANGELOG.md)

**Who’s still waiting on me?** · 60-second trailer · [Read the transcript](docs/trailer.md)

https://github.com/user-attachments/assets/6a925dd7-9826-4ee4-a31d-e93438e51370

## Try it without an account

Install [uv](https://docs.astral.sh/uv/) and use Python 3.12 or newer. The sample contains two fictional DM previews and one comment.

```sh
git clone https://github.com/tpitre/linkedin-mcp.git
cd linkedin-mcp
uv sync --locked
uv run --locked linkedin-mcp-inbox --observations --preview --details < examples/inbox.json
```

On a fresh checkout the JSON puts these three items in order.

| Priority | What arrived | Suggested action |
| --- | --- | --- |
| High | Avery asks for an estimate for a design system audit | Ask about scope or timing before quoting |
| Normal | Sam asks how to measure component adoption | Answer in the public thread and keep private details out |
| Low | Riley offers a demo of scheduling software | Review as a vendor pitch and skip drafting |

The sample is deliberately marked `partial` because it covers only the supplied observations. The command skips LinkedIn, the keychain and browser startup. It uses local SQLite by default and records zero observations in preview mode. Omit `--details` for counts without names or text.

For an end-to-end installation check, run `uv run --locked python scripts/diagnose_init.py`. It starts an isolated server, connects a real MCP client, lists tools and prompts, processes the sample, and previews a post and a nested reply. No account or live write is involved.

## Connect an MCP client

Register the command below in a host that supports local stdio servers. Replace both absolute paths. Use `which uv` on macOS or Linux to locate uv. A [JSON example for Claude Desktop](examples/claude_desktop_config.json) is included.

```toml
[mcp_servers.linkedin]
command = "/absolute/path/to/uv"
args = ["--directory", "/absolute/path/to/linkedin-mcp", "run", "--locked", "linkedin-mcp"]
```

The host starts the server. Restart it after configuration or authorization changes. Try any of these requests.

> Show my LinkedIn permissions with get_auth_status. Tell me which tools I can preview locally and which require another scope. Don't contact LinkedIn.

> Use review_linkedin_post to turn my notes into a short post for my connections. Show me the exact text and audience. Wait for my approval.

> Use review_comment_thread with the post URN I give you. Check replies before suggesting an answer. Show me anything you couldn't verify. Leave the reply here.

## Choose what to connect

Local previews and supplied observations need no developer app. For live official calls, check the products and scopes on **your own** [LinkedIn developer app](https://www.linkedin.com/developers/apps). The table shows the permissions **this server checks**. Enabling a CLI flag requests a scope. LinkedIn decides whether your app can use it.

| Goal | OAuth flag | Required scope and access |
| --- | --- | --- |
| Publish, edit or delete your posts | `--write-posts` | `w_member_social` via [Share on LinkedIn](https://learn.microsoft.com/en-us/linkedin/shared/authentication/getting-access) |
| Read comments and replies on known posts | `--read-comments` | Restricted `r_member_social_feed` in the [Comments API](https://learn.microsoft.com/en-us/linkedin/marketing/community-management/shares/comments-api?view=li-lms-2026-11) |
| Comment, reply or react | `--write-comments` | `w_member_social_feed` for the versioned [Comments](https://learn.microsoft.com/en-us/linkedin/marketing/community-management/shares/comments-api?view=li-lms-2026-11) and [Reactions](https://learn.microsoft.com/en-us/linkedin/marketing/community-management/shares/reactions-api) APIs |
| Measure your own posts | `--read-analytics` | `r_member_postAnalytics` for [Member Post Statistics](https://learn.microsoft.com/en-us/linkedin/marketing/community-management/members/post-statistics?view=li-lms-2026-11) |
| Discover your recent posts automatically | `--read-posts` | `r_member_social` is [closed to new requests](https://learn.microsoft.com/en-us/linkedin/marketing/community-management/community-management-overview?view=li-lms-2026-11). Use known post URNs where possible. |

**Personal DMs are separate.** The [self-service products](https://learn.microsoft.com/en-us/linkedin/shared/authentication/getting-access) do not give this server a personal mailbox or real-time notification feed. Use permitted observations for local review. A separate, unofficial session integration exists for message history. It can fail or put an account at risk. A Chrome login alone does not connect this server. See [source limitations and privacy](CAPABILITIES.md#choose-how-to-read-each-channel).

### Authorize the official API

1. Enable Sign In with LinkedIn using OpenID Connect and the products needed for your task. Copy `.env.example` to `.env` if you have no local configuration. Set `LINKEDIN_CLIENT_ID` and `LINKEDIN_CLIENT_SECRET` there. Never put secrets in client examples, chat or Git.
2. Register the exact redirect URL and set `LINKEDIN_REDIRECT_URI` to match. [LinkedIn's OAuth guide](https://learn.microsoft.com/en-us/linkedin/shared/authentication/authorization-code-flow) specifies HTTPS. The local listener supports loopback addresses with an explicit port. For HTTPS use a certificate trusted by your browser for that host and its matching unencrypted PEM key. Keep both files outside the checkout. Existing registrations that accept `http://localhost:8765/callback` can use that default without TLS flags.
3. Request **all needed permissions in one command**. The example below requests publishing only. Add other flags from the table if approved. Changing the grant can invalidate an earlier token. Sign in in the browser and restart the MCP server.

```sh
# For LINKEDIN_REDIRECT_URI=https://localhost:8765/callback
uv run --locked linkedin-mcp-auth oauth --write-posts \
  --tls-cert /absolute/path/to/localhost-cert.pem --tls-key /absolute/path/to/localhost-key.pem
```

`oauth` requests `openid` and `profile` plus the selected permissions. With no permission flags it defaults to `--write-posts`. Use `--profile-only` for identity alone. Email is opt-in. `--community-management` combines both write flags and analytics. The OAuth CLI stores tokens in your system keychain. Use `get_auth_status` to inspect `official_api.permissions`. A loaded scope is local evidence. Only LinkedIn can verify actual access. See [troubleshooting](CAPABILITIES.md#troubleshooting).

## Publish after review

Call `create_post` with these example arguments in your MCP client. The examples below are tool inputs, not shell commands.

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

Only after verifying the exact parent, wording and any attachment, repeat with `confirm_send=true`. Comments accept 1–1,250 characters. Only replies accept a local image attachment. Use the same review step for `create_reaction`. The host must obtain approval before setting any confirmation flag. An MCP client with write tools enabled can pass the flag itself, so limit tool access in your host when you need read-only use.

## Review the inbox

Use the `review_linkedin_inbox` prompt or `check_linkedin_inbox`. Ask for known posts only with `{"post_urns":["urn:li:share:123"],"conversation_limit":0,"record":false}`. The server checks a bounded window on demand and does not install a background job. To review supplied messages and comments, use the [observation format](CAPABILITIES.md#review-supplied-activity).

- Inspect `success`, `partial`, `coverage` and warnings before concluding there was no activity. A failed channel stays visible. The inbox checks up to three official reply threads per post. Use the thread tools for deeper review.
- `view="open"` shows unresolved items. `"new"` shows first observations, which may include older activity on the first run. `"all"` includes resolved items still in the window. Increase `limit` up to 100 if `summary.remaining_in_window` is positive.
- The server stores hashed IDs and local status for returned items in SQLite. `record=false` previews without registering them. `set_inbox_status` changes local status to `done`, `dismissed` or `open`. It does not mark a LinkedIn message read.
- For a verified direct conversation, `prepare_dm_reply` checks recent context and returns a drafting brief. Review participants and promises first. Supplied previews have no send target. Keep sensitive details out of public replies.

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
uv run --locked --extra dev ruff check src tests scripts/diagnose_init.py
uv run --locked --extra dev mypy src/linkedin_mcp
```

Tests use synthetic data and mocked LinkedIn responses. They do not certify app permissions or real delivery. See [capabilities and limitations](CAPABILITIES.md), [release history](CHANGELOG.md) and the [MIT license](LICENSE).
