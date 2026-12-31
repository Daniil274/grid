"""Plans: what a user's tier lets them run, and with whose key.

A *tier* is a named plan in the server's config (``tiers``). It bundles the
three things that used to be global: which key pays for the user's calls (the
operator's pool, or the user's own), which models they may use, and how much
they may run (``limits``, in dollars as well as turns and tokens). Roles stay
about who administers; a tier is about what a user may consume.

The user's tier is stored with the account and read at every turn, so an
admin's change applies at once. A server whose config has no ``tiers`` has one
implicit plan for everybody, which is how servers behaved before tiers.
"""

from __future__ import annotations

import fnmatch
import logging
import os
from dataclasses import dataclass
from typing import Callable, Iterable, Mapping, Optional, Protocol

from core.credentials import (
    PROVIDER_PRESETS,
    Credential,
    CredentialError,
    EnvCredentials,
    OperatorCredentials,
    allowed_custom_providers,
    credential_kind_for,
    preset_for,
)
from web_chat.accounts.services import (
    SERVICE_EMBEDDINGS,
    SERVICE_POLICY_DECISIONS,
    SERVICE_STT,
    SERVICE_TTS,
    normalize_service,
    normalize_services,
)
from schemas.schemas import GridConfig, UserLimitsPolicy

logger = logging.getLogger(__name__)

ADMIN_TIER = "admin"
#: The name of the one plan of a server whose config defines no tiers.
IMPLICIT_TIER = "default"
#: The pool of the providers' own keys (the ones in the operator's environment).
DEFAULT_POOL = "default"
#: Every credential a user may bring: a key per provider preset, and a ChatGPT login.
ALL_OWN_CREDENTIALS = frozenset({*PROVIDER_PRESETS, "chatgpt"})
CHATGPT = "chatgpt"
CLAUDE = "claude"


def _is_claude(provider: object) -> bool:
    """Whether *provider* runs on the official Claude Code CLI login (provider ``auth: claude``)."""
    return getattr(provider, "auth", "api_key") == CLAUDE


def _is_operator_only(provider: object) -> bool:
    """Whether *provider* serves the server's own calls only (``operator_only``).

    Its key is the operator's, read from the operator's own config
    (core.credentials.OperatorCredentials) for the policy validator and the
    router. No user's plan and no user's own key reaches it.
    """
    return bool(getattr(provider, "operator_only", False))


@dataclass(frozen=True)
class Entitlement:
    """What one user may use now."""

    tier: str
    label: str
    pool: Optional[str]
    own_credentials: frozenset[str]
    models: tuple[str, ...]
    limits: UserLimitsPolicy
    #: Служебные назначения tester (пусто для всех остальных).
    services: frozenset[str] = frozenset()
    #: Тип аккаунта: "" или "tester".
    account_type: str = ""

    @property
    def is_tester(self) -> bool:
        return self.account_type == "tester"

    def has_service(self, service: str) -> bool:
        name = normalize_service(service)
        return name is not None and name in self.services

    def permits_model(self, key: str, name: str) -> bool:
        return any(fnmatch.fnmatchcase(candidate, pattern) for pattern in self.models for candidate in (key, name))

    def allows_own(self, kind: Optional[str], *, custom: bool = False) -> bool:
        """Whether this plan lets the user bring a key of *kind*.

        Presets are named explicitly in the plan. An unrestricted plan (the
        admin's, or the implicit one on a server without tiers) also accepts
        the custom endpoints configured by the operator; a restricted tier
        opts in by listing the custom provider id in ``own_credentials``.
        """
        if not kind:
            return False
        if kind in self.own_credentials or "*" in self.own_credentials:
            return True
        return bool(custom and self.own_credentials == ALL_OWN_CREDENTIALS)

    def signature(self) -> str:
        """Changes when the models the user may use change."""
        services = ",".join(sorted(self.services))
        return f"{self.tier}|{'|'.join(self.models)}|{self.account_type}|{services}"


