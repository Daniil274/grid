"""Whose key a model call is made with.

A provider's key used to be read from the process environment at the moment a
client was built, which suits one operator and no one else. Here a
:class:`CredentialSource` answers per *request* - the key of the pool the user's
tier draws on, a key the user stored, a subscription's access token - and
:class:`ManagedAuth` puts it on the request as it leaves. A client therefore
never holds a secret, and a changed tier, a rotated key or a refreshed token
applies at once, without rebuilding any agent.

A source that has no credential for a provider raises :class:`CredentialError`.
It never falls through to someone else's: a user with no key of their own is
told to add one, not billed to the operator.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from typing import Any, AsyncIterator, Dict, Mapping, Optional, Protocol
from urllib.parse import urlparse

import httpx

from utils.exceptions import AgentError


class CredentialError(AgentError):
    """No credential may be used for this provider, now."""


def credential_error_in(exc: Optional[BaseException]) -> Optional[CredentialError]:
    """The CredentialError behind *exc*, if one is.

    It is raised while a request is signed (:class:`ManagedAuth`), inside the
    HTTP client, and the OpenAI SDK reports anything raised there as
    ``APIConnectionError: Connection error.`` - the reason to act on
    ("reconnect your key") would be lost behind a network error that never was.
    """
    seen: set = set()
    while exc is not None and id(exc) not in seen:
        if isinstance(exc, CredentialError):
            return exc
        seen.add(id(exc))
        exc = exc.__cause__ or exc.__context__
    return None


@dataclass(frozen=True)
class Credential:
    """What authorizes one request, and who pays for it."""

    secret: str = field(repr=False)
    #: Where it came from: ``env``, ``pool:<name>``, ``own`` or ``chatgpt``.
    source: str = "env"
    #: Whether the operator pays for calls made with it (budgets count only those).
    charged: bool = True
    #: Whether it spends a subscription's allowance rather than money.
    subscription: bool = False
    headers: Mapping[str, str] = field(default_factory=dict, repr=False)


@dataclass(frozen=True)
class ProviderKey:
    """One of a provider's keys: how it is named, the secret, and where it came from.

    The name is the key's own label from the config (``main``, ``reserve``), the
    variable that holds it, or "key N"; it is safe to log. The secret never is.
    """

    label: str
    secret: str = field(repr=False)
    env_var: Optional[str] = None
    #: Its place in the provider's list, the order requests try keys in.
    index: int = 0


def _declared_keys(provider: Any) -> list:
    """The provider's key entries in the order they are tried.

    The schema answers this itself when it can (``ProviderConfig.keys``), so a
    top-level key written beside ``api_keys`` is one more key there as well: a
    key pasted into the file to unblock a server is used, not refused.
    """
    if isinstance(provider, Mapping):
        declared = list(provider.get("api_keys") or ())
        env_var, secret = provider.get("api_key_env"), provider.get("api_key")
        if env_var or secret:
            declared.append({"api_key_env": env_var, "api_key": secret})
        return declared
    keys_of = getattr(provider, "keys", None)
    if callable(keys_of):
        return list(keys_of())
    declared = getattr(provider, "api_keys", None) or ()
    if declared:
        return list(declared)
    env_var = getattr(provider, "api_key_env", None)
    secret = getattr(provider, "api_key", None)
    if env_var or secret:
        return [{"api_key_env": env_var, "api_key": secret}]
    return []


def _field(entry: Any, name: str) -> Any:
    """One field of a key entry: an attribute of the schema, or a plain mapping's key."""
    if isinstance(entry, Mapping):
        return entry.get(name)
    return getattr(entry, name, None)


def provider_keys(provider: Any, environ: Optional[Mapping[str, str]] = None) -> tuple:
    """The provider's keys in the order the config lists them, secrets read now.

    A key whose variable is unset is not a key: it is left out, so a provider
    with two declared keys and one variable set still serves. A plan login
    (``auth: chatgpt``/``claude``) has no key at all - its credential is the
    sign-in, not an environment variable.
    """
    if getattr(provider, "auth", "api_key") != "api_key":
        return ()
    environ = environ if environ is not None else os.environ
    keys = []
    for index, entry in enumerate(_declared_keys(provider)):
        env_var = _field(entry, "api_key_env")
        secret = _field(entry, "api_key") or (environ.get(env_var) if env_var else None)
        if not secret:
            continue
        label = _field(entry, "name") or env_var or f"key {index + 1}"
        keys.append(ProviderKey(label=label, secret=secret, env_var=env_var, index=index))
    return tuple(keys)


