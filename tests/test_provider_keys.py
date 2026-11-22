"""A provider's keys are a list, tried in order, and each reports its own quota.

Covers the key list itself (schemas, credentials), the order requests try keys
in (core.key_health) and the OpenCode Go windows each key reports
(web_chat.opencode_quota, web_chat.usage_snapshot).
"""

import json
from types import SimpleNamespace

import httpx
import pytest

from core import key_health
from core.credentials import EnvCredentials, provider_keys
from schemas.schemas import GridConfig, ProviderConfig
from web_chat.entitlements import Plans
from web_chat.opencode_quota import (
    QuotaUnavailable,
    fetch_usage,
    reading_from_payload,
    refusing_until,
    usage_url,
)
from web_chat.usage_snapshot import UsageSnapshot

NOW = 1_795_000_000.0  # 2026-11-19, before the fixture's resets

USAGE = {
    "usage": {
        "rolling": {"status": "ok", "percent": 0, "resetsAt": "2026-11-21T14:10:20.429Z"},
        "weekly": {"status": "rate-limited", "percent": 100, "resetsAt": "2026-11-23T00:00:00.000Z"},
        "monthly": {"status": "ok", "percent": 57, "resetsAt": "2026-12-06T18:28:49.000Z"},
    }
}


# -- the key list itself ---------------------------------------------------------


def test_a_provider_lists_its_keys_in_the_order_they_are_tried():
    provider = ProviderConfig(
        name="opencode",
        base_url="https://opencode.ai/zen/go/v1",
        api_keys=[
            {"name": "main", "api_key_env": "OPENCODE_API_KEY"},
            {"name": "reserve", "api_key_env": "OPENCODE_RESERVE_API_KEY"},
        ],
    )
    keys = provider_keys(provider, {"OPENCODE_API_KEY": "first", "OPENCODE_RESERVE_API_KEY": "second"})
    assert [(key.label, key.index) for key in keys] == [("main", 0), ("reserve", 1)]
    assert keys[0].secret == "first"


def test_a_key_whose_variable_is_unset_is_left_out_not_treated_as_a_broken_provider():
    provider = ProviderConfig(
        name="opencode",
        base_url="https://opencode.ai/zen/go/v1",
        api_keys=["OPENCODE_API_KEY", "OPENCODE_RESERVE_API_KEY"],
    )
    keys = provider_keys(provider, {"OPENCODE_RESERVE_API_KEY": "second"})
    assert [key.label for key in keys] == ["OPENCODE_RESERVE_API_KEY"]


def test_one_key_still_reads_as_a_list_of_one():
    provider = ProviderConfig(name="kimi", base_url="https://api.kimi.ai/coding/v1", api_key_env="KIMI_CODE_API_KEY")
    keys = provider_keys(provider, {"KIMI_CODE_API_KEY": "sk-kimi"})
    assert [key.label for key in keys] == ["KIMI_CODE_API_KEY"]
    assert EnvCredentials({"KIMI_CODE_API_KEY": "sk-kimi"}).available(provider) is True


def test_a_plan_login_has_no_keys_at_all():
    provider = ProviderConfig(name="chatgpt", base_url="https://api.openai.com/v1", auth="chatgpt")
    assert provider_keys(provider, {"OPENAI_API_KEY": "sk-openai"}) == ()


def test_a_single_key_beside_a_list_is_one_more_key_tried_last():
    """A key pasted into the file to unblock a server is used, not a refused config."""
    provider = ProviderConfig(
        name="opencode",
        base_url="https://opencode.ai/zen/go/v1",
        api_key_env="OPENCODE_API_KEY",
        api_keys=[{"name": "reserve", "api_key_env": "OPENCODE_RESERVE_API_KEY"}],
    )
    assert [key.api_key_env for key in provider.keys()] == [
        "OPENCODE_RESERVE_API_KEY",
        "OPENCODE_API_KEY",
    ]

    # The same variable in both forms is one key, not two attempts with one secret.
    same = ProviderConfig(
        name="opencode",
        base_url="https://opencode.ai/zen/go/v1",
        api_key_env="OPENCODE_API_KEY",
        api_keys=[{"name": "main", "api_key_env": "OPENCODE_API_KEY"}],
    )
    assert len(same.keys()) == 1


