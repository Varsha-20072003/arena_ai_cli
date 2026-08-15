import pytest

from arena.exceptions import DiscoveryError
from arena.models import (
    catalog_from_html,
    find_model,
    parse_initial_models,
    render_model_list,
    select_chat_models,
)
from arena.protocol import RawModelEntry

FIXTURE = "tests/fixtures/arena_direct.html"


def _entry(**overrides):
    base = {
        "id": "019b24bb-5caf-71c3-b854-37d0c7086f21",
        "publicName": "test-model",
        "displayName": "test-model",
        "organization": "acme",
        "provider": "acme",
        "userSelectable": True,
        "rankByModality": {"chat": 10},
        "capabilities": {
            "inputCapabilities": {"text": True},
            "outputCapabilities": {"text": True},
        },
    }
    base.update(overrides)
    return RawModelEntry.from_dict(base)


def test_parse_live_fixture():
    html = open(FIXTURE, encoding="utf-8").read()
    entries = parse_initial_models(html)
    assert len(entries) == 932
    assert all(e.id for e in entries)


def test_catalog_from_live_fixture():
    html = open(FIXTURE, encoding="utf-8").read()
    models = catalog_from_html(html)
    assert len(models) == 17
    names = [m.display_name for m in models]
    assert "gpt-5.4-no-system-prompt" in names
    assert "claude-sonnet-4-5-20250929" in names
    assert "gemini-3.1-pro-preview" in names


def test_dedupe_by_public_name():
    entries = [
        _entry(publicName="gem", displayName="gemini", id="00000000-0000-0000-0000-000000000001", rankByModality={"chat": 30}),
        _entry(publicName="gem", displayName="gemini", id="00000000-0000-0000-0000-000000000002", rankByModality={"chat": 20}),
    ]
    models = select_chat_models(entries)
    assert len(models) == 1
    assert models[0].chat_rank == 20


def test_filter_excludes_unranked_and_non_selectable():
    entries = [
        _entry(rankByModality={"chat": 9007199254740991}),
        _entry(userSelectable=False),
        _entry(capabilities={"inputCapabilities": {"text": True}, "outputCapabilities": {"image": {"aspectRatios": ["1:1"]}}}),
        _entry(),
    ]
    models = select_chat_models(entries)
    assert len(models) == 1
    assert models[0].name == "test-model"


def test_find_model():
    html = open(FIXTURE, encoding="utf-8").read()
    models = catalog_from_html(html)
    by_name = find_model(models, "gpt-5.2")
    assert by_name is not None and by_name.display_name == "gpt-5.2"
    by_id = find_model(models, by_name.id)
    assert by_id is not None and by_id.id == by_name.id
    assert find_model(models, "does-not-exist-xyz") is None


def test_render_model_list_is_numbered():
    from arena.models import ArenaModel

    models = [
        ArenaModel(
            id="019b24bb-5caf-71c3-b854-37d0c7086f21",
            name="test-model",
            display_name="test-model",
            organization="acme",
            provider="acme",
            chat_rank=10,
        )
    ]
    lines = render_model_list(models).splitlines()
    assert lines[0].startswith("  1.")


def test_image_input_flag():
    entry = _entry(
        capabilities={
            "inputCapabilities": {"text": True, "image": {"multipleImages": True}},
            "outputCapabilities": {"text": True},
        }
    )
    from arena.models import supports_image_input

    assert supports_image_input(entry) is True


def test_unparseable_html_raises():
    with pytest.raises(DiscoveryError):
        parse_initial_models("<html>no catalog here</html>")
