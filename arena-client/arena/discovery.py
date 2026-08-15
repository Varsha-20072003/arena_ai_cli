"""Protocol/network discovery (``python main.py --discover``).

Probes the live arena.ai implementation with a Chrome-impersonated transport
and reports what the current implementation looks like: HTTP statuses, model
catalog size, observed auth-cookie family, Cloudflare presence, and whether the
unauthenticated chat endpoint is reachable. Everything is printed redacted.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Dict, List, Optional

from curl_cffi import requests as curl_requests

from .exceptions import DiscoveryError
from .models import parse_initial_models, select_chat_models
from .protocol import (
    AUTH_COOKIE_RE,
    CHAT_URL,
    ME_URL,
    TEXT_DIRECT_URL,
    build_chat_body,
    build_chat_headers,
    looks_like_cloudflare_challenge,
    new_uuid_v7,
)
from .redact import scrub_common_secrets

_RECAPTCHA_SITEKEY = "6LeTGMcsAAAAALuIlkVwIxaAuZA8VledA6d3Nnb0"


@dataclass
class DiscoveryReport:
    base_url: str = ""
    direct_page_status: Optional[int] = None
    catalog_raw_entries: int = 0
    catalog_chat_models: List[str] = field(default_factory=list)
    me_status: Optional[int] = None
    me_body: str = ""
    create_evaluation_status: Optional[int] = None
    create_evaluation_body: str = ""
    cloudflare_detected: bool = False
    tls_impersonation: str = "chrome"
    auth_cookie_family: List[str] = field(default_factory=list)
    recaptcha_sitekey: str = _RECAPTCHA_SITEKEY
    notes: List[str] = field(default_factory=list)

    def to_lines(self) -> List[str]:
        lines = [f"arena.ai discovery report ({self.base_url})"]
        lines.append(f"  tls impersonation       : {self.tls_impersonation}")
        lines.append(
            f"  catalog page /text/direct: HTTP {self.direct_page_status}"
        )
        if self.catalog_raw_entries:
            lines.append(
                f"  model catalog           : {self.catalog_raw_entries} raw entries, "
                f"{len(self.catalog_chat_models)} chat-usable models"
            )
            for name in self.catalog_chat_models:
                lines.append(f"      - {name}")
        lines.append(f"  /api/me                 : HTTP {self.me_status}")
        lines.append(
            f"  create-evaluation       : HTTP {self.create_evaluation_status}"
        )
        lines.append(
            f"  cloudflare              : {'yes' if self.cloudflare_detected else 'no'}"
        )
        lines.append(
            f"  auth cookie family      : {', '.join(self.auth_cookie_family) or '(none observed)'}"
        )
        lines.append(f"  recaptcha v3 sitekey    : {self.recaptcha_sitekey}")
        for note in self.notes:
            lines.append(f"  note                    : {note}")
        return lines

    def render(self) -> str:
        return "\n".join(self.to_lines())


def _observe(response, report: DiscoveryReport) -> None:
    headers = getattr(response, "headers", None) or {}
    server = str(headers.get("server", "") or "")
    if "cloudflare" in server.lower():
        report.cloudflare_detected = True
    for name, value in headers.items():
        if name.lower() != "set-cookie":
            continue
        match = AUTH_COOKIE_RE.match(value.split("=", 1)[0].strip())
        if match and match.group(0) not in report.auth_cookie_family:
            report.auth_cookie_family.append(match.group(0))


def discover(
    *,
    impersonate: str = "chrome",
    timeout: float = 30.0,
    headers: Optional[Dict[str, str]] = None,
) -> DiscoveryReport:
    """Run the discovery probes against the live arena.ai implementation."""
    report = DiscoveryReport(
        base_url=TEXT_DIRECT_URL.rsplit("/text/direct", 1)[0],
        tls_impersonation=impersonate,
    )
    http = curl_requests.Session(impersonate=impersonate)

    # 1. Catalog page.
    try:
        response = http.get(TEXT_DIRECT_URL, headers=headers, timeout=timeout)
        report.direct_page_status = response.status_code
        _observe(response, report)
        if report.direct_page_status == 200 and not looks_like_cloudflare_challenge(
            response.text
        ):
            try:
                entries = parse_initial_models(response.text)
                report.catalog_raw_entries = len(entries)
                report.catalog_chat_models = [
                    m.display_name for m in select_chat_models(entries)
                ]
            except DiscoveryError as exc:
                report.notes.append(f"catalog parse failed: {exc}")
        else:
            report.notes.append(
                "catalog page did not yield a parseable catalog (challenge?)"
            )
    except Exception as exc:
        report.notes.append(f"catalog probe error: {exc}")

    # 2. Session identity endpoint.
    try:
        response = http.get(ME_URL, headers=headers, timeout=timeout)
        report.me_status = response.status_code
        report.me_body = scrub_common_secrets((response.text or "")[:200])
        _observe(response, report)
    except Exception as exc:
        report.notes.append(f"/api/me probe error: {exc}")

    # 3. Chat endpoint (unauthenticated baseline).
    try:
        payload = build_chat_body(
            model_a_id=new_uuid_v7(), messages=[{"role": "user", "content": "ping"}]
        )
        response = http.post(
            CHAT_URL,
            data=json.dumps(payload),
            headers=build_chat_headers(""),
            timeout=timeout,
        )
        report.create_evaluation_status = response.status_code
        report.create_evaluation_body = scrub_common_secrets((response.text or "")[:200])
        _observe(response, report)
    except Exception as exc:
        report.notes.append(f"create-evaluation probe error: {exc}")

    return report
