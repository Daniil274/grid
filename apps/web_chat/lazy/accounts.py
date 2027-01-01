"""Which subscription an agent runs on, and the windows of one that reports nothing.

An agent's models are tried in order and the first one the user may use runs
(core.agent_factory). That model's provider says whose quota a lazy step
spends. A provider is a subscription by *how it is authorized*, never by its
vendor: the schema names the authorizations (``auth``), and each one has a
protocol - where its windows come from, and the ledger account it spends. So a
provider added to a config with ``auth: chatgpt`` is offered like any other,
without a list of vendors to edit here or in the page.

An agent that would run on a pay-per-use API key is not offered: lazy agents
exist to work within a subscription, never to bill one.

A subscription that reports its windows with every answer is planned on exact
readings (core.quota_telemetry). One that reports nothing is counted from the
tokens the user's calls through it reported (web_chat.usage), against the
capacity the user declared - an estimate, and labeled as one.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, List, Optional

from core.credentials import preset_for
from core.lazy.model import Settings
from core.lazy.windows import DAY, FIVE_HOUR, HOUR, SEVEN_DAY, WINDOWS, WindowSet, WindowSpec
from core.quota_telemetry import CLAUDE_CODE, QuotaReading, WindowReading

#: The ChatGPT plan's ledger account; the one lazy agents plan without reported windows.
CHATGPT = "chatgpt"


@dataclass(frozen=True)
class Protocol:
    """One authorization, and what it means for a lazy agent's pool.

    ``account`` is the ledger's name for the allowance behind this
    authorization - the name stored on a task grows no further behind a vendor.
    ``windows`` is what the subscription meters: its own set, of any length, is
    what the planner works on. Nothing here fixes a pair for the whole product.
    """

    account: str
    label: str
    reports_windows: bool
    detail: str
    windows: WindowSet


#: The authorizations lazy agents can spend. Keys are the schema's ``auth``
#: values; nothing here names a vendor's provider key, so a provider of any
#: name configured with one of these is offered as it is.
PROTOCOLS: Dict[str, Protocol] = {
    "claude": Protocol(
        CLAUDE_CODE,
        "Claude Code subscription",
        True,
        "Reports its windows with every answer: exact.",
        WindowSet.of(FIVE_HOUR, SEVEN_DAY),
    ),
    "chatgpt": Protocol(
        CHATGPT,
        "ChatGPT plan",
        False,
        "Reports nothing: estimated from your token use.",
        WindowSet.of(FIVE_HOUR, SEVEN_DAY),
    ),
}
BY_ACCOUNT: Dict[str, Protocol] = {protocol.account: protocol for protocol in PROTOCOLS.values()}
#: The windows a provider *preset* reports, for a config that does not repeat
#: what its endpoint already says it meters. Not a vendor list of what may be
#: spent - a provider is still a subscription by its credential, and any
#: provider may declare its own windows instead of using these.
PRESET_WINDOWS: Dict[str, tuple] = {
    "opencode-go": (
        "OpenCode Go",
        WindowSet.of(
            WindowSpec("rolling", "5-hour window", 5 * HOUR, anchored=True),
            WindowSpec("weekly", "Weekly limit", 7 * DAY, anchored=False),
            WindowSpec("monthly", "Monthly limit", 30 * DAY, anchored=False),
        ),
    ),
}
#: Every account whose windows this process has seen, plan logins included.
_WINDOW_SETS: Dict[str, WindowSet] = {account: protocol.windows for account, protocol in BY_ACCOUNT.items()}


def remember_windows(account: str, windows: WindowSet) -> None:
    """Keep *account*'s window set, so a pool planned later knows its periods."""
    if windows:
        _WINDOW_SETS[account] = windows


def windows_for(account: str) -> WindowSet:
    """The windows of *account*; the plan logins' two when nothing else is known."""
    return _WINDOW_SETS.get(account, WINDOWS)


