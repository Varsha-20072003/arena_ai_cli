# arena-client

Programmatic access to **arena.ai**'s Direct chat from Python.

The model list is **never static** — it is discovered live from the
`https://arena.ai/text/direct` page each time. Chat happens **directly from
Python** over HTTPS; a real browser (Playwright) is used only for the one-time
login/session capture and for re-authorization when the session expires.

> This is an unofficial client. It authenticates with *your own* arena.ai
> account, in your own browser. It never bypasses Google sign-in, CAPTCHA, or
> MFA — you complete those yourself.

## Features

- Live model catalog discovery from `arena.ai/text/direct` (Next.js Flight payload)
- Direct Python chat (no browser in the request path) via
  `POST /nextjs-api/stream/create-evaluation`
- Browser-based one-time session capture + auto re-authorization
- reCAPTCHA v3 token minting on demand (short-lived, never persisted)
- OpenAI-compatible local API (`/v1/chat/completions`, streaming included),
  bound to `127.0.0.1` only
- Secret redaction everywhere: cookies/tokens are never printed or logged

## Install

```bash
pip install -r requirements.txt
playwright install chromium
```

## Usage

### Probe the live protocol (no login needed)

```bash
python main.py --discover
```

Prints a redacted report: catalog status, model count/names, `/api/me` and
`create-evaluation` statuses, Cloudflare presence, and the observed auth-cookie
family.

### Interactive REPL

```bash
python main.py
```

On first run a Chromium window opens on arena.ai — sign in with your Google
account, and the session is captured automatically. The session is stored in
`~/.arena-client/session.json` (chmod 600) and reused on later runs.

Commands inside the REPL:

```
/models            list models from the live catalog (numbered)
/model <query>     select by id, name, or number
/new               clear conversation history
/history           show the current conversation
/session           redacted session summary (no secrets)
/refresh           re-capture the session via the browser
/help              show help
/exit              quit
```

Anything else is sent to the currently selected model as a chat turn.

### One-shot

```bash
python main.py --model gpt-5.2 --prompt "hello"
```

### OpenAI-compatible API

```bash
python main.py --api --port 8000
```

```bash
curl http://127.0.0.1:8000/v1/models
curl http://127.0.0.1:8000/v1/chat/completions \
  -H 'content-type: application/json' \
  -d '{"model":"gpt-5.2","messages":[{"role":"user","content":"hi"}],"stream":true}'
```

The server binds to `127.0.0.1` only.

## Architecture

```
main.py            CLI / entry points
arena/
  protocol.py      Arena endpoint + request/body schema (the contract)
  models.py        live catalog extraction + filtering (flight payload decode)
  session.py       session persistence + Supabase SSR cookie reconstruction
  streaming.py     AI-SDK stream parser (a0:/ad:/ag:/a3:/…)
  client.py        direct HTTP chat + model discovery (curl_cffi)
  browser.py       Playwright login capture + reCAPTCHA minting
  auth.py          session validation / re-authorization orchestration
  discovery.py     --discover report
  api_server.py    optional OpenAI-compatible local API
  redact.py        secret redaction (never printed)
```

See `docs/ARENA_PROTOCOL.md` for the reverse-engineered protocol details.

## Security

- Session cookies are stored locally (`0600` perms) and never printed.
- All debug output goes through `arena/redact.py`.
- reCAPTCHA tokens are minted on demand and never persisted.
- The optional API binds to `127.0.0.1` only.

## Tests

```bash
python -m pytest tests/ -q
```

The suite is network-free (mocked transports); the live HTML fixture in
`tests/fixtures/` exercises the real catalog decoding.
