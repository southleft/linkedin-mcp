# LinkedIn MCP capabilities

Start with the `review_linkedin_inbox` prompt or call `check_linkedin_inbox`. Each check covers a recent window on demand. The server is idle between calls. For repeated checks while a terminal is open, use the [foreground watcher](README.md#check-from-a-terminal).

## Choose how to read each channel

| Source | What it can check | How to use it |
| --- | --- | --- |
| Signed-in Chrome | DM previews and comments visible to an authorized browser-capable host | The host supplies `browser_previews` and/or `browser_comments`. This path needs no cookie export, developer app or separate browser login. |
| Dedicated messaging browser | Recent threads, message history and reply preparation | Install Chromium with `playwright install chromium`, run `linkedin-mcp-auth browser`, then restart the server. Verify with `get_conversations(limit=1)`. This uses unofficial LinkedIn endpoints that may change or be unavailable. |
| Official API | Your recent posts and comments on share or ugcPost URNs | For approved apps, run `linkedin-mcp-auth oauth --read-posts --read-comments`. The [Posts API](https://learn.microsoft.com/en-us/linkedin/marketing/community-management/shares/posts-api?view=li-lms-2026-06) requires `r_member_social` for member post discovery. The [Social Actions API](https://learn.microsoft.com/en-us/linkedin/marketing/community-management/shares/network-update-social-actions?view=li-lms-2026-08) restricts `r_member_social_feed` for member comment reads. |
| Configured post provider | Public posts and available comments, including activity URNs | Supply your public profile slug or URL via `profile_id` or `LINKEDIN_PROFILE_ID`. A configured RapidAPI provider such as Professional Network Data (PND) may receive profile or post identifiers and charge for requests. Access depends on your subscription. |

Use `get_auth_status` for local configuration. A saved session still needs a successful read to confirm access. An explicit profile selects provider-based discovery. Leave both profile settings unset to try official discovery first. Supply `post_urns` to check 1–10 known posts directly.

## Review visible activity in Chrome

With the user's authorization, the host reads visible rows in the messaging overlay without opening unread threads. On the user's own posts, select **Most recent** when available and check existing replies. The MCP server receives only the supplied observations. Use the same owner profile slug on each check.

These sample arguments preview both channels without recording observations. Replace the fictional values with visible data.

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

Chrome observations always give partial coverage. Identical previews can merge, and edits or source changes can appear new. They provide no verified send target. Keep drafts provisional until the conversation or comment is verified.

## Decide what needs a response

- Check `success`, `partial`, `coverage`, warnings and `summary.remaining_in_window` first. The default live check requests 20 recent conversations, 3 posts and 20 comments per post, returning up to 20 items. DM coverage is the latest message per thread on the first available page. Replies on posts may be incomplete.
- Review `intent`, `evidence`, `priority`, `next_step` and `draft_recommended` as rule-based suggestions. Separate concrete buying questions and referrals from vendor offers. Respect opt-outs. Verify unanswered questions, participants and prior commitments before drafting.
- Use `view="open"` for unresolved items, `"new"` for first observations and `"all"` to include locally resolved items still visible. First observations can predate the check. The local inbox table stores hashed identifiers and review status for returned items. `record=false` previews without registering them. The host still sees the text.
- After review, use `set_inbox_status` with recorded item IDs and `open`, `done` or `dismissed`. This leaves LinkedIn read status unchanged.
- With a verified conversation ID, `prepare_dm_reply` returns recent context and a drafting brief. Draft in chat. Only after approval of the exact destination, text and any attachment may the host pass `confirm_send=true` to a DM or comment tool. Pass the brief's `expected_last_message_id` when replying to catch a changed thread. Never retry uncertain delivery automatically.

## Registered tools

The server registers 90 tools. Availability depends on the account, product permissions, provider access and feature flags. The host's `tools/list` response gives the exact argument schemas.

| Task | Tools |
| --- | --- |
| Review and track | `check_linkedin_inbox`, `set_inbox_status`, `prepare_dm_reply` |
| Read DMs | `get_conversations`, `get_conversation`, `get_conversation_details` |
| Change messaging state | `reply_to_conversation`, `send_message`, `mark_conversation_as_seen` |
| Read posts and engagement | `get_my_posts`, `get_profile_posts`, `get_feed`, `get_post_comments`, `get_comments_official`, `get_post_reactions` |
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

Other prompts are `engagement_analysis_prompt`, `content_strategy` and `competitor_analysis`. The `linkedin://server/info` resource reports server configuration and status. See [setup and examples](README.md).