class CredentialSource(Protocol):
    def available(self, provider: Any) -> bool:
        """Whether a credential for *provider* (a ProviderConfig) exists now."""

    def key_labels(self, provider: Any) -> list:
        """The labels of the keys this source would try for *provider*, in order."""

    async def credential(self, provider: Any) -> Credential:
        """The credential for a request to *provider*; CredentialError when none."""

    async def credential_for(self, provider: Any, label: Optional[str] = None) -> Credential:
        """The credential for one named key; None means the source's own choice."""


class EnvCredentials:
    """The operator's keys: ``api_key`` in the config, else the ``api_key_env`` variable."""

    def __init__(self, environ: Optional[Mapping[str, str]] = None) -> None:
        self._environ = environ if environ is not None else os.environ

    def keys(self, provider: Any) -> tuple:
        """Every key of *provider* this environment holds, in configured order."""
        return provider_keys(provider, self._environ)

    def key_labels(self, provider: Any) -> list:
        """The labels of the provider's keys this environment holds, in order."""
        return [key.label for key in self.keys(provider)]

    def _secret(self, provider: Any) -> Optional[str]:
        keys = self.keys(provider)
        return keys[0].secret if keys else None

    def available(self, provider: Any) -> bool:
        return self._secret(provider) is not None

    async def credential(self, provider: Any) -> Credential:
        secret = self._secret(provider)
        if secret is None:
            if getattr(provider, "auth", "api_key") == "chatgpt":
                raise CredentialError(
                    f"Provider '{getattr(provider, 'name', '')}' uses a ChatGPT plan: sign in with ChatGPT first.",
                    details={"provider": getattr(provider, "name", "")},
                )
            raise CredentialError(
                f"API key not found for provider '{getattr(provider, 'name', '')}'",
                details={"provider": getattr(provider, "name", ""), "env_var": getattr(provider, "api_key_env", None)},
            )
        return Credential(secret, "env")

    async def credential_for(self, provider: Any, label: Optional[str] = None) -> Credential:
        """The credential of *label*; an unknown label falls back to the first key."""
        if label:
            for key in self.keys(provider):
                if key.label == label:
                    return Credential(key.secret, "env")
        return await self.credential(provider)


def _providers_of(config: Any) -> Dict[str, Any]:
    """The providers a Config (or the GridConfig it wraps) declares, by key."""
    inner = getattr(config, "config", None)
    providers = getattr(inner, "providers", None)
    if providers is None:
        providers = getattr(config, "providers", None)
    return providers or {}


def _provider_signature(provider: Any) -> tuple:
    """What makes two copies of the same provider config the same provider.

    A config may copy its providers (``BuilderAccess.load`` does), so identity is
    not enough; the name, the address it calls and the variable of its key are.
    """
    return (
        getattr(provider, "name", "") or "",
        str(getattr(provider, "base_url", "") or "").rstrip("/"),
        getattr(provider, "api_key_env", None) or "",
    )


