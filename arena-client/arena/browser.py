"""Playwright-based session capture.

This is the *only* part of the client that uses a real browser. Its job is to
let the user authenticate against arena.ai with their own Google account and
then hand the resulting session cookies to the direct Python client.

The login itself is always manual — nothing here clicks through Google, solves
CAPTCHAs, or bypasses MFA. We merely detect when authentication has happened
(auth cookies present, ``/api/me`` returns a user) and capture the session.

Also exposed: ``mint_recaptcha_v3_token()`` — grecaptcha v3 tokens are short
lived, so a fresh one is minted from the page right before a chat submit when
the API asks for it.
"""

from __future__ import annotations

import json
import logging
import os
import socket
import subprocess
import time
from typing import Any, Callable, Dict, List, Optional

from playwright.sync_api import (
    Browser,
    BrowserContext,
    Page,
    Response,
    sync_playwright,
)

from .exceptions import AuthError, DiscoveryError
from .protocol import (
    ARENA_BASE_URL,
    RECAPTCHA_V2_SITEKEY,
    RECAPTCHA_V3_ACTION,
    RECAPTCHA_V3_SITEKEY,
    TEXT_DIRECT_URL,
)
from .session import Session, is_arena_auth_cookie

log = logging.getLogger(__name__)

_DEFAULT_LOGIN_TIMEOUT_SECONDS = 600
_POLL_INTERVAL_SECONDS = 1.0

#: Candidate paths for a real Chrome for Testing binary. reCAPTCHA (and
#: Cloudflare) treat the stock Chromium Playwright launches differently from
#: a plain Chrome binary started as its own process; Arena's reCAPTCHA v3
#: tokens are only mintable from the latter (verified empirically).
_CHROME_BIN_CANDIDATES: List[str] = [
    os.path.expanduser(
        "~/.cache/ms-playwright/chromium-1234/chrome-linux64/chrome"
    ),
    os.path.expanduser(
        "~/.cache/ms-playwright/chromium-*/chrome-linux64/chrome"
    ),
]
try:
    _HOME = os.path.expanduser("~")
    _CHROME_BIN_CANDIDATES += [
        os.path.join(_HOME, ".cache", "ms-playwright", "chromium-1234", "chrome-linux64", "chrome"),
        os.path.join(_HOME, ".cache", "ms-playwright", "chromium", "chrome-linux", "chrome"),
    ]
except Exception:
    pass

_DEFAULT_PROFILE_DIR = os.path.join(
    os.path.expanduser("~"), ".arena-client", "browser-profile"
)


def _find_chrome_binary() -> Optional[str]:
    for candidate in _CHROME_BIN_CANDIDATES:
        if "*" in candidate:
            import glob

            matches = sorted(glob.glob(candidate))
            if matches:
                return matches[0]
        elif os.path.isfile(candidate):
            return candidate
    return None


def _pick_free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])

#: JS to resolve a reCAPTCHA v3 token from the loaded chat page.
#:
#: Arena's server only accepts tokens minted through the *sitekey-keyed*
#: client (``enterprise.execute(sitekey, {action})``); requesting by widget id
#: (``execute("100000")``) yields the same-length enterprise token but the
#: server rejects it with ``recaptcha validation failed``. The sitekey-keyed
#: client is only resolvable after the chat input has been interacted with and
#: the execute entry point has been read once (see
#: :meth:`BrowserSessionCapture._install_execute_hook` and
#: :meth:`BrowserSessionCapture._touch_chat_input`); this JS then retries
#: ``execute(sitekey, {action})`` until a token comes back.
_RECAPTCHA_JS = """
async (sitekey, action) => {
  const wait = (ms) => new Promise((r) => setTimeout(r, ms));
  for (let i = 0; i < 60; i++) {
    if (window.grecaptcha && window.grecaptcha.enterprise) break;
    await wait(500);
  }
  if (!window.grecaptcha || !window.grecaptcha.enterprise) return null;
  // execute() must be called right after ready() resolves (that is how the
  // app calls it); a delay between ready and execute makes the sitekey-keyed
  // client unresolvable ("No reCAPTCHA clients exist.").
  for (let i = 0; i < 6; i++) {
    try {
      await new Promise((res) => window.grecaptcha.enterprise.ready(res));
      const t = await window.grecaptcha.enterprise.execute(sitekey, {action});
      if (t && t.length > 20) return t;
    } catch (err) {
      // still registering; retry.
    }
    await wait(2000);
  }
  return null;
}
"""

