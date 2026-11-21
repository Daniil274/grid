"""How an agent reaches its models: the credentials it signs with, the spend it reports.

One :class:`ModelAccess` serves every client a factory builds. Left default, a
client is the plain one it always was: the provider's key from the environment,
read when the client is built, and nothing measured. Given a credential source
or a spend sink, the client becomes *managed*: it signs each request with the
source's credential (core.credentials) and reports what every call cost
(core.metering, core.pricing) to the sink. A server with accounts always runs
managed, per user.
"""

from __future__ import annotations

import contextvars
import logging
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any, Callable, Dict, Iterator, Mapping, Optional

import httpx
from openai import AsyncOpenAI

from core.credentials import CredentialError, CredentialSource, EnvCredentials, ManagedAuth
from core.metering import MeteredCall, MeteredTransport
from core.pricing import Cost, Price, PriceBook, TokenUsage, charge
from utils.exceptions import AgentError

logger = logging.getLogger(__name__)

#: The client's own ``api_key``: never sent, ManagedAuth replaces the header.
MANAGED_KEY = "managed-by-grid"


@dataclass(frozen=True)
class SpendEvent:
    """What one finished model call cost, and who bore it."""

    provider: str
    model: str
    usage: TokenUsage
    cost: Cost
    source: str
    charged: bool
    subscription: bool


SpendSink = Callable[[SpendEvent], None]


@dataclass
class SpendTally:
    """What the model calls made inside one :func:`tally_spend` scope cost."""

    calls: int = 0
    micro: int = 0
    #: Calls on a subscription: priced as the API would, nothing billed.
    subscription_calls: int = 0

    def add(self, event: SpendEvent) -> None:
        self.calls += 1
        self.micro += event.cost.micro
        self.subscription_calls += event.subscription


_tallies: contextvars.ContextVar[tuple[SpendTally, ...]] = contextvars.ContextVar(
    "_spend_tallies", default=()
)


@contextmanager
def tally_spend() -> Iterator[SpendTally]:
    """Count the spend of every model call made in this context from here on.

    Tasks started inside inherit the scope - the agents and compactions a run
    starts count toward it - and scopes nest: a call counts in each one open.
    Only managed clients see their spend (ModelAccess.managed), so outside one
    the tally stays empty.
    """
    tally = SpendTally()
    token = _tallies.set((*_tallies.get(), tally))
    try:
        yield tally
    finally:
        _tallies.reset(token)
#: Whether a model, by config key and by name, may be used: a plan's model list.
ModelFilter = Callable[[str, str], bool]


class ModelNotInPlan(AgentError):
    """The model is not one the user's plan includes."""


