"""Optional OpenAI-compatible HTTP API (localhost only).

Exposes the Arena-backed chat through OpenAI's ``/v1/chat/completions`` shape
(including SSE streaming) so existing OpenAI tooling can use it unchanged.

Security: the server binds to 127.0.0.1 only and requires the caller to be the
same user that owns the captured session. It is a local integration endpoint,
not a public service.
"""

from __future__ import annotations

import asyncio
import json
import logging
import threading
import time
from typing import Any, Dict, List, Optional

import aiohttp.web as web

from .auth import AuthManager
from .client import ArenaClient
from .models import ArenaModel

log = logging.getLogger(__name__)

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8000


def _now() -> int:
    return int(time.time())


def _model_name(model: ArenaModel) -> str:
    return model.name or model.display_name


def _openai_model_payload(model: ArenaModel) -> Dict[str, Any]:
    return {
        "id": _model_name(model),
        "object": "model",
        "created": _now(),
        "owned_by": model.organization or "arena.ai",
        "arena_id": model.id,
    }


def _error_payload(message: str) -> Dict[str, Any]:
    return {"error": {"message": message, "type": "invalid_request_error"}}


def _resolve_model(client: ArenaClient, request_model: str) -> ArenaModel:
    try:
        return client.find_model(request_model)
    except Exception:
        raise web.HTTPNotFound(
            text=json.dumps(_error_payload(f"unknown model {request_model}"))
        )


class ApiServer:
    def __init__(self, client: ArenaClient, auth: Optional[AuthManager] = None) -> None:
        self.client = client
        self.auth = auth

    def _require_auth(self) -> AuthManager:
        if self.auth is None:
            raise web.HTTPInternalServerError(
                text=json.dumps(_error_payload("auth manager not configured"))
            )
        return self.auth

    # ------------------------------------------------------------------
    async def handle_models(self, request: web.Request) -> web.Response:
        models = await asyncio.to_thread(self.client.get_models)
        return web.json_response(
            {"object": "list", "data": [_openai_model_payload(m) for m in models]}
        )

    async def handle_health(self, request: web.Request) -> web.Response:
        try:
            session_ok = await asyncio.to_thread(self.client.validate_session)
        except Exception:
            session_ok = False
        return web.json_response({"ok": True, "authenticated": session_ok})

    async def handle_chat(self, request: web.Request) -> web.StreamResponse:
        try:
            body = await request.json()
        except Exception:
            raise web.HTTPBadRequest(
                text=json.dumps(_error_payload("invalid JSON body"))
            )

        model_name = str(body.get("model") or "")
        messages = body.get("messages")
        if not isinstance(messages, list) or not messages:
            raise web.HTTPBadRequest(
                text=json.dumps(
                    _error_payload("'messages' must be a non-empty list")
                )
            )
        stream = bool(body.get("stream", False))

        model = await asyncio.to_thread(_resolve_model, self.client, model_name)
        openai_messages = [dict(m) for m in messages if isinstance(m, dict)]
        auth = self._require_auth()

        # Session acquisition must happen before the event loop starts (see
        # main.cmd_api). At request time we only *validate* the captured session
        # with a plain HTTP check — never run the browser inside the loop.
        try:
            authenticated = await asyncio.to_thread(self.client.validate_session)
        except Exception as exc:
            raise web.HTTPBadGateway(
                text=json.dumps(_error_payload(f"session check failed: {exc}"))
            ) from exc
        if not authenticated:
            raise web.HTTPUnauthorized(
                text=json.dumps(
                    _error_payload(
                        "no authenticated arena.ai session; run `python main.py --api` "
                        "and complete the browser sign-in"
                    )
                )
            )

        if stream:
            return await self._stream_chat(request, auth, model, openai_messages)
        return await self._complete_chat(auth, model, openai_messages)

    async def _complete_chat(
        self, auth: AuthManager, model: ArenaModel, messages: List[dict]
    ) -> web.Response:
        loop = asyncio.get_event_loop()
        try:
            text = await loop.run_in_executor(
                None, auth.chat_with_retry, model.id, messages
            )
        except Exception as exc:
            raise web.HTTPBadGateway(text=json.dumps(_error_payload(str(exc))))
        return web.json_response(
            {
                "id": "chatcmpl-arena",
                "object": "chat.completion",
                "created": _now(),
                "model": _model_name(model),
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": text},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
            }
        )

    async def _stream_chat(
        self,
        request: web.Request,
        auth: AuthManager,
        model: ArenaModel,
        messages: List[dict],
    ) -> web.StreamResponse:
        response = web.StreamResponse(
            status=200,
            headers={
                "Content-Type": "text/event-stream",
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
            },
        )
        await response.prepare(request)

        loop = asyncio.get_event_loop()
        queue: "asyncio.Queue[Optional[bytes]]" = asyncio.Queue()
        thread = threading.Thread(
            target=self._produce_stream,
            args=(auth, model, messages, loop, queue),
            daemon=True,
        )
        thread.start()

        try:
            while True:
                chunk = await queue.get()
                if chunk is None:
                    break
                await response.write(chunk)
            await response.write_eof()
        finally:
            thread.join(timeout=2)
        return response

    def _produce_stream(
        self,
        auth: AuthManager,
        model: ArenaModel,
        messages: List[dict],
        loop: asyncio.AbstractEventLoop,
        queue: "asyncio.Queue[Optional[bytes]]",
    ) -> None:
        def put(chunk: Optional[bytes]) -> None:
            loop.call_soon_threadsafe(queue.put_nowait, chunk)

        def sse(data: Dict[str, Any]) -> bytes:
            return f"data: {json.dumps(data)}\n\n".encode("utf-8")

        base = {
            "id": "chatcmpl-arena",
            "object": "chat.completion.chunk",
            "created": _now(),
            "model": _model_name(model),
        }
        try:
            put(sse({**base, "choices": [{"index": 0, "delta": {"role": "assistant"}, "finish_reason": None}]}))
            for event in auth.client.stream(model.id, messages):
                if event.type == "text" and event.value is not None:
                    put(
                        sse(
                            {
                                **base,
                                "choices": [
                                    {"index": 0, "delta": {"content": event.value}, "finish_reason": None}
                                ],
                            }
                        )
                    )
                elif event.is_finish:
                    break
                elif event.is_error:
                    put(
                        sse(
                            {
                                **base,
                                "choices": [{"index": 0, "delta": {}, "finish_reason": "error"}],
                            }
                        )
                    )
                    break
            put(
                sse(
                    {
                        **base,
                        "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
                    }
                )
            )
            put(b"data: [DONE]\n\n")
        except Exception as exc:
            log.error("stream producer failed: %s", exc)
            put(
                sse(
                    {
                        **base,
                        "choices": [{"index": 0, "delta": {}, "finish_reason": "error"}],
                    }
                )
            )
            put(b"data: [DONE]\n\n")
        finally:
            put(None)


def build_app(client: ArenaClient, auth: Optional[AuthManager] = None) -> web.Application:
    server = ApiServer(client, auth)
    app = web.Application()
    app.router.add_get("/v1/models", server.handle_models)
    app.router.add_get("/healthz", server.handle_health)
    app.router.add_post("/v1/chat/completions", server.handle_chat)
    return app


async def run_server(
    client: ArenaClient,
    auth: Optional[AuthManager] = None,
    *,
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
) -> None:
    app = build_app(client, auth)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, host, port)
    await site.start()
    log.info("OpenAI-compatible API listening on http://%s:%s", host, port)
    while True:
        await asyncio.sleep(3600)