class OperatorCredentials:
    """The operator's own keys, for the server's own calls (the policy, the router).

    The source is the operator's environment (:class:`EnvCredentials`), but only
    for a provider the operator's config declares: asked for any other provider,
    it refuses. This is what separates the two classes of callers - a policy
    validator or auto-router built from the operator's config spends the
    operator's key, while a user's agent is given ``UserCredentials`` and can
    never reach this source, whatever provider its system names.
    """

    #: Read by core.model_access.ModelAccess: an access built on this source may
    #: use an ``operator_only`` provider; a user's may not.
    operator_scoped = True

    def __init__(self, config: Any, environ: Optional[Mapping[str, str]] = None) -> None:
        # A core.config.Config, or the bare schemas.GridConfig it wraps.
        self._config = config
        self._env = EnvCredentials(environ)
        self._declared = {_provider_signature(provider) for provider in _providers_of(config).values()}

    def declares(self, provider: Any) -> bool:
        """Whether the operator's config declares *provider*."""
        return _provider_signature(provider) in self._declared

    def _refuse(self, provider: Any) -> CredentialError:
        return CredentialError(
            f"Provider '{getattr(provider, 'name', '')}' is not one the operator's config declares; "
            "the server uses only its own providers for its own calls.",
            details={"provider": getattr(provider, "name", "")},
        )

    def keys(self, provider: Any) -> tuple:
        return self._env.keys(provider) if self.declares(provider) else ()

    def key_labels(self, provider: Any) -> list:
        return [key.label for key in self.keys(provider)]

    def available(self, provider: Any) -> bool:
        return self.declares(provider) and self._env.available(provider)

    async def credential(self, provider: Any) -> Credential:
        if not self.declares(provider):
            raise self._refuse(provider)
        return await self._env.credential(provider)

    async def credential_for(self, provider: Any, label: Optional[str] = None) -> Credential:
        if not self.declares(provider):
            raise self._refuse(provider)
        return await self._env.credential_for(provider, label)


class ManagedAuth(httpx.Auth):
    """Signs each request with the credential the source gives for *provider*.

    *key_label* pins the request to one of the provider's keys when the source
    can name them (``credential_for``): the web chat builds one model candidate
    per key, so a key out of quota hands the request to the next candidate
    instead of every candidate signing with the same first key.
    """

    requires_request_body = False

    def __init__(self, source: CredentialSource, provider: Any, key_label: Optional[str] = None) -> None:
        self._source = source
        self._provider = provider
        self._key_label = key_label

    async def async_auth_flow(self, request: httpx.Request) -> AsyncIterator[httpx.Request]:
        credential_for = getattr(self._source, "credential_for", None)
        credential = None
        if callable(credential_for):
            # A source that cannot name keys answers with anything else; its
            # own choice below is then the only one it ever had.
            offered = await credential_for(self._provider, self._key_label)
            if isinstance(offered, Credential):
                credential = offered
        if credential is None:
            credential = await self._source.credential(self._provider)
        request.headers["Authorization"] = f"Bearer {credential.secret}"
        for name, value in credential.headers.items():
            request.headers[name] = value
        # The metering transport reads who paid for the call from here.
        request.extensions["grid_credential"] = credential
        yield request


def pool_environment(pool: Mapping[str, str], environ: Optional[Mapping[str, str]] = None) -> Dict[str, Optional[str]]:
    """What each variable a provider asks for is replaced by in *pool*, resolved."""
    environ = environ if environ is not None else os.environ
    return {name: (environ.get(replacement) or None) for name, replacement in pool.items()}


#: The server's own secrets, never a user's to read: the vault's key and the
#: control token authorize the server, not a run.
SERVER_SECRET_VARIABLES = ("GRID_SECRETS_KEY", "GRID_CONTROL_TOKEN")


def _key_variables(config: Any) -> set:
    """Every environment variable an operator's provider declares and reads its key from."""
    providers = _providers_of(config)
    names = set()
    for provider in providers.values():
        for entry in _declared_keys(provider):
            env_var = _field(entry, "api_key_env")
            if env_var:
                names.add(env_var)
    return names


def scrubbed_environment(
    environ: Optional[Mapping[str, str]] = None, config: Any = None
) -> Dict[str, str]:
    """*environ* without the server's keys: what a user's own process may inherit.

    A host subprocess - a tool package, a shell - inherits the environment it is
    started with, and the server's environment holds the operator's keys (loaded
    from ``.env`` and ``~/.grid/.env``). A managed (non-admin) run must not be
    able to read them, so every variable an operator provider takes its key
    from, and the vault's key and control token, are dropped here. The
    container path never had them; this is the host one.
    """
    environ = os.environ if environ is None else environ
    secrets = set(SERVER_SECRET_VARIABLES) | _key_variables(config)
    return {name: value for name, value in environ.items() if name not in secrets}