class ModelAccess:
    """Credentials in, spend out, for the clients of one factory."""

    def __init__(
        self,
        credentials: Optional[CredentialSource] = None,
        *,
        on_spend: Optional[SpendSink] = None,
        prices: Optional[PriceBook] = None,
        unknown_price: Optional[Price] = None,
        permits: Optional[ModelFilter] = None,
        signature: Optional[Callable[[], str]] = None,
    ) -> None:
        self._permits = permits
        self._signature = signature
        self._credentials = credentials
        self._on_spend = on_spend
        self._prices = prices or PriceBook()
        self._unknown_price = unknown_price

    @property
    def managed(self) -> bool:
        return self._credentials is not None or self._on_spend is not None

    @property
    def credentials(self) -> CredentialSource:
        return self._credentials or EnvCredentials()

    # -- models -----------------------------------------------------------------
    def check_model(self, config: Any, model_key: str) -> None:
        """Raise ModelNotInPlan unless the user's plan includes *model_key*."""
        if self._permits is None:
            return
        name = config.get_model(model_key).name
        if not self._permits(model_key, name):
            raise ModelNotInPlan(
                f"The model '{model_key}' is not included in your plan.",
                details={"model": model_key},
            )

    def signature(self) -> str:
        """Changes when what the user may use changes; agents built before it are rebuilt."""
        return self._signature() if self._signature is not None else ""

    # -- credentials ------------------------------------------------------------
    def check_cli_login(self, config: Any, provider_key: str) -> None:
        """Raise CredentialError unless this user may spend the machine's Claude Code login.

        A Claude Code model has no key to look up, so :meth:`api_key` is never
        asked for it; this is its credential check. Unmanaged (a local run) it
        is the operator's own CLI; managed, the credential source decides (on
        a server with accounts: admins only, web_chat.entitlements).
        """
        if self._credentials is None:
            # Unmanaged, or only metered: the operator's own environment, and
            # the CLI login is the operator's own.
            return
        provider = config.get_provider(provider_key)
        if self.credentials.available(provider):
            return
        problem = getattr(self.credentials, "problem", None)
        reason = problem(provider) if callable(problem) else None
        raise CredentialError(
            (reason if isinstance(reason, str) else None)
            or f"Provider '{provider_key}' runs on this machine's Claude Code CLI login, which this "
            "account may not use.",
            details={"provider": provider_key},
        )

    def api_key(self, config: Any, provider_key: str) -> str:
        """The key to build a client with; AgentError when the provider has none for this user.

        A managed client holds only a placeholder: the real credential is chosen
        per request.
        """
        provider = config.get_provider(provider_key)
        if getattr(provider, "auth", "api_key") == "claude":
            raise CredentialError(
                f"Provider '{provider_key}' runs through the official Claude Code CLI, which holds "
                "the login itself; Grid has no API key to build a client with. Configure a separate "
                "OpenAI-compatible model for compaction.",
                details={"provider": provider_key},
            )
        if not self.managed:
            if getattr(provider, "auth", "api_key") == "chatgpt":
                raise CredentialError(
                    f"Provider '{provider_key}' uses a ChatGPT plan, which needs a signed-in user: "
                    "run it in the web chat and sign in with ChatGPT.",
                    details={"provider": provider_key},
                )
            key = config.get_api_key(provider_key)
            if not key:
                raise AgentError(
                    f"API key not found for provider '{provider_key}'",
                    details={"provider": provider_key, "env_var": provider.api_key_env},
                )
            return key
        if not self.credentials.available(provider):
            problem = getattr(self.credentials, "problem", None)
            reason = problem(provider) if callable(problem) else None
            raise CredentialError(
                (reason if isinstance(reason, str) else None)
                or f"No credential for provider '{provider_key}'. Add your own key in the settings, "
                "or ask an admin to change your plan.",
                details={"provider": provider_key},
            )
        return MANAGED_KEY

    def api_keys(self, config: Any, provider_key: str) -> list:
        """``(label, key)`` of every key a request may sign with, in the order to try.

        A provider lists its keys as an agent lists its models: the first key
        that is not out of quota serves, and a key the provider refuses hands
        the request to the next one (core.agent_factory turns this list into
        the model chain). A managed client holds only the placeholder - its
        credential is chosen per request by the source - so it has one entry.
        """
        provider = config.get_provider(provider_key)
        if self.managed:
            return [("", self.api_key(config, provider_key))]
        keys = config.get_api_keys(provider_key)
        if not keys:
            # Let api_key() say why in its own words (a plan login, no key set).
            return [("", self.api_key(config, provider_key))]
        return [(key.label, key.secret) for key in keys]

    # -- clients ----------------------------------------------------------------
    def client(
        self,
        config: Any,
        *,
        api_key: str,
        base_url: str,
        timeout: int = 30,
        max_retries: int = 2,
        provider_key: Optional[str] = None,
    ) -> AsyncOpenAI:
        """An AsyncOpenAI client for a provider; avoids env proxies, uses the configured one."""
        kwargs: Dict[str, Any] = dict(api_key=api_key, base_url=base_url, timeout=timeout, max_retries=max_retries)
        provider = config.get_provider(provider_key) if provider_key else None
        if provider is not None and provider.default_headers:
            kwargs["default_headers"] = dict(provider.default_headers)
        proxy_url = config.get_proxy_for_provider(provider_key)
        if not self.managed:
            # We control proxy selection explicitly; disable env proxy usage in httpx.
            kwargs["http_client"] = httpx.AsyncClient(proxy=proxy_url or None, timeout=float(timeout), trust_env=False)
            return AsyncOpenAI(**kwargs)
        transport: httpx.AsyncBaseTransport = httpx.AsyncHTTPTransport(proxy=proxy_url or None, trust_env=False)
        if self._on_spend is not None:
            transport = MeteredTransport(
                transport, provider_key or "", lambda call: self._spend(config, provider_key, call)
            )
        kwargs["http_client"] = httpx.AsyncClient(
            transport=transport,
            auth=ManagedAuth(self.credentials, provider) if provider is not None else None,
            timeout=float(timeout),
            trust_env=False,
        )
        return AsyncOpenAI(**kwargs)

    # -- spend ------------------------------------------------------------------
    def record_cli_call(self, config: Any, provider_key: str, model: str, usage: Mapping[str, Any]) -> None:
        """Book one Claude Code CLI run: the machine's subscription, nothing billed.

        A CLI model has no HTTP client for MeteredTransport to read, so the
        runner reports each run's usage here (core.claude_cli) - it then counts
        in the user's usage, their plan's limits and a turn's tally like any
        other call.
        """
        if self._on_spend is None:
            return
        self._spend(
            config, provider_key,
            MeteredCall(provider_key, model, usage, source="claude", charged=False, subscription=True),
        )

    def _spend(self, config: Any, provider_key: Optional[str], call: MeteredCall) -> None:
        provider = config.get_provider(provider_key) if provider_key else None
        usage = TokenUsage.from_payload(call.usage)
        price = self._price(config, provider_key, provider, call.model)
        cost = charge(
            usage,
            reported_usd=call.usage.get("cost"),
            price=price,
            fallback=self._unknown_price,
            subscription=call.subscription,
        )
        if not (usage.total or cost.micro):
            return
        assert self._on_spend is not None
        event = SpendEvent(provider_key or "", call.model, usage, cost, call.source, call.charged, call.subscription)
        for tally in _tallies.get():
            tally.add(event)
        self._on_spend(event)

    def _price(self, config: Any, provider_key: Optional[str], provider: Any, model: str) -> Optional[Price]:
        for candidate in config.config.models.values():
            declared = getattr(candidate, "price", None)
            if declared and candidate.provider == provider_key and candidate.name == model:
                found = Price.from_mapping(declared)
                if found is not None:
                    return found
        if provider is None:
            return None
        return self._prices.lookup(provider.base_url, model, getattr(provider, "price_source", None))
