"""High-level Arena client.

Transport: curl_cffi with Chrome TLS impersonation (Arena sits behind
Cloudflare; a plain stdlib/httpx TLS fingerprint gets challenged). Chat and
model discovery go directly from Python; the *only* browser involvement is the
one-time session capture / re-auth, done by :mod:`arena.browser`.

Public surface (also re-exported from :mod:`arena`):
    - ``get_models()`` / ``find_model()`` / ``refresh_models()``
    - ``chat()``  — one-shot turn, returns the assistant text
    - ``stream()`` — iterator of :class:`arena.streaming.StreamEvent`
    - ``validate_session()`` — hits ``/api/me``
"""

from __future__ import annotations

import json
import time
from contextlib import AbstractContextManager
from typing import Any, Dict, Iterator, List, Mapping, Optional, Tuple

from curl_cffi import requests as curl_requests

from .exceptions import (
    BotBlockedError,
    ChatError,
    ConfigError,
    ModelNotFoundError,
    RecaptchaRequiredError,
    RetriesExhausted,
    SessionExpiredError,
    TransportError,
)
from .models import ArenaModel, catalog_from_html, find_model
from .protocol import (
    CHAT_URL,
    ME_URL,
    TEXT_DIRECT_URL,
    build_chat_body,
    build_chat_headers,
    build_browser_headers,
    looks_like_cloudflare_challenge,
    parse_error_response,
    RECAPTCHA_VALIDATION_FAILED_MESSAGE,
    RATE_LIMIT_REACHED_ERROR_MESSAGE,
    SESSION_TOKEN_LIMIT_ERROR_MESSAGE,
)
from .redact import Redactor
from .session import Session
from .streaming import StreamEvent, iter_stream_events

TRANSIENT_STATUS = {429, 500, 502, 503, 504}