def declared_protocol(provider: Any) -> Optional[Protocol]:
    """The protocol a provider declares in its own config (``subscription``), if it does.

    This is the open door: a provider is a subscription because its config says
    which windows it meters, with no name of a vendor anywhere in the code.
    """
    declared = getattr(provider, "subscription", None)
    if declared is None:
        return None
    name = str(getattr(provider, "name", "") or "").strip() or "subscription"
    specs = []
    for key, window in (getattr(declared, "windows", None) or {}).items():
        hours = float(getattr(window, "hours", 0.0) or 0.0)
        if hours <= 0:
            continue
        specs.append(WindowSpec(
            name=str(key),
            label=str(getattr(window, "label", "") or str(key).replace("_", " ").title()),
            length=hours * 3600.0,
            anchored=bool(getattr(window, "anchored", False)),
        ))
    windows = WindowSet.of(*specs) if specs else WindowSet({})
    label = str(getattr(declared, "label", "") or "").strip() or str(getattr(provider, "label", "") or "").strip() or name
    return Protocol(
        account=f"subscription:{name}",
        label=label,
        reports_windows=bool(specs),
        detail=(
            f"Reports its own windows ({len(specs)}): exact."
            if specs else "No windows declared: estimated from your token use."
        ),
        windows=windows,
    )


def protocol_of(provider: Any) -> Optional[Protocol]:
    """The protocol *provider* is a subscription with; None when it is not one."""
    declared = declared_protocol(provider)
    if declared is not None:
        remember_windows(declared.account, declared.windows)
        return declared
    protocol = PROTOCOLS.get(getattr(provider, "auth", "api_key"))
    if protocol is not None:
        remember_windows(protocol.account, protocol.windows)
        return protocol
    # Some endpoints report their own windows whatever the config says (OpenCode
    # Go): a provider there is a subscription by what it meters, and its plan is
    # the account of its config name, so its readings land on the same pool.
    known = PRESET_WINDOWS.get(preset_for(getattr(provider, "base_url", "") or ""))
    if known is None:
        return None
    label, windows = known
    name = str(getattr(provider, "name", "") or "").strip() or "subscription"
    protocol = Protocol(
        account=f"subscription:{name}",
        label=str(getattr(provider, "label", "") or "").strip() or label,
        reports_windows=bool(windows),
        detail=f"Reports its own windows ({len(windows)}): exact.",
        windows=windows,
    )
    remember_windows(protocol.account, protocol.windows)
    return protocol


def account_of(provider: Any) -> Optional[str]:
    """The ledger account a request to *provider* spends; None for a pay-per-use key."""
    protocol = protocol_of(provider)
    return protocol.account if protocol is not None else None


def pool_key(account: str, user_id: str) -> str:
    """The ledger's name for an account: the host login is one, a plan is each user's."""
    return account if account == CLAUDE_CODE else f"{account}:{user_id}"


def reports_windows(account: str) -> bool:
    protocol = BY_ACCOUNT.get(account)
    if protocol is not None:
        return protocol.reports_windows
    # A declared subscription reports the windows it declares; one that declares
    # none is counted from tokens, like any other silent plan.
    return bool(windows_for(account))


@dataclass(frozen=True)
class Subscription:
    """One subscription the create form can spend, as the page shows it."""

    key: str
    label: str
    detail: str
    reports_windows: bool
    #: False when this user has no credential for it now; *problem* says why.
    available: bool = True
    problem: Optional[str] = None
    #: How many of the user's agents run on it.
    agents: int = 0
    #: Its windows' names and labels, as the page shows them in the order they come.
    windows: tuple = ()

    def to_dict(self) -> dict:
        return {
            "key": self.key, "label": self.label, "detail": self.detail,
            "reports_windows": self.reports_windows,
            "available": self.available, "problem": self.problem, "agents": self.agents,
            "windows": [{"name": name, "label": label} for name, label in self.windows],
        }


@dataclass(frozen=True)
class AgentChoice:
    system: str
    agent: str
    label: str
    system_label: str
    account: Optional[str]
    model: Optional[str]
    #: The subscription's own label, when it is known.
    account_label: Optional[str] = None
    #: Why it cannot run lazy work, in words for the user; None when it can.
    problem: Optional[str] = None
    #: Every subscription the agent's own models may spend, in its model order:
    #: ``account`` is the one it prefers, and the rest are the pools that take
    #: the work when the first one is out of quota (one agent, several
    #: subscriptions - several instances of one provider included).
    accounts: tuple = ()

    def to_dict(self) -> dict:
        return {
            "system": self.system, "agent": self.agent, "label": self.label, "system_label": self.system_label,
            "account": self.account, "account_label": self.account_label,
            "model": self.model, "problem": self.problem,
            "accounts": list(self.accounts),
        }


