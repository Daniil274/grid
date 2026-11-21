"""Which subscriptions the lazy page offers, read from the configured providers.

The page keeps no vendor list: a provider authorized as a plan login is a
subscription because of how it is authorized, and its name comes from its own
config. A pay-per-use key is not one, whatever it is called.
"""

from types import SimpleNamespace

from web_chat.lazy.accounts import (
    CHATGPT, account_of, agent_choices, subscriptions, subscription_labels,
)


class Access:
    def __init__(self, denied=()):
        self.denied = set(denied)
        self.credentials = SimpleNamespace(
            available=lambda provider: provider.name not in self.denied,
            problem=lambda provider: f"no credential for {provider.name}",
        )

    def check_model(self, config, key):
        if key in config.denied:
            raise ValueError(f"{key} is not in your plan")


class Config:
    def __init__(self, agents, providers, denied=()):
        self.agents = agents
        self.denied = set(denied)
        self.config = SimpleNamespace(providers=providers)

    def get_agent(self, key):
        return SimpleNamespace(model_keys=lambda: list(self.agents[key]))

    def get_model(self, key):
        return SimpleNamespace(provider=key)

    def get_provider(self, key):
        return self.config.providers[key]


class Registry:
    def __init__(self, agents, providers, denied=()):
        self._config = Config(agents, providers, denied)
        self._access = Access(denied)

    def systems(self):
        return [SimpleNamespace(key="eng", name="Engineering")]

    def agents(self, system):
        return {key: SimpleNamespace(routable=True) for key in self._config.agents}

    def agent_label(self, system, agent):
        return agent.title()

    def config(self, system):
        return self._config

    def factory(self, system):
        return SimpleNamespace(models=SimpleNamespace(access=self._access))


def provider(name, auth="api_key", label=None):
    return SimpleNamespace(name=name, auth=auth, label=label)


def space(agents, providers, denied=()):
    return SimpleNamespace(registry=Registry(agents, providers, denied))


AGENTS = {"engineer": ["opus"], "planner": ["plan"], "payg": ["cheap"]}
PROVIDERS = {
    "opus": provider("opus", "claude", "Claude Code subscription"),
    "plan": provider("plan", "chatgpt", "ChatGPT plan"),
    "cheap": provider("cheap"),
}


def test_a_subscription_is_found_by_its_authorization_and_named_by_its_config():
    found = subscriptions(space(AGENTS, PROVIDERS))
    assert [subscription.key for subscription in found] == ["claude-code", "chatgpt"]
    assert [subscription.label for subscription in found] == ["Claude Code subscription", "ChatGPT plan"]
    assert all(subscription.available for subscription in found)
    assert [subscription.agents for subscription in found] == [1, 1]
    # A pay-per-use key is not a subscription, so it is not offered at all.
    assert all(account_of(provider) is None for name, provider in PROVIDERS.items() if name == "cheap")


def test_an_unconfigured_label_falls_back_to_the_protocol_not_a_vendor_list():
    found = subscriptions(space({"planner": ["plan"]}, {"plan": provider("plan", "chatgpt")}))
    assert [(item.key, item.label) for item in found] == [(CHATGPT, "ChatGPT plan")]


def test_every_open_subscription_is_offered_even_with_no_agent_on_it_yet():
    found = subscriptions(space({"engineer": ["opus"]}, PROVIDERS))
    assert [subscription.key for subscription in found] == ["claude-code", "chatgpt"]
    assert [subscription.agents for subscription in found] == [1, 0]
    assert found[1].detail


def test_a_subscription_without_a_credential_keeps_its_place_and_says_why():
    found = subscriptions(space(AGENTS, PROVIDERS, denied={"plan"}))
    by_key = {subscription.key: subscription for subscription in found}
    assert by_key["chatgpt"].available is False
    assert by_key["chatgpt"].problem == "no credential for plan"


def test_a_label_map_names_the_other_pools_the_tasks_spend():
    labels = subscription_labels(space(AGENTS, PROVIDERS))
    assert labels == {"claude-code": "Claude Code subscription", "chatgpt": "ChatGPT plan"}


def test_an_agent_on_a_pay_per_use_key_is_still_refused():
    choices = {choice.agent: choice for choice in agent_choices(space(AGENTS, PROVIDERS))}
    assert choices["payg"].account is None
    assert "pay-per-use" in choices["payg"].problem
