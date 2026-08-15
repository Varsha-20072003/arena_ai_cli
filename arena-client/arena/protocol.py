"""Arena protocol layer.

This module is the *contract* between this client and Arena's current network
API. Everything Arena-specific (endpoint paths, header shape, request body
schema, auth-cookie family, SSE event codes) is centralised here so that when
Arena changes something, this is the only file that needs to change.

The values below were verified against the live arena.ai implementation
(2026-08): the ``/text/direct`` page still embeds an ``initialModels`` catalog,
chat is a POST to ``/nextjs-api/stream/create-evaluation`` returning an
AI-SDK-style stream, and authentication is a Supabase SSR cookie family
prefixed ``arena-auth-prod``. See docs/ARENA_PROTOCOL.md.
"""

from __future__ import annotations

import json
import re
import secrets
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Dict, List, Mapping, Optional

# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------

ARENA_BASE_URL = "https://arena.ai"

#: The Direct chat page — source of truth for the live model catalog.
TEXT_DIRECT_PATH = "/text/direct"
TEXT_DIRECT_URL = ARENA_BASE_URL + TEXT_DIRECT_PATH

#: Chat endpoint — POST a direct-battle evaluation, stream an NDJSON/SSE reply.
CHAT_PATH = "/nextjs-api/stream/create-evaluation"
CHAT_URL = ARENA_BASE_URL + CHAT_PATH

#: Session/identity endpoint — 200 + ``{"user": {...}}`` when authenticated.
ME_PATH = "/api/me"
ME_URL = ARENA_BASE_URL + ME_PATH

# ---------------------------------------------------------------------------
# Authentication
# ---------------------------------------------------------------------------

#: Supabase SSR auth cookie family. Detection is dynamic (any cookie whose name
#: starts with this prefix is part of the Arena session). Known current
#: variants: ``arena-auth-prod-v1``, ``arena-auth-prod-v1.0``, ``arena-auth-prod-v1.1``,
#: and the user-observed ``arena-auth-prod-v2`` family.
AUTH_COOKIE_PREFIX = "arena-auth-prod"
AUTH_COOKIE_RE = re.compile(r"^arena-auth-prod(?:-v[0-9]+)?(?:\.[0-9]+)?$")

#: Cloudflare cookies that are part of a valid browser-like session.
CLOUDFLARE_COOKIE_RE = re.compile(r"^(cf_clearance|__cf_bm|__cflb|cf_chl_)")

#: Arena model ids are UUIDs (v7). This is how ``modelAId`` is addressed.
ARENA_MODEL_ID_RE = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.IGNORECASE
)

#: Browser surface Arena's UI presents. Kept configurable in one place.
#: Values match the browser surface that produced Arena's accepted chat
#: requests when captured live (Chromium 151 on Linux).
CHROME_VERSION = "151"
USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    f"(KHTML, like Gecko) Chrome/{CHROME_VERSION}.0.0.0 Safari/537.36"
)
SEC_CH_UA = f'"Chromium";v="{CHROME_VERSION}", "Not=A?Brand";v="99"'

#: reCAPTCHA v3 site key Arena mints ``recaptchaV3Token`` with (from the
#: current JS bundle). Used to mint fresh tokens from a real browser context.
RECAPTCHA_V3_SITEKEY = "6LeTGMcsAAAAALuIlkVwIxaAuZA8VledA6d3Nnb0"
RECAPTCHA_V3_ACTION = "chat_submit"
#: reCAPTCHA v2 checkbox sitekey Arena falls back to when the v3 token is
#: rejected ("recaptcha validation failed"): the app renders this checkbox,
#: the user proves they are human, and the resulting token is POSTed in the
#: *same* ``recaptchaV3Token`` body field. Mirrors arena.ai's own escalation.
RECAPTCHA_V2_SITEKEY = "6Le3_cYsAAAAAGwWOK2RLDgNI15Bh8C0yLBOL1yL"
#: reCAPTCHA tokens are short-lived (~2 minutes); below this age they are used.
RECAPTCHA_MAX_AGE_SECONDS = 90

