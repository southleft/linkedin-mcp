"""
LinkedIn Posts API Client.

Provides content creation capabilities using the official LinkedIn API
with the w_member_social scope (Share on LinkedIn product).

Supports:
- Text posts
- Image posts
- Video posts
- Document posts
- Polls
"""

import mimetypes
import re
from enum import Enum
from pathlib import Path
from typing import Any, TypeGuard
from urllib.parse import quote, urlsplit

import requests
import structlog

from linkedin_mcp.config.constants import LINKEDIN_API_VERSION, MAX_POST_LENGTH
from linkedin_mcp.services.linkedin import comment_api

logger = structlog.get_logger(__name__)


class PostVisibility(str, Enum):
    """Post visibility options."""

    PUBLIC = "PUBLIC"
    CONNECTIONS = "CONNECTIONS"


class MediaType(str, Enum):
    """Media types for uploads."""

    IMAGE = "IMAGE"
    VIDEO = "VIDEO"
    DOCUMENT = "DOCUMENT"


POLL_DURATIONS = {1: "ONE_DAY", 3: "THREE_DAYS", 7: "SEVEN_DAYS", 14: "FOURTEEN_DAYS"}
_POST_ID = re.compile(r"urn:li:(?:share|ugcPost):[0-9]+")
_EXTENSIONS = {
    MediaType.IMAGE: {".png", ".jpg", ".jpeg", ".gif"},
    MediaType.VIDEO: {".mp4"},
    MediaType.DOCUMENT: {".pdf", ".pptx", ".docx"},
}


def valid_official_post_urn(value: object) -> bool:
    return isinstance(value, str) and bool(_POST_ID.fullmatch(value))


def validate_comment(
    post_urn: str,
    text: str,
    parent_comment_urn: str | None,
    image_path: Path | None,
) -> str | None:
    """Validate the exact target, content and attachment for both preview and submission."""
    if not valid_official_post_urn(post_urn):
        return comment_api.POST_HINT
    if parent_comment_urn is not None and not comment_api.COMMENT.fullmatch(parent_comment_urn):
        return comment_api.PARENT_HINT
    if not text.strip() or len(text) > 1250:
        return "Provide a nonblank comment of 1–1250 characters."
    if image_path is not None:
        if not parent_comment_urn or not image_path.is_absolute():
            return "Provide an absolute local image path for a reply."
        return validate_media_file(image_path, MediaType.IMAGE)
    return None


def validate_post_text(text: str, *, media: bool = False) -> str | None:
    if not media and not text.strip():
        return "Post text cannot be empty."
    if len(text) > MAX_POST_LENGTH:
        return f"Post text exceeds the maximum of {MAX_POST_LENGTH} characters."
    return None


def validate_poll(question: str, options: list[str], duration_days: int) -> str | None:
    if not question.strip() or len(question) > 140:
        return "Provide a poll question of 1–140 characters."
    if not 2 <= len(options) <= 4 or any(not o.strip() or len(o) > 30 for o in options):
        return "Provide 2–4 poll options of 1–30 characters each."
    if duration_days not in POLL_DURATIONS:
        return "Poll duration must be 1, 3, 7, or 14 days."
    return None


def validate_media_file(path: Path, kind: MediaType) -> str | None:
    """Validate a local file before starting any upload. LinkedIn checks full media specs."""
    extensions = _EXTENSIONS[kind]
    if path.suffix.lower() not in extensions:
        return f"Expected a local {kind.value.lower()} file ({', '.join(sorted(extensions))})."
    try:
        if not path.is_file():
            return "Attachment must be an existing local file."
        size = path.stat().st_size
        if not size:
            return "The attachment is empty."
        if kind == MediaType.VIDEO and not 75_000 <= size <= 500_000_000:
            return "MP4 files must be between 75 kB and 500 MB."
        if kind == MediaType.DOCUMENT and size > 100_000_000:
            return "Documents must be at most 100 MB."
        with path.open("rb") as file:
            signature = file.read(12)
    except (OSError, ValueError):
        return "Cannot read the local attachment."
    if not matches_media_format(path.suffix.lower(), signature):
        return "Attachment content does not match its file type."
    return None


