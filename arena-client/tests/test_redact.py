import json

from arena.redact import (
    Redactor,
    redact_json,
    scrub_common_secrets,
    summarize_cookies,
)


def test_redact_json_masks_sensitive_keys():
    obj = {
        "cookies": {"arena-auth-prod-v1": "secretvalue"},
        "recaptchaV3Token": "tok",
        "ok": "visible",
        "headers": {"authorization": "Bearer abc"},
    }
    redacted = redact_json(obj)
    assert redacted["ok"] == "visible"
    assert "secretvalue" not in json.dumps(redacted)
    assert "Bearer abc" not in json.dumps(redacted)
    assert "REDACTED" in json.dumps(redacted)


def test_summarize_cookies_never_leaks_values():
    summary = summarize_cookies({"arena-auth-prod-v1": "ultra-secret-token-abc"})
    blob = json.dumps(summary)
    assert "ultra-secret-token-abc" not in blob
    assert summary[0]["name"] == "arena-auth-prod-v1"
    assert summary[0]["length"] == 22
    assert summary[0]["redacted"] == "[REDACTED]"


def test_redactor_tracks_and_scrubs():
    redactor = Redactor()
    redactor.track("supersecretvalue123")
    out = redactor.scrub("error included supersecretvalue123 here")
    assert "supersecretvalue123" not in out
    assert "REDACTED" in out


def test_redactor_ignores_short_values():
    redactor = Redactor()
    redactor.track("abc")
    assert redactor.scrub("prefix abc suffix") == "prefix abc suffix"


def test_scrub_common_secrets_masks_jwt():
    text = "token=eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c"
    out = scrub_common_secrets(text)
    assert "REDACTED_JWT" in out


def test_scrub_common_secrets_masks_long_values():
    out = scrub_common_secrets("auth=abcdefghijklmnopqrstuvwxyz0123456789ABCDEFGH")
    assert "REDACTED" in out
