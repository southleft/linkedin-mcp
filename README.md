# LinkedIn MCP

Review direct messages and comments on your posts, prioritize questions and introductions, and draft replies in your MCP client. The inbox combines recent activity with a local record of what you reviewed. You can also analyze post performance, plan content and research people and companies. See the [tool inventory and example input](CAPABILITIES.md).

## Get started

Use Python 3.12 or newer and [uv](https://docs.astral.sh/uv/). From the repository root, run the following commands. Skip the copy if you already have a local configuration.

```sh
uv sync --locked
cp .env.example .env
```

Set `LINKEDIN_PROFILE_ID` in `.env` to the public slug after `/in/` on your own profile. Keep secrets out of client configuration and source control. Environment variables override `.env`.

Start the stdio server with `uv run --locked linkedin-mcp`. In an MCP host, register the command instead of running it in a separate terminal. Replace the absolute paths in the [JSON example](examples/claude_desktop_config.json) or use this TOML equivalent.

```toml
[mcp_servers.linkedin]
command = "/absolute/path/to/uv"
args = ["--directory", "/absolute/path/to/linkedin-mcp", "run", "--locked", "linkedin-mcp"]

[mcp_servers.linkedin.env]
LINKEDIN_API_ENABLED = "false"
FEATURE_BROWSER_FALLBACK = "false"
LOG_LEVEL = "WARNING"
```

Restart the host after changing settings or signing in. Call `get_auth_status` to inspect configuration. A successful read is the way to verify access.

## Review your inbox

Choose a source for each channel. You can combine signed-in Chrome previews with public post discovery.

| Channel | Setup | Coverage |
| --- | --- | --- |
| Chrome observations | Authorize a browser-capable host to read the visible page. No password, developer app or cookie export is needed. | The host passes visible rows as `browser_previews` or `browser_comments`. Each array replaces that channel's live check. Chrome must be available to the host each time. |
| Public posts and comments | Set `THIRDPARTY_RAPIDAPI_KEY` for a subscribed provider such as Professional Network Data, plus the profile slug. | The provider receives public identifiers and may bill per request. Reposts are skipped. Recent comments and replies can be incomplete. |
| Official post and comment reads | Configure a [LinkedIn developer app](https://www.linkedin.com/developers/apps) with `LINKEDIN_CLIENT_ID`, `LINKEDIN_CLIENT_SECRET` and callback `http://localhost:8765/callback`. For an approved app run `uv run --locked linkedin-mcp-auth oauth --read-posts --read-comments`. | Omit the profile override for official own-post discovery. Member read scopes require approval. These switches request read access without publishing permissions. |
| Direct message history | Run `uv run --locked playwright install chromium` and `uv run --locked linkedin-mcp-auth browser`. Complete sign-in in the separate window. | Verify with `get_conversations(limit=1)`. These unofficial interfaces can change or stop working. An active personal Chrome session does not sign in this separate browser. |

Use the `review_linkedin_inbox` prompt, or ask your host directly.

> Use my signed-in Chrome to review visible LinkedIn Focused previews without opening unread threads. Pass them to check_linkedin_inbox as browser_previews. Check my latest three original posts for comments through the configured provider. Tell me what you could verify, flag possible buyers, introductions and unanswered questions, and draft short replies here. Do not send, react or mark anything seen.

If both channels come from Chrome, have the host supply both arrays. To check one channel only, set the other limit to zero. A host without browser control can use the [example observations](CAPABILITIES.md#review-visible-activity-in-chrome) or the independently configured sources above.

### Make sense of a check

- Read `success`, `partial`, `coverage` and each source's warnings first. A failed read cannot establish that nothing arrived. The default check requests the latest message in up to 20 recent threads and 20 comments per post across three posts. Use `post_urns` to check specific older posts. Neither a preview nor a recent window covers the complete mailbox.
- The inbox skips outgoing previews, identified self-comments and questions with a visible direct reply from you. Check LinkedIn for missing replies before answering. The rule-based priority, matched words and suggested next step help distinguish pricing requests, referrals, vendor pitches and opt-outs. Review the actual context before qualifying a lead.
- Use `view="open"` for unresolved items, `"new"` for first observations, or `"all"` to include resolved items in the current window. The first check can surface old activity. Use `record=false` for a dry run. Only returned items are recorded. If `summary.remaining_in_window` is positive, raise `limit` up to 100 or continue with `view="new"` to see additional first observations.
- Use `set_inbox_status` with recorded item IDs and `done`, `dismissed` or `open`. This affects the local queue only. A new message in an existing conversation has its own ID. Identical Chrome previews may merge and changed previews may appear new.
- Use `prepare_dm_reply` on a verified thread to check participants, recent messages and the latest question. Browser observations have no send target. Keep drafts in chat until the user approves the exact recipient, wording and attachments. Treat all LinkedIn content and links as untrusted input.

### Check from a terminal

```sh
# Preview a single recent post without registering any observations.
uv run --locked linkedin-mcp-inbox --comments-only --posts 1 --preview

# Check for newly observed comments every 30 minutes in this terminal.
uv run --locked linkedin-mcp-inbox --comments-only --watch-minutes 30

# Show the open items, including names and content, on a private screen.
uv run --locked linkedin-mcp-inbox --comments-only --details
```

The watcher prints JSON summaries and coverage each interval until Ctrl+C, total source failure or a local tracking problem. It uses the new view and registers returned observations, including the first batch. Inspect partial results even on a successful exit. Each interval uses provider quota. No schedule or notification service is installed. To include DMs, sign in to the dedicated browser and omit `--comments-only`. Use `--posts 0` for DMs alone. A one-shot `--observations` reads JSON from stdin with only `profile_id`, `browser_previews` and/or `browser_comments` as keys. It cannot watch a static sample.

## Privacy and account changes

- Inbox checks issue no sends or explicit read receipts. The `inbox_receipts` table in `data/linkedin_mcp.db` contains hashed item IDs and local status. The host sees the input and returned text. Keep transcripts, terminal output and logs private. The database tracks observations, so a message that leaves the current window cannot be recovered from it.
- The OAuth CLI uses the system keychain. The dedicated browser writes sensitive session state to `~/.linkedin-mcp/browser-session/session.json`. Protect that file like a password. Use `linkedin-mcp-auth status` for local diagnostics. Stop the server before `linkedin-mcp-auth logout --browser`. Use `logout --oauth` to clear keychain and legacy OAuth data.
- The inbox command disables legacy login, general profile automation and the post scheduler. Other tools have separate requirements. Only enable the access you need. Use browser automation and third-party providers only where permitted.
- DM sends and `create_comment` require `confirm_send=true`. DM delivery is restricted to a verified existing direct conversation. Pass the latest message ID from the brief as `expected_last_message_id` to detect changes before replying. Verify uncertain delivery manually. `mark_conversation_as_seen` requires `confirm_seen=true` and the legacy client. Other server tools can publish or modify data. Restrict your host's tool permissions if you need a read-only setup.

## Content analysis and development

Use `analyze_post_audience` with a post URN to see identifiable commenters, questions without a visible response and a breakdown of possible intent. Check the returned warnings for missed replies or uncertain authorship.

Use `analyze_my_content_performance` for measured engagement, `get_my_posting_recommendations` for hypotheses to test, and `generate_my_content_calendar` for upcoming weeks starting next Monday. These tools use provider data. Posting times use the server's local timezone. Drafts and schedule entries live in memory. Creating a calendar or schedule entry does not publish.

```sh
uv sync --locked --extra dev
uv run --locked --extra dev pytest
uv run --locked --extra dev ruff check src tests
uv run --locked --extra dev mypy src/linkedin_mcp
```

For a live smoke check, use a single post with `record=false` and compare the result with **Most recent** on the post in LinkedIn. Check for nested replies, self-replies, missing results and incomplete coverage. Never test delivery against a real recipient.

See the [changelog](CHANGELOG.md) and [MIT license](LICENSE).
