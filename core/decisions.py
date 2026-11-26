"""Shared Decisions API transport using Grid's model/provider registry."""

from dataclasses import dataclass, field
from typing import Any, Optional

import httpx


@dataclass(frozen=True)
class DecisionsModel:
    """One operator-configured policy model, addressed by its URL and model name.

    The object never holds the key when it is built from a config *with* a
    credential source: :meth:`http_client` signs each request through
    ``ManagedAuth`` as it leaves (core.credentials), so the secret cannot appear
    in a repr, an exception, a log line or an event. ``api_key`` stays for the
    local, unmanaged path (the CLI), where the operator's own environment is the
    caller anyway.
    """

    url: str
    api_key: str = field(repr=False)
    model_name: str = ""
    timeout: float = 30
    proxy: str | None = None
    #: The source that signs requests (core.credentials.OperatorCredentials),
    #: and the provider it is asked about. Both stay out of repr and equality.
    credentials: Any = field(default=None, repr=False, compare=False)
    provider: Any = field(default=None, repr=False, compare=False)

    @classmethod
    def from_config(cls, config, model_key: str, *, credentials=None):
        model = config.get_model(model_key)
        provider = config.get_provider(model.provider)
        base_url = provider.base_url.rstrip("/").removesuffix("/v1")
        return cls(
            url=f"{base_url}/alpha/decisions",
            # With a source the client signs per request: no key is kept here.
            api_key="" if credentials is not None else (config.get_api_key(model.provider) or ""),
            model_name=model.name,
            timeout=float(model.request_timeout or provider.timeout),
            proxy=config.get_proxy_for_provider(model.provider),
            credentials=credentials,
            provider=provider,
        )

    def auth(self) -> Optional[httpx.Auth]:
        """The per-request signer, when this model was built with a credential source."""
        if self.credentials is None or self.provider is None:
            return None
        from core.credentials import ManagedAuth

        return ManagedAuth(self.credentials, self.provider)

    def headers(self, base: Optional[dict] = None) -> dict:
        """The request headers, with the legacy key only when there is one."""
        headers = dict(base or {})
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        return headers

    def http_client(self, *, transport=None, timeout=None):
        return httpx.AsyncClient(
            timeout=self.timeout if timeout is None else timeout,
            # An injected transport owns delivery (including tests). A proxy
            # mount would otherwise bypass it and make real network requests.
            proxy=self.proxy if transport is None else None,
            transport=transport,
            follow_redirects=False,
            trust_env=False,
            auth=self.auth(),
        )

    async def evaluate(
        self, http: httpx.AsyncClient, state: Any, questions: dict
    ) -> dict:
        response = await http.post(
            self.url,
            headers=self.headers(),
            json={"model": self.model_name, "state": state, "questions": questions},
        )
        response.raise_for_status()
        return response.json()["answers"]