def test_one_key_entry_names_exactly_one_source():
    with pytest.raises(ValueError):
        ProviderConfig(
            name="opencode",
            base_url="https://opencode.ai/zen/go/v1",
            api_keys=[{"name": "both", "api_key": "a", "api_key_env": "B"}],
        )


# -- the order keys are tried in -------------------------------------------------


def test_an_exhausted_key_is_tried_last_and_never_dropped():
    key_health.clear("opencode")
    entries = [("model", "main"), ("model", "reserve")]
    key_health.mark("opencode", "reserve", NOW + 60)
    ordered = key_health.healthy_first("opencode", entries, label=lambda entry: entry[1], now=NOW)
    assert [entry[1] for entry in ordered] == ["main", "reserve"]

    key_health.mark("opencode", "main", NOW + 60)
    ordered = key_health.healthy_first("opencode", entries, label=lambda entry: entry[1], now=NOW)
    # Both are resting: the configured order is kept, and both are still reachable.
    assert [entry[1] for entry in ordered] == ["main", "reserve"]
    key_health.clear("opencode")


def test_a_rest_ends_and_the_key_moves_back_to_its_place():
    key_health.clear("kimi")
    key_health.mark("kimi", "main", NOW - 1)
    assert key_health.exhausted_until("kimi", "main", now=NOW) is None
    key_health.clear("kimi")


def test_a_quota_failure_rests_the_key_it_came_from():
    key_health.clear("opencode")
    key_health.note_failure("opencode", "main", "APIStatusError: Error code: 429 - usage limit reached", now=NOW)
    assert key_health.exhausted_until("opencode", "main", now=NOW + 1) is not None
    key_health.clear("opencode")
    key_health.note_failure("opencode", "main", "APIStatusError: 400 invalid request", now=NOW)
    assert key_health.exhausted_until("opencode", "main", now=NOW + 1) is None


# -- the windows an OpenCode Go key reports --------------------------------------


def test_the_three_windows_are_read_as_percentages_with_their_resets():
    reading = reading_from_payload(USAGE, "opencode:main", now=NOW)
    assert set(reading.windows) == {"rolling", "weekly", "monthly"}
    assert reading.windows["weekly"].used == 100.0
    assert reading.windows["monthly"].used == 57.0
    assert reading.windows["monthly"].resets_at == 1796581729.0
    # One window at its limit is the subscription refusing, whatever the others allow.
    assert reading.status == "rejected"
    assert refusing_until(reading) == 1795392000.0


def test_a_subscription_with_quota_left_is_not_refusing():
    reading = reading_from_payload(
        {"usage": {"monthly": {"status": "ok", "percent": 12, "resetsAt": None}}}, "opencode:main", now=NOW
    )
    assert reading.status == "allowed"
    assert refusing_until(reading) is None
    assert reading.windows["monthly"].resets_at is None


def test_an_answer_without_windows_is_refused_in_words():
    with pytest.raises(QuotaUnavailable):
        reading_from_payload({"usage": {}}, "opencode:main", now=NOW)
    with pytest.raises(QuotaUnavailable):
        reading_from_payload({"data": []}, "opencode:main", now=NOW)


def test_the_usage_endpoint_follows_the_base_url_and_needs_only_the_key():
    assert usage_url("https://opencode.ai/zen/go/v1") == "https://opencode.ai/zen/go/v1/usage"
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["auth"] = request.headers["authorization"]
        return httpx.Response(200, json=USAGE)

    reading = reading_from_payload(USAGE, "opencode:main", now=NOW)
    assert reading.account == "opencode:main"
    assert seen == {}  # nothing is sent by parsing alone


@pytest.mark.asyncio
async def test_fetching_a_key_sends_it_as_bearer_and_reports_a_refusal_in_words():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["auth"] = request.headers["authorization"]
        return httpx.Response(200, json=USAGE)

    reading = await fetch_usage(
        "https://opencode.ai/zen/go/v1", "oc_sk_test", account="opencode:main",
        transport=httpx.MockTransport(handler), now=NOW,
    )
    assert seen["url"] == "https://opencode.ai/zen/go/v1/usage"
    assert seen["auth"] == "Bearer oc_sk_test"
    assert reading.windows["weekly"].used == 100.0


