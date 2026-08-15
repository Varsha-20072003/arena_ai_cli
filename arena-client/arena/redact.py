"""Secret redaction helpers.

Nothing here should ever be used to *reveal* a secret: the only purpose is to
make debug output, logs, reports and CLI output safe to print. Sensitive values
are always replaced with redacted placeholders.
"""

from __future__ import annotations

import re
from typing import Any, Dict, Iterable, List, Optional

#: Header names whose values must always be redacted.
SENSITIVE_HEADERS = {
    "cookie",
    "set-cookie",
    "authorization",
    "proxy-authorization",
    "x-api-key",
    "api-key",
    "x-auth-token",
    "x-access-token",
    "x-session-token",
}

#: JSON object keys whose values must always be redacted.
SENSITIVE_KEYS = {
    "cookie",
    "cookies",
    "setCookie",
    "token",
    "tokens",
    "accessToken",
    "refreshToken",
    "idToken",
    "secret",
    "password",
    "apiKey",
    "authorization",
    "credential",
    "credentials",
    "recaptchaV3Token",
    "recaptchaV2Token",
    "session",
    "sessionId",
    "jwt",
    "passwordHash",
}

#: A value whose full content is never shown.
def _mask(value: str, keep: int = 6) -> str:
    return "[REDACTED]"


def redact_header_value(name: str, value: str) -> str:
    """Redact a single HTTP header value based on its name."""
    if name.lower() in SENSITIVE_HEADERS and value:
        return _mask(value)
    return value


def redact_json(obj: Any, keep: int = 6) -> Any:
    """Deep-copy ``obj`` replacing values under sensitive keys with masks.

    Preserves structure so callers can see *where* secrets live (headers,
    cookies, tokens) without seeing their values.
    """
    if isinstance(obj, dict):
        return {
            key: (redact_json(value, keep) if not _is_sensitive(key) else _mask_json(value, keep))
            for key, value in obj.items()
        }
    if isinstance(obj, list):
        return [redact_json(item, keep) for item in obj]
    return obj


def _is_sensitive(key: str) -> bool:
    k = key.strip().lower()
    return k in SENSITIVE_KEYS or "token" in k or "cookie" in k or "secret" in k or "password" in k


def _mask_json(value: Any, keep: int) -> Any:
    """Mask every string leaf of ``value`` (values under a sensitive key)."""
    if isinstance(value, str):
        return _mask(value, keep)
    if isinstance(value, dict):
        return {key: _mask_json(item, keep) for key, item in value.items()}
    if isinstance(value, list):
        return [_mask_json(item, keep) for item in value]
    return "[REDACTED]"


class Redactor:
    """Redacts known secret values from arbitrary text (logs, bodies, URLs).

    Track every cookie value / token we ever capture so that any string that
    accidentally contains one (error messages, response bodies, URLs) can be
    scrubbed before it is printed or persisted.
    """

    def __init__(self) -> None:
        self._secrets: List[str] = []
        self._secret_len_floor = 8  # ignore tiny fragments to avoid over-masking

    def track(self, value: Optional[str]) -> None:
        if not value or not isinstance(value, str):
            return
        stripped = value.strip()
        if len(stripped) >= self._secret_len_floor and stripped not in self._secrets:
            self._secrets.append(stripped)

    def track_many(self, values: Iterable[Optional[str]]) -> None:
        for v in values:
            self.track(v)

    def scrub(self, text: str) -> str:
        """Replace every tracked secret found in ``text`` with a mask."""
        if not self._secrets or not text:
            return text
        out = text
        for secret in self._secrets:
            if secret and secret in out:
                out = out.replace(secret, _mask(secret))
        return out

    def scrub_bytes(self, data: bytes) -> bytes:
        if not self._secrets or not data:
            return data
        text = data.decode("utf-8", errors="replace")
        return self.scrub(text).encode("utf-8")


#: Compiled pattern for values that commonly look like secrets (long opaque
#: base64 / JWT / hex blobs) — used to mask accidental leaks even when the
#: exact value was not tracked.
_JWT_RE = re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b")
_LONG_VALUE_RE = re.compile(r"(?<==)[A-Za-z0-9+/=_-]{32,}")


def scrub_common_secrets(text: str) -> str:
    """Best-effort masking of JWT / long opaque values in ``text``."""
    out = _JWT_RE.sub("[REDACTED_JWT]", text)
    out = _LONG_VALUE_RE.sub("[REDACTED]", out)
    return out


def url_without_credentials(url: str) -> str:
    """Strip userinfo (user:pass@) from a URL for safe display."""
    if "://" not in url:
        return url
    scheme, _, rest = url.partition("://")
    if "@" in rest:
        rest = rest.rsplit("@", 1)[1]
    return f"{scheme}://{rest}"


def summarize_cookies(cookies: Dict[str, str]) -> List[Dict[str, Any]]:
    """Summarise a cookie map for display: names + lengths only, no values."""
    out = []
    for name, value in sorted(cookies.items()):
        out.append(
            {
                "name": name,
                "present": bool(value),
                "length": len(value) if value else 0,
                "redacted": "[REDACTED]" if value else None,
            }
        )
    return out
