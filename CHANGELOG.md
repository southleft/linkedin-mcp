# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

- Run a readable sample inbox with Python alone. Register a review-only MCP in Codex or Claude Code, or generate a client configuration with absolute paths. Setup verifies a real stdio session before registration.
- Separate the two local review tools from the full server. Existing installations keep their original tools. See [setup](docs/setup.md) and [account connections](docs/connected.md).

## [0.4.0] - 2026-12-15

### Added

- Try a [fictional inbox](examples/inbox.json) without credentials or run `scripts/diagnose_init.py` for an isolated MCP client and server check.
- Follow a discussion with `get_comment_replies`, `review_comment_thread` and paginated official reads. Check known posts with repeatable `--post-urn` in the CLI.
- Preview posts and polls with `review_linkedin_post`. Review text, local media, visibility and targets before making changes.
- Request lifetime statistics for specific posts or all your posts, including saves, sends, link and premium CTA clicks, follower gains and profile views.
- Choose individual OAuth permissions, inspect loaded scopes and use local HTTPS callbacks with `--tls-cert` and `--tls-key`.

### Upgrade notes

- Post publication requires `confirm_publish=true`. Draft publication also requires the exact approved `expected_content`. Edits use `confirm_edit=true`. Comment and reaction creation use `confirm_send=true`. Post, comment and reaction deletion require `confirm_delete=true`.
- Member posting uses official OAuth only. Use `--write-posts` for posts and `--write-comments` for comments and reactions. Email is opt-in. Combine needed flags in one grant. Review [app requirements](docs/connected.md#choose-what-to-connect).
- Use absolute local media paths or a supported image data URL. Remote downloads, silent truncation and unsupported image edits were removed. Check uncertain writes before trying again.
- Versioned clients use LinkedIn 202611. The official analytics tool now requests each metric separately with a limit of 50 pairs. Its default discovery limit is three. It reports coverage, missing counts and errors separately.
- General browser fallback and the idle scheduler now default off. `--observations` skips all live sources unless explicitly combined with a post lookup. Supplied comments and live post options are mutually exclusive.
- Official member comment review focuses on profile management. Removed personal paths and cookie output from the startup diagnostic.

## [0.3.0] - 2026-12-13

### Added

- Review DMs and comments in one prioritized inbox with explicit channel coverage, local review status, first-observation tracking and a reply brief.
- Accept visible observations from an authorized browser host without exporting sessions. Support one-shot and foreground checks with `linkedin-mcp-inbox`.
- Add an explicit browser sign-in command for direct messaging and separate OAuth read scopes for approved apps.

### Changed

- Require Python 3.12 or later. Upgrade FastMCP to 4.x and linkedin-api to 2.4, and refresh the lockfile for dependency advisories.
- DM sends and comment creation now require `confirm_send=true`. DM delivery requires a verified existing direct thread. Marking a conversation seen requires `confirm_seen=true`.
- An unconfirmed official text post no longer triggers a second publication attempt through the legacy client.
- Use Playwright for the separate browser session. Polls no longer start an interactive sign-in. Restart the server after authentication.
- Resolve profile and provider settings from the checkout. Fix post and comment discovery, nested replies, missing counts, provider errors and calendar generation. Remove unsupported engagement multipliers.

## [0.2.0] - 2026-02-03

### Added

#### Messaging Tools
- `get_conversations` - List all messaging conversations with pagination
- `get_conversation` - Get messages from a specific conversation
- `get_conversation_details` - Get conversation ID for a profile (to start messaging)
- `send_message` - Send direct messages to connections
- `mark_conversation_as_seen` - Mark conversations as read

#### Connection Management Tools
- `get_invitations` - View pending connection requests (received)
- `send_connection_request` - Send connection requests with optional message
- `reply_invitation` - Accept or reject connection invitations
- `remove_connection` - Remove existing connections

#### Job Search Tools
- `search_jobs` - Search LinkedIn job postings with filters (keywords, location, remote, experience level, job type)
- `get_job` - Get detailed job posting information
- `get_job_skills` - Get required skills for a job posting

#### Profile Analytics
- `get_profile_views` - Get profile view statistics for authenticated user

### Changed

#### Cookie Extraction Improvements
- Changed default browser from Firefox to Chrome for cookie extraction
- Added support for 6 additional browsers: Arc, Brave, Opera, Opera GX, Vivaldi, Safari
- Now supports 11 browsers total: Chrome, Arc, Brave, Edge, Firefox, Opera, Opera GX, Vivaldi, Chromium, Safari, LibreWolf
- Fixed JSESSIONID cookie extraction by checking multiple LinkedIn domains (`.linkedin.com` and `.www.linkedin.com`)
- Added fallback to scan all LinkedIn cookies when domain-specific extraction fails

#### Feature Flags
- Added `messaging_enabled` flag (default: true) - Enable/disable messaging tools
- Added `connections_enabled` flag (default: true) - Enable/disable connection tools
- Added `jobs_enabled` flag (default: true) - Enable/disable job search tools
- Feature flags allow granular control over unofficial API features

#### Authentication Status
- `get_auth_status` now shows enabled feature flags status

### Fixed
- Fixed `get_invitations` to use correct linkedin-api parameter signature (`start`, `limit` only)

## [0.1.0] - 2024-12-01

### Added
- Initial release
- Content creation tools (posts, images, polls, comments)
- Draft management system
- Post scheduling with timezone support
- Profile and company research tools
- Analytics and engagement tracking
- Multi-source profile enrichment with fallback chain
- OAuth 2.0 authentication for official API
- Cookie-based authentication for unofficial API
- Browser automation fallback with Playwright
- Secure credential storage in system keychain
