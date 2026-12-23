"""Runtime-применение tiers-override в момент вызова orchestrate.

Хранение ``tool_settings[system][orchestrate].tiers`` покрыто
tests/test_tool_settings_preferences.py; здесь — только применение:
``core.fallback_model.TieredModelOverride.for_tier`` и сборка снимка хода
в ``web_chat.session.AgentTurn._orchestrate_override`` (резолв по каталогу
области, reasoning, строгие отказы по записям). Вызовы orchestrate с этими
объектами — в tests/test_orchestrator_tools.py.
"""

from types import SimpleNamespace

import pytest

from core.fallback_model import ModelOverride, TieredModelOverride
from web_chat import model_preference as mp


CATALOG = {
    "glm-high": {"name": "glm", "provider": "p", "reasoning": {"effort": "high"}},
    "glm-low": {"name": "glm", "provider": "p", "reasoning": {"effort": "low"}},
    "plain": {"name": "plain", "provider": "p"},
    "sub-x": {"name": "sx", "provider": "p", "reasoning": {"effort": "medium"}},
}


class _Space:
    """Каталог области orchestrate одной системы."""

    def orchestrate_model_catalog(self, system_key, context_id=None):
        return dict(CATALOG)


def _turn_with(prefs):
    from web_chat.session import AgentTurn

    turn = object.__new__(AgentTurn)
    turn._preferences = prefs
    turn._session = SimpleNamespace(space=_Space(), context_id="ctx")
    resolution = SimpleNamespace(system="base")
    return turn, resolution


def _prefs(flat=None, tiers=None):
    """Preferences из снимка хранения: flat — systems-запись, tiers — tool_settings."""
    data = {}
    if flat:
        entry = {"mode": "manual", "model_key": flat["model_key"]}
        if flat.get("effort"):
            entry["effort"] = flat["effort"]
        data["orchestrate"] = {"systems": {"base": entry}}
    if tiers is not None:
        data["tool_settings"] = {"base": {"orchestrate": {"tiers": tiers}}}
    return mp.ModelPreferences.from_dict(data)


def _override(prefs):
    turn, resolution = _turn_with(prefs)
    return turn._orchestrate_override(resolution)


# --- core: выбор записи по tier ----------------------------------------------


def test_for_tier_picks_entry_default_key_flat_and_auto():
    tiered = TieredModelOverride(
        flat=ModelOverride("flat-key"),
        tiers={
            "": ModelOverride("default-key"),
            "fast": ModelOverride("fast-key", "low"),
            "strong": None,  # явный {} — Auto именно этого tier
        },
    )
    assert tiered.for_tier(None).key == "default-key"
    assert tiered.for_tier("fast") == ModelOverride("fast-key", "low")
    assert tiered.for_tier("strong") is None
    # Произвольное имя вне карты наследует flat.
    assert tiered.for_tier("warp-9").key == "flat-key"


def test_for_tier_empty_map_is_auto_for_every_tier():
    # tiers={} целиком: flat не наследуется ни для одного tier.
    tiered = TieredModelOverride(flat=ModelOverride("flat-key"), tiers={}, inherit_flat=False)
    assert tiered.for_tier(None) is None
    assert tiered.for_tier("fast") is None


def test_for_tier_absent_without_flat_is_auto():
    tiered = TieredModelOverride(flat=None, tiers={"fast": ModelOverride("k")})
    assert tiered.for_tier("other") is None
    assert tiered.for_tier(None) is None


# --- session: сборка снимка из tool_settings --------------------------------


def test_default_key_independent_of_named_tiers_and_reasoning_variant():
    ov = _override(_prefs(tiers={
        "": {"model_key": "plain", "effort": "low"},
        "fast": {"model_key": "glm-high", "effort": "low"},
    }))
    assert isinstance(ov, TieredModelOverride)
    assert ov.for_tier(None) == ModelOverride("plain", "low")
    # effort записи совпал с вариантным ключом того же шлюза — ключ переключён.
    assert ov.for_tier("fast") == ModelOverride("glm-low", "low")
    # flat нет — прочие tier остаются Auto.
    assert ov.for_tier("strong") is None


def test_reasoning_falls_back_to_the_catalog_effort_of_the_key():
    ov = _override(_prefs(tiers={"fast": {"model_key": "sub-x"}}))
    assert ov.for_tier("fast") == ModelOverride("sub-x", "medium")


def test_explicit_auto_entry_cancels_flat_only_for_that_tier():
    ov = _override(_prefs(flat={"model_key": "plain"}, tiers={"fast": {}}))
    assert isinstance(ov, TieredModelOverride)
    assert ov.for_tier("fast") is None
    assert ov.for_tier(None).key == "plain"
    assert ov.for_tier("strong").key == "plain"


def test_whole_empty_tiers_map_cancels_flat_for_all_tiers():
    ov = _override(_prefs(flat={"model_key": "plain"}, tiers={}))
    assert isinstance(ov, TieredModelOverride)
    assert ov.for_tier(None) is None
    assert ov.for_tier("fast") is None


def test_absent_tier_inherits_flat_and_no_tiers_keeps_legacy_shape():
    ov = _override(_prefs(
        flat={"model_key": "glm-high"},
        tiers={"fast": {"model_key": "plain"}},
    ))
    assert ov.for_tier("fast").key == "plain"
    # flat разрешён по каталогу: усилие без выбора — каталожное (high).
    assert ov.for_tier("strong") == ModelOverride("glm-high", "high")

    legacy = _override(_prefs(flat={"model_key": "plain"}))
    assert type(legacy) is ModelOverride
    assert legacy.key == "plain"


def test_tier_entry_outside_the_catalog_refuses_only_that_tier():
    ov = _override(_prefs(tiers={
        "": {"model_key": "plain"},
        "fast": {"model_key": "alien"},
    }))
    refused = ov.for_tier("fast")
    assert refused.key == "alien"
    assert refused.refused_reason
    assert ov.for_tier(None).key == "plain"
    assert ov.for_tier(None).refused_reason == ""


def test_malformed_tier_entry_refuses_at_runtime():
    # Запись мимо валидации хранения (прямая конструкция): runtime строг.
    prefs = mp.ModelPreferences(orchestrate_tiers={
        "base": {"fast": {"model_key": "plain", "effort": "bogus"}}
    })
    ov = _override(prefs)
    assert ov.for_tier("fast").refused_reason
    assert ov.for_tier(None) is None
