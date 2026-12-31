"""Личный провайдер и его отдельный ключ в Vault: runtime, HTTP и изоляция."""

from __future__ import annotations

from pathlib import Path
import httpx
import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

from core.credentials import CredentialError, allowed_custom_providers
from core.model_profiles import ModelProfiles, ProfileError
from schemas.schemas import GridConfig, ProviderConfig
from web_chat import credentials_api
from web_chat.accounts.store import CredentialRow
from web_chat.entitlements import Plans, UserCredentials
from web_chat.identity import User
from web_chat.vault import Cipher, Vault


def _config() -> GridConfig:
    return GridConfig(
        providers={
            "gateway": {
                "name": "gateway",
                "label": "Gateway",
                "base_url": "https://gateway.example/v1",
                "kind": "custom",
            },
            "locked": {
                "name": "locked",
                "base_url": "https://locked.example/v1",
                "operator_only": True,
            },
            "openrouter": {
                "name": "openrouter",
                "base_url": "https://openrouter.ai/api/v1",
            },
        },
        tiers={
            "byok": {"own_credentials": ["gateway"]},
            "preset": {"own_credentials": ["openrouter"]},
        },
        default_tier="byok",
    )


def _profiles(tmp_path: Path, config: GridConfig, user_id: str) -> ModelProfiles:
    return ModelProfiles(
        personal_path=tmp_path / user_id / "personal.json",
        admin_path=tmp_path / "admin.json",
        is_admin=False,
        user_id=user_id,
        server_providers=lambda: dict(config.providers),
        server_models=lambda: {},
    )


def _vault(tmp_path: Path) -> Vault:
    return Vault(_MemoryStore(), Cipher([Cipher.new_key()]))


class _MemoryStore:
    """Минимальное хранилище credential-строк (как AccountStore, без аккаунтов)."""

    def __init__(self) -> None:
        self.rows = {}

    def put_credential(self, user_id, kind, ciphertext, hint, now):
        self.rows[(user_id, kind)] = CredentialRow(user_id, kind, ciphertext, hint, "ok", now, now)

    def credential(self, user_id, kind):
        return self.rows.get((user_id, kind))

    def credentials_of(self, user_id):
        return [row for (uid, _), row in self.rows.items() if uid == user_id]

    def set_credential_status(self, user_id, kind, status):
        row = self.rows.get((user_id, kind))
        if row is not None:
            row.status = status

    def delete_credential(self, user_id, kind):
        return self.rows.pop((user_id, kind), None) is not None


def test_personal_provider_uses_admin_endpoint_and_stores_no_secret(tmp_path):
    config = _config()
    alice = _profiles(tmp_path, config, "alice")
    bob = _profiles(tmp_path, config, "bob")

    alice.update(
        {
            "providers": {
                "mine": {
                    "name": "Mine",
                    "endpoint": "gateway",
                    "kind": "custom",
                    "api_key": "sk-should-not-stay",
                    "default_headers": {"Authorization": "Bearer sk-should-not-stay"},
                }
            },
            "models": {"pm": {"name": "meta/llama-3", "provider": "mine"}},
            "personal": {
                "custom": {
                    "name": "Custom",
                    "providers": ["mine"],
                    "types": {"fast": ["pm"]},
                }
            },
            "active": "custom",
        }
    )
    stored = (tmp_path / "alice" / "personal.json").read_text(encoding="utf-8")
    assert "sk-should-not-stay" not in stored
    assert "default_headers" not in stored
    assert '"api_key":' not in stored

    snap = alice.snapshot()
    provider = snap["providers"]["mine"]
    assert provider["personal"] is True
    assert provider["personal_key_allowed"] is True
    assert provider["credential_kind"] == "gateway"
    assert provider["base_url"] == "https://gateway.example/v1"
    assert "pm" in provider["personal_models"]
    assert snap["models"]["pm"] == {"name": "meta/llama-3", "provider": "mine"}

    # Произвольный endpoint и чужой провайдер оператора не подключаются.
    with pytest.raises(ProfileError):
        bob.update({"providers": {"evil": {"base_url": "https://evil.example/v1"}}})
    with pytest.raises(ProfileError):
        bob.update({"providers": {"other": {"endpoint": "locked"}}})
    with pytest.raises(ProfileError):
        bob.update({"providers": {"openrouter": {"base_url": "https://openrouter.ai/api/v1"}}})
    assert bob.snapshot()["providers"].get("mine") is None