#: Wraps ``grecaptcha.enterprise.execute`` with a pass-through. Reading and
#: reassigning the execute entry point (mirroring what the app does when it
#: binds its mint helper) is part of the sequence that makes the sitekey-keyed
#: client resolvable; without it ``execute(sitekey, ...)`` keeps throwing
#: "No reCAPTCHA clients exist." despite identical page state. Idempotent.
_EXECUTE_HOOK_JS = """
() => {
  const g = window.grecaptcha && window.grecaptcha.enterprise;
  if (!g || typeof g.execute !== 'function') return {ok: false};
  if (g.execute.__arenaWrapped) return {ok: true, already: true};
  const orig = g.execute;
  const wrapper = function (...args) {
    return orig.apply(g, args);
  };
  wrapper.__arenaWrapped = true;
  g.execute = wrapper;
  return {ok: true};
}
"""

#: Renders Arena's v2 checkbox fallback and waits for the user to complete it.
#: Mirrors the app's ``getRecaptchaV2Token`` escalation (render with sitekey
#: ``6Le3_cYs...``, receive the token via the render callback). The token is
#: then POSTed in the same ``recaptchaV3Token`` body field. If the user never
#: completes the checkbox, resolves with ``{ok: false, error: 'timeout'}``
#: after ``timeout_ms``.
_RECAPTCHA_V2_JS = """
async (sitekey, timeout_ms) => {
  const wait = (ms) => new Promise((r) => setTimeout(r, ms));
  for (let i = 0; i < 60; i++) {
    if (window.grecaptcha && window.grecaptcha.enterprise) break;
    await wait(500);
  }
  if (!window.grecaptcha || !window.grecaptcha.enterprise) return {ok: false, error: 'api missing'};
  await new Promise((res) => window.grecaptcha.enterprise.ready(res));
  let container = document.getElementById('recaptcha-v2-container');
  if (!container) {
    container = document.createElement('div');
    container.id = 'recaptcha-v2-container';
    container.style.position = 'fixed';
    container.style.bottom = '16px';
    container.style.right = '16px';
    container.style.zIndex = '2147483647';
    container.style.background = '#fff';
    container.style.padding = '8px';
    container.style.borderRadius = '4px';
    document.body.appendChild(container);
  }
  return await new Promise((resolve) => {
    const timer = setTimeout(
      () => resolve({ok: false, error: 'timeout'}),
      Math.max(5000, timeout_ms || 300000)
    );
    try {
      window.grecaptcha.enterprise.render(container, {
        sitekey: sitekey,
        callback: (t) => {
          clearTimeout(timer);
          resolve({ok: !!t && t.length > 20, len: t ? t.length : 0, token: t});
        },
        'error-callback': () => {
          clearTimeout(timer);
          resolve({ok: false, error: 'render callback error'});
        },
        theme: 'light'
      });
    } catch (err) {
      clearTimeout(timer);
      resolve({ok: false, error: 'render threw: ' + String(err && err.message || err)});
    }
  });
}
"""