class Plans:
    """The entitlements of a server's config, read fresh so an edited config applies at once."""

    def __init__(self, config: Callable[[], GridConfig]) -> None:
        self._config = config

    @property
    def configured(self) -> bool:
        return bool(self._config().tiers)

    def tier_names(self) -> list[str]:
        """Tiers an admin may assign: the configured ones except the admin's own."""
        return [name for name in self._config().tiers if name != ADMIN_TIER]

    def pool(self, name: str) -> Mapping[str, str]:
        return self._config().pools.get(name, {})

    def config(self):
        """Конфиг оператора: из него берутся ресурсы для служебных назначений tester."""
        return self._config()

    def service_providers(self, service: str) -> frozenset[str]:
        """Провайдеры оператора, которые обслуживают конкретное служебное назначение."""
        name = normalize_service(service)
        config = self._config()
        providers: set[str] = set()

        def add_provider(key: object) -> None:
            key = str(key or "").strip()
            if not key:
                return
            models = getattr(config, "models", None) or {}
            model = models.get(key) if hasattr(models, "get") else None
            provider = getattr(model, "provider", "") if model is not None else ""
            if provider:
                providers.add(str(provider))

        if name == SERVICE_EMBEDDINGS:
            memory = getattr(config, "memory", None)
            embeddings = getattr(memory, "embeddings", None)
            provider = getattr(embeddings, "provider", "")
            if provider:
                providers.add(str(provider))
        elif name == SERVICE_POLICY_DECISIONS:
            settings = getattr(config, "settings", None)
            policy = getattr(settings, "action_policy", None)
            validator = getattr(policy, "validator", None)
            routes = getattr(validator, "routes", None)
            if routes:
                for key in routes:
                    add_provider(key)
            else:
                add_provider(getattr(validator, "model", ""))
                for key in getattr(validator, "fallback_models", ()) or ():
                    add_provider(key)
        elif name in (SERVICE_STT, SERVICE_TTS):
            voice = getattr(config, "voice", None)
            section = getattr(voice, "stt" if name == SERVICE_STT else "tts", None)
            provider = section.get("provider") if isinstance(section, Mapping) else getattr(section, "provider", None)
            if provider:
                providers.add(str(provider))
        return frozenset(providers)

    def resolve(
        self, *, admin: bool, tier: str = "", role: str = "",
        account_type: str = "", services: Iterable[str] = (),
    ) -> Entitlement:
        is_tester = (not admin) and (account_type == "tester" or role == "tester")
        granted = frozenset(normalize_services(services)) if is_tester else frozenset()
        config = self._config()
        if not config.tiers:
            # An admin (and the one local user) may spend the operator's keys and
            # bring any credential. Everybody else on a server that defines no
            # tiers brings their own: the pool is None, so the keys in .env and
            # ~/.grid/.env stay the admin's alone, while a key the user stored -
            # their own, or one an invite gave them - still works.
            pool = DEFAULT_POOL if admin else None
            return Entitlement(
                IMPLICIT_TIER, "", pool, ALL_OWN_CREDENTIALS, ("*",), config.user_limits,
                granted, "tester" if is_tester else "",
            )
        if admin:
            name = ADMIN_TIER
            policy = config.tiers.get(ADMIN_TIER)
            if policy is None:
                # An unconfigured admin plan: the operator's keys, every model, the root limits.
                return Entitlement(ADMIN_TIER, "Admin", DEFAULT_POOL, ALL_OWN_CREDENTIALS, ("*",), config.user_limits)
        else:
            name = tier or config.default_tier
            policy = config.tiers.get(name)
            if policy is None:
                logger.warning("User is on tier %r, which the config does not define; using %r", name, config.default_tier)
                name = config.default_tier
                policy = config.tiers[name]
        return Entitlement(
            name,
            policy.label or name,
            # Tester never gets the operator's pool for agent calls: only the
            # granted service assignments below may spend operator resources.
            None if is_tester else policy.pool,
            frozenset(policy.own_credentials),
            tuple(policy.models),
            policy.limits if policy.limits is not None else config.user_limits,
            granted,
            "tester" if is_tester else "",
        )


class OwnCredentials(Protocol):
    """The keys and tokens users stored for themselves (web_chat.vault)."""

    def has(self, user_id: str, kind: str) -> bool: ...

    def status(self, user_id: str, kind: str) -> Optional[str]: ...

    async def credential(self, user_id: str, kind: str) -> Optional[Credential]: ...


