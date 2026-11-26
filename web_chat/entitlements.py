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
from typing import Callable, Mapping, Optional, Protocol

from core.credentials import PROVIDER_PRESETS, Credential, CredentialError, EnvCredentials, preset_for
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

    def permits_model(self, key: str, name: str) -> bool:
        return any(fnmatch.fnmatchcase(candidate, pattern) for pattern in self.models for candidate in (key, name))

    def signature(self) -> str:
        """Changes when the models the user may use change."""
        return f"{self.tier}|{'|'.join(self.models)}"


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

    def resolve(self, *, admin: bool, tier: str = "") -> Entitlement:
        config = self._config()
        if not config.tiers:
            # An admin (and the one local user) may spend the operator's keys and
            # bring any credential. Everybody else on a server that defines no
            # tiers brings their own: the pool is None, so the keys in .env and
            # ~/.grid/.env stay the admin's alone, while a key the user stored -
            # their own, or one an invite gave them - still works.
            pool = DEFAULT_POOL if admin else None
            return Entitlement(IMPLICIT_TIER, "", pool, ALL_OWN_CREDENTIALS, ("*",), config.user_limits)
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
            policy.pool,
            frozenset(policy.own_credentials),
            tuple(policy.models),
            policy.limits if policy.limits is not None else config.user_limits,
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

    # -- own ---------------------------------------------------------------------
    def _own_kind(self, provider: object, entitlement: Entitlement) -> Optional[str]:
        """The kind of own credential that would serve *provider*, if the plan allows one."""
        if self._own is None or _is_operator_only(provider):
            return None
        if _is_claude(provider):
            return None  # the CLI holds the Claude login; there is nothing for a user to store
        if getattr(provider, "auth", "api_key") == "chatgpt":
            kind = CHATGPT
        else:
            kind = preset_for(getattr(provider, "base_url", ""))
        if kind is not None and kind in entitlement.own_credentials and self._own.has(self._user_id, kind):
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
        kind = CHATGPT if is_plan else preset_for(getattr(provider, "base_url", ""))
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
        return ",".join(sorted(kind for kind in ALL_OWN_CREDENTIALS if self._own.has(self._user_id, kind)))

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