#: Providers a user may bring a key for, by where their API is: a key stored for
#: one is only ever sent to that address, whatever a system's config calls the
#: provider or points it at.
PROVIDER_PRESETS: Dict[str, str] = {
    "kimi": "https://api.moonshot.ai/v1",
    # The Kimi Plus membership pays for Kimi Code, not for the Open Platform:
    # a key made in the Kimi Code console works here and nowhere else.
    "kimi-code": "https://api.kimi.ai/coding/v1",
    "openrouter": "https://openrouter.ai/api/v1",
    "openai": "https://api.openai.com/v1",
    "opencode-go": "https://opencode.ai/zen/go/v1",
}


def preset_for(base_url: str) -> Optional[str]:
    """The preset whose API *base_url* is, or None for any other address."""
    wanted = base_url.rstrip("/").lower()
    for name, url in PROVIDER_PRESETS.items():
        if url.rstrip("/").lower() == wanted:
            return name
    return None


_SAFE_PROVIDER_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")


def safe_endpoint_url(base_url: str) -> bool:
    """Whether *base_url* may receive a user's personal key.

    Only HTTPS (or HTTP on loopback for local testing) is accepted, and an
    address may not carry credentials in its userinfo part.
    """
    text = str(base_url or "").strip().rstrip("/")
    if not text:
        return False
    parsed = urlparse(text)
    if parsed.username or parsed.password:
        return False
    if parsed.scheme == "https":
        return bool(parsed.hostname)
    if parsed.scheme == "http":
        return parsed.hostname in ("localhost", "127.0.0.1", "::1")
    return False


def _spec_field(spec: Any, name: str, default: Any = None) -> Any:
    if isinstance(spec, Mapping):
        return spec.get(name, default)
    return getattr(spec, name, default)


def _normalized_url(base_url: Any) -> str:
    return str(base_url or "").strip().rstrip("/")


def allowed_custom_providers(providers: Optional[Mapping[str, Any]]) -> Dict[str, Any]:
    """Admin-configured OpenAI-compatible endpoints usable with a personal key.

    A provider declared in the operator's config is an allowed destination;
    the server's own ``operator_only`` providers and plan logins are excluded,
    as are preset endpoints (those keep their own preset credential flow).
    Only an endpoint safe to send a key to is offered.
    """
    result: Dict[str, Any] = {}
    for pid, spec in (providers or {}).items():
        ident = str(pid).strip()
        if not _SAFE_PROVIDER_ID.fullmatch(ident):
            continue
        if ident in PROVIDER_PRESETS or ident in ("chatgpt", "claude"):
            continue
        auth = str(_spec_field(spec, "auth", "api_key") or "api_key")
        if auth != "api_key":
            continue
        if bool(_spec_field(spec, "operator_only", False)):
            continue
        base_url = _normalized_url(_spec_field(spec, "base_url", ""))
        if not base_url or not safe_endpoint_url(base_url):
            continue
        if preset_for(base_url) is not None:
            continue
        result[ident] = spec
    return result


def credential_kind_for(provider: Any, config: Any = None) -> Optional[str]:
    """The vault kind that serves *provider*: a preset, chatgpt, or custom id.

    A custom provider is identified only through the operator's config
    (``allowed_custom_providers``): a profile cannot invent a destination and
    have a stored key sent there by choosing a different ``base_url``.
    """
    auth = str(_spec_field(provider, "auth", "api_key") or "api_key")
    if auth == "chatgpt":
        return "chatgpt"
    if auth == "claude":
        return None
    base_url = _normalized_url(_spec_field(provider, "base_url", ""))
    preset = preset_for(base_url)
    if preset is not None:
        return preset
    custom = allowed_custom_providers(_providers_of(config) if config is not None else {})
    if not custom:
        return None
    name = str(_spec_field(provider, "name", "") or "")
    if name in custom and _normalized_url(_spec_field(custom[name], "base_url", "")) == base_url:
        return name
    for pid, spec in custom.items():
        if _normalized_url(_spec_field(spec, "base_url", "")) == base_url:
            return pid
    return None
