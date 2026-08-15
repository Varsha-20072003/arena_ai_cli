"""Captured Arena session persistence.

A "session" is the set of cookies that authenticate against arena.ai. It is
captured from a real, manually-authenticated Playwright browser (never typed or
pasted), persisted locally as JSON, and only ever *reconstructed* here when the
client sends a request.

Security posture: cookie values are never printed. Everything user-facing goes
through :func:`arena.redact.summarize_cookies` / the ``summary()`` helper.

Supabase SSR cookie chunking
----------------------------
Arena's auth cookie family is ``arena-auth-prod`` (variants ``-v1``, ``-v1.N``,
``-v2``, ...). When a single cookie's value exceeds the 4096-byte limit it is
split as ``name`` + ``name.0`` + ``name.1`` + ...; the full value is the
ascending concatenation of the chunks. Reconstruction mirrors what OmniRoute
does for ``arena-auth-prod-v1``.
"""

from __future__ import annotations

import json
import os
import re
import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Mapping, Optional, Tuple

from .exceptions import SessionStoreError
from .protocol import AUTH_COOKIE_RE

DEFAULT_SESSION_DIR = os.path.join(os.path.expanduser("~"), ".arena-client")
DEFAULT_SESSION_PATH = os.path.join(DEFAULT_SESSION_DIR, "session.json")

#: Cookie names that must be sent with API requests.
_SESSION_COOKIE_PREFIXES = ("arena-auth-prod", "sb-")
#: Cloudflare / platform cookies worth persisting so the API transport looks
#: browser-like (they are short-lived; the client still validates via /api/me).
_PLATFORM_COOKIE_PREFIXES = ("cf_clearance", "__cf_bm", "__cflb", "cf_chl_")


def is_arena_auth_cookie(name: str) -> bool:
    return bool(AUTH_COOKIE_RE.match(name))


def is_persistable_cookie(name: str) -> bool:
    lower = name.lower()
    if is_arena_auth_cookie(name):
        return True
    if lower.startswith("sb-"):
        return True
    return any(lower.startswith(p) for p in _PLATFORM_COOKIE_PREFIXES)


@dataclass
class Session:
    """An authenticated arena.ai session (cookie set + captured identity)."""

    cookies: Dict[str, str] = field(default_factory=dict)
    user_id: Optional[str] = None
    email: Optional[str] = None
    captured_at: float = field(default_factory=time.time)
    path: Optional[str] = None

    # ------------------------------------------------------------------
    # Serialization
    # ------------------------------------------------------------------
    def to_dict(self) -> Dict[str, Any]:
        return {
            "cookies": dict(self.cookies),
            "user_id": self.user_id,
            "email": self.email,
            "captured_at": self.captured_at,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any], path: Optional[str] = None) -> "Session":
        cookies = data.get("cookies") or {}
        return cls(
            cookies={str(k): str(v) for k, v in cookies.items()},
            user_id=data.get("user_id"),
            email=data.get("email"),
            captured_at=float(data.get("captured_at") or time.time()),
            path=path,
        )

    def save(self, path: Optional[str] = None) -> str:
        target = path or self.path or DEFAULT_SESSION_PATH
        directory = os.path.dirname(target) or "."
        os.makedirs(directory, exist_ok=True)
        payload = json.dumps(self.to_dict())
        try:
            with open(target, "w") as handle:
                handle.write(payload)
            os.chmod(target, 0o600)  # the file holds session cookies
        except OSError as exc:
            raise SessionStoreError(f"cannot persist session to {target}: {exc}") from exc
        self.path = target
        return target

    @classmethod
    def load(cls, path: Optional[str] = None) -> "Session":
        target = path or DEFAULT_SESSION_PATH
        if not os.path.exists(target):
            raise SessionStoreError(
                f"no session file at {target}; run the browser login flow first"
            )
        try:
            with open(target, "r") as handle:
                data = json.loads(handle.read())
        except (OSError, json.JSONDecodeError) as exc:
            raise SessionStoreError(f"cannot read session file {target}: {exc}") from exc
        return cls.from_dict(data, path=target)

    # ------------------------------------------------------------------
    # Cookie header reconstruction
    # ------------------------------------------------------------------
    def auth_cookie_headers(self) -> List[Tuple[str, str]]:
        """Reconstructed auth-cookie pairs.

        Chunked Supabase SSR cookies are joined into their single base cookie;
        chunk entries are dropped from the returned pairs.
        """
        pairs: List[Tuple[str, str]] = []
        chunks_by_base: Dict[str, List[Tuple[int, str]]] = {}
        direct: Dict[str, str] = {}

        for name, value in self.cookies.items():
            if not is_arena_auth_cookie(name):
                continue
            base, index = _split_chunk(name)
            if index is None:
                direct[base] = value
            else:
                chunks_by_base.setdefault(base, []).append((index, value))

        emitted_bases: set[str] = set()
        for base, value in direct.items():
            if value:
                pairs.append((base, value))
                emitted_bases.add(base)

        for base, chunks in chunks_by_base.items():
            if base in emitted_bases:
                continue  # base cookie present; chunks are redundant
            chunks.sort(key=lambda item: item[0])
            joined = "".join(v for _, v in chunks)
            if joined:
                pairs.append((base, joined))

        pairs.sort(key=lambda item: item[0])
        return pairs

    def cookie_header(self) -> str:
        """Full ``Cookie:`` header value for arena.ai API requests."""
        pairs = self.auth_cookie_headers()
        for name, value in self.cookies.items():
            if any(n == name for n, _ in pairs):
                continue
            if is_persistable_cookie(name) and value:
                pairs.append((name, value))
        # de-duplicate by name (keep first, deterministic order)
        seen: set[str] = set()
        ordered: List[Tuple[str, str]] = []
        for name, value in pairs:
            if name in seen:
                continue
            seen.add(name)
            ordered.append((name, value))
        return "; ".join(f"{name}={value}" for name, value in ordered)

    # ------------------------------------------------------------------
    # Convenience / safety
    # ------------------------------------------------------------------
    def has_auth_cookies(self) -> bool:
        return bool(self.auth_cookie_headers())

    def age_seconds(self) -> float:
        return time.time() - self.captured_at

    def summary(self) -> Dict[str, Any]:
        """Redacted, safe-to-display summary (cookie names + lengths only)."""
        from .redact import summarize_cookies

        return {
            "path": self.path,
            "captured_at": self.captured_at,
            "age_seconds": int(self.age_seconds()),
            "user_id": self.user_id,
            "email": self.email,
            "cookie_count": len(self.cookies),
            "cookies": summarize_cookies(self.cookies),
        }


def _split_chunk(name: str) -> Tuple[str, Optional[int]]:
    """Split ``name`` into (base, chunk_index) when it is a chunked cookie."""
    match = re.match(r"^(.*)\.(\d+)$", name)
    if match and AUTH_COOKIE_RE.match(match.group(1)):
        return match.group(1), int(match.group(2))
    return name, None
