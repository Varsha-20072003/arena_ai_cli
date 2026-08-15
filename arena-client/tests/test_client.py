import pytest

from arena.client import ArenaClient
from arena.exceptions import (
    BotBlockedError,
    ChatError,
    RecaptchaRequiredError,
    SessionExpiredError,
)
from arena.session import Session


class FakeResponse:
    def __init__(self, status_code=200, text=""):
        self.status_code = status_code
        self.text = text


class FakeStreamResponse:
    def __init__(self, status_code=200, lines=None):
        self.status_code = status_code
        self.text = ""
        self._lines = lines or []

    def iter_lines(self, delimiter="\n"):
        yield from self._lines


class _FakeCM:
    def __init__(self, response):
        self._response = response

    def __enter__(self):
        return self._response

    def __exit__(self, *exc):
        return False


class FakeTransport:
    """Mimics the curl_cffi surface the client uses."""

    def __init__(self, status=200, text="", stream_lines=None):
        self.status = status
        self.text = text
        self.stream_lines = stream_lines or []
        self.requests = []
        self.streams = []

    def request(self, method, url, headers=None, timeout=None, **kwargs):
        self.requests.append((method, url))
        return FakeResponse(self.status, self.text)

    def stream(self, method, url, data=None, headers=None, timeout=None, **kwargs):
        self.streams.append((method, url))
        return _FakeCM(FakeStreamResponse(self.status, self.stream_lines))


def _client(transport, session=None):
    session = session or Session(cookies={"arena-auth-prod-v1": "secret"})
    return ArenaClient(session=session, transport=transport, retries=1)


def test_get_models_hits_catalog_page():
    transport = FakeTransport(status=200, text="<html>no catalog</html>")
    client = _client(transport)
    with pytest.raises(Exception):
        client.get_models()
    assert any(url.endswith("/text/direct") for _, url in transport.requests)


def test_401_maps_to_session_expired():
    transport = FakeTransport(status=401, text='{"message":"User not found"}')
    client = _client(transport)
    assert client.validate_session() is False


def test_recaptcha_message_maps_to_recaptcha_required():
    transport = FakeTransport(status=400, text='{"error":"recaptcha validation failed"}')
    client = _client(transport)
    with pytest.raises(RecaptchaRequiredError):
        client.refresh_models()  # exercises _request error mapping


def test_recaptcha_403_maps_to_recaptcha_required():
    # Arena returns "recaptcha validation failed" as a 403, which must map to
    # RecaptchaRequiredError (not BotBlockedError) so the client can escalate.
    transport = FakeTransport(status=403, text='{"error":"recaptcha validation failed"}')
    client = _client(transport)
    with pytest.raises(RecaptchaRequiredError):
        client.refresh_models()


def test_generic_403_still_maps_to_bot_blocked():
    from arena.exceptions import BotBlockedError

    transport = FakeTransport(status=403, text='{"error":"forbidden"}')
    client = _client(transport)
    with pytest.raises(BotBlockedError):
        client.refresh_models()


def test_chat_stream_parses_events():
    lines = [
        'a0:{"text":"Hello "}',
        'a0:{"text":"world"}',
        'ad:{"finishReason":"stop"}',
    ]
    transport = FakeTransport(status=200, stream_lines=lines)
    client = _client(transport)
    events = list(client.stream("model-id", [{"role": "user", "content": "hi"}]))
    texts = [e.value for e in events if e.type == "text"]
    assert "".join(texts) == "Hello world"


def test_chat_returns_joined_text():
    lines = ['a0:{"text":"one"}', 'a0:{"text":"two"}', 'ad:{"finishReason":"stop"}']
    transport = FakeTransport(status=200, stream_lines=lines)
    client = _client(transport)
    assert client.chat("model-id", [{"role": "user", "content": "hi"}]) == "onetwo"


def test_chat_stream_error_raises():
    lines = ['a3:{"error":"boom"}']
    transport = FakeTransport(status=200, stream_lines=lines)
    client = _client(transport)
    with pytest.raises(ChatError):
        client.chat("model-id", [{"role": "user", "content": "hi"}])


def test_stream_401_maps_to_session_expired():
    transport = FakeTransport(status=401, text='{"message":"User not found"}')
    client = _client(transport)
    with pytest.raises(SessionExpiredError):
        list(client.stream("model-id", [{"role": "user", "content": "hi"}]))


def test_cloudflare_challenge_raises_bot_blocked():
    transport = FakeTransport(
        status=200, text="<html>Just a moment...</html><script>window._cf_chl_opt</script>"
    )
    client = _client(transport)
    with pytest.raises(BotBlockedError):
        client.refresh_models()


def test_no_session_raises_config_error():
    from arena.exceptions import ConfigError

    client = ArenaClient(session=Session(), transport=FakeTransport())
    with pytest.raises(ConfigError):
        list(client.stream("model-id", [{"role": "user", "content": "hi"}]))