def matches_media_format(extension: str, data: bytes) -> bool:
    """Reject obvious mismatches without parsing an entire file."""
    if extension == ".mp4":
        return data[4:8] == b"ftyp"
    headers = {
        ".pdf": (b"%PDF-",),
        ".docx": (b"PK\x03\x04",),
        ".pptx": (b"PK\x03\x04",),
        ".png": (b"\x89PNG\r\n\x1a\n",),
        ".gif": (b"GIF87a", b"GIF89a"),
        ".jpg": (b"\xff\xd8\xff",),
        ".jpeg": (b"\xff\xd8\xff",),
    }
    return data.startswith(headers.get(extension, ()))


def _valid_upload_url(url: object) -> TypeGuard[str]:
    """Only send the attachment or bearer token to LinkedIn's HTTPS upload service."""
    if not isinstance(url, str):
        return False
    try:
        parsed = urlsplit(url)
        return (
            parsed.scheme == "https"
            and parsed.hostname in {"www.linkedin.com", "api.linkedin.com", "linkedin.com"}
            and parsed.port in (443, None)
            and parsed.username is None
            and "\\" not in url
        )
    except ValueError:
        return False


def post_failure(status: int | None = None) -> dict[str, Any]:
    """Do not return LinkedIn error bodies, which can echo content or credentials."""
    if status is not None and 400 <= status < 500 and status != 408:
        reason = {
            401: "Refresh the OAuth token.",
            403: "Check the author's permissions and w_member_social access.",
            404: "Check the exact share or ugcPost URN.",
            409: "Check LinkedIn for an existing post before retrying.",
            422: "Check for duplicate content or invalid post fields.",
            429: "Check your LinkedIn rate limits.",
        }.get(status, "Review the requested post and LinkedIn app configuration.")
        return {
            "success": False,
            "delivery": "rejected",
            "status_code": status,
            "error": f"LinkedIn rejected this request (HTTP {status}). {reason}",
        }
    return {
        "success": False,
        "delivery": "unconfirmed",
        "status_code": status,
        "error": "Post change unconfirmed. Check LinkedIn before attempting another submission.",
    }


class ReactionType(str, Enum):
    """
    LinkedIn reaction types for posts and comments.

    Maps to the UI labels:
    - LIKE = "Like" (thumbs up)
    - PRAISE = "Celebrate" (clapping hands)
    - EMPATHY = "Love" (heart)
    - INTEREST = "Insightful" (lightbulb)
    - APPRECIATION = "Support" (hands together)
    - ENTERTAINMENT = "Funny" (laughing face)

    Note: MAYBE is deprecated since API version 202307.
    """

    LIKE = "LIKE"
    PRAISE = "PRAISE"  # Celebrate
    EMPATHY = "EMPATHY"  # Love
    INTEREST = "INTEREST"  # Insightful
    APPRECIATION = "APPRECIATION"  # Support
    ENTERTAINMENT = "ENTERTAINMENT"  # Funny


def valid_reaction_target(urn: str) -> bool:
    return bool(
        valid_official_post_urn(urn)
        or re.fullmatch(r"urn:li:activity:[0-9]+", urn)
        or comment_api.COMMENT.fullmatch(urn)
    )


def normalize_reaction(value: str) -> ReactionType:
    aliases = {
        "CELEBRATE": "PRAISE",
        "LOVE": "EMPATHY",
        "INSIGHTFUL": "INTEREST",
        "SUPPORT": "APPRECIATION",
        "FUNNY": "ENTERTAINMENT",
    }
    return ReactionType(aliases.get(value.upper(), value.upper()))


def escape_little_text(text: str, preserve_hashtags: bool = True) -> str:
    """
    Escape reserved characters for LinkedIn's 'little text' format.

    LinkedIn's Posts API uses a special text format that requires certain
    characters to be escaped with a backslash to be treated as plaintext.

    Reserved characters: | { } @ [ ] ( ) < > # \\ * _ ~

    Args:
        text: The text to escape
        preserve_hashtags: If True, don't escape # when followed by word characters
                          (allows hashtags like #AI to work). Default True.

    See: https://learn.microsoft.com/en-us/linkedin/marketing/community-management/shares/little-text-format
    """
    # Characters to always escape (order matters: backslash first)
    always_escape = ["\\", "|", "{", "}", "[", "]", "<", ">", "*", "_", "~"]

    # Start with the original text
    result = text

    # Escape backslash first to avoid double-escaping
    for char in always_escape:
        result = result.replace(char, f"\\{char}")

    # Handle @ - escape unless it looks like a mention @[Name](urn:...)
    # For now, escape all @ since we don't support mentions yet
    result = result.replace("@", "\\@")

    # Handle ( and ) - escape them
    result = result.replace("(", "\\(")
    result = result.replace(")", "\\)")

    # Preserve #hashtag but escape standalone # when hashtags are enabled.
    return re.sub(r"#(?!\w)", r"\\#", result) if preserve_hashtags else result.replace("#", "\\#")