class UserCredentials:
    """The credentials of one user: their own where their plan lets them, else the plan's pool.

    The user's own credential wins: they chose to spend it. Neither falls through
    to the other when it fails - a user whose own key was revoked is told so,
    never silently moved onto the operator's bill.
    """

    def __init__(
        self,
        user_id: str,
        entitlement: Callable[[], Entitlement],
        plans: Plans,
        own: Optional[OwnCredentials] = None,
        environ: Optional[Mapping[str, str]] = None,
        local_cli_login: bool = False,
    ) -> None:
        self._user_id = user_id
        self._entitlement = entitlement
        self._plans = plans
        self._own = own
        self._environ = environ if environ is not None else os.environ
        self._env = EnvCredentials(self._environ)
        #: True only on the explicit local, single-user server, where the CLI
        #: login in the operator's home directory is that one user's own
        #: credential. On a server with accounts the host login is not any one
        #: user's to spend, so the Claude provider is refused outright.
        self._local_cli_login = local_cli_login

    # -- tester service assignments ------------------------------------------------
    @property
    def is_tester(self) -> bool:
        return self._entitlement().is_tester

    def service_available(self, service: str) -> bool:
        """Есть ли у tester это служебное назначение (и настроен ли провайдер)."""
        entitlement = self._entitlement()
        name = normalize_service(service)
        if name is None or not entitlement.has_service(name):
            return False
        return bool(self._plans.service_providers(name))

    def service_source(self, service: str) -> Optional["ServiceCredentials"]:
        """Источник ключей оператора только для одного назначения tester; иначе None."""
        entitlement = self._entitlement()
        name = normalize_service(service)
        if name is None or not entitlement.has_service(name):
            return None
        providers = self._plans.service_providers(name)
        if not providers:
            return None
        return ServiceCredentials(
            name,
            self._plans.config(),
            providers,
            self._environ,
            user_id=self._user_id,
        )

    def service_denied(self, service: str) -> "UnavailableServiceCredentials":
        """Источник-отказ для tester без назначения: агент не получает ключ оператора."""
        name = normalize_service(service) or str(service)
        return UnavailableServiceCredentials(name, self._plans.config(), self._environ)

    # -- own ---------------------------------------------------------------------
    def _plan_config(self):
        try:
            return self._plans.config() if self._plans is not None else None
        except Exception:  # noqa: BLE001 - no plans context: presets only
            return None

    def _own_kind(self, provider: object, entitlement: Entitlement) -> Optional[str]:
        """The kind of own credential that would serve *provider*, if the plan allows one."""
        if self._own is None or _is_operator_only(provider):
            return None
        if _is_claude(provider):
            return None  # the CLI holds the Claude login; there is nothing for a user to store
        kind = credential_kind_for(provider, self._plan_config())
        custom = kind is not None and kind not in ALL_OWN_CREDENTIALS
        if entitlement.allows_own(kind, custom=custom) and self._own.has(self._user_id, kind):
            return kind
        return None

    # -- pool --------------------------------------------------------------------
    def _pool_credential(
        self, provider: object, entitlement: Entitlement, label: Optional[str] = None
    ) -> Optional[Credential]:
        pool = entitlement.pool
        if pool is None or _is_operator_only(provider) or getattr(provider, "auth", "api_key") in (CHATGPT, CLAUDE):
            return None  # a plan login is the user's alone: no pool serves it
        if pool == DEFAULT_POOL:
            keys = self._env.keys(provider)
            if label:
                chosen = next((key for key in keys if key.label == label), None)
                secret = chosen.secret if chosen is not None else (keys[0].secret if keys else None)
            else:
                secret = keys[0].secret if keys else None
        else:
            variable = self._plans.pool(pool).get(getattr(provider, "api_key_env", None) or "")
            secret = (self._environ.get(variable) or None) if variable else None
        return Credential(secret, f"pool:{pool}") if secret else None

    def problem(self, provider: object) -> Optional[str]:
        """Why *provider* has no credential for this user, in words to act on; None if it has one."""
        entitlement = self._entitlement()
        if self.available(provider):
            return None
        if _is_operator_only(provider):
            return (
                f"Provider '{getattr(provider, 'name', '')}' serves this server's own calls (the "
                "action policy's judgment and routing) and is not available to agents. "
                "Choose a model on your plan, or add your own key in the settings."
            )
        if _is_claude(provider):
            if not self._local_cli_login:
                return (
                    "This model runs on the Claude Code CLI login of this machine's operator, which "
                    "is not a credential a user account may spend. It is available only to admins "
                    "and on the local, single-user server."
                )
            return (
                "This model runs on the Claude Code CLI's own login. Sign in on the host with "
                "'claude auth login' (a Claude subscription, not an API key)."
            )
        is_plan = getattr(provider, "auth", "api_key") == "chatgpt"
        kind = CHATGPT if is_plan else credential_kind_for(provider, self._plan_config())
        status = getattr(self._own, "status", None)
        if kind is not None and callable(status) and status(self._user_id, kind) not in (None, "ok"):
            label = "ChatGPT sign-in" if is_plan else f"{kind} key"
            return f"Your {label} has expired or was revoked. Reconnect it in Settings → Credentials."
        if is_plan:
            return "This model runs on your ChatGPT plan. Sign in with ChatGPT in Settings → Credentials."
        return (
            f"No credential for provider '{getattr(provider, 'name', '')}' on your plan "
            f"({entitlement.label or entitlement.tier}). Add your own key in the settings, or ask an admin."
        )

    # -- the CredentialSource protocol -------------------------------------------
    def available(self, provider: object) -> bool:
        """Whether this user has a credential for *provider* now."""
        entitlement = self._entitlement()
        if _is_operator_only(provider):
            # The server's own provider: its key is the operator's, for the
            # policy validator and the router, never a user's agent.
            return False
        if _is_claude(provider):
            # The CLI's login is the operator's own, on the operator's machine.
            # Only the explicit local, single-user server may spend it: on a
            # server with accounts no user may reach the host login.
            return self._local_cli_login
        return self._own_kind(provider, entitlement) is not None or self._pool_credential(provider, entitlement) is not None

    def signature(self) -> str:
        """Which own credentials exist now, for whoever caches work built from them.

        The environment cannot change while the process lives; the vault can -
        a key pasted into the settings appears at once. Agents are built for
        the credentials in hand (core.agent_factory skips a model whose provider
        has none), so this belongs in their access signature: otherwise a saved
        key is only picked up after a restart, and the chain quietly stays short.
        """
        if self._own is None:
            return ""
        try:
            config = self._plan_config()
            custom = set(allowed_custom_providers(getattr(config, "providers", None)))
        except Exception:  # noqa: BLE001 - no config context: presets only
            custom = set()
        kinds = set(ALL_OWN_CREDENTIALS) | custom
        return ",".join(sorted(kind for kind in kinds if self._own.has(self._user_id, kind)))

    def key_labels(self, provider: object) -> list:
        """The pool keys this user would try, in order; one unnamed entry otherwise.

        A user's own credential is a single key, and a plan login has none: both
        are one candidate. The operator's default pool lists the provider's keys
        so each becomes a candidate, as on an unmanaged run; a named pool holds
        one key per provider.
        """
        entitlement = self._entitlement()
        if (
            _is_operator_only(provider)
            or _is_claude(provider)
            or getattr(provider, "auth", "api_key") in (CHATGPT, CLAUDE)
        ):
            return [""]
        if self._own_kind(provider, entitlement) is not None:
            return [""]
        if entitlement.pool == DEFAULT_POOL:
            return [key.label for key in self._env.keys(provider)] or [""]
        return [""]

    async def credential_for(self, provider: object, label: Optional[str] = None) -> Credential:
        """The credential of one named pool key; an unknown label falls back to the plan's choice."""
        entitlement = self._entitlement()
        if label and self._own_kind(provider, entitlement) is None:
            pooled = self._pool_credential(provider, entitlement, label=label)
            if pooled is not None:
                return pooled
        return await self.credential(provider)

    async def credential(self, provider: object) -> Credential:
        entitlement = self._entitlement()
        if _is_operator_only(provider):
            raise CredentialError(
                f"Provider '{getattr(provider, 'name', '')}' serves this server's own calls only "
                "(the action policy's judgment and routing); no agent of yours may spend it.",
                details={"provider": getattr(provider, "name", "")},
            )
        if _is_claude(provider):
            if not self._local_cli_login:
                raise CredentialError(
                    "The Claude subscription runs on the Claude Code CLI login of this machine's "
                    "operator. It is available only to admins and on the local, single-user "
                    "server, not to a user account on a shared server.",
                    details={"provider": getattr(provider, "name", "")},
                )
            return Credential("", CLAUDE, charged=False, subscription=True)
        kind = self._own_kind(provider, entitlement)
        if kind is not None:
            found = await self._own.credential(self._user_id, kind)  # type: ignore[union-attr]
            if found is None:
                raise CredentialError(
                    f"Your {kind} credential cannot be used right now. Reconnect it in the settings.",
                    details={"provider": getattr(provider, "name", ""), "kind": kind},
                )
            return found
        pooled = self._pool_credential(provider, entitlement)
        if pooled is None and getattr(provider, "auth", "api_key") == "chatgpt":
            raise CredentialError(
                "This model runs on your ChatGPT plan. Sign in with ChatGPT in the settings to use it.",
                details={"provider": getattr(provider, "name", ""), "tier": entitlement.tier},
            )
        if pooled is None:
            raise CredentialError(
                f"No credential for provider '{getattr(provider, 'name', '')}' on your plan "
                f"({entitlement.label or entitlement.tier}). Add your own key in the settings, or ask an admin.",
                details={"provider": getattr(provider, "name", ""), "tier": entitlement.tier},
            )
        return pooled