class ArenaClient:
    def __init__(
        self,
        session: Optional[Session] = None,
        *,
        session_path: Optional[str] = None,
        impersonate: str = "chrome",
        timeout: float = 60.0,
        retries: int = 3,
        transport: Optional[Any] = None,
    ) -> None:
        if session is None:
            session = self._load_optional_session(session_path)
        self.session = session
        self.timeout = timeout
        self.retries = retries
        self.redactor = Redactor()
        self._models: Optional[List[ArenaModel]] = None
        self._http = transport or curl_requests.Session(impersonate=impersonate)
        if session is not None:
            for cookie in session.cookies.values():
                self.redactor.track(cookie)

    @staticmethod
    def _load_optional_session(session_path: Optional[str]) -> Session:
        from .exceptions import SessionStoreError

        try:
            return Session.load(session_path) if session_path else Session.load()
        except SessionStoreError:
            return Session()  # unauthenticated until the login flow runs

    # ------------------------------------------------------------------
    # Session helpers
    # ------------------------------------------------------------------
    def set_session(self, session: Session) -> None:
        self.session = session
        for cookie in session.cookies.values():
            self.redactor.track(cookie)
        self._models = None

    def validate_session(self) -> bool:
        """True when the captured session is currently authenticated."""
        try:
            response = self._request("GET", ME_URL, timeout=15)
        except SessionExpiredError:
            return False
        return response.status_code == 200

    # ------------------------------------------------------------------
    # Models
    # ------------------------------------------------------------------
    def get_models(self, *, refresh: bool = False) -> List[ArenaModel]:
        if self._models is None or refresh:
            self.refresh_models()
        return list(self._models or [])

    def refresh_models(self) -> List[ArenaModel]:
        response = self._request("GET", TEXT_DIRECT_URL, timeout=30)
        if looks_like_cloudflare_challenge(response.text):
            raise BotBlockedError(
                "arena.ai returned a Cloudflare challenge for the catalog page"
            )
        self._models = catalog_from_html(response.text)
        return list(self._models)

    def find_model(self, query: str) -> ArenaModel:
        model = find_model(self.get_models(), query)
        if model is None:
            raise ModelNotFoundError(f"no Arena model matches {query!r}")
        return model

    # ------------------------------------------------------------------
    # Chat
    # ------------------------------------------------------------------
    def _require_session(self) -> Session:
        if not self.session or not self.session.has_auth_cookies():
            raise ConfigError("no authenticated session; run the browser login flow first")
        return self.session

    def _build_payload(
        self,
        model_id: str,
        messages: List[Mapping[str, Any]],
        recaptcha_v3_token: Optional[str] = None,
    ) -> Dict[str, Any]:
        return build_chat_body(
            model_a_id=model_id,
            messages=messages,
            recaptcha_v3_token=recaptcha_v3_token,
        )

    def stream(
        self,
        model_id: str,
        messages: List[Mapping[str, Any]],
        *,
        recaptcha_v3_token: Optional[str] = None,
    ) -> Iterator[StreamEvent]:
        session = self._require_session()
        payload = self._build_payload(model_id, messages, recaptcha_v3_token)
        headers = build_chat_headers(session.cookie_header())
        cm: Optional[AbstractContextManager] = None
        try:
            response, cm = self._open_stream(CHAT_URL, payload, headers)
            self._raise_for_arena_error(response, url=CHAT_URL, body=response.text or "")
            for event in iter_stream_events(response.iter_lines(delimiter="\n")):
                yield event
                if event.is_error:
                    break
        finally:
            if cm is not None:
                try:
                    cm.__exit__(None, None, None)
                except Exception:
                    pass

    def chat(
        self,
        model_id: str,
        messages: List[Mapping[str, Any]],
        *,
        recaptcha_v3_token: Optional[str] = None,
    ) -> str:
        """Run one turn and return the model A assistant text."""
        text_parts: List[str] = []
        error: Optional[str] = None
        for event in self.stream(model_id, messages, recaptcha_v3_token=recaptcha_v3_token):
            if event.type == "text" and event.value is not None:
                text_parts.append(event.value)
            elif event.is_error:
                error = str(event.value) if event.value else "stream error"
        if error:
            raise ChatError(error)
        return "".join(text_parts)

    # ------------------------------------------------------------------
    # Low-level HTTP
    # ------------------------------------------------------------------
    def _headers_for(self, accept: str) -> Dict[str, str]:
        session = self.session
        cookie = session.cookie_header() if session else ""
        return build_browser_headers(cookie, accept=accept)

    def _request(self, method: str, url: str, **kwargs: Any):
        headers = kwargs.pop("headers", None) or self._headers_for("text/html")
        timeout = kwargs.pop("timeout", self.timeout)
        last_exc: Optional[Exception] = None
        for attempt in range(self.retries):
            try:
                response = self._http.request(
                    method, url, headers=headers, timeout=timeout, **kwargs
                )
                self._raise_for_arena_error(response, url=url)
                return response
            except (SessionExpiredError, BotBlockedError, RecaptchaRequiredError, ChatError):
                raise
            except TransportError as exc:
                last_exc = exc
                if attempt + 1 < self.retries:
                    time.sleep(0.5 * (2 ** attempt))
                    continue
        raise RetriesExhausted(
            f"request to {url} failed after {self.retries} attempts"
        ) from last_exc

    def _open_stream(
        self, url: str, payload: Dict[str, Any], headers: Dict[str, str]
    ) -> Tuple[Any, AbstractContextManager]:
        """Enter curl_cffi's stream context manager; returns (response, cm).

        The caller must call ``cm.__exit__`` when done with the response.
        """
        last_exc: Optional[Exception] = None
        for attempt in range(self.retries):
            try:
                cm = self._http.stream(
                    "POST",
                    url,
                    data=json.dumps(payload),
                    headers=headers,
                    timeout=self.timeout,
                )
            except Exception as exc:  # curl-level connection failure
                last_exc = exc
                if attempt + 1 < self.retries:
                    time.sleep(0.5 * (2 ** attempt))
                    continue
                raise TransportError(f"stream connect failed: {exc}") from last_exc
            try:
                response = cm.__enter__()
            except Exception as exc:
                last_exc = exc
                try:
                    cm.__exit__(None, None, None)
                except Exception:
                    pass
                if attempt + 1 < self.retries:
                    time.sleep(0.5 * (2 ** attempt))
                    continue
                raise TransportError(f"stream connect failed: {exc}") from last_exc
            return response, cm
        raise TransportError("stream connect failed") from last_exc

    def _raise_for_arena_error(
        self, response, *, url: str, body: Optional[str] = None
    ) -> None:
        status = response.status_code
        if 200 <= status < 300:
            return
        text = body if body is not None else (response.text or "")
        message = parse_error_response(status, text)

        if status in (400, 403) and RECAPTCHA_VALIDATION_FAILED_MESSAGE in message:
            # Arena returns this as a 403 (not 400); it means the v3 token was
            # scored/rejected and the flow must escalate (re-mint or v2).
            raise RecaptchaRequiredError(
                "arena.ai demanded a fresh reCAPTCHA token; re-run via the browser login flow"
            )
        if status == 401:
            raise SessionExpiredError(
                f"Arena says the session is not authenticated (401 on {url}); re-auth required"
            )
        if status in TRANSIENT_STATUS:
            raise TransportError(f"Arena returned {status} ({message}) on {url}")
        if looks_like_cloudflare_challenge(text) or status == 403:
            raise BotBlockedError(
                f"arena.ai rejected the request as bot-like ({status}): {message}"
            )
        if status == 400:
            if RATE_LIMIT_REACHED_ERROR_MESSAGE in message:
                raise ChatError("rate limit reached on arena.ai; wait and retry")
            if SESSION_TOKEN_LIMIT_ERROR_MESSAGE in message:
                raise ChatError(SESSION_TOKEN_LIMIT_ERROR_MESSAGE)
        if status == 429:
            raise ChatError("rate limited by arena.ai; retry later")
        raise ChatError(f"Arena chat error ({status}): {message}")
