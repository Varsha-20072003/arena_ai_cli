#!/usr/bin/env python3
"""arena-client — programmatic CLI for arena.ai's Direct chat.

Use cases:
    python main.py --discover          # probe the live arena.ai protocol
    python main.py                     # interactive REPL (logs in once via browser)
    python main.py --api --port 8000   # OpenAI-compatible local API

The model list always comes from the live https://arena.ai/text/direct page.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from typing import List, Optional

from arena.auth import AuthManager
from arena.client import ArenaClient
from arena.discovery import discover
from arena.exceptions import (
    ArenaError,
    BotBlockedError,
    ChatError,
    RecaptchaRequiredError,
    SessionExpiredError,
)
from arena.models import ArenaModel, render_model_list
from arena.redact import summarize_cookies
from arena.streaming import StreamEvent

HELP = """commands:
  /models            list available models (from the live arena.ai catalog)
  /model <query>     select a model by id, name, or number from /models
  /new               start a fresh conversation (clears history)
  /history           show the current conversation
  /session           show a redacted summary of the captured session
  /refresh           re-capture the session via the browser
  /help              show this help
  /exit              quit
anything else is sent to the selected model as a chat turn"""


class Repl:
    def __init__(self, args: argparse.Namespace) -> None:
        self.args = args
        self.client = ArenaClient(session_path=args.session_path)
        self.auth = AuthManager(
            self.client,
            headless=args.headless,
            email=args.email,
            password=args.password,
            on_status=self._status,
        )
        self.models: List[ArenaModel] = []
        self.current: Optional[ArenaModel] = None
        self.history: List[dict] = []
        self._session_ready = False

    def _status(self, message: str) -> None:
        print(f"[arena] {message}", flush=True)

    # ------------------------------------------------------------------
    def run(self) -> int:
        self._banner()
        self._ensure_session()
        self._load_models()
        if self.args.model:
            self._select_model(self.args.model)
        if self.args.prompt:
            self._send(self.args.prompt)
            return 0
        return self._loop()

    def _banner(self) -> None:
        print("arena-client — programmatic access to arena.ai Direct")
        print("models are discovered live from https://arena.ai/text/direct")
        print("type /help for commands", flush=True)

    # ------------------------------------------------------------------
    def _ensure_session(self) -> None:
        try:
            self._session_ready = True
            self.auth.session_ready()
        except Exception as exc:
            self._status(f"could not acquire a session: {exc}")
            self._status("chat will be unavailable until a session exists (use /refresh)")
            self._session_ready = False

    def _load_models(self) -> None:
        try:
            self.models = self.client.get_models()
            if not self.models:
                self._status("no chat models available from the live catalog")
                return
            self._status(f"{len(self.models)} chat models discovered")
            self.current = self.models[0]
        except (ArenaError, BotBlockedError) as exc:
            self._status(f"could not load models: {exc}")

    def _select_model(self, query: str) -> None:
        q = query.strip()
        if q.isdigit() and self.models:
            index = int(q)
            if 1 <= index <= len(self.models):
                self.current = self.models[index - 1]
                self._status(f"selected model {index}: {self.current.label}")
                return
        model = self.client.find_model(q)
        self.current = model
        self._status(f"selected model: {model.label}")

    # ------------------------------------------------------------------
    def _loop(self) -> int:
        while True:
            try:
                raw = input("arena> ")
            except (EOFError, KeyboardInterrupt):
                print()
                break
            command = raw.strip()
            if not command:
                continue
            if command.startswith("/"):
                if self._dispatch_command(command):
                    break
                continue
            try:
                self._send(command)
            except (KeyboardInterrupt, EOFError):
                print()
                break
            except ArenaError as exc:
                self._status(f"error: {exc}")
        return 0

    def _dispatch_command(self, command: str) -> bool:
        head, _, tail = command.partition(" ")
        if head == "/exit":
            return True
        if head == "/help":
            print(HELP)
        elif head == "/models":
            self._load_models()
            if self.models:
                print(render_model_list(self.models))
        elif head == "/model":
            if not tail:
                self._status("usage: /model <id|name|number>")
            else:
                try:
                    self._select_model(tail)
                except ArenaError as exc:
                    self._status(f"model lookup failed: {exc}")
        elif head == "/new":
            self.history = []
            self._status("new conversation started")
        elif head == "/history":
            self._print_history()
        elif head == "/session":
            self._print_session()
        elif head == "/refresh":
            try:
                self.auth.refresh()
                self._session_ready = True
                self._status("session refreshed")
            except ArenaError as exc:
                self._status(f"refresh failed: {exc}")
        else:
            print(f"unknown command: {head} (try /help)")
        return False

    def _print_history(self) -> None:
        if not self.history:
            self._status("history is empty")
            return
        for message in self.history:
            role = message.get("role", "?")
            content = message.get("content", "")
            print(f"{role}: {content}")

    def _print_session(self) -> None:
        session = self.client.session
        if not session or not session.has_auth_cookies():
            self._status("no session captured yet")
            return
        summary = session.summary()
        print(f"session: {summary.get('path')}")
        print(f"  user        : {summary.get('user_id')} ({summary.get('email')})")
        print(f"  captured    : {summary.get('age_seconds')}s ago")
        print(f"  cookies     : {summary.get('cookie_count')}")
        for cookie in summary.get("cookies", []):
            print(
                f"    - {cookie['name']} (len {cookie['length']}, "
                f"{cookie['redacted']})"
            )

    # ------------------------------------------------------------------
    def _send(self, prompt: str) -> None:
        if not self.current:
            self._status("no model selected (use /model)")
            return
        if not self._session_ready:
            self._ensure_session()
        self.history.append({"role": "user", "content": prompt})

        recaptcha_token: Optional[str] = None
        for attempt in range(2):
            try:
                self._stream_turn(recaptcha_token=recaptcha_token)
                return
            except RecaptchaRequiredError:
                self._status("arena.ai requested a fresh reCAPTCHA token — minting one")
                recaptcha_token = self.auth.mint_recaptcha_token()
                continue
            except SessionExpiredError:
                self._status("session expired — refreshing via browser")
                self.auth.refresh()
                self._session_ready = True
                continue
        self._status("turn failed after re-auth attempts")

    def _stream_turn(self, *, recaptcha_token: Optional[str]) -> None:
        assert self.current is not None
        text_parts: List[str] = []
        for event in self.client.stream(
            self.current.id, self.history, recaptcha_v3_token=recaptcha_token
        ):
            if event.participant and event.participant != "a":
                continue
            if event.type == "text" and event.value is not None:
                print(event.value, end="", flush=True)
                text_parts.append(event.value)
            elif event.type == "reasoning" and event.value is not None:
                self._print_reasoning(event.value)
            elif event.is_finish:
                break
            elif event.is_error:
                print()
                raise ChatError(
                    str(event.value) if event.value else "stream reported an error"
                )
        print()
        self.history.append(
            {"role": "assistant", "content": "".join(text_parts)}
        )

    @staticmethod
    def _print_reasoning(value: str) -> None:
        for line in value.splitlines():
            print(f"  \u23f3 {line}")

    def close(self) -> None:
        pass


# ---------------------------------------------------------------------------
# Entry points
# ---------------------------------------------------------------------------


def cmd_discover() -> int:
    report = discover()
    print(report.render())
    return 0


def cmd_api(args: argparse.Namespace) -> int:
    from arena.api_server import run_server

    client = ArenaClient(session_path=args.session_path)
    auth = AuthManager(
        client,
        headless=args.headless,
        email=args.email,
        password=args.password,
        on_status=lambda m: print(f"[arena] {m}"),
    )
    try:
        # Browser login can only run before the event loop starts (Playwright's
        # sync API refuses to run while an asyncio loop is running in the main
        # thread). Capture/validate the session up-front.
        auth.session_ready()
    except Exception as exc:
        print(f"[arena] warning: no session available ({exc}); server will report unauthenticated")
    try:
        asyncio.run(run_server(client, auth, host=args.host, port=args.port))
    except KeyboardInterrupt:
        print()
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="arena-client",
        description="Programmatic access to arena.ai's Direct chat.",
    )
    parser.add_argument(
        "--discover",
        action="store_true",
        help="probe the live arena.ai protocol and print a redacted report",
    )
    parser.add_argument(
        "--api",
        action="store_true",
        help="start the OpenAI-compatible local API instead of the REPL",
    )
    parser.add_argument("--host", default="127.0.0.1", help="API bind host (default 127.0.0.1)")
    parser.add_argument("--port", type=int, default=8000, help="API bind port (default 8000)")
    parser.add_argument(
        "--headless", action="store_true", help="run the login browser headless"
    )
    parser.add_argument(
        "--session-path", default=None, help="path to the session file (default ~/.arena-client/session.json)"
    )
    parser.add_argument(
        "--model", default=None, help="pre-select a model by id, name, or number"
    )
    parser.add_argument(
        "--prompt", default=None, help="send one prompt to the model and exit (with --model)"
    )
    parser.add_argument(
        "--email",
        default=None,
        help="arena account email — automates Google sign-in when a session is missing",
    )
    parser.add_argument(
        "--password",
        default=None,
        help="arena account password for automated Google sign-in (use with --email)",
    )
    return parser


def main(argv: Optional[List[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        if args.discover:
            return cmd_discover()
        if args.api:
            return cmd_api(args)
        return Repl(args).run()
    except ArenaError as exc:
        print(f"[arena] fatal: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