class ServiceCredentials:
    """Ресурсы оператора только для одного служебного назначения tester.

    Источник не отдаёт ключи других провайдеров и не делает пользователя
    оператором: агенты, субагенты и роутер получают обычный UserCredentials,
    а этот объект передаётся только конкретной службе (embeddings, policy
    decisions, STT или TTS).
    """

    operator_scoped = True

    def __init__(
        self,
        service: str,
        config: object,
        providers: Iterable[str],
        environ: Optional[Mapping[str, str]] = None,
        *,
        user_id: str = "",
    ) -> None:
        self.service = normalize_service(service) or service
        self._user_id = user_id
        self._providers = frozenset(str(name) for name in providers)
        self._operator = OperatorCredentials(config, environ)
        self._signatures: set[tuple[str, str, str]] = set()
        declared = getattr(getattr(config, "config", None), "providers", None)
        if declared is None:
            declared = getattr(config, "providers", None) or {}
        for name, provider in getattr(declared, "items", lambda: ())():
            if str(name) in self._providers or str(getattr(provider, "name", "")) in self._providers:
                self._signatures.add(self._signature(provider))

    @staticmethod
    def _signature(provider: object) -> tuple[str, str, str]:
        return (
            str(getattr(provider, "name", "") or ""),
            str(getattr(provider, "base_url", "") or "").rstrip("/"),
            str(getattr(provider, "api_key_env", None) or ""),
        )

    def allows(self, provider: object) -> bool:
        name = str(getattr(provider, "name", "") or "")
        if name in self._providers:
            return True
        return bool(self._signatures and self._signature(provider) in self._signatures)

    def declares(self, provider: object) -> bool:
        return self.allows(provider) and self._operator.declares(provider)

    def available(self, provider: object) -> bool:
        return self.allows(provider) and self._operator.available(provider)

    def key_labels(self, provider: object) -> list:
        if not self.allows(provider):
            return [""]
        return self._operator.key_labels(provider)

    def problem(self, provider: object) -> str:
        if not self.allows(provider):
            return (
                f"Provider '{getattr(provider, 'name', '')}' is not the operator resource "
                f"assigned to service '{self.service}'."
            )
        if not self._operator.available(provider):
            return f"The operator resource for service '{self.service}' has no key configured."
        return ""

    async def credential(self, provider: object) -> Credential:
        if not self.allows(provider):
            raise CredentialError(
                f"Provider '{getattr(provider, 'name', '')}' is not assigned to service '{self.service}'.",
                details={"provider": getattr(provider, "name", ""), "service": self.service},
            )
        found = await self._operator.credential(provider)
        return Credential(
            found.secret,
            f"service:{self.service}",
            charged=True,
            subscription=found.subscription,
            headers=found.headers,
        )

    async def credential_for(self, provider: object, label: Optional[str] = None) -> Credential:
        if not self.allows(provider):
            return await self.credential(provider)
        found = await self._operator.credential_for(provider, label)
        return Credential(
            found.secret,
            f"service:{self.service}",
            charged=True,
            subscription=found.subscription,
            headers=found.headers,
        )


class UnavailableServiceCredentials:
    """Отказ для tester без назначения: политика не падает в ключ оператора."""

    operator_scoped = True

    def __init__(self, service: str, config: object, environ: Optional[Mapping[str, str]] = None) -> None:
        self.service = normalize_service(service) or service
        self._operator = OperatorCredentials(config, environ)

    def declares(self, provider: object) -> bool:
        return self._operator.declares(provider)

    def available(self, provider: object) -> bool:
        return False

    def key_labels(self, provider: object) -> list:
        return [""]

    def problem(self, provider: object) -> str:
        return f"Service '{self.service}' is not included in this tester invite."

    async def credential(self, provider: object) -> Credential:
        raise CredentialError(
            f"Service '{self.service}' is not included in this tester invite.",
            details={"service": self.service},
        )

    async def credential_for(self, provider: object, label: Optional[str] = None) -> Credential:
        return await self.credential(provider)
