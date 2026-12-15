# LinkedIn MCP capabilities

[Review-only setup](docs/setup.md) provides two tools. Use `demo_linkedin_inbox` for fictional inputs and `review_linkedin_items` to prioritize supplied text. It has no live tools, persistence or LinkedIn credentials. Your assistant drafts in chat.

The rest of this reference describes the [full server](docs/connected.md). Use `get_auth_status` to inspect its loaded permissions before making live calls.

## Choose how to read each channel

| Source | Coverage | Setup and limitations |
| --- | --- | --- |
| Supplied observations | Specific DM previews and comments chosen by the user | Supply permitted fields as `browser_previews` or `browser_comments`. This input format needs no saved session, app or cookie export. The server never attaches to your personal Chrome session. |
| Official member API | Posts and comment threads accessible to an approved app | Use `get_comments_official` and `get_comment_replies` for strictly official reads. Supply exact share or ugcPost URNs. [Reading comments](https://learn.microsoft.com/en-us/linkedin/marketing/community-management/shares/comments-api?view=li-lms-2026-11) and [finding your posts](https://learn.microsoft.com/en-us/linkedin/marketing/community-management/community-management-overview?view=li-lms-2026-11) have separate permissions. |
| Optional provider | Public posts and available comments, including activity URNs when supported | Set `THIRDPARTY_RAPIDAPI_KEY` for a subscribed provider such as Professional Network Data. An explicit `profile_id` or `LINKEDIN_PROFILE_ID` selects provider discovery. A provider may receive identifiers, charge per request or omit replies. |
| Legacy messaging session | Recent conversations and message history, where available | Separate browser state, independent of OAuth and your Chrome sign-in. The unofficial interface may fail or trigger account restrictions. Supplied observations avoid this dependency. |

The combined inbox can fall back to a configured provider when official reads fail. For official discovery, leave both profile settings unset. Pass `post_urns` to skip discovery entirely. With `conversation_limit=0`, the inbox skips live messaging. With `post_limit=0` and no `post_urns`, it skips live post reads.

[LinkedIn restricts unauthorized website automation](https://www.linkedin.com/help/linkedin/answer/a1341543). A login alone does not authorize scraping. The unofficial session tools are separate from the supported developer APIs. The browser CLI, where permitted, uses Playwright Chromium and `linkedin-mcp-auth browser`. Its session file at `~/.linkedin-mcp/browser-session/session.json` is sensitive. Stop the server before `linkedin-mcp-auth logout --browser`. Use `logout --oauth` to clear stored OAuth credentials.

## Review supplied activity

Use a consistent owner profile slug. Provide only information you're authorized to share with the host. Never pass credentials, cookies or a browser profile. The following sample can be passed to `check_linkedin_inbox` without a live channel or new tracking records.

```json
{
  "profile_id": "example-owner",
  "record": false,
  "conversation_limit": 0,
  "post_limit": 0,
  "browser_previews": [
    {
      "thread": "Example buyer",
      "text": "Could you send an estimate?",
      "direction": "inbound",
      "displayed_time": "10:42 AM",
      "group": false
    }
  ],
  "browser_comments": [
    {
      "post_urn": "urn:li:activity:123",
      "author": "Example reader",
      "text": "How did you measure the impact?",
      "displayed_time": "2h",
      "is_self": false,
      "answered_by_me": false
    }
  ]
}
```

Each supplied array replaces that channel's live read and accepts 1–100 observations. Omit empty arrays. Keep the other channel's limit at zero to skip it. Use either `browser_comments` or `post_urns` for a check. Omit sender prefixes from preview text, mark “You” rows `outbound`, and use `unknown` for uncertain direction. Omit `group` and `is_self` when unsure.

Supplied observations always give partial coverage. Identical previews can merge, and edits or source changes can appear new. They provide no verified send target. Keep drafts provisional until the conversation or comment is verified.

## Decide what needs a response

- Check `success`, `partial`, `coverage`, warnings and `summary.remaining_in_window` first. The default live check requests 20 recent conversations, 3 posts and 20 comments per post, returning up to 20 items. DM coverage is the latest message per thread on the first available page. Replies on posts may be incomplete.
- Review `intent`, `evidence`, `priority`, `next_step` and `draft_recommended` as rule-based suggestions. For official member comments the classifier focuses on questions, acknowledgments, sensitive issues and declines. Follow [member data use and retention limits](https://learn.microsoft.com/en-us/linkedin/marketing/restricted-use-cases?view=li-lms-2026-11). Respect opt-outs. Verify unanswered questions, participants and prior commitments before drafting.
- Use `view="open"` for unresolved items, `"new"` for first observations and `"all"` to include locally resolved items still visible. First observations can predate the check. The local inbox table stores hashed identifiers and review status for returned items. `record=false` previews without registering them. The host still sees the text.
- After review, use `set_inbox_status` with recorded item IDs and `open`, `done` or `dismissed`. This leaves LinkedIn read status unchanged.
- With a verified conversation ID, `prepare_dm_reply` returns recent context and a drafting brief. Draft in chat. Only after approval of the exact destination, text and any attachment may the host pass `confirm_send=true` to a DM or comment tool. Pass the brief's `expected_last_message_id` when replying to catch a changed thread. Never retry uncertain delivery automatically.

## Publishing and analytics

- [Preview a post](docs/connected.md#publish-after-review) with `review_linkedin_post`. The post tools use the [Posts API](https://learn.microsoft.com/en-us/linkedin/marketing/community-management/shares/posts-api?view=li-lms-2026-11) and [Poll API](https://learn.microsoft.com/en-us/linkedin/marketing/community-management/shares/poll-post-api?view=li-lms-2026-11). Comments and reactions require their own write scope. This server acts as the authorized member. It does not publish as an organization.
- [Review a thread](docs/connected.md#reply-in-the-right-thread) with `review_comment_thread`. The inbox checks up to three reply threads per post, prioritizing reported replies. The official page tools take `count` from 1 to 100 and a zero-based `start`. Follow `next_start` until it is null. If `truncated` is still true, report the gap. A missing count means unknown.
- Use `get_my_post_analytics` for [official lifetime totals](docs/connected.md#measure-results). The defaults are `IMPRESSION`, `MEMBERS_REACHED`, `RESHARE`, `REACTION` and `COMMENT`. You can also request `POST_SAVE`, `POST_SEND`, `LINK_CLICKS`, `PREMIUM_CTA_CLICKS`, `FOLLOWER_GAINED_FROM_CONTENT` and `PROFILE_VIEW_FROM_CONTENT`. Omitting both `post_urns` and `aggregate` selects the three most recent posts via official discovery.
- `analyze_post_audience` groups identifiable commenters and highlights questions without a visible self-reply. Treat missing authors and unseen replies as gaps. `analyze_my_content_performance`, `get_my_posting_recommendations` and `generate_my_content_calendar` use provider data. Timing suggestions use the server's timezone and are hypotheses to test. The older `get_post_analytics` uses a legacy client and cannot supply official impressions.

## Troubleshooting

| Symptom | What to check |
| --- | --- |
| `confirmation_required` | A preview is awaiting approval. Inspect the exact action, target, text, audience and files. |
| `restart_required` or `expired` | Restart after authorizing. Renew expired credentials with `oauth --force` and all needed flags, including TLS options when applicable. |
| HTTP 403 | Check your app's approved products and `get_auth_status`. A posting grant alone does not unlock the thread tools. |
| HTTP 429 | Pause and review quota. The analytics client stops remaining calls after this response. |
| A known post works but discovery fails | Keep the original created post URN and use `--post-urn`. Activity IDs cannot be converted by replacing their prefix. |
| Empty or partial inbox | Inspect each channel in `coverage`, including truncation and source warnings. Only a successful read can establish an empty window. |
| `delivery="unconfirmed"` | Check LinkedIn manually for the exact change. Automatic retries can duplicate a post or reply. |

## Registered tools

The server registers 91 tools. Availability depends on the account, product permissions, provider access and feature flags. The host's `tools/list` response gives the exact argument schemas.

| Task | Tools |
| --- | --- |
| Review and track | `check_linkedin_inbox`, `set_inbox_status`, `prepare_dm_reply` |
| Read DMs | `get_conversations`, `get_conversation`, `get_conversation_details` |
| Change messaging state | `reply_to_conversation`, `send_message`, `mark_conversation_as_seen` |
| Read posts and engagement | `get_my_posts`, `get_profile_posts`, `get_feed`, `get_post_comments`, `get_comments_official`, `get_comment_replies`, `get_post_reactions` |
| Comment or react | `create_comment`, `delete_comment`, `create_reaction`, `delete_reaction` |
| Publish and edit | `create_post`, `create_image_post`, `create_video_post`, `create_document_post`, `create_poll`, `edit_post`, `delete_post` |
| Manage post drafts | `analyze_draft_content`, `create_draft`, `list_drafts`, `get_draft`, `update_draft`, `delete_draft`, `publish_draft` |
| Manage schedule entries | `schedule_post`, `list_scheduled_posts`, `get_scheduled_post`, `update_scheduled_post`, `cancel_scheduled_post` |
| Measure post performance | `get_my_post_analytics`, `get_post_analytics`, `analyze_engagement`, `analyze_post_audience`, `generate_engagement_report` |
| Plan content | `analyze_content_performance`, `analyze_optimal_posting_times`, `analyze_hashtag_performance`, `analyze_my_content_performance`, `get_my_posting_recommendations`, `generate_my_content_calendar` |
| Research people | `get_my_profile`, `get_profile`, `batch_get_profiles`, `get_profile_contact_info`, `get_profile_skills`, `get_profile_interests`, `get_similar_profiles`, `get_profile_articles`, `get_article`, `get_profile_views`, `get_network_stats` |
| Review and edit profile | `get_profile_sections`, `get_profile_completeness`, `update_profile_headline`, `update_profile_summary`, `upload_profile_photo`, `upload_background_photo`, `add_profile_skill` |
| Research organizations | `get_company`, `get_company_by_domain`, `get_company_updates`, `get_organization_followers`, `get_school` |
| Search people, companies and content | `search_people`, `search_companies`, `search_content` |
| Search ads | `search_ads`, `search_ads_by_advertiser`, `search_ads_by_keyword` |
| Explore jobs | `search_jobs`, `get_job`, `get_job_skills` |
| Manage connections | `get_invitations`, `send_connection_request`, `reply_invitation`, `remove_connection` |
| Diagnose | `get_auth_status`, `debug_context`, `get_cache_stats`, `get_rate_limit_status`, `check_browser_automation_status` |

`send_message` requires one exact recipient matched to an existing direct thread. `mark_conversation_as_seen` uses the separate legacy client and requires `confirm_seen=true`. Draft and schedule entries are held in process memory. A schedule entry alone does not run a publisher.

Prompts include `review_linkedin_inbox`, `review_linkedin_post`, `review_comment_thread`, `engagement_analysis_prompt`, `content_strategy` and `competitor_analysis`. The `linkedin://server/info` resource reports server configuration and status. See [setup and examples](README.md).