def test_custom_endpoint_key_isolated_per_user_and_never_used_for_operator_only(tmp_path):
    config = _config()
    plan = Plans(lambda: config)
    vault = _vault(tmp_path)
    vault.put_api_key("alice", "gateway", "sk-alice-key-12345", allowed_kinds=("gateway",))
    vault.put_api_key("bob", "gateway", "sk-bob-key-67890", allowed_kinds=("gateway",))
    vault.put_api_key("alice", "locked", "sk-locked-key-00000", allowed_kinds=("locked",))

    alice = UserCredentials(
        "alice", lambda: plan.resolve(admin=False, tier="byok"), plan, vault
    )
    bob = UserCredentials("bob", lambda: plan.resolve(admin=False, tier="byok"), plan, vault)
    restricted = UserCredentials(
        "alice", lambda: plan.resolve(admin=False, tier="preset"), plan, vault
    )
    gateway = ProviderConfig(name="gateway", base_url="https://gateway.example/v1", kind="custom")
    personal = ProviderConfig(name="Mine", base_url="https://gateway.example/v1", kind="custom")
    locked = config.providers["locked"]

    assert alice.available(personal)
    import asyncio

    assert asyncio.run(alice.credential(personal)).secret == "sk-alice-key-12345"
    assert asyncio.run(bob.credential(gateway)).secret == "sk-bob-key-67890"
    assert "gateway" in alice.signature()

    # Чужой ключ не виден, а план без custom-разрешения его не использует.
    vault.delete("bob", "gateway")
    assert not bob.available(gateway)
    with pytest.raises(CredentialError):
        asyncio.run(bob.credential(gateway))
    assert not restricted.available(gateway)
    with pytest.raises(CredentialError):
        asyncio.run(restricted.credential(gateway))

    # operator_only провайдер не получает личный ключ даже при наличии записи.
    assert not alice.available(locked)
    assert allowed_custom_providers(config.providers) == {"gateway": config.providers["gateway"]}


@pytest.mark.asyncio
async def test_custom_key_verification_uses_admin_endpoint_without_redirects():
    seen = []

    def handler(request):
        seen.append(request)
        return httpx.Response(200 if request.headers["authorization"] == "Bearer good" else 401)

    await credentials_api.verify_key(
        "gateway",
        "good",
        httpx.MockTransport(handler),
        base_url="https://gateway.example/v1",
        label="Gateway",
    )
    assert [str(request.url) for request in seen] == ["https://gateway.example/v1/models"]
    assert seen[0].method == "GET"

    with pytest.raises(credentials_api.KeyRejected):
        await credentials_api.verify_key(
            "gateway", "bad", httpx.MockTransport(handler), base_url="https://gateway.example/v1"
        )

    redirecting = httpx.MockTransport(
        lambda request: httpx.Response(302, headers={"location": "https://evil.example/v1/models"})
    )
    with pytest.raises(ConnectionError):
        await credentials_api.verify_key(
            "gateway", "good", redirecting, base_url="https://gateway.example/v1"
        )
    with pytest.raises(credentials_api.KeyRejected):
        await credentials_api.verify_key("gateway", "good", httpx.MockTransport(handler))


def test_http_credentials_route_stores_custom_key_per_user_with_plan_limits(tmp_path, monkeypatch):
    config = _config()
    plan = Plans(lambda: config)
    vault = _vault(tmp_path)
    calls = []

    async def fake_verify(kind, secret, transport=None, *, base_url=None, label=None):
        calls.append((kind, secret, base_url, label))

    monkeypatch.setattr(credentials_api, "verify_key", fake_verify)

    async def current_user(request: Request) -> User:
        uid = request.headers.get("x-user", "alice")
        tier = "preset" if uid == "carol" else "byok"
        return User(id=uid, username=uid, role="user", tier=tier)

    app = FastAPI()
    credentials_api.register_credential_routes(
        app,
        current_user,
        plans=plan,
        vault=vault,
        spent_micro=lambda user_id, since: 0,
    )
    client = TestClient(app)

    saved = client.put(
        "/api/credentials/gateway",
        json={"secret": "  sk-alice-route-key  "},
        headers={"x-user": "alice"},
    )
    assert saved.status_code == 200
    assert calls[-1] == ("gateway", "sk-alice-route-key", "https://gateway.example/v1", "Gateway")
    assert vault.has("alice", "gateway")

    bob = client.put(
        "/api/credentials/gateway",
        json={"secret": "sk-bob-route-key"},
        headers={"x-user": "bob"},
    )
    assert bob.status_code == 200
    assert vault.has("alice", "gateway") and vault.has("bob", "gateway")

    # Ключ операторского провайдера и неизвестный id запрещены; план без custom — тоже.
    assert client.put(
        "/api/credentials/locked", json={"secret": "sk-nope-key"}, headers={"x-user": "alice"}
    ).status_code == 403
    assert client.put(
        "/api/credentials/unknown", json={"secret": "sk-nope-key"}, headers={"x-user": "alice"}
    ).status_code == 403
    assert client.put(
        "/api/credentials/gateway", json={"secret": "sk-carol-key"}, headers={"x-user": "carol"}
    ).status_code == 403

    plan_a = client.get("/api/plan", headers={"x-user": "alice"})
    assert plan_a.status_code == 200
    by_kind = {entry["kind"]: entry for entry in plan_a.json()["credentials"]}
    assert by_kind["gateway"]["connected"] is True
    assert by_kind["gateway"]["hint"] == "…-key"
    assert "sk-alice-route-key" not in plan_a.text
    assert "gateway" not in {
        entry["kind"] for entry in client.get("/api/plan", headers={"x-user": "carol"}).json()["credentials"]
    }

    removed = client.delete("/api/credentials/gateway", headers={"x-user": "alice"})
    assert removed.status_code == 200
    assert not vault.has("alice", "gateway")
    assert vault.has("bob", "gateway")