@pytest.mark.asyncio
async def test_a_non_go_address_and_a_refused_key_are_explained_without_numbers():
    async def call(status: int):
        return await fetch_usage(
            "https://opencode.ai/zen/v1", "oc_sk_test", account="opencode:main",
            transport=httpx.MockTransport(lambda request: httpx.Response(status, json={})), now=NOW,
        )

    with pytest.raises(QuotaUnavailable, match="not a Go subscription"):
        await call(404)
    with pytest.raises(QuotaUnavailable, match="did not accept this key"):
        await call(401)


# -- what the Usage page shows for each key --------------------------------------


class Vault:
    enabled = False

    def status(self, user_id, kind):
        return "none"

    def listing(self, user_id):
        return []

    def state(self, user_id, kind):
        return None

    async def credential(self, user_id, kind):
        return None


def admin():
    return SimpleNamespace(id="a1", is_admin=True, tier="byok")


def user():
    return SimpleNamespace(id="u1", is_admin=False, tier="byok")


def opencode_config():
    return GridConfig(
        providers={
            "opencode": {
                "name": "OpenCode Go",
                "base_url": "https://opencode.ai/zen/go/v1",
                "api_keys": [
                    {"name": "main", "api_key_env": "OPENCODE_API_KEY"},
                    {"name": "reserve", "api_key_env": "OPENCODE_RESERVE_API_KEY"},
                ],
                "usage": {"mode": "opencode_go"},
            }
        },
        models={"glm-flash": {"name": "glm-5.3-flash", "provider": "opencode"}},
    )


def opencode_snapshot(config):
    return UsageSnapshot(
        lambda: Plans(lambda: config),
        lambda: config,
        vault=Vault(),
        environ={"OPENCODE_API_KEY": "oc_sk_main", "OPENCODE_RESERVE_API_KEY": "oc_sk_reserve"},
        key_transport=httpx.MockTransport(
            lambda request: httpx.Response(
                200,
                json=USAGE
                if request.headers["authorization"] == "Bearer oc_sk_main"
                else {
                    "usage": {
                        "rolling": {"status": "ok", "percent": 5, "resetsAt": None},
                        "weekly": {"status": "ok", "percent": 20, "resetsAt": "2026-11-24T00:00:00Z"},
                        "monthly": {"status": "ok", "percent": 8, "resetsAt": "2026-12-06T00:00:00Z"},
                    }
                },
            )
        ),
        clock=lambda: NOW,
    )


def by_id(state):
    return {source["id"]: source for source in state["sources"]}


@pytest.mark.asyncio
async def test_every_key_of_the_subscription_gets_its_own_card_with_its_own_windows():
    key_health.clear("opencode")
    config = opencode_config()
    snapshot = opencode_snapshot(config)
    state = await snapshot.snapshot_live(admin())
    sources = by_id(state)
    assert "server:opencode:main" in sources and "server:opencode:reserve" in sources
    main = sources["server:opencode:main"]
    assert main["status"] == "live"
    assert main["connected"] is True
    assert [window["name"] for window in main["windows"]] == ["rolling", "weekly", "monthly"]
    assert main["windows"][1]["used"] == 100.0
    assert main["windows"][1]["label"] == "Weekly limit"
    reserve = sources["server:opencode:reserve"]
    assert reserve["windows"][1]["used"] == 20.0
    assert "out of quota" in main["note"]
    assert "out of quota" not in reserve["note"]
    # The refusing key is rested until the window it named resets, the other is not.
    assert key_health.exhausted_until("opencode", "main", now=NOW) == 1795392000.0
    assert key_health.exhausted_until("opencode", "reserve", now=NOW) is None
    key_health.clear("opencode")


@pytest.mark.asyncio
async def test_a_user_only_sees_the_provider_card_not_the_operators_keys():
    config = opencode_config()
    snapshot = opencode_snapshot(config)
    sources = by_id(snapshot.snapshot(user()))
    assert "server:opencode:main" not in sources
    assert "server:opencode" in sources
    key_health.clear("opencode")


def test_no_secret_reaches_the_page():
    config = opencode_config()
    snapshot = opencode_snapshot(config)
    state = snapshot.snapshot(admin())
    assert "oc_sk_main" not in json.dumps(state)
    assert "oc_sk_reserve" not in json.dumps(state)