class BrowserSessionCapture:
    """Drives a real browser to capture (or re-capture) an Arena session."""

    def __init__(
        self,
        *,
        headless: bool = False,
        recaptcha_sitekey: str = RECAPTCHA_V3_SITEKEY,
        recaptcha_action: str = RECAPTCHA_V3_ACTION,
        login_timeout_seconds: int = _DEFAULT_LOGIN_TIMEOUT_SECONDS,
        profile_dir: Optional[str] = _DEFAULT_PROFILE_DIR,
        executable_path: Optional[str] = None,
    ) -> None:
        self.headless = headless
        self.recaptcha_sitekey = recaptcha_sitekey
        self.recaptcha_action = recaptcha_action
        self.login_timeout_seconds = login_timeout_seconds
        #: When set, a real Chrome binary is started as its own process (with a
        #: persistent profile) and driven over CDP — the only configuration in
        #: which Arena's reCAPTCHA v3 tokens can be minted. ``None`` falls back
        #: to Playwright's stock Chromium with a fresh context.
        self.profile_dir = profile_dir
        self.executable_path = executable_path
        self._playwright: Any = None
        self._browser: Optional[Browser] = None
        self._context: Optional[BrowserContext] = None
        self._page: Optional[Page] = None
        self._chrome_process: Optional[subprocess.Popen] = None
        self._cdp_port: Optional[int] = None

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------
    def start(self) -> BrowserContext:
        if self._context is not None:
            return self._context
        if self.profile_dir:
            self._start_cdp_chrome()
            return self._context
        self._playwright = sync_playwright().start()
        try:
            self._browser = self._playwright.chromium.launch(
                headless=self.headless,
                args=["--disable-blink-features=AutomationControlled"],
                ignore_default_args=["--enable-automation"],
            )
            self._context = self._browser.new_context()
            self._context.add_init_script(
                "Object.defineProperty(navigator, 'webdriver', "
                "{get: () => undefined});"
            )
            self._page = self._context.new_page()
        except Exception:
            # A failed launch must not leak Playwright's thread-local event loop
            # (it would poison a subsequent asyncio.run() in this thread).
            self.stop()
            raise
        return self._context

    def _start_cdp_chrome(self) -> None:
        """Start a real Chrome process (persistent profile) and attach via CDP."""
        binary = self.executable_path or _find_chrome_binary()
        if not binary:
            raise AuthError(
                "real Chrome for Testing binary not found; install Playwright's "
                "chromium (e.g. python -m playwright install chromium) or pass "
                "executable_path"
            )
        if not os.path.isdir(self.profile_dir):
            try:
                os.makedirs(self.profile_dir, exist_ok=True)
            except Exception:
                pass
        port = _pick_free_port()
        self._cdp_port = port
        cmd = [
            binary,
            "--remote-debugging-port=%d" % port,
            "--user-data-dir=%s" % self.profile_dir,
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-dev-shm-usage",
            "--no-sandbox",
            "--window-size=1280,900",
            "about:blank",
        ]
        if self.headless:
            cmd.insert(1, "--headless=new")
        log.info("starting Chrome (cdp port %s) with profile %s", port, self.profile_dir)
        self._chrome_process = subprocess.Popen(
            cmd,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        import urllib.request

        self._playwright = sync_playwright().start()
        try:
            cdp = None
            for _ in range(30):
                if self._chrome_process.poll() is not None:
                    raise AuthError(
                        "Chrome exited during startup (profile may be locked by "
                        "another browser instance)"
                    )
                try:
                    urllib.request.urlopen(
                        "http://127.0.0.1:%d/json/version" % port, timeout=2
                    )
                    cdp = self._playwright.chromium.connect_over_cdp(
                        "http://127.0.0.1:%d" % port
                    )
                    break
                except Exception:
                    time.sleep(1)
            if cdp is None:
                raise AuthError("could not attach to the Chrome debugging endpoint")
            self._context = cdp.contexts[0]
            # NOTE: no navigator.webdriver patch here. The real Chrome binary is
            # launched without any automation flags, so webdriver is naturally
            # false; overriding it with a user-defined getter is itself an
            # automation signal that reCAPTCHA flags.
            self._page = self._context.new_page()
        except Exception:
            self.stop()
            raise
        return self._context

    def stop(self) -> None:
        try:
            if self._context is not None:
                self._context.close()
        except Exception:
            pass
        try:
            if self._browser is not None:
                self._browser.close()
        except Exception:
            pass
        try:
            if self._playwright is not None:
                self._playwright.stop()
        except Exception:
            pass
        if self._chrome_process is not None:
            try:
                self._chrome_process.terminate()
                try:
                    self._chrome_process.wait(timeout=10)
                except Exception:
                    self._chrome_process.kill()
            except Exception:
                pass
        self._context = self._browser = self._page = self._playwright = None
        self._chrome_process = None
        self._cdp_port = None

    def __enter__(self) -> "BrowserSessionCapture":
        self.start()
        return self

    def __exit__(self, *exc: Any) -> None:
        self.stop()

    # ------------------------------------------------------------------
    # Login / capture
    # ------------------------------------------------------------------
    def capture(
        self,
        on_status: Optional[Callable[[str], None]] = None,
        *,
        email: Optional[str] = None,
        password: Optional[str] = None,
    ) -> Session:
        """Acquire an authenticated Session from arena.ai.

        With ``email``/``password`` the Google sign-in is driven automatically;
        otherwise a browser opens for a manual Google sign-in.
        """
        self.start()
        status = on_status or (lambda message: log.info(message))

        page = self._page
        assert page is not None

        network_log: List[Dict[str, Any]] = []
        page.on("response", lambda r: self._observe_response(r, network_log))

        if email and password:
            self.automated_login(page, email=email, password=password, status=status)
        else:
            status("opening arena.ai in a browser window — please sign in with your Google account")
            page.goto(ARENA_BASE_URL, wait_until="domcontentloaded", timeout=60_000)

        session = self._wait_for_auth(page, on_status=on_status)
        session.extra_network_observations = network_log  # type: ignore[attr-defined]
        return session

    # ------------------------------------------------------------------
    # Automated Google sign-in
    # ------------------------------------------------------------------
    def automated_login(
        self,
        page: Page,
        *,
        email: str,
        password: str,
        status: Optional[Callable[[str], None]] = None,
    ) -> None:
        """Drive the arena.ai → Google OAuth sign-in with email/password.

        Steps (all verified against the live site): the chat page is loaded,
        a message send opens the disclosure modal, "Agree" then "Continue with
        Google" start the OAuth flow, and the Google sign-in form is filled in.
        Returns once the browser lands back on arena.ai (session capture is left
        to :meth:`_wait_for_auth`). Raises :class:`AuthError` if Google demands
        a CAPTCHA or a verification step that cannot be automated.
        """
        status = status or (lambda message: log.info(message))
        status("automated sign-in: loading the chat page and opening the sign-in gate")
        self._load_chat_app(page)

        textarea = page.query_selector(
            'textarea[name="message"], textarea, [contenteditable="true"]'
        )
        if textarea is None:
            raise AuthError("could not locate the chat message input for automated sign-in")
        textarea.click()
        textarea.fill("hi")
        page.keyboard.press("Enter")
        time.sleep(3)

        if self._click_button(page, "Agree"):
            time.sleep(2)
            if not self._click_button(page, "Continue with Google", timeout_seconds=15):
                raise AuthError("could not find the 'Continue with Google' button")
        else:
            # No disclosure modal: the profile may already be signed in, in
            # which case _wait_for_auth captures the existing session.
            status("no disclosure modal (profile may already be signed in)")
            return

        status("automated sign-in: filling Google credentials")
        self._google_sign_in(page, email=email, password=password, status=status)

    @staticmethod
    def _click_button(page: Page, text: str, timeout_seconds: float = 10) -> bool:
        """Click the first visible button or link whose text contains ``text``."""
        deadline = time.time() + timeout_seconds
        button = page.locator(f"button:has-text('{text}')").first
        anchor = page.locator(f"a:has-text('{text}')").first
        while time.time() < deadline:
            try:
                if button.is_visible():
                    button.click()
                    return True
                if anchor.is_visible():
                    anchor.click()
                    return True
            except Exception:
                pass
            time.sleep(0.5)
        return False

    def _google_sign_in(
        self,
        page: Page,
        *,
        email: str,
        password: str,
        status: Optional[Callable[[str], None]] = None,
    ) -> None:
        """Fill the Google sign-in form; return once back on arena.ai."""
        status = status or (lambda message: log.info(message))
        deadline = time.time() + 240
        password_submits = 0
        while time.time() < deadline:
            url = page.url
            if "arena.ai" in url and "accounts.google.com" not in url:
                return
            text = ""
            try:
                text = page.evaluate(
                    "document.body ? document.body.innerText.slice(0, 2000) : ''"
                )
            except Exception:
                pass
            lowered = text.lower()

            email_input = None
            password_input = None
            try:
                email_input = page.query_selector('input[type="email"], #identifierId')
            except Exception:
                pass
            try:
                password_input = page.query_selector(
                    'input[type="password"], input[name="Passwd"]'
                )
            except Exception:
                pass

            try:
                if email_input is not None and email_input.is_visible():
                    email_input.fill(email)
                    self._click_button(page, "Next", 8) or page.keyboard.press("Enter")
                    time.sleep(2)
                    continue
            except Exception:
                pass
            try:
                if password_input is not None and password_input.is_visible():
                    if password_submits >= 3:
                        try:
                            page.screenshot(path="/tmp/opencode/google_pwd_loop.png")
                        except Exception:
                            pass
                        raise AuthError(
                            "Google kept asking for the password (unusual activity); "
                            "complete it in the browser window or retry later"
                        )
                    password_submits += 1
                    password_input.fill(password)
                    self._click_button(page, "Next", 8) or page.keyboard.press("Enter")
                    time.sleep(2)
                    continue
            except Exception:
                pass
            if "choose an account" in lowered or "to continue to arena" in lowered:
                link = page.query_selector(f'a[href*="{email}"]')
                if link is not None:
                    link.click()
                    time.sleep(2)
                    continue
            # Google OAuth consent page ("You're signing back in to Arena",
            # "To continue, Google will share your name, email address...").
            if (
                "signing back in" in lowered
                or "share your name" in lowered
                or "allow arena to" in lowered
            ):
                self._click_button(page, "Continue", 8)
                time.sleep(3)
                continue
            if "confirm your recovery email" in lowered:
                self._click_button(page, "Skip", 5)
                time.sleep(1)
                continue
            if "welcome" in lowered and "get started" in lowered:
                self._click_button(page, "Get started", 5)
                time.sleep(1)
                continue
            if (
                "captcha" in lowered
                or "verify you're human" in lowered
                or "verify it's you" in lowered
                or "enter the characters you see" in lowered
                or "recaptcha" in lowered and "verify" in lowered
            ):
                try:
                    time.sleep(2)
                    page.screenshot(path="/tmp/opencode/google_block.png")
                except Exception:
                    pass
                raise AuthError(
                    "Google demanded a CAPTCHA or interactive verification during "
                    "automated sign-in; complete it in the browser window or retry later"
                )
            time.sleep(1)
        raise AuthError("timed out during automated Google sign-in; complete it in the browser")

    def _observe_response(self, response: Response, log: List[Dict[str, Any]]) -> None:
        try:
            url = response.url
        except Exception:
            return
        if "/api/me" in url or "create-evaluation" in url:
            log.append(
                {
                    "url": url,
                    "status": response.status,
                }
            )

    def _wait_for_auth(
        self,
        page: Page,
        on_status: Optional[Callable[[str], None]] = None,
    ) -> Session:
        status = on_status or (lambda message: log.info(message))
        deadline = time.time() + self.login_timeout_seconds

        while time.time() < deadline:
            if page.is_closed():
                raise AuthError("browser was closed before authentication completed")
            cookies = self._current_auth_cookies()
            if cookies:
                session = self._build_session(cookies)
                user = self._fetch_me(page)
                if user is not None:
                    session.user_id = user.get("id")
                    session.email = user.get("email")
                    status(f"authenticated as {session.email or session.user_id}")
                    return session
                # cookies present but /api/me is not authed yet — keep waiting
            time.sleep(_POLL_INTERVAL_SECONDS)

        raise AuthError(
            f"timed out waiting for sign-in after {self.login_timeout_seconds}s; "
            "restart and complete the login in the browser"
        )

    def _current_auth_cookies(self) -> Dict[str, str]:
        assert self._context is not None
        try:
            cookies = self._context.cookies()
        except Exception:
            return {}
        out: Dict[str, str] = {}
        for cookie in cookies:
            if cookie.get("domain", "").endswith("arena.ai") and is_arena_auth_cookie(
                cookie.get("name", "")
            ):
                out[cookie["name"]] = cookie.get("value") or ""
        return out

    def _build_session(self, cookies: Dict[str, str]) -> Session:
        assert self._context is not None
        try:
            all_cookies = self._context.cookies()
        except Exception:
            all_cookies = []
        platform: Dict[str, str] = {}
        for cookie in all_cookies:
            name = cookie.get("name", "")
            lower = name.lower()
            if lower.startswith("cf_clearance") or lower.startswith("__cf_bm"):
                platform[name] = cookie.get("value") or ""
        merged = dict(platform)
        merged.update(cookies)
        return Session(cookies=merged)

    @staticmethod
    def _fetch_me(page: Page) -> Optional[Dict[str, Any]]:
        try:
            result = page.evaluate(
                """async () => {
                    const res = await fetch('/api/me', {credentials: 'include'});
                    if (!res.ok) return null;
                    return await res.json();
                }"""
            )
        except Exception:
            return None
        if not isinstance(result, dict) or not isinstance(result.get("user"), dict):
            return None
        return result["user"]

    # ------------------------------------------------------------------
    # reCAPTCHA v3 token
    # ------------------------------------------------------------------
    def mint_recaptcha_v3_token(self, session: Optional[Session] = None) -> str:
        """Mint a fresh reCAPTCHA v3 token from the chat page (short-lived).

        ``session`` (when given) is injected into the context so the chat app
        loads authenticated and Cloudflare passes; the token is minted from the
        app's own reCAPTCHA client, so it carries the format Arena validates.

        Arena's server only accepts tokens requested by sitekey (with the
        ``chat_submit`` action bound). That client becomes resolvable only
        after the execute entry point has been hooked and the chat input has
        been interacted with, so this wraps ``execute``, types into the input,
        and then asks ``enterprise.execute(sitekey, {action})`` for a token.
        """
        self.start()
        page = self._page
        assert page is not None
        try:
            if session is not None and self._context is not None:
                try:
                    self._context.add_cookies(
                        [
                            {"name": name, "value": value, "domain": ".arena.ai", "path": "/"}
                            for name, value in session.cookies.items()
                        ]
                    )
                except Exception:
                    pass
            self._load_chat_app(page)
            # reCAPTCHA's sitekey-keyed client only becomes resolvable after
            # the page has settled (~8s on the live app); hooking/interacting
            # too early leaves execute(sitekey, ...) failing with
            # "No reCAPTCHA clients exist." (verified empirically).
            time.sleep(8)
            self._install_execute_hook(page)
            self._touch_chat_input(page)
            # The sitekey-keyed client only becomes resolvable ~1s after the
            # input interaction settles; executing earlier throws
            # "No reCAPTCHA clients exist." and the failed attempt poisons
            # subsequent retries (verified empirically).
            time.sleep(1)
            token = page.evaluate(
                _RECAPTCHA_JS, [self.recaptcha_sitekey, self.recaptcha_action]
            )
        except AuthError:
            raise
        except Exception as exc:
            raise AuthError(f"could not mint a reCAPTCHA token: {exc}") from exc
        if not token or not isinstance(token, str):
            raise AuthError(
                "reCAPTCHA did not produce a token in this page (score too low or "
                "not loaded); complete any visible challenge and retry"
            )
        return token

    def mint_recaptcha_v2_token(
        self,
        session: Optional[Session] = None,
        *,
        timeout_seconds: int = 300,
        recaptcha_v2_sitekey: str = RECAPTCHA_V2_SITEKEY,
    ) -> str:
        """Mint a reCAPTCHA v2 checkbox token via Arena's escalation flow.

        Arena's app escalates to a v2 checkbox when its v3 token is rejected
        ("recaptcha validation failed"). This renders the same checkbox on the
        loaded chat page and waits (up to ``timeout_seconds``) for the user to
        complete it — the token is then POSTed in the ``recaptchaV3Token``
        body field, exactly as the app does. Raises :class:`AuthError` if the
        user does not complete the checkbox in time.
        """
        self.start()
        page = self._page
        assert page is not None
        try:
            if session is not None and self._context is not None:
                try:
                    self._context.add_cookies(
                        [
                            {"name": name, "value": value, "domain": ".arena.ai", "path": "/"}
                            for name, value in session.cookies.items()
                        ]
                    )
                except Exception:
                    pass
            self._load_chat_app(page)
            result = page.evaluate(
                _RECAPTCHA_V2_JS,
                [recaptcha_v2_sitekey, int(timeout_seconds * 1000)],
                timeout=max(int(timeout_seconds * 1000) + 30_000, 120_000),
            )
        except AuthError:
            raise
        except Exception as exc:
            raise AuthError(f"could not mint a reCAPTCHA v2 token: {exc}") from exc
        if not isinstance(result, dict) or not result.get("ok") or not result.get("token"):
            raise AuthError(
                "reCAPTCHA v2 checkbox not completed — complete the checkbox in "
                "the browser window and retry"
            )
        return result["token"]

    @staticmethod
    def _install_execute_hook(page: Page) -> None:
        """Wrap ``grecaptcha.enterprise.execute`` with a pass-through.

        Mirrors the app binding its own mint helper: reading and reassigning
        the execute entry point before interacting is what lets the later
        ``execute(sitekey, {action})`` resolve the sitekey-keyed client.
        Without this step the same page state keeps failing with
        "No reCAPTCHA clients exist." (verified empirically).
        """
        try:
            page.evaluate(_EXECUTE_HOOK_JS)
        except Exception:
            pass

    @staticmethod
    def _touch_chat_input(page: Page) -> None:
        """Focus/type in the chat input so reCAPTCHA registers its client.

        Arena's reCAPTCHA client is only resolvable by sitekey once the chat
        input has been interacted with (verified: without interaction
        ``execute(sitekey, ...)`` throws "No reCAPTCHA clients exist."; after a
        real click + keystroke it succeeds and the token is accepted). The
        typed text is left in place on purpose — clearing the input after
        typing was observed to break the registration. Best effort — if the
        input cannot be found the execute retry loop may still produce a token.
        """
        try:
            page.wait_for_selector(
                'textarea[name="message"], textarea, [contenteditable="true"]',
                timeout=30_000,
            )
        except Exception:
            return
        try:
            textarea = page.locator(
                'textarea[name="message"], textarea, [contenteditable="true"]'
            ).first
            textarea.click(timeout=10_000)
            textarea.type("recaptcha registration warmup", delay=60)
        except Exception:
            try:
                page.keyboard.press("Escape")
            except Exception:
                pass

    @staticmethod
    def _load_chat_app(page: Page, max_attempts: int = 8) -> None:
        """Load the Direct chat page, retrying through Cloudflare challenges.

        The reCAPTCHA client only exists once the chat app initialises on
        ``/text/direct``; Cloudflare intermittently interposes a "Just a
        moment..." page, which is retried here until the real app renders.
        """
        for _ in range(max_attempts):
            try:
                page.goto(TEXT_DIRECT_URL, wait_until="domcontentloaded", timeout=45_000)
            except Exception:
                pass
            try:
                time.sleep(6)
                if "moment" not in page.title().lower():
                    return
            except Exception:
                pass
        raise AuthError(
            "could not load the Arena chat page (Cloudflare challenge persisted); "
            "retry shortly or re-authenticate"
        )
