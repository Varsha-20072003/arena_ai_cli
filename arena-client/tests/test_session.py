import json

from arena.exceptions import SessionStoreError
from arena.session import Session


def _chunked_session():
    return Session(
        cookies={
            "arena-auth-prod-v1": "basevalue",
            "cf_clearance": "cfsecret",
            "some_other": "x",
        }
    )


def test_single_auth_cookie_passthrough():
    session = _chunked_session()
    pairs = dict(session.auth_cookie_headers())
    assert pairs["arena-auth-prod-v1"] == "basevalue"


def test_chunked_cookie_joining():
    session = Session(
        cookies={
            "arena-auth-prod-v1": "",
            "arena-auth-prod-v1.0": "part0",
            "arena-auth-prod-v1.1": "part1",
            "arena-auth-prod-v1.2": "part2",
            "cf_clearance": "cfsecret",
        }
    )
    pairs = dict(session.auth_cookie_headers())
    assert pairs["arena-auth-prod-v1"] == "part0part1part2"


def test_chunked_cookie_without_base():
    session = Session(cookies={"arena-auth-prod-v2.0": "aa", "arena-auth-prod-v2.1": "bb"})
    pairs = dict(session.auth_cookie_headers())
    assert pairs["arena-auth-prod-v2"] == "aabb"


def test_cookie_header_includes_platform_cookies():
    session = _chunked_session()
    header = session.cookie_header()
    assert "arena-auth-prod-v1=basevalue" in header
    assert "cf_clearance=cfsecret" in header
    assert "some_other" not in header  # non-persistable cookies are dropped


def test_cookie_header_dedupes():
    session = Session(
        cookies={
            "arena-auth-prod-v1": "base",
            "arena-auth-prod-v1.0": "c0",
            "arena-auth-prod-v1.1": "c1",
            "cf_clearance": "cf",
        }
    )
    header = session.cookie_header()
    # exactly one arena-auth-prod-v1 occurrence
    assert header.count("arena-auth-prod-v1=") == 1


def test_save_load_roundtrip(tmp_path):
    path = str(tmp_path / "session.json")
    session = Session(cookies={"arena-auth-prod-v1": "abc"}, user_id="u1", email="a@b.c")
    saved = session.save(path)
    assert saved == path
    loaded = Session.load(path)
    assert loaded.cookies == {"arena-auth-prod-v1": "abc"}
    assert loaded.user_id == "u1"
    assert loaded.email == "a@b.c"


def test_load_missing_raises(tmp_path):
    import pytest

    with pytest.raises(SessionStoreError):
        Session.load(str(tmp_path / "nope.json"))


def test_load_bad_json_raises(tmp_path):
    import pytest

    path = tmp_path / "bad.json"
    path.write_text("{not json")
    with pytest.raises(SessionStoreError):
        Session.load(str(path))


def test_summary_redacts_values():
    session = Session(cookies={"arena-auth-prod-v1": "super-secret-token-value"}, user_id="u")
    summary = session.summary()
    blob = json.dumps(summary)
    assert "super-secret-token-value" not in blob
    assert "REDACTED" in blob or "..." in blob


def test_has_auth_cookies():
    assert Session(cookies={"arena-auth-prod-v1": "x"}).has_auth_cookies() is True
    assert Session(cookies={"cf_clearance": "x"}).has_auth_cookies() is False
    assert Session().has_auth_cookies() is False