def test_each_key_of_a_provider_becomes_its_own_candidate_with_the_healthy_one_first(monkeypatch, tmp_path):
    """The client is built once per key, so an exhausted key is not the first one tried."""
    from core.config import Config
    from core.factory.models import ModelProvider
    from core.model_access import ModelAccess

    monkeypatch.setenv("OPENCODE_API_KEY", "oc_sk_main")
    monkeypatch.setenv("OPENCODE_RESERVE_API_KEY", "oc_sk_reserve")
    key_health.clear("opencode")
    document = tmp_path / "config.yaml"
    document.write_text(
        """
providers:
  opencode:
    name: OpenCode Go
    base_url: https://opencode.ai/zen/go/v1
    api_keys:
      - name: main
        api_key_env: OPENCODE_API_KEY
      - name: reserve
        api_key_env: OPENCODE_RESERVE_API_KEY
    usage:
      mode: opencode_go
models:
  glm-flash:
    name: glm-5.3-flash
    provider: opencode
"""
    )
    config = Config(str(document))
    provider = ModelProvider(config, SimpleNamespace(access=ModelAccess()), None)

    assert [label for _model, _config, label in provider.sdk_models("glm-flash")] == ["main", "reserve"]

    # The key that answered "no quota left" moves behind the other, and stays reachable.
    key_health.rest("opencode", "main", seconds=600)
    assert [label for _model, _config, label in provider.sdk_models("glm-flash")] == ["reserve", "main"]
    # sdk_model still answers with one model, as the rest of the code expects.
    model, model_config = provider.sdk_model("glm-flash")
    assert model is not None and model_config.name == "glm-5.3-flash"
    key_health.clear("opencode")


def test_a_server_with_accounts_too_builds_one_candidate_per_key(monkeypatch, tmp_path):
    """The managed chain of the web chat gets the provider's keys as candidates."""
    from core.config import Config
    from core.factory.models import ModelProvider
    from core.model_access import ModelAccess
    from web_chat.entitlements import Plans, UserCredentials

    environ = {"OPENCODE_API_KEY": "oc_sk_main", "OPENCODE_RESERVE_API_KEY": "oc_sk_reserve"}
    key_health.clear("opencode")
    document = tmp_path / "config.yaml"
    document.write_text(
        """
providers:
  opencode:
    name: OpenCode Go
    base_url: https://opencode.ai/zen/go/v1
    api_keys:
      - name: main
        api_key_env: OPENCODE_API_KEY
      - name: reserve
        api_key_env: OPENCODE_RESERVE_API_KEY
models:
  glm-flash:
    name: glm-5.3-flash
    provider: opencode
"""
    )
    config = Config(str(document))
    plans = Plans(lambda: config.config)
    credentials = UserCredentials(
        "u1", lambda: plans.resolve(admin=True), plans, environ=environ
    )
    provider = ModelProvider(config, SimpleNamespace(access=ModelAccess(credentials)), None)

    built = provider.sdk_models("glm-flash")
    assert [label for _model, _config, label in built] == ["main", "reserve"]
    # The key that ran out moves behind its reserve on this server too.
    key_health.rest("opencode", "main", seconds=600)
    assert [label for _model, _config, label in provider.sdk_models("glm-flash")] == ["reserve", "main"]
    key_health.clear("opencode")


@pytest.mark.asyncio
async def test_a_managed_request_is_signed_with_the_key_its_label_names():
    """One candidate per key is only half of it: each signs with its own key."""
    import httpx

    from core.credentials import ManagedAuth
    from schemas.schemas import ProviderConfig
    from web_chat.entitlements import Plans, UserCredentials

    environ = {"OPENCODE_API_KEY": "oc_sk_main", "OPENCODE_RESERVE_API_KEY": "oc_sk_reserve"}
    provider = ProviderConfig(
        name="OpenCode Go",
        base_url="https://opencode.ai/zen/go/v1",
        api_keys=[
            {"name": "main", "api_key_env": "OPENCODE_API_KEY"},
            {"name": "reserve", "api_key_env": "OPENCODE_RESERVE_API_KEY"},
        ],
    )
    plans = Plans(lambda: GridConfig())
    credentials = UserCredentials(
        "u1", lambda: plans.resolve(admin=True), plans, environ=environ
    )

    async def signed_with(label):
        request = httpx.Request("POST", "https://opencode.ai/zen/go/v1/chat/completions")
        async for request in ManagedAuth(credentials, provider, label).async_auth_flow(request):
            return request.headers["authorization"]

    assert await signed_with("main") == "Bearer oc_sk_main"
    assert await signed_with("reserve") == "Bearer oc_sk_reserve"
    # No label: the source's own choice, which stays the first key.
    assert await signed_with(None) == "Bearer oc_sk_main"


