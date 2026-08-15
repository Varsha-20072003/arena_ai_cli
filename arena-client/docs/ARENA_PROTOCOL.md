# Arena.ai protocol notes (reverse-engineered)

Everything here was verified against the **live arena.ai implementation**
(2026-08): the `/text/direct` page HTML and the downloaded JS bundles. The
bundle analysis focused on the chunk containing the chat submit + stream
reader (`self.__next_f.push` modules `48634`, `14725`, `20938`, `46354`,
`55143`) and the reCAPTCHA/auth chunk (`43052`). This document is the contract
that `arena/protocol.py` encodes.

## 1. Endpoints

| Endpoint | Method | Auth | Purpose |
|---|---|---|---|
| `https://arena.ai/text/direct` | GET | no | Direct chat page; embeds `initialModels` catalog |
| `https://arena.ai/nextjs-api/stream/create-evaluation` | POST | yes | Start a chat turn; returns an AI-SDK stream |
| `https://arena.ai/api/me` | GET | yes | Identity; `200 {"user":{...}}` authed / `401 {"message":"User not found"}` |
| `https://arena.ai/nextjs-api/stream/rerun` | POST | yes | Re-run a battle |
| `https://arena.ai/nextjs-api/stream/post-to-evaluation/{id}` | POST | yes | Multi-turn chat continuation |
| `https://arena.ai/nextjs-api/stream/resample`, `stop`, `skip-direct-battle` | POST | yes | Battle controls |

Chat is a per-turn `create-evaluation`; multi-turn history is embedded in the
request (see §5). There is no websocket — the reply is an HTTP stream.

## 2. Authentication

Supabase SSR cookie family `arena-auth-prod` with variants
`arena-auth-prod-v1`, `arena-auth-prod-v1.0`, `arena-auth-prod-v1.1`, … and the
newer `arena-auth-prod-v2`. A cookie whose value exceeds the ~4096-byte limit is
split across `<name>`, `<name>.0`, `<name>.1`, … — the real value is the
ascending concatenation of the chunks. Reconstruction is done in
`arena/session.py` (same logic OmniRoute uses for `arena-auth-prod-v1`).

Session validity is checked with `GET /api/me`.

Cloudflare sits in front (`server: cloudflare`); a Chrome TLS fingerprint is
required or the origin challenges the client. `curl_cffi` with
`impersonate="chrome"` is the MITM-free way to satisfy this.

## 3. reCAPTCHA

Site keys extracted from the JS bundle:

- v3: `6LeTGMcsAAAAALuIlkVwIxaAuZA8VledA6d3Nnb0`, action `chat_submit`
- v2: `6Le3_cYsAAAAAGwWOK2RLDgNI15Bh8C0yLBOL1yL`

The browser mints a v3 token with `grecaptcha.execute(sitekey, {action})` and
sends it as `recaptchaV3Token` in the chat body. Tokens are short-lived
(~2 minutes). When a submit fails with `recaptcha validation failed`, the
browser escalates: reCAPTCHA v2 + `recaptchaV2Token`.

## 4. Chat request

`POST /nextjs-api/stream/create-evaluation` with browser-shaped headers
(`Origin: https://arena.ai`, `Referer`, `Sec-Ch-Ua` for Chrome 150, `Cookie`).