def provider_label(provider: Any, protocol: Protocol) -> str:
    """A subscription's name for people: the provider's own label, else the protocol's.

    The provider's ``name`` is its id in a config, not a name to read - a page
    that printed it would be showing a vendor list again.
    """
    value = getattr(provider, "label", None)
    return value.strip() if isinstance(value, str) and value.strip() else protocol.label


def configured_providers(space: Any) -> List[tuple]:
    """(system, provider key, provider) for every provider of every system this user sees."""
    found: List[tuple] = []
    seen = set()
    try:
        systems = space.registry.systems()
    except Exception:  # noqa: BLE001 - a broken registry offers no subscriptions
        return found
    for info in systems:
        try:
            config = space.registry.config(info.key)
        except Exception:  # noqa: BLE001 - one broken system does not hide the others
            continue
        providers = getattr(getattr(config, "config", None), "providers", None)
        if not isinstance(providers, dict):
            providers = getattr(config, "providers", None)
        if not isinstance(providers, dict):
            continue
        for name, provider in providers.items():
            key = (info.key, name)
            if key in seen:
                continue
            seen.add(key)
            found.append((info, name, provider))
    return found


def agent_choice(space: Any, system: str, agent: str, labels: Optional[Dict[str, str]] = None) -> AgentChoice:
    """The subscription *agent* of *system* would spend for this user, and its model.

    Every model of the agent is read, not just the first usable one: an agent
    whose ``model:`` chain names models on several subscriptions (or on
    several instances of one provider, each with its own keys) can run on any
    of them, and the caller may pick the one that still has room. The first
    one stays the agent's own preference, and is ``account``.
    """
    registry = space.registry
    label = registry.agent_label(system, agent)
    system_label = next((info.name for info in registry.systems() if info.key == system), system)
    try:
        config = registry.config(system)
        agent_config = config.get_agent(agent)
        access = registry.factory(system).models.access
    except Exception as exc:  # noqa: BLE001 - a broken system is reported, not raised
        return AgentChoice(system, agent, label, system_label, None, None, None, f"Cannot be used: {exc}")
    problems: List[str] = []
    found: List[tuple] = []  # (account, model key, account label), in the agent's own order
    for key in agent_config.model_keys():
        try:
            access.check_model(config, key)
            provider = config.get_provider(config.get_model(key).provider)
        except Exception as exc:  # noqa: BLE001 - not in the plan, or misconfigured
            problems.append(str(exc))
            continue
        if not access.credentials.available(provider):
            problem = getattr(access.credentials, "problem", None)
            problems.append(problem(provider) if callable(problem) else f"No credential for {key}")
            continue
        protocol = protocol_of(provider)
        if protocol is None:
            problems.append("Runs on a pay-per-use API, not a subscription: lazy work is not offered on it.")
            continue
        account_label = (labels or {}).get(protocol.account) or provider_label(provider, protocol)
        found.append((protocol.account, key, account_label))
    if not found:
        return AgentChoice(
            system, agent, label, system_label, None, None, None,
            problems[0] if problems else "None of its models is available to you.",
        )
    account, model_key, account_label = found[0]
    accounts = tuple(dict.fromkeys(entry[0] for entry in found))
    return AgentChoice(system, agent, label, system_label, account, model_key, account_label, None, accounts)


def agent_choices(space: Any) -> List[AgentChoice]:
    """Every agent of every system the user can open, with the subscription it would spend."""
    choices: List[AgentChoice] = []
    for info in space.registry.systems():
        try:
            agents = space.registry.agents(info.key)
        except Exception:  # noqa: BLE001 - a broken system lists nothing
            continue
        for agent_key, agent in agents.items():
            if getattr(agent, "routable", True) is False:
                continue
            choices.append(agent_choice(space, info.key, agent_key))
    return choices