#: Server-side error messages (extracted from the live JS bundle, 2026-08).
RECAPTCHA_VALIDATION_FAILED_MESSAGE = "recaptcha validation failed"
PROMPT_FAILED_ERROR_MESSAGE = "prompt failed"
RATE_LIMIT_REACHED_ERROR_MESSAGE = "rate limit reached"
SESSION_TOKEN_LIMIT_ERROR_MESSAGE = (
    "This session has reached its token usage limit. "
    "Please start a new chat to continue."
)
LONG_PROMPT_ERROR_MESSAGE = "Conversation is too long. Please start a new chat."


# ---------------------------------------------------------------------------
# Model catalog (embedded in the /text/direct page)
# ---------------------------------------------------------------------------

#: Markers that delimit the ``initialModels`` JSON array inside the Next.js
#: page payload. The array is embedded escaped (``\\"initialModels\\":[``) or
#: plain (``"initialModels":[``) and terminates before the following key.
INITIAL_MODELS_MARKERS = ('\\"initialModels\\":[', '"initialModels":[')
INITIAL_MODELS_TERMINATORS = (
    '],"initialModelAId"',
    '],"initialModelBId"',
    '],"initialModelA' + '"',
    '],"initialModels"',  # defensive
)


@dataclass
class RawModelEntry:
    """One row of Arena's ``initialModels`` catalog (before filtering)."""

    id: str
    public_name: str
    display_name: str
    name: str = ""
    organization: str = ""
    provider: str = ""
    user_selectable: bool = True
    rank: Optional[int] = None
    rank_by_modality: Dict[str, int] = field(default_factory=dict)
    capabilities: Dict[str, Any] = field(default_factory=dict)
    raw: Dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "RawModelEntry":
        rank_by = data.get("rankByModality") or {}
        return cls(
            id=str(data.get("id") or ""),
            public_name=str(data.get("publicName") or ""),
            display_name=str(data.get("displayName") or data.get("publicName") or ""),
            name=str(data.get("name") or ""),
            organization=str(data.get("organization") or ""),
            provider=str(data.get("provider") or ""),
            user_selectable=bool(data.get("userSelectable", True)),
            rank=_as_int(data.get("rank")),
            rank_by_modality={
                k: _as_int(v) for k, v in rank_by.items() if isinstance(v, (int, float))
            },
            capabilities=dict(data.get("capabilities") or {}),
            raw=dict(data),
        )


def _as_int(value: Any) -> Optional[int]:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value) if value < 1e15 else None
    return None


# ---------------------------------------------------------------------------
# Request construction
# ---------------------------------------------------------------------------


def build_browser_headers(
    cookie_header: Optional[str] = None, *, accept: str = "text/event-stream"
) -> Dict[str, str]:
    """Headers shaped like the browser's own fetch() to Arena's API."""
    headers = {
        "Accept": accept,
        "Accept-Language": "en-US,en;q=0.9",
        "Cache-Control": "no-cache",
        "Pragma": "no-cache",
        "Origin": ARENA_BASE_URL,
        "Referer": ARENA_BASE_URL + "/",
        "Sec-Ch-Ua": SEC_CH_UA,
        "Sec-Ch-Ua-Mobile": "?0",
        "Sec-Ch-Ua-Platform": '"Linux"',
        "Sec-Fetch-Dest": "empty",
        "Sec-Fetch-Mode": "cors",
        "Sec-Fetch-Site": "same-origin",
        "User-Agent": USER_AGENT,
    }
    if cookie_header:
        headers["Cookie"] = cookie_header
    return headers


def build_chat_headers(cookie_header: str) -> Dict[str, str]:
    headers = build_browser_headers(cookie_header, accept="text/event-stream")
    # Arena's route reads the body as raw text (the UI posts a JSON *string*
    # with a text/plain content type); a JSON content type changes how the
    # route parses the payload and can trip the recaptcha gate.
    headers["Content-Type"] = "text/plain;charset=UTF-8"
    # Arena's UI posts from the conversation page (/c/<id>), not the chat home.
    headers["Referer"] = ARENA_BASE_URL + "/c/" + new_uuid_v7()
    return headers