Body (mirrors the browser's own `fetch`):

```json
{
  "id": "<uuid7>",
  "mode": "direct-battle",
  "modelAId": "<arena model uuid>",
  "userMessageId": "<uuid7>",
  "modelAMessageId": "<uuid7>",
  "userMessage": {
    "content": "<rendered prompt>",
    "experimental_attachments": [],
    "metadata": {}
  },
  "modality": "chat",
  "recaptchaV3Token": "<token or null>"
}
```

`modelAId` values are the catalog ids; `direct-battle` is used even for a single
model (the Direct UI does the same — only `modelAId` is populated).

Known server error messages (from the bundle):

- `recaptcha validation failed`
- `prompt failed`
- `rate limit reached`
- `This session has reached its token usage limit. Please start a new chat to continue.`
- `Conversation is too long. Please start a new chat.`
- `401 {"message":"User not found"}` → session expired
- `401 {"code":"LOGIN_GATE"}` → login-gate modal

## 5. Prompt rendering

A single user message is sent verbatim. Multi-message histories are rendered
as `Role: text` blocks separated by blank lines (`User:`, `Assistant:`,
`System:`, `Developer:`) — this matches what Arena's own client sends.

## 6. Stream format

The response body is **newline-delimited, bare lines** (no `data:` prefix —
the bundle reads `response.body.getReader()` directly and splits on `\n`):

```
a0:"Hello "                    <- model A text chunk
ag:{"reasoning":"..."}         <- model A reasoning
ad:{"finishReason":"stop"}     <- model A done
b0:"...", bd:{"finishReason":...}  <- same for model B (battles)
```

Each line is `<participant><part>` where `participant` is the first character
(`a`/`b`) and `part` is an AI-SDK v4 chunk `<code>:<json>`.

Chunk codes (from AI-SDK module `14725` in the bundle):

| code | event | payload |
|---|---|---|
| `0` | text | JSON string (or `{"text": …}`) |
| `2` | data | array |
| `3` | error | string |
| `8` | message_annotations | array |
| `9` | tool_call | object |
| `a` | tool_result | object |
| `b` | tool_call_streaming_start | object |
| `c` | tool_call_delta | object |
| `d` | finish_message | `{finishReason, usage?}` |
| `e` | finish_step | `{finishReason, isContinued?}` (not terminal) |
| `f` | start_step | `{messageId}` |
| `g` | reasoning | JSON string |
| `h` | source | object |
| `i` | redacted_reasoning | `{data}` |
| `j` | reasoning_signature | `{signature}` |
| `k` | file | `{data, mimeType}` |

Semantics (matching the browser's handler):

- `finish_message` with `finishReason == "error"` is an error, not a finish.
- Only `finish_message` terminates a participant; `finish_step` is ignored.
- A line whose payload contains `hasArenaError` is a participant-level error.
- `3`/error parts carry a message string.

The `stream_text_for`/`chat` helpers in this client collect the `a` participant
text until `finish_message`.

## 7. Model catalog (Next.js Flight payload)

`/text/direct` embeds `initialModels` inside a Flight payload. Decode:

1. Find every `self.__next_f.push([1,"<flight>"]);` script segment; the inner
   JS string is JSON-escaped, so `json.loads` of `[1,"…"]` yields the flight
   string.
2. Pick the largest segment containing `initialModels`.
3. Find `"initialModels":[` and extract the balanced array with an
   escape-aware bracket counter; `json.loads` the slice.

Each entry has `id` (UUIDv7), `publicName`, `displayName`, `organization`,
`provider`, `userSelectable`, `rankByModality` (`{chat, webdev, image, search}`,
unranked uses `9007199254740991`), and `capabilities` (`inputCapabilities`,
`outputCapabilities`).

Chat-usable filter used by this client: `userSelectable == true` AND
`outputCapabilities.text == true` AND `rankByModality.chat < 1e5`. Duplicates
(same `publicName`, different revision ids) are deduped keeping the best rank.
As of 2026-08 that yields 17 models.

## 8. Transport notes

- `curl_cffi.requests.Session(impersonate="chrome")` works against all three
  probe endpoints (200 on `/text/direct`, 401 on `/api/me` and
  `create-evaluation` when unauthenticated).
- Streaming uses `session.stream("POST", …)` and `response.iter_lines()`.
- The optional OpenAI-compatible server binds to `127.0.0.1` only.

## 9. References

- OmniRoute (`open-sse/executors/lmarena.ts` and `executors/lmarena/*`) — the
  independently-derived reference for the same endpoints and cookie chunking.
- AI-SDK v4 `parseChatStreamPart` semantics (module `14725`).