def subscriptions(space: Any) -> List[Subscription]:
    """Every subscription this user can pick a lazy agent on, named by its provider's config.

    Configured providers come first, so a subscription that no agent uses yet is
    still offered - "open" means the server has it, not that an agent happens to
    name it. Accounts seen through the agents fill in whatever a config could not
    be read for. Unavailable ones keep their place with the reason, so the form
    says why a subscription cannot be spent instead of hiding it.
    """
    found: Dict[str, Subscription] = {}

    def merge(
        account: str, label: str, detail: str, windows: bool,
        available: bool = True, problem: Optional[str] = None,
    ) -> None:
        current = found.get(account)
        if current is None:
            found[account] = Subscription(account, label, detail, windows, available, problem)
            return
        found[account] = Subscription(
            account,
            current.label or label,
            current.detail or detail,
            current.reports_windows or windows,
            current.available or available,
            current.problem if current.available else (problem or current.problem),
            current.agents,
        )

    for info, _name, provider in configured_providers(space):
        protocol = protocol_of(provider)
        if protocol is None:
            continue
        available, problem = True, None
        try:
            access = space.registry.factory(info.key).models.access
            available = bool(access.credentials.available(provider))
            if not available:
                describe = getattr(access.credentials, "problem", None)
                problem = describe(provider) if callable(describe) else None
        except Exception as exc:  # noqa: BLE001 - an unreadable credential is reported, not raised
            available, problem = False, f"Cannot be used now: {exc}"
        merge(
            protocol.account, provider_label(provider, protocol), protocol.detail,
            protocol.reports_windows, available, problem,
        )

    for choice in agent_choices(space):
        if not choice.account:
            continue
        protocol = BY_ACCOUNT.get(choice.account)
        merge(
            choice.account,
            choice.account_label or (protocol.label if protocol else choice.account),
            protocol.detail if protocol else "Reports its own windows: exact.",
            protocol.reports_windows if protocol else reports_windows(choice.account),
            True, None,
        )

    labels = {account: subscription.label for account, subscription in found.items()}
    counts: Dict[str, int] = {}
    for choice in agent_choices(space):
        if choice.account and not choice.problem:
            counts[choice.account] = counts.get(choice.account, 0) + 1
    # Every offered subscription carries its own windows: the page never assumes a pair.
    return [
        Subscription(
            subscription.key, labels[subscription.key], subscription.detail, subscription.reports_windows,
            subscription.available, subscription.problem, counts.get(subscription.key, 0),
            tuple(windows_for(subscription.key).labels().items()),
        )
        for subscription in found.values()
    ]


def subscription_labels(space: Any) -> Dict[str, str]:
    """Each ledger account's name for people, as the page shows it."""
    return {subscription.key: subscription.label for subscription in subscriptions(space)}


#: Tokens one hour of a window holds when the user declared no capacity: a guess
#: as good as any before the first reading, and calibrated by every run.
CAPACITY_PER_HOUR = 1_000_000


def estimated_reading(
    usage: Any,
    user_id: str,
    settings: Settings,
    now: float,
    *,
    specs: Optional[WindowSet] = None,
    source: str = CHATGPT,
) -> QuotaReading:
    """A plan's windows from the tokens of the user's calls through it.

    Each window counts the tokens of its length back from now against the
    declared capacity (or a guess by its length); it frees up as the oldest of
    them age out, so it is taken to reset when the first call in it is one
    length old. *specs* is the subscription's own set, never a fixed pair.
    """
    windows = {}
    for name, spec in (specs or WINDOWS).items():
        tokens, first = usage.tokens_since(user_id, source, now - spec.length) if usage is not None else (0, None)
        capacity = max(1, int(settings.capacity_tokens.get(name) or spec.length / 3600.0 * CAPACITY_PER_HOUR))
        windows[name] = WindowReading(
            name=name,
            used=min(100.0, tokens / capacity * 100.0),
            resets_at=(first + spec.length) if first is not None else None,
        )
    return QuotaReading(account=pool_key(source, user_id), windows=windows, observed_at=now, status="estimate")