@pytest.mark.asyncio
async def test_a_users_own_key_wins_over_the_label_the_pool_named():
    """A plan with its own credential has one unnamed key; labels never reach it."""
    from schemas.schemas import ProviderConfig
    from web_chat.entitlements import Plans, UserCredentials

    provider = ProviderConfig(
        name="OpenCode Go",
        base_url="https://opencode.ai/zen/go/v1",
        api_keys=[{"name": "main", "api_key_env": "OPENCODE_API_KEY"}],
    )
    document = {
        "tiers": {"byok": {"own_credentials": ["opencode-go"]}},
        "default_tier": "byok",
    }
    config = GridConfig(**document)
    plans = Plans(lambda: config)

    class Stored:
        def has(self, user_id, kind):
            return kind == "opencode-go"

        async def credential(self, user_id, kind):
            from core.credentials import Credential

            return Credential("user-key", "own", charged=False)

    credentials = UserCredentials(
        "u1",
        lambda: plans.resolve(admin=False, tier="byok"),
        plans,
        own=Stored(),
        environ={"OPENCODE_API_KEY": "oc_sk_main"},
    )
    assert credentials.key_labels(provider) == [""]
    assert (await credentials.credential_for(provider, "main")).secret == "user-key"


def test_the_rest_of_a_key_changes_the_signature_a_cache_is_built_on():
    key_health.clear("opencode")
    assert key_health.signature(now=NOW) == ""
    key_health.mark("opencode", "main", NOW + 60)
    assert key_health.signature(now=NOW) == "opencode:main"
    # The rest is over: the key takes its configured place back.
    assert key_health.signature(now=NOW + 61) == ""
    key_health.clear("opencode")


@pytest.mark.asyncio
async def test_a_one_off_client_signs_with_the_first_healthy_key(monkeypatch, tmp_path):
    """Memory and compaction clients name no key: they still avoid a spent one."""
    from core import model_access
    from core.config import Config
    from core.model_access import MANAGED_KEY, ModelAccess
    from web_chat.entitlements import Plans, UserCredentials

    monkeypatch.setenv("OPENCODE_API_KEY", "oc_sk_main")
    monkeypatch.setenv("OPENCODE_RESERVE_API_KEY", "oc_sk_reserve")
    key_health.clear("opencode")
    document = tmp_path / "config.yaml"
    document.write_text(
        """
providers:
  opencode:
    name: OpenCode Go
    base_url: https://opencode.ai/zen/go/v1
    api_keys:
      - name: main
        api_key_env: OPENCODE_API_KEY
      - name: reserve
        api_key_env: OPENCODE_RESERVE_API_KEY
"""
    )
    config = Config(str(document))
    plans = Plans(lambda: config.config)
    credentials = UserCredentials("u1", lambda: plans.resolve(admin=True), plans)
    access = ModelAccess(credentials)

    seen = []

    def handler(request):
        seen.append(request.headers["authorization"])
        return httpx.Response(200, json={"choices": [], "usage": {}})

    monkeypatch.setattr(model_access.httpx, "AsyncHTTPTransport", lambda **kwargs: httpx.MockTransport(handler))

    async def ask():
        client = access.client(
            config, api_key=MANAGED_KEY, base_url="https://opencode.ai/zen/go/v1",
            provider_key="opencode", key_label=None,
        )
        await client.chat.completions.create(model="glm-5.3-flash", messages=[{"role": "user", "content": "hi"}])

    await ask()
    assert seen == ["Bearer oc_sk_main"]
    # The main key ran out: the next one-off client signs with the reserve.
    key_health.rest("opencode", "main", seconds=600)
    await ask()
    assert seen == ["Bearer oc_sk_main", "Bearer oc_sk_reserve"]
    key_health.clear("opencode")
