"""Тесты профилей моделей, типов агентов и динамического orchestrate."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from core.config.config import Config
from core.model_profiles import (
    ModelProfiles,
    ProfileError,
    ProfilePermissionError,
)
from tools.orchestrator_tools import _configured_models
from web_chat.profiles_api import register_model_profile_routes


def _write_config(tmp_path: Path) -> Path:
    document = {
        "settings": {"default_agent": "coder"},
        "providers": {
            "p1": {"name": "p1", "base_url": "https://api.openai.com/v1"},
            "p2": {"name": "p2", "base_url": "https://openrouter.ai/api/v1"},
        },
        "models": {
            "m1": {"name": "model-one", "provider": "p1"},
            "m2": {"name": "model-two", "provider": "p2"},
        },
        "tools": {
            "orchestrate": {
                "type": "function",
                "models": ["m2"],
                "tiers": {"fast": ["m2"], "strong": ["m2"]},
                "model_choice": True,
            }
        },
        "agents": {
            "coder": {"name": "Coder", "model": ["m2"], "tools": []},
            "typed": {"name": "Typed", "type": "fast", "tools": []},
        },
    }
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump(document), encoding="utf-8")
    return path


def _service(tmp_path: Path, *, admin: bool = False, config: Config | None = None) -> ModelProfiles:
    providers = (lambda: dict(config.config.providers)) if config else (lambda: {})
    models = (lambda: dict(config.config.models)) if config else (lambda: {})
    return ModelProfiles(
        personal_path=tmp_path / "personal.json",
        admin_path=tmp_path / "admin.json",
        is_admin=admin,
        user_id="u1",
        server_providers=providers,
        server_models=models,
        connected=lambda pid, spec: pid == "p1",
    )


def _admin_setup(service: ModelProfiles) -> dict:
    return service.update(
        {
            "types": {"fast": "Fast", "strong": "Strong", "review": "Review"},
            "profiles": {
                "custom": {"name": "Custom", "providers": [], "types": {}},
                "p1p": {
                    "name": "P1 profile",
                    "providers": ["p1"],
                    "types": {
                        "fast": ["m1"],
                        "strong": ["m1"],
                        "review": ["m1"],
                    },
                },
            },
            "orchestrate": {
                "default": "fast",
                "tiers": {"fast": "fast", "strong": "strong", "review": "review"},
            },
        }
    )


def test_permissions_types_isolation_and_no_secrets(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("GRID_CONFIG_DIR", str(tmp_path / "conf"))
    base = Config(str(_write_config(tmp_path)), str(tmp_path))

    admin = _service(tmp_path / "admin", admin=True, config=base)
    user_a = ModelProfiles(
        personal_path=tmp_path / "a" / "personal.json",
        admin_path=admin.admin_path,
        is_admin=False,
        user_id="a",
        server_providers=lambda: dict(base.config.providers),
        server_models=lambda: dict(base.config.models),
    )
    user_b = ModelProfiles(
        personal_path=tmp_path / "b" / "personal.json",
        admin_path=admin.admin_path,
        is_admin=False,
        user_id="b",
        server_providers=lambda: dict(base.config.providers),
        server_models=lambda: dict(base.config.models),
    )

    with pytest.raises(ProfilePermissionError):
        user_a.update({"types": {"fast": "Fast"}})

    user_a.update(
        {
            "providers": {
                "mine": {
                    "name": "Mine",
                    "base_url": "https://openrouter.ai/api/v1",
                    "api_key": "sk-secret-value",
                    "api_key_env": "OPERATOR_KEY",
                    "type": "secret",
                }
            },
            "models": {"pm": {"name": "pm-name", "provider": "mine"}},
            "personal": {
                "mineprof": {
                    "name": "Mine",
                    "providers": ["mine"],
                    "types": {"fast": ["pm"]},
                }
            },
            "active": "mineprof",
        }
    )
    stored = (tmp_path / "a" / "personal.json").read_text(encoding="utf-8")
    assert "sk-secret-value" not in stored
    assert "OPERATOR_KEY" not in stored
    assert '"api_key":' not in stored
    assert '"api_key_env":' not in stored
    assert user_a.snapshot()["active"] == "mineprof"
    assert user_a.snapshot()["providers"]["mine"]["name"] == "Mine"
    assert user_a.snapshot()["models"]["pm"] == {"name": "pm-name", "provider": "mine"}

    # Личные профили и активность не протекают к другому пользователю.
    assert user_b.snapshot()["personal"] == {}
    assert user_b.snapshot()["active"] == "custom"

    # Админ меняет типы/профили, пользователи видят изменения без рестарта.
    _admin_setup(admin)
    assert "p1p" in user_a.snapshot()["profiles"]
    with pytest.raises(ProfileError):
        admin.update(
            {
                "profiles": {
                    "bad": {"name": "Bad", "providers": ["p1"], "types": {"fast": ["nope"]}}
                }
            }
        )
    with pytest.raises(ProfileError):
        admin.update(
            {
                "profiles": {
                    "bad": {"name": "Bad", "providers": ["p1"], "types": {"missing": ["m1"]}}
                }
            }
        )
    with pytest.raises(ProfileError):
        user_a.update({"providers": {"x": {"base_url": "http://example.com/v1"}}})


def test_agent_build_resolution_and_dynamic_orchestrate_tiers(tmp_path):
    cfg_path = _write_config(tmp_path)
    base_config = Config(str(cfg_path), str(tmp_path))
    service = _service(tmp_path, admin=True, config=base_config)
    config = Config(str(cfg_path), str(tmp_path), model_profiles=service)

    # Без настроенных типов (custom) сохраняются текущие цепочки конфига.
    assert config.get_agent("coder").model_keys() == ["m2"]
    assert config.get_agent("typed").model_keys() == []
    assert config.get_tool("orchestrate").models == ["m2"]

    _admin_setup(service)
    signature_before = config.model_profile_signature()
    service.update({"active": "p1p"})
    assert config.model_profile_signature() != signature_before

    # Реальное разрешение при сборке агента: тип -> цепочка профиля.
    # Прежний агент без type получает назначенный админом тип default.
    assert config.get_agent("typed").model_keys() == ["m1"]
    assert config.get_agent("coder").model_keys() == ["m1"]

    tool = config.get_tool("orchestrate")
    assert tool.models == ["m1"]
    assert tool.tiers == {
        "fast": ["m1"],
        "strong": ["m1"],
        "review": ["m1"],
    }
    factory = SimpleNamespace(config=config)
    # Произвольные tier, включая fast и strong на одной модели.
    assert _configured_models(factory, "review") == ["m1"]
    assert _configured_models(factory, "fast") == _configured_models(factory, "strong") == ["m1"]

    # Смена активного профиля применяется без перезагрузки файла.
    signature_typed = config.model_profile_signature()
    service.update({"active": "custom"})
    assert config.model_profile_signature() != signature_typed
    # Custom без назначений сохраняет исходные цепочки агентов и tiers.
    assert config.get_agent("coder").model_keys() == ["m2"]
    custom_tool = config.get_tool("orchestrate")
    assert custom_tool.models == ["m2"]
    assert custom_tool.tiers == {"fast": ["m2"], "strong": ["m2"], "review": ["m2"]}


def test_legacy_agent_default_type_and_empty_filtered_chain_no_fallback(tmp_path):
    """Пустая после фильтра провайдеров цепочка не откатывается к чужой."""
    cfg_path = _write_config(tmp_path)
    base_config = Config(str(cfg_path), str(tmp_path))
    service = _service(tmp_path, admin=True, config=base_config)
    config = Config(str(cfg_path), str(tmp_path), model_profiles=service)
    _admin_setup(service)
    service.update({"active": "p1p"})

    factory = SimpleNamespace(config=config)
    assert config.get_agent("typed").model_keys() == ["m1"]
    assert config.get_agent("coder").model_keys() == ["m1"]
    assert _configured_models(factory, "fast") == ["m1"]

    # m2 принадлежит p2, а профиль p1p разрешает только p1: все назначенные
    # типы отфильтровываются впустую и не должны брать legacy m2 у p2.
    service.update(
        {
            "profiles": {
                "custom": {"name": "Custom", "providers": [], "types": {}},
                "p1p": {
                    "name": "P1 profile",
                    "providers": ["p1"],
                    "types": {
                        "fast": ["m2"],
                        "strong": ["m2"],
                        "review": ["m2"],
                    },
                },
            }
        }
    )
    assert config.get_agent("typed").model_keys() == []
    assert config.get_agent("coder").model_keys() == []
    tool = config.get_tool("orchestrate")
    assert tool.models == []
    assert tool.tiers == {"fast": [], "strong": [], "review": []}
    assert _configured_models(factory, "fast") == []
    assert _configured_models(factory, "review") == []


def test_profile_file_change_reloads_config_and_resolves_catalog_model(tmp_path, monkeypatch):
    """Новый профиль из каталога подхватывается слежением за файлом профилей."""
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("GRID_CONFIG_DIR", str(tmp_path / "conf"))
    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text(
        yaml.safe_dump(
            {
                "settings": {"default_agent": "typed"},
                "agents": {"typed": {"name": "Typed", "type": "fast", "tools": []}},
            }
        ),
        encoding="utf-8",
    )
    service = _service(tmp_path, admin=True)
    config = Config(str(cfg_path), str(tmp_path), model_profiles=service)
    assert config.get_agent("typed").model_keys() == []

    # Секции models в файле нет: цепочка профиля из каталога обязана
    # разрешиться после перечитывания файла профилей.
    service.update(
        {
            "types": {"fast": "Fast"},
            "profiles": {
                "catalog": {
                    "name": "Catalog",
                    "providers": [],
                    "types": {"fast": ["router"]},
                }
            },
            "active": "catalog",
        }
    )
    assert service.admin_path in config._profile_source_paths()
    assert config.maybe_reload() is True
    assert config.get_model("router").name == "typesafe/jev-1.13"
    assert config.get_agent("typed").model_keys() == ["router"]


def test_agent_type_schema_supports_type_only_agents(tmp_path):
    """Редактор конфигураций видит поле type; агент может быть без model."""
    from pydantic import ValidationError
    from schemas import AgentConfig
    from web_chat.schemas import config_schema

    typed = AgentConfig(name="Typed", type="fast")
    assert typed.model_keys() == []
    assert typed.primary_model == ""
    model_only = AgentConfig(name="Plain", model=["m1", "m2"])
    assert model_only.type is None
    with pytest.raises(ValidationError):
        AgentConfig(name="Empty")

    schema = config_schema()
    properties = schema["$defs"]["AgentConfig"]["properties"]
    assert "type" in properties
    assert "model" in properties
    drawer = (Path(__file__).resolve().parent.parent / "apps/web_chat/js/settings/drawer.js").read_text(
        encoding="utf-8"
    )
    assert '"agents.*.type"' in drawer


def test_personal_model_reaches_config_and_composer_filter(tmp_path):
    cfg_path = _write_config(tmp_path)
    base_config = Config(str(cfg_path), str(tmp_path))
    service = _service(tmp_path, admin=True, config=base_config)
    config = Config(str(cfg_path), str(tmp_path), model_profiles=service)
    _admin_setup(service)
    service.update(
        {
            "providers": {
                "mine": {"name": "Mine", "base_url": "https://openrouter.ai/api/v1"}
            },
            "models": {"pm": {"name": "pm-name", "provider": "mine"}},
            "personal": {
                "mineprof": {
                    "name": "Mine",
                    "providers": ["mine"],
                    "types": {"fast": ["pm"]},
                }
            },
            "active": "mineprof",
        }
    )
    config.reload()
    assert config.get_model("pm").provider == "mine"
    assert config.get_agent("typed").model_keys() == ["pm"]

    # Фильтр композера: подключённый персональный источник виден,
    # отключённый — нет; профиль ограничивает источники.
    from web_chat.space import UserSpace

    dummy = SimpleNamespace()
    dummy.model_profile_service = lambda: service
    dummy.config = config
    dummy._profile_provider_connected = lambda pid, spec: pid == "mine"
    catalog = {
        "pm": {"name": "pm-name", "provider": "mine"},
        "m1": {"name": "model-one", "provider": "p1"},
        "m2": {"name": "model-two", "provider": "p2"},
    }
    filtered = UserSpace._profile_catalog_filter(dummy, catalog)
    assert set(filtered) == {"pm"}
    dummy._profile_provider_connected = lambda pid, spec: False
    assert UserSpace._profile_catalog_filter(dummy, catalog) == {}


def test_http_contract_get_put_permissions(tmp_path):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    service = _service(tmp_path, admin=False)
    calls = []

    class Space:
        admin = False

        def model_profile_service(self):
            return service

        def sync_model_profiles(self):
            calls.append(True)

    space = Space()
    app = FastAPI()
    register_model_profile_routes(app, lambda: space)
    client = TestClient(app)

    got = client.get("/api/model-profiles")
    assert got.status_code == 200
    data = got.json()
    assert set(data) == {
        "admin", "types", "profiles", "personal", "active", "personal_active_supported",
        "models", "providers", "orchestrate",
    }
    assert data["personal_active_supported"] is True
    assert data["admin"] is False
    assert {"opencode_go", "chatgpt", "openrouter", "custom"} <= set(data["profiles"])

    denied = client.put("/api/model-profiles", json={"types": {"x": "X"}})
    assert denied.status_code == 403

    changed = client.put(
        "/api/model-profiles",
        json={
            "personal": {
                "mine": {"name": "Mine", "providers": [], "types": {"fast": ["m1"]}}
            },
            "active": "mine",
        },
    )
    assert changed.status_code == 200
    assert changed.json()["active"] == "mine"
    assert calls

    space.admin = True
    updated = client.put(
        "/api/model-profiles",
        json={
            "types": {"fast": "Fast"},
            "profiles": {
                "custom": {"name": "Custom", "providers": ["p1"], "types": {"fast": ["m1"]}}
            },
            "orchestrate": {"default": "fast", "tiers": {"fast": "fast"}},
        },
    )
    assert updated.status_code == 200
    body = updated.json()
    assert body["admin"] is True
    assert body["types"] == {"fast": "Fast"}
    assert body["orchestrate"] == {"default": "fast", "tiers": {"fast": "fast"}}


def test_admin_active_choice_is_personal_and_isolated(tmp_path):
    """PUT {active} у админа — личный выбор, а не глобальный для всех."""
    admin_tmp = tmp_path / "admin_space"
    user_tmp = tmp_path / "user_space"
    admin = _service(admin_tmp, admin=True)
    user = ModelProfiles(
        personal_path=user_tmp / "personal.json",
        admin_path=admin.admin_path,
        is_admin=False,
        user_id="u2",
    )
    _admin_setup(admin)
    admin_file_before = admin.admin_path.read_text(encoding="utf-8")

    result = admin.update({"active": "p1p"})
    assert result["active"] == "p1p"
    assert result["personal_active_supported"] is True
    # Выбор лёг в личный файл админа, глобальный active не изменился.
    assert json.loads(admin.personal_path.read_text(encoding="utf-8"))["active"] == "p1p"
    assert admin.admin_path.read_text(encoding="utf-8") == admin_file_before
    # Другой аккаунт не видит выбор админа.
    assert user.snapshot()["active"] == "custom"

    # Личный пользовательский выбор тоже не влияет на админа.
    user.update({"personal": {"mine": {"name": "Mine", "providers": [], "types": {}}}, "active": "mine"})
    assert user.snapshot()["active"] == "mine"
    assert admin.snapshot()["active"] == "p1p"

    # Переключение админа на custom сохраняется лично и не меняет других.
    assert admin.update({"active": "custom"})["active"] == "custom"
    assert admin.personal_state()["active"] == "custom"
    assert ModelProfiles(
        personal_path=admin_tmp / "personal.json", admin_path=admin.admin_path,
        is_admin=True, user_id="u1",
    ).snapshot()["active"] == "custom"
    assert user.snapshot()["active"] == "mine"


def test_multiple_chains_save_and_reload(tmp_path):
    """Несколько цепочек по типам/профилям сохраняются и читаются после reload."""
    service = _service(tmp_path, admin=True)
    service.update(
        {
            "types": {"fast": "Fast", "strong": "Strong", "review": "Review"},
            "profiles": {
                "custom": {"name": "Custom", "providers": [], "types": {}},
                "p1p": {
                    "name": "P1",
                    "providers": ["p1"],
                    "types": {
                        "fast": ["m1", "m2"],
                        "strong": ["m2", "m1"],
                        "review": ["m1"],
                    },
                },
                "p2p": {
                    "name": "P2",
                    "providers": ["p2"],
                    "types": {"fast": ["m2"], "strong": ["m2"]},
                },
            },
            "orchestrate": {
                "default": "fast",
                "tiers": {"fast": "fast", "strong": "strong", "review": "review"},
            },
        }
    )
    expected = service.snapshot()
    fresh = _service(tmp_path, admin=True)
    reloaded = fresh.snapshot()
    assert reloaded["profiles"]["p1p"]["types"] == {
        "fast": ["m1", "m2"], "strong": ["m2", "m1"], "review": ["m1"],
    }
    assert reloaded["profiles"]["p2p"]["types"] == {"fast": ["m2"], "strong": ["m2"]}
    assert reloaded["orchestrate"] == expected["orchestrate"]

    # Личные цепочки тоже переживают reload.
    fresh.update(
        {
            "personal": {
                "mine": {
                    "name": "Mine",
                    "providers": ["p1"],
                    "types": {"fast": ["m1", "m2"], "review": ["m2", "m1"]},
                }
            },
            "active": "mine",
        }
    )
    again = ModelProfiles(
        personal_path=tmp_path / "personal.json", admin_path=tmp_path / "admin.json",
        is_admin=True, user_id="u1",
    ).snapshot()
    assert again["active"] == "mine"
    assert again["personal"]["mine"]["types"] == {
        "fast": ["m1", "m2"], "review": ["m2", "m1"],
    }


def test_delete_used_type_and_invalid_payload_preserve_data(tmp_path):
    """Удаление используемого типа и ошибки валидации не стирают сохранённое."""
    base = Config(str(_write_config(tmp_path)), str(tmp_path))
    service = _service(tmp_path, admin=True, config=base)
    _admin_setup(service)
    admin_before = service.admin_path.read_text(encoding="utf-8")
    personal_before = service.personal_path.read_text(encoding="utf-8") if service.personal_path.is_file() else None

    # Тип review используется профилем p1p.
    with pytest.raises(ProfileError, match="review"):
        service.update({"types": {"fast": "Fast", "strong": "Strong"}})
    # Неизвестная модель, тип, провайдер, активный профиль и пустой active.
    bad_payloads = [
        ({"profiles": {"bad": {"name": "Bad", "providers": ["p1"], "types": {"fast": ["nope"]}}}}, "nope"),
        ({"profiles": {"bad": {"name": "Bad", "providers": ["p1"], "types": {"missing": ["m1"]}}}}, "missing"),
        ({"profiles": {"bad": {"name": "Bad", "providers": ["ghost"], "types": {}}}}, "ghost"),
        ({"active": "no-such-profile"}, "no-such-profile"),
        ({"active": ""}, "active"),
    ]
    for payload, needle in bad_payloads:
        with pytest.raises(ProfileError, match=needle):
            service.update(payload)
    assert service.admin_path.read_text(encoding="utf-8") == admin_before
    if personal_before is not None:
        assert service.personal_path.read_text(encoding="utf-8") == personal_before
    # Прежние назначения на месте.
    snap = service.snapshot()
    assert snap["profiles"]["p1p"]["types"]["review"] == ["m1"]
    assert snap["orchestrate"]["default"] == "fast"
