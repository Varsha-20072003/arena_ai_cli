"""Session acquisition / re-authorization orchestration.

Ties the direct HTTP client (:mod:`arena.client`) to the one-time browser flow
(:mod:`arena.browser`): validates the captured session, re-captures it when it
expires, and mints fresh reCAPTCHA tokens when Arena asks for them.
"""

from __future__ import annotations

import logging
from typing import Callable, Dict, List, Optional

from .browser import BrowserSessionCapture
from .client import ArenaClient
from .exceptions import (
    AuthError,
    RecaptchaRequiredError,
    SessionExpiredError,
    SessionStoreError,
)
from .session import Session

log = logging.getLogger(__name__)

StatusCallback = Callable[[str], None]


class AuthManager:
    """Validates and refreshes the Arena session via a real browser when needed."""

    def __init__(
        self,
        client: ArenaClient,
        *,
        headless: bool = False,
        email: Optional[str] = None,
        password: Optional[str] = None,
        on_status: Optional[StatusCallback] = None,
    ) -> None:
        self.client = client
        self.headless = headless
        self.email = email
        self.password = password
        self.on_status = on_status or (lambda message: log.info(message))

    # ------------------------------------------------------------------
    def session_ready(self, *, force: bool = False) -> Session:
        """Return a session known-good for API use; re-capture if needed."""
        session = self.client.session or Session()
        if force or not self._session_valid(session):
            self.on_status("session missing or expired — opening browser for sign-in")
            session = self.capture_session()
        self.client.set_session(session)
        return session

    def _session_valid(self, session: Session) -> bool:
        if not session.has_auth_cookies():
            return False
        # Cheap local check first (chunked Supabase cookies are a strong signal),
        # then the real check via /api/me.
        return self.client.validate_session()

    def capture_session(self) -> Session:
        """Run the (interactive or automated) browser login flow and persist."""
        with BrowserSessionCapture(headless=self.headless) as browser:
            session = browser.capture(
                on_status=self.on_status,
                email=self.email,
                password=self.password,
            )
        try:
            path = session.save()
            self.on_status(f"session saved to {path}")
        except SessionStoreError as exc:
            self.on_status(f"warning: could not persist session: {exc}")
        self.client.set_session(session)
        return session

    def refresh(self) -> Session:
        """Re-capture a session even if the current one looks valid."""
        return self.capture_session()

    # ------------------------------------------------------------------
    def mint_recaptcha_token(self) -> str:
        """Mint a fresh reCAPTCHA v3 token via the browser."""
        with BrowserSessionCapture(headless=self.headless) as browser:
            token = browser.mint_recaptcha_v3_token(session=self.client.session)
        return token

    def mint_recaptcha_v2_token(self, *, timeout_seconds: int = 300) -> str:
        """Mint a reCAPTCHA v2 checkbox token (Arena's escalation fallback).

        The browser stays open so the user can complete the "I'm not a robot"
        checkbox; the token returned is what the app itself posts when its v3
        token is rejected.
        """
        self.on_status(
            "arena.ai wants a reCAPTCHA checkbox — complete the \"I'm not a "
            "robot\" box in the browser window"
        )
        with BrowserSessionCapture(headless=self.headless) as browser:
            token = browser.mint_recaptcha_v2_token(
                session=self.client.session, timeout_seconds=timeout_seconds
            )
        return token

    def chat_with_retry(
        self,
        model_id: str,
        messages: List[dict],
        *,
        recaptcha_v3_token: Optional[str] = None,
        allow_recaptcha_retry: bool = True,
        allow_recaptcha_v2_escalation: bool = True,
    ) -> str:
        """Run one turn; on reCAPTCHA demand, mint a token and retry once.

        Arena rejects the v3 token with "recaptcha validation failed" when its
        risk engine scores the request low. The app then escalates to a v2
        checkbox, and so does this client: ``allow_recaptcha_v2_escalation``
        (default on) renders the checkbox and retries once the user completes
        it. Set it to ``False`` to fail on v3 rejection instead.
        """
        try:
            return self.client.chat(
                model_id, messages, recaptcha_v3_token=recaptcha_v3_token
            )
        except RecaptchaRequiredError as exc:
            if not allow_recaptcha_retry:
                raise
            self.on_status("arena.ai requested a fresh reCAPTCHA token — minting one")
            token = self.mint_recaptcha_token()
            try:
                return self.client.chat(model_id, messages, recaptcha_v3_token=token)
            except RecaptchaRequiredError:
                if not allow_recaptcha_v2_escalation:
                    raise
                v2_token = self.mint_recaptcha_v2_token()
                return self.client.chat(
                    model_id, messages, recaptcha_v3_token=v2_token
                )
        except SessionExpiredError:
            self.on_status("session expired — refreshing via browser")
            self.refresh()
            return self.client.chat(model_id, messages, recaptcha_v3_token=recaptcha_v3_token)