def new_uuid_v7() -> str:
    """Generate a real RFC 9562 UUIDv7.

    Python 3.11 lacks ``uuid.uuid7``; construct one with the full 48-bit
    Unix-millisecond timestamp in the high bits. Arena validates the timestamp
    offset of evaluation IDs and rejects spoofed-looking values, so the
    timestamp must be genuine (not random bytes with a version nibble).
    """
    timestamp_ms = int(time.time() * 1000) & ((1 << 48) - 1)
    rand_a = secrets.randbits(12)
    rand_b = secrets.randbits(62)
    value = (
        (timestamp_ms << 80)
        | (0x7 << 76)  # version 7
        | (rand_a << 64)
        | (0x2 << 62)  # RFC 9562 variant
        | rand_b
    )
    return str(uuid.UUID(int=value))


def format_prompt(messages: List[Mapping[str, Any]]) -> str:
    """Render OpenAI-style messages into Arena's ``userMessage.content``.

    Mirrors Arena's own client: a single user message is sent verbatim;
    multi-message histories are rendered as ``Role: text`` blocks.
    """
    if not messages:
        return ""
    if len(messages) == 1 and messages[0].get("role", "user") == "user":
        return _content_to_text(messages[0].get("content"))

    blocks: List[str] = []
    for message in messages:
        text = _content_to_text(message.get("content")).strip()
        if not text:
            continue
        role = str(message.get("role", "user"))
        label = {
            "system": "System",
            "assistant": "Assistant",
            "developer": "Developer",
        }.get(role, "User")
        blocks.append(f"{label}: {text}")
    return "\n\n".join(blocks)


def _content_to_text(content: Any) -> str:
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: List[str] = []
        for part in content:
            if isinstance(part, str):
                parts.append(part)
            elif isinstance(part, dict):
                if isinstance(part.get("text"), str):
                    parts.append(part["text"])
                elif part.get("type") == "image_url":
                    parts.append("[image]")
        return "\n".join(p for p in parts if p)
    if isinstance(content, dict):
        text = content.get("text")
        return text if isinstance(text, str) else ""
    return str(content)


def build_chat_body(
    *,
    model_a_id: str,
    messages: List[Mapping[str, Any]],
    modality: str = "chat",
    recaptcha_v3_token: Optional[str] = None,
    extra_metadata: Optional[Mapping[str, Any]] = None,
) -> Dict[str, Any]:
    """Build the create-evaluation request body for the current Arena schema."""
    metadata = dict(extra_metadata or {})
    return {
        "id": new_uuid_v7(),
        "mode": "direct-battle",
        "modelAId": model_a_id,
        "userMessageId": new_uuid_v7(),
        "modelAMessageId": new_uuid_v7(),
        "userMessage": {
            "content": format_prompt(messages),
            "experimental_attachments": [],
            "metadata": metadata,
        },
        "modality": modality,
        "recaptchaV3Token": recaptcha_v3_token,
    }


def parse_error_response(status: int, text: str) -> str:
    """Extract a human message from an Arena error body (or fall back)."""
    if not text:
        return f"Arena API error: {status}"
    try:
        data = json.loads(text)
        if isinstance(data, dict):
            if isinstance(data.get("message"), str):
                return data["message"]
            if isinstance(data.get("error"), dict) and isinstance(
                data["error"].get("message"), str
            ):
                return data["error"]["message"]
            if isinstance(data.get("error"), str):
                return data["error"]
    except (json.JSONDecodeError, TypeError):
        pass
    cleaned = text.strip()
    return cleaned[:500] if cleaned else f"Arena API error: {status}"


def looks_like_cloudflare_challenge(text: str) -> bool:
    return bool(
        re.search(
            r"just a moment|window\._cf_chl_opt|challenges\.cloudflare\.com|attention required",
            text,
            re.IGNORECASE,
        )
    )
