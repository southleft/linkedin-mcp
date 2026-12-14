"""Visible observations supplied by an MCP host with access to signed-in Chrome.

No credentials, browser control, thread URLs or external actions are accepted here.
"""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class BrowserPreview(BaseModel):
    """One visible row of the LinkedIn messaging overlay, never a send target."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    thread: str = Field(min_length=1, max_length=200, description="Visible conversation heading")
    text: str = Field(max_length=4000, description="Visible preview, without sender prefix")
    direction: Literal["inbound", "outbound", "unknown"] = "unknown"
    displayed_time: str | None = Field(None, max_length=50)
    group: bool | None = None


class BrowserComment(BaseModel):
    """One visible comment or reply under a specific post, never a send target."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    post_urn: str = Field(pattern=r"^urn:li:(activity|ugcPost|share):[0-9]{1,25}$")
    author: str = Field(min_length=1, max_length=200)
    text: str = Field(min_length=1, max_length=4000)
    displayed_time: str | None = Field(None, max_length=50)
    is_self: bool | None = None
    answered_by_me: bool = False
