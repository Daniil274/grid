"""Private-system model resolution shares the deployment resolver.

``BuilderAccess._resolve_against_server`` used to walk ``models.use`` by
hand: ``'*'`` iterated its single character, refine-only keys were dropped
and a partial inline spec merged over ``{}`` instead of the offered entry.
It now runs ``core.model_registry._resolve_section`` against the models the
server offers to accounts, so both paths mean the same document the same way.
"""

import pytest

from core.system_store import BuilderAccess, StoreError
from schemas import ModelConfig


def _access(models):
    access = BuilderAccess.__new__(BuilderAccess)
    access.providers = lambda: {"p": {"base_url": "https://example.invalid"}}
    access.allowed_models = lambda: dict(models)
    return access


def _model(name):
    return ModelConfig(name=name, provider="p")


@pytest.fixture
def access():
    return _access({"a": _model("model-a"), "b": _model("model-b")})


def test_wildcard_and_all_select_every_offered_model(access):
    for use in ("*", "all"):
        resolved = access._resolve_against_server({"models": {"use": use}})
        assert sorted(resolved["models"]) == ["a", "b"]
        assert resolved["models"]["a"]["name"] == "model-a"


def test_refine_only_pulls_the_registration(access):
    resolved = access._resolve_against_server(
        {"models": {"refine": {"a": {"temperature": 0.2}}}}
    )
    assert resolved["models"]["a"]["temperature"] == 0.2
    assert resolved["models"]["a"]["provider"] == "p"


def test_partial_inline_spec_merges_onto_the_offered_entry(access):
    resolved = access._resolve_against_server(
        {"models": {"inline-only": {"name": "model-a", "provider": "p"}}}
    )
    assert resolved["models"]["inline-only"]["provider"] == "p"


def test_unknown_use_key_is_refused_as_not_offered(access):
    with pytest.raises(StoreError, match="is not a model this server offers"):
        access._resolve_against_server({"models": {"use": ["ghost"]}})


def test_string_use_is_refused_instead_of_iterating_characters(access):
    with pytest.raises(StoreError, match=r"models\.use"):
        access._resolve_against_server({"models": {"use": "a"}})


def test_empty_document_resolves_to_no_models(access):
    resolved = access._resolve_against_server({})
    assert resolved["models"] == {}
    assert resolved["providers"] == {"p": {"base_url": "https://example.invalid"}}
