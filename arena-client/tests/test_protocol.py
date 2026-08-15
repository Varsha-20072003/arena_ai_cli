import json
import re

from arena.protocol import (
    build_chat_body,
    build_chat_headers,
    format_prompt,
    new_uuid_v7,
    parse_error_response,
)


def test_build_chat_body_shape():
    body = build_chat_body(
        model_a_id="019b24bb-5caf-71c3-b854-37d0c7086f21",
        messages=[{"role": "user", "content": "hi"}],
    )
    assert body["mode"] == "direct-battle"
    assert body["modelAId"] == "019b24bb-5caf-71c3-b854-37d0c7086f21"
    assert body["modality"] == "chat"
    assert body["userMessage"]["content"] == "hi"
    assert body["userMessage"]["experimental_attachments"] == []
    assert body["recaptchaV3Token"] is None
    assert re.match(
        r"^[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$",
        body["id"],
    ), "evaluation id should be UUIDv7"


def test_build_chat_body_with_recaptcha():
    body = build_chat_body(model_a_id="m", messages=[{"role": "user", "content": "x"}], recaptcha_v3_token="tok")
    assert body["recaptchaV3Token"] == "tok"


def test_format_prompt_single_user_verbatim():
    assert format_prompt([{"role": "user", "content": "hello world"}]) == "hello world"


def test_format_prompt_multi_turn():
    messages = [
        {"role": "user", "content": "hi"},
        {"role": "assistant", "content": "hello"},
        {"role": "user", "content": "again"},
    ]
    text = format_prompt(messages)
    assert "User: hi" in text
    assert "Assistant: hello" in text
    assert "User: again" in text


def test_format_prompt_content_forms():
    assert format_prompt([{"role": "user", "content": [{"type": "text", "text": "part"}]}]) == "part"
    assert format_prompt([{"role": "user", "content": [{"type": "image_url", "url": "..."}]}]) == "[image]"
    assert format_prompt([]) == ""


def test_build_chat_headers_include_cookie_and_content_type():
    headers = build_chat_headers("arena-auth-prod-v1=abc")
    assert headers["Cookie"] == "arena-auth-prod-v1=abc"
    assert headers["Content-Type"] == "text/plain;charset=UTF-8"
    assert headers["Origin"] == "https://arena.ai"
    assert headers["Referer"].startswith("https://arena.ai/c/")


def test_uuid_v7_version_and_variant():
    value = new_uuid_v7()
    parts = value.split("-")
    assert parts[2][0] == "7"
    assert parts[3][0] in "89ab"


def test_parse_error_response():
    assert parse_error_response(401, '{"message":"User not found"}') == "User not found"
    assert parse_error_response(500, "oops") == "oops"
    assert parse_error_response(500, "") == "Arena API error: 500"