class LinkedInPostsClient:
    """
    LinkedIn Posts API client for content creation.

    Requires the w_member_social scope from "Share on LinkedIn" product.
    """

    API_BASE = "https://api.linkedin.com"
    API_VERSION = LINKEDIN_API_VERSION

    def __init__(self, access_token: str, member_urn: str | None = None):
        """
        Initialize the Posts API client.

        Args:
            access_token: OAuth access token with w_member_social scope
            member_urn: LinkedIn member URN (e.g., "urn:li:person:ABC123")
                       If not provided, will be fetched from userinfo
        """
        self.access_token = access_token
        self._member_urn = member_urn
        self._session = requests.Session()

    def _get_headers(self, content_type: str = "application/json") -> dict[str, str]:
        """Get headers for API requests."""
        return {
            "Authorization": f"Bearer {self.access_token}",
            "Content-Type": content_type,
            "X-Restli-Protocol-Version": "2.0.0",
            "LinkedIn-Version": self.API_VERSION,
        }

    @property
    def member_urn(self) -> str:
        """Get the authenticated member's URN."""
        if not self._member_urn:
            self._member_urn = self._fetch_member_urn()
        return self._member_urn

    def _fetch_member_urn(self) -> str:
        """Confirm the OAuth member identity before posting or commenting."""
        response = self._session.get(
            f"{self.API_BASE}/v2/userinfo",
            headers=self._get_headers(),
            timeout=15,
            allow_redirects=False,
        )
        if response.status_code != 200:
            raise ValueError("Could not fetch the member URN")
        data = response.json()
        member_id = data.get("sub") if isinstance(data, dict) else None
        if not isinstance(member_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", member_id):
            raise ValueError("LinkedIn returned an invalid member identity")
        return f"urn:li:person:{member_id}"

    def _create_post(
        self,
        text: str,
        visibility: PostVisibility,
        content: dict[str, Any] | None = None,
        **details: Any,
    ) -> dict[str, Any]:
        """Submit once and require LinkedIn's documented creation receipt."""
        try:
            author = self.member_urn
        except (requests.RequestException, ValueError):
            return {"success": False, "error": "Could not verify the OAuth member. No post sent."}
        payload: dict[str, Any] = {
            "author": author,
            "commentary": escape_little_text(text),
            "visibility": visibility.value,
            "distribution": {
                "feedDistribution": "MAIN_FEED",
                "targetEntities": [],
                "thirdPartyDistributionChannels": [],
            },
            "lifecycleState": "PUBLISHED",
            "isReshareDisabledByAuthor": False,
        }
        if content is not None:
            payload["content"] = content
        try:
            response = self._session.post(
                f"{self.API_BASE}/rest/posts",
                headers=self._get_headers(),
                json=payload,
                timeout=30,
                allow_redirects=False,
            )
        except requests.RequestException:
            return post_failure()
        urn = response.headers.get("x-restli-id")
        if response.status_code != 201 or not valid_official_post_urn(urn):
            return post_failure(response.status_code)
        return {
            "success": True,
            "post_urn": urn,
            "post_url": f"https://www.linkedin.com/feed/update/{urn}/",
            "author": payload["author"],
            "visibility": visibility.value,
            "text_length": len(text),
            **details,
        }

    def create_text_post(
        self,
        text: str,
        visibility: PostVisibility = PostVisibility.PUBLIC,
    ) -> dict[str, Any]:
        """Create a text-only post without truncating the reviewed content."""
        if error := validate_post_text(text):
            return {"success": False, "error": error}
        return self._create_post(text, visibility)

    def _initialize_upload(
        self,
        media_type: MediaType,
        file_size: int | None = None,
    ) -> dict[str, Any] | None:
        """Obtain a LinkedIn upload destination for the authenticated member."""
        try:
            parameters: dict[str, Any] = {"owner": self.member_urn}
            if media_type == MediaType.VIDEO:
                if not file_size:
                    return None
                parameters.update(
                    fileSizeBytes=file_size, uploadCaptions=False, uploadThumbnail=False
                )
            response = self._session.post(
                f"{self.API_BASE}/rest/{media_type.value.lower()}s?action=initializeUpload",
                headers=self._get_headers(),
                json={"initializeUploadRequest": parameters},
                timeout=30,
                allow_redirects=False,
            )
            if response.status_code != 200:
                return None
            body = response.json()
            value = body.get("value") if isinstance(body, dict) else None
            return value if isinstance(value, dict) else None
        except (requests.RequestException, ValueError):
            return None

    def _upload_media(self, upload_url: str, file_path: Path) -> bool:
        """Upload an image or document without following redirects with the token."""
        if not _valid_upload_url(upload_url):
            return False
        try:
            with file_path.open("rb") as file:
                response = self._session.put(
                    upload_url,
                    headers={
                        "Authorization": f"Bearer {self.access_token}",
                        "Content-Type": mimetypes.guess_type(file_path.name)[0]
                        or "application/octet-stream",
                    },
                    data=file,
                    timeout=120,
                    allow_redirects=False,
                )
            return response.status_code in (200, 201)
        except (OSError, requests.RequestException):
            return False

    def _upload_video_chunked(
        self, upload_instructions: list[dict[str, Any]], file_path: Path
    ) -> list[str] | None:
        """Cover the whole MP4 in order. The final range can extend past EOF."""
        parts: list[str] = []
        try:
            size = file_path.stat().st_size
            with file_path.open("rb") as file:
                for instruction in upload_instructions:
                    if not isinstance(instruction, dict):
                        return None
                    first, last = instruction.get("firstByte"), instruction.get("lastByte")
                    url = instruction.get("uploadUrl")
                    if (
                        not isinstance(first, int)
                        or not isinstance(last, int)
                        or first != file.tell()
                        or last < first
                        or first >= size
                        or not _valid_upload_url(url)
                    ):
                        return None
                    length = min(last + 1, size) - first
                    data = file.read(length)
                    if len(data) != length:
                        return None
                    response = self._session.put(
                        url,
                        headers={"Content-Type": "application/octet-stream"},
                        data=data,
                        timeout=120,
                        allow_redirects=False,
                    )
                    etag = response.headers.get("ETag", "").strip('"')
                    if response.status_code != 200 or not etag:
                        return None
                    parts.append(etag)
                return parts if parts and file.tell() == size else None
        except (OSError, requests.RequestException):
            return None

    def _finalize_video_upload(
        self, upload_token: str, uploaded_part_ids: list[str], video_urn: str
    ) -> bool:
        try:
            response = self._session.post(
                f"{self.API_BASE}/rest/videos?action=finalizeUpload",
                headers=self._get_headers(),
                json={
                    "finalizeUploadRequest": {
                        "uploadToken": upload_token,
                        "uploadedPartIds": uploaded_part_ids,
                        "video": video_urn,
                    }
                },
                timeout=30,
                allow_redirects=False,
            )
            return response.status_code in (200, 204)
        except requests.RequestException:
            return False

    def _create_media_post(
        self,
        text: str,
        kind: MediaType,
        path: Path,
        visibility: PostVisibility,
        *,
        title: str | None = None,
        alt_text: str | None = None,
    ) -> dict[str, Any]:
        """Create the post only after its requested attachment has uploaded."""
        if error := validate_post_text(text, media=True) or validate_media_file(path, kind):
            return {"success": False, "error": error}
        label = kind.value.lower()
        failed = {"success": False, "error": f"{kind.value.title()} upload failed. No post sent."}
        try:
            size = path.stat().st_size if kind == MediaType.VIDEO else None
        except OSError:
            return failed
        upload = self._initialize_upload(kind, size) or {}
        asset = upload.get(label)
        if not isinstance(asset, str) or not re.fullmatch(rf"urn:li:{label}:[A-Za-z0-9_-]+", asset):
            return failed
        if kind == MediaType.VIDEO:
            instructions, token = upload.get("uploadInstructions"), upload.get("uploadToken")
            if not isinstance(instructions, list) or not isinstance(token, str):
                return failed
            parts = self._upload_video_chunked(instructions, path)
            if not parts or not self._finalize_video_upload(token, parts, asset):
                return failed
        elif not self._upload_media(upload.get("uploadUrl", ""), path):
            return failed

        media = {"id": asset}
        if alt_text is not None:
            media["altText"] = alt_text
        if title is not None:
            media["title"] = title
        return self._create_post(text, visibility, {"media": media}, **{f"{label}_urn": asset})

    def create_image_post(
        self,
        text: str,
        image_path: Path,
        alt_text: str | None = None,
        visibility: PostVisibility = PostVisibility.PUBLIC,
    ) -> dict[str, Any]:
        return self._create_media_post(
            text, MediaType.IMAGE, image_path, visibility, alt_text=alt_text
        )

    def create_video_post(
        self,
        text: str,
        video_path: Path,
        title: str | None = None,
        visibility: PostVisibility = PostVisibility.PUBLIC,
    ) -> dict[str, Any]:
        return self._create_media_post(text, MediaType.VIDEO, video_path, visibility, title=title)

    def create_document_post(
        self,
        text: str,
        document_path: Path,
        title: str | None = None,
        visibility: PostVisibility = PostVisibility.PUBLIC,
    ) -> dict[str, Any]:
        if title is None:
            title = document_path.stem.replace("_", " ").replace("-", " ")
        return self._create_media_post(
            text, MediaType.DOCUMENT, document_path, visibility, title=title
        )

    def create_poll(
        self,
        question: str,
        options: list[str],
        duration_days: int = 7,
        visibility: PostVisibility = PostVisibility.PUBLIC,
    ) -> dict[str, Any]:
        if error := validate_poll(question, options, duration_days):
            return {"success": False, "error": error}
        poll = {
            "question": question,
            "options": [{"text": option} for option in options],
            "settings": {"duration": POLL_DURATIONS[duration_days]},
        }
        return self._create_post(
            question,
            visibility,
            {"poll": poll},
            question=question,
            options=options,
            duration_days=duration_days,
        )

    def delete_post(self, post_urn: str) -> dict[str, Any]:
        if not valid_official_post_urn(post_urn):
            return {"success": False, "error": "Expected a LinkedIn share or ugcPost URN."}
        try:
            response = self._session.delete(
                f"{self.API_BASE}/rest/posts/{quote(post_urn, safe='')}",
                headers={**self._get_headers(), "X-RestLi-Method": "DELETE"},
                timeout=30,
                allow_redirects=False,
            )
        except requests.RequestException:
            return post_failure()
        if response.status_code != 204:
            return post_failure(response.status_code)
        return {"success": True, "post_urn": post_urn}

    def get_post(self, post_urn: str) -> dict[str, Any] | None:
        if not valid_official_post_urn(post_urn):
            return None
        try:
            response = self._session.get(
                f"{self.API_BASE}/rest/posts/{quote(post_urn, safe='')}",
                headers=self._get_headers(),
                timeout=30,
                allow_redirects=False,
            )
            post = response.json() if response.status_code == 200 else None
            return post if isinstance(post, dict) else None
        except (requests.RequestException, ValueError):
            return None

    def update_post(
        self,
        post_urn: str,
        text: str | None = None,
        image_path: Path | None = None,
        alt_text: str | None = None,
    ) -> dict[str, Any]:
        """The Posts API supports updating commentary, not replacing an attachment."""
        if not valid_official_post_urn(post_urn):
            return {"success": False, "error": "Expected a LinkedIn share or ugcPost URN."}
        if image_path is not None or alt_text is not None:
            return {"success": False, "error": "Only post text can be edited."}
        if error := validate_post_text(text or ""):
            return {"success": False, "error": error}
        try:
            response = self._session.post(
                f"{self.API_BASE}/rest/posts/{quote(post_urn, safe='')}",
                headers={**self._get_headers(), "X-RestLi-Method": "PARTIAL_UPDATE"},
                json={"patch": {"$set": {"commentary": escape_little_text(text or "")}}},
                timeout=30,
                allow_redirects=False,
            )
        except requests.RequestException:
            return post_failure()
        if response.status_code != 204:
            return post_failure(response.status_code)
        return {"success": True, "post_urn": post_urn, "updated_fields": ["commentary"]}

    def _comments_url(self, urn: str) -> str:
        return f"{self.API_BASE}/rest/socialActions/{quote(urn, safe='')}/comments"

    def create_comment(
        self,
        post_urn: str,
        text: str,
        parent_comment_urn: str | None = None,
        image_path: Path | None = None,
    ) -> dict[str, Any]:
        """Send one comment or reply. Never substitute an activity for the original post."""
        if error := validate_comment(post_urn, text, parent_comment_urn, image_path):
            return {"success": False, "error": error}

        # LinkedIn's nested-comment endpoint uses the full composite comment URN
        # in the path and parentComment. The object is still the original post.
        try:
            actor = self.member_urn
        except (requests.RequestException, ValueError):
            return {"success": False, "error": "Could not verify the member. No comment sent."}
        payload: dict[str, Any] = {"actor": actor, "object": post_urn, "message": {"text": text}}
        if parent_comment_urn:
            payload["parentComment"] = parent_comment_urn
        image_urn = None
        if image_path is not None:
            upload = self._initialize_upload(MediaType.IMAGE) or {}
            image_urn = upload.get("image")
            upload_url = upload.get("uploadUrl")
            if (
                not isinstance(image_urn, str)
                or not comment_api.IMAGE.fullmatch(image_urn)
                or not isinstance(upload_url, str)
                or not self._upload_media(upload_url, image_path)
            ):
                return {"success": False, "error": "Image upload failed. No comment sent."}
            payload["content"] = [{"entity": {"image": image_urn}}]

        try:
            response = self._session.post(
                self._comments_url(parent_comment_urn or post_urn),
                headers=self._get_headers(),
                json=payload,
                timeout=30,
                allow_redirects=False,
            )
        except requests.RequestException:
            return comment_api.write_error()
        if response.status_code != 201:
            return comment_api.write_error(response.status_code)
        try:
            body = response.json()
        except ValueError:
            body = {}
        if not isinstance(body, dict) or body.get("error") or body.get("success") is False:
            return comment_api.write_error(201)
        try:
            comment_id, urn = comment_api.comment_identity(
                body, response.headers.get("x-restli-id")
            )
            if parent_comment_urn and comment_id:
                comment_api.check_reply(parent_comment_urn, comment_id, urn)
        except ValueError:
            return comment_api.write_error(201)
        if (
            not comment_id
            or body.get("parentComment", parent_comment_urn) != parent_comment_urn
            or body.get("actor", actor) != actor
            or (valid_official_post_urn(body.get("object")) and body["object"] != post_urn)
        ):
            return comment_api.write_error(201)
        return {
            "success": True,
            "comment_id": comment_id,
            "comment_urn": urn,
            "post_urn": post_urn,
            "parent_comment_urn": parent_comment_urn,
            "image_urn": image_urn,
            "text": text,
        }

    def get_post_comments(self, post_urn: str, start: int = 0, count: int = 50) -> dict[str, Any]:
        """Get one page for a share, ugcPost or composite parent comment URN."""
        parent = post_urn if comment_api.COMMENT.fullmatch(post_urn) else None
        if not parent and not valid_official_post_urn(post_urn):
            return {"success": False, "comments": [], "error": comment_api.POST_HINT}
        if start < 0 or not 1 <= count <= 100:
            return {"success": False, "comments": [], "error": "Use start >= 0 and count 1–100."}
        try:
            response = self._session.get(
                self._comments_url(post_urn),
                headers=self._get_headers(),
                params={"start": start, "count": count},
                timeout=15,
                allow_redirects=False,
            )
            if response.status_code != 200:
                hint = {
                    401: "Refresh your OAuth token.",
                    403: comment_api.READ_HINT,
                    429: "Check your LinkedIn rate limits.",
                }.get(response.status_code, "Check the target and access.")
                return {
                    "success": False,
                    "status_code": response.status_code,
                    "error": f"Could not read comments (HTTP {response.status_code}). {hint}",
                    "comments": [],
                }
            return comment_api.comment_page(response.json(), parent, start, count)
        except (requests.RequestException, ValueError, AttributeError, TypeError):
            return {"success": False, "error": "Could not read LinkedIn comments.", "comments": []}

    def delete_comment(self, post_urn: str, comment_id: str) -> dict[str, Any]:
        """Delete a member's own comment by numeric ID on its original post."""
        if not valid_official_post_urn(post_urn):
            return {"success": False, "error": comment_api.POST_HINT}
        if not (numeric_id := comment_api.numeric_id(comment_id)):
            return {"success": False, "error": comment_api.ID_HINT}
        try:
            response = self._session.delete(
                f"{self._comments_url(post_urn)}/{numeric_id}",
                headers=self._get_headers(),
                timeout=30,
                allow_redirects=False,
            )
        except requests.RequestException:
            return comment_api.write_error()
        if response.status_code != 204:
            return comment_api.write_error(response.status_code)
        return {"success": True, "comment_id": numeric_id, "post_urn": post_urn}

    def create_reaction(
        self, target_urn: str, reaction_type: ReactionType | str = ReactionType.LIKE,
    ) -> dict[str, Any]:
        """Create a single reaction using the exact root URN."""
        try:
            kind = normalize_reaction(reaction_type)
        except ValueError:
            return {"success": False, "error": "Unsupported reaction type."}
        return self._change_reaction(target_urn, kind)

    def delete_reaction(self, target_urn: str) -> dict[str, Any]:
        """Remove the signed-in actor's reaction from an exact entity."""
        return self._change_reaction(target_urn, None)

    def _change_reaction(self, target: str, kind: ReactionType | None) -> dict[str, Any]:
        if not valid_reaction_target(target):
            return {"success": False, "error": "Invalid reaction target."}
        endpoint = f"{self.API_BASE}/rest/reactions"
        status = None
        try:
            actor = quote(self.member_urn, safe="")
            if kind is not None:
                response = self._session.post(
                    f"{endpoint}?actor={actor}",
                    headers=self._get_headers(),
                    json={"root": target, "reactionType": kind.value},
                    timeout=15,
                    allow_redirects=False,
                )
                if response.status_code == 201:
                    return {
                        "success": True,
                        "target_urn": target,
                        "reaction_type": kind.value,
                        "reaction_id": response.headers.get("x-restli-id"),
                    }
            else:
                response = self._session.delete(
                    f"{endpoint}/(actor:{actor},entity:{quote(target, safe='')})",
                    headers=self._get_headers(),
                    timeout=15,
                    allow_redirects=False,
                )
                if response.status_code in (200, 204):
                    return {"success": True, "target_urn": target}
            status = response.status_code
        except (ValueError, requests.RequestException):
            pass
        if status is not None and 400 <= status < 500 and status != 408:
            return {
                "success": False,
                "status_code": status,
                "delivery": "rejected",
                "error": {
                    403: comment_api.WRITE_HINT,
                    404: "LinkedIn could not find the target or reaction.",
                    409: "Check the existing reaction. The requested change was not verified.",
                    429: "LinkedIn rate limit reached. Wait before trying again.",
                }.get(status, f"LinkedIn rejected this reaction change (HTTP {status})."),
            }
        return {
            "success": False,
            "status_code": status,
            "delivery": "unconfirmed",
            "error": "Reaction change unconfirmed. Check LinkedIn before trying again.",
        }

    def debug_context(self) -> dict[str, Any]:
        """
        Get debug information about the Posts client.

        Returns:
            Debug info dict
        """
        return {
            "client_type": "posts_api",
            "api_version": self.API_VERSION,
            "member_urn": self._member_urn or "not_fetched",
            "available_features": [
                "create_text_post",
                "create_image_post",
                "create_video_post",
                "create_document_post",
                "create_poll",
                "create_comment",
                "delete_comment",
                "create_reaction",
                "delete_reaction",
                "delete_post",
                "get_post",
            ],
            "required_scopes": {
                "posts": "w_member_social",
                "comments_reactions": "w_member_social_feed",
            },
            "required_products": {
                "posts": "Share on LinkedIn",
                "comments_reactions": "Community Management API",
            },
        }
