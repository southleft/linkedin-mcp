"""Local review. No server configuration, file-backed inbox, or account clients."""

import json
from pathlib import Path
from typing import Any

from linkedin_mcp.services.triage import triage


def review(items: list[dict[str, Any]]) -> dict[str, Any]:
    """Use the full inbox's triage rules, without inventing owners or post identifiers."""
    rows = []
    for index, item in enumerate(items, 1):
        direction = item.get("direction", "unknown")
        if direction == "outbound" or item.get("answered_by_me"):
            continue
        public = item["channel"] == "comment"
        rows.append(
            {
                "number": index,
                "author": item.get("author") or f"Item {index}",
                "channel": item["channel"],
                "text": item["text"],
                **triage(
                    item["text"],
                    direction=direction,
                    public=public,
                    group=not public and item.get("group") is not False,
                    profile_management=public,
                ),
            }
        )
    rows.sort(key=lambda row: {"high": 0, "normal": 1, "low": 2}[row["priority"]])
    return {
        "source": "supplied_text",
        "coverage": "Only the supplied text. No LinkedIn account or reply history checked.",
        "received": len(items),
        "excluded": len(items) - len(rows),
        "items": rows,
    }


def sample() -> dict[str, Any]:
    """Use the same synthetic input as the full server's integration test."""
    source = Path(__file__).resolve()
    path = source.parents[1] / "inbox_sample.json"
    if not path.is_file():  # Editable source checkout
        path = source.parents[3] / "examples" / "inbox.json"
    fixture = json.loads(path.read_text(encoding="utf-8"))
    messages = [
        {**row, "channel": "dm", "author": row["thread"]} for row in fixture["browser_previews"]
    ]
    comments = [
        {**row, "channel": "comment", "direction": "inbound"} for row in fixture["browser_comments"]
    ]
    report = review(messages + comments)
    report["source"] = "fictional_demo"
    return report


def format_sample(report: dict[str, Any]) -> str:
    lines = ["Who's still waiting on me?  |  Fictional inbox  |  No account accessed"]
    for row in report["items"]:
        label = "DM" if row["channel"] == "dm" else "Comment"
        lines.extend(
            [
                "",
                f"{row['priority'].upper()}  {row['author']} ({label})",
                f"  {row['text']}",
                f"  -> {row['next_step']}",
            ]
        )
    return "\n".join(lines)
