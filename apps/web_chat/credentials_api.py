"""The user's plan and their own credentials, over HTTP.

``GET /api/plan`` tells the signed-in user what their plan is, what it lets them
bring (own keys, a ChatGPT login), what they have connected and what they have
spent. ``PUT``/``DELETE /api/credentials/{kind}`` store and remove a provider
key. A key is checked against its provider before it is kept, and is never
returned: the answer carries only a hint.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Mapping
from typing import Any, Callable, Optional

import httpx
from fastapi import APIRouter, Depends, HTTPException, status
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from core.credentials import (
    PROVIDER_PRESETS,
    allowed_custom_providers,
    safe_endpoint_url,
)
from web_chat.accounts.limits import AttemptLimiter
from web_chat.billing.entitlements import Plans
from web_chat.identity import User
from web_chat.billing.limits import utc_day_start, utc_month_start
from web_chat.vault import Vault, VaultUnavailable

logger = logging.getLogger(__name__)

NO_VAULT = (
    "This server cannot store credentials: the operator has not set GRID_SECRETS_KEY. "
    "Make one with `python -m web_chat.vault new-key`, add GRID_SECRETS_KEY=<key> to .env and restart the server."
)

#: What each provider preset answers when its key is good. OpenRouter's model list
#: is public, so its key is checked on the endpoint that describes the key.
VERIFY_PATHS = {
    "kimi": "/models",
    "kimi-code": "/models",
    "openrouter": "/key",
    "openai": "/models",
    "opencode-go": "/models",
}
LABELS = {
    "kimi": "Kimi (Moonshot AI)",
    "kimi-code": "Kimi Code (Kimi Plus)",
    "openrouter": "OpenRouter",
    "openai": "OpenAI API",
    "opencode-go": "OpenCode Go",
    "chatgpt": "ChatGPT subscription",
}
#: Key checks one user may make per minute.
CHECKS_PER_MINUTE = 10

#: The provider's own words for "the key is fine, the account is not": an empty
#: balance, a suspended account, a plan without the model.
_QUOTA_MARKERS = (
    "insufficient balance",
    "insufficient_quota",
    "exceeded_current_quota",
    "suspended",
    "quota exceeded",
    "credit",
    "billing",
)
_MODEL_MARKERS = ("model_not_found", "model not found", "does not exist", "no access to the model")
_PLAN_MARKERS = ("doesn't have access", "does not have access", "plan does not", "upgrade")


class KeyRejected(Exception):
    """The provider does not know this key: nothing to store."""


class KeyUnusable(Exception):
    """The key is real, but it cannot run the model the systems ask for.

    Carries a machine-readable ``code`` (``quota_exceeded``,
    ``model_unavailable``, ``plan_lacks_model``, ``bad_request``) so the panel
    says what to fix instead of "connected, and nothing works".
    """

    def __init__(self, message: str, code: str = "unusable") -> None:
        super().__init__(message)
        self.code = code


class KeyBody(BaseModel):
    secret: str = Field(min_length=8, max_length=400)


async def verify_key(
    kind: str,
    secret: str,
    transport: Optional[httpx.AsyncBaseTransport] = None,
    *,
    base_url: Optional[str] = None,
    label: Optional[str] = None,
) -> None:
    """Ask the provider whether *secret* is a working key, without running a model.

    The address is the preset's or the operator-configured endpoint passed as
    *base_url* - never one supplied by the user in the same request - and
    redirects are not followed, so the key cannot be sent anywhere else.
    """
    if kind in PROVIDER_PRESETS:
        base = PROVIDER_PRESETS[kind].rstrip("/")
        path = VERIFY_PATHS[kind]
        display = LABELS[kind]
    else:
        if not base_url or not safe_endpoint_url(base_url):
            raise KeyRejected(f"Provider {kind!r} is not an allowed key endpoint.")
        base = str(base_url).strip().rstrip("/")
        path = "/models"
        display = label or kind
    headers = {"Authorization": f"Bearer {secret}"}
    try:
        async with httpx.AsyncClient(timeout=10, follow_redirects=False, trust_env=False, transport=transport) as http:
            response = await http.get(base + path, headers=headers)
            _refusal(kind, response, label=display)
    except httpx.HTTPError as exc:
        raise ConnectionError(f"Could not reach {display} to check the key: {type(exc).__name__}.") from exc


def _text_of(value: Any) -> str:
    """A provider's field as text: a string as it is, anything else rendered."""
    if value is None:
        return ""
    return value.strip() if isinstance(value, str) else str(value)


def _error_of(response: httpx.Response) -> tuple[str, str]:
    """The provider's error ``type``/``code`` and its message, as far as it gives them.

    A provider may answer with something other than the documented
    ``{"error": {"type": ..., "message": ...}}``: a bare list, a plain string,
    ``"error": null``, or numbers where text is expected. None of those may
    crash the check or hide why the key was refused, so every shape is read for
    what it says and an unreadable body falls back to its own (truncated) text.
    """
    try:
        payload = response.json()
    except ValueError:
        return "", response.text[:300]
    if not isinstance(payload, Mapping):
        # Valid JSON that is not an object (a list, a bare string): only its
        # text can be read, exactly as for a body that is not JSON at all.
        return "", response.text[:300]
    error = payload.get("error")
    if isinstance(error, Mapping):
        kind = _text_of(error.get("type")) or _text_of(error.get("code"))
        message = _text_of(error.get("message"))
        if not message:
            message = _text_of(error.get("detail")) or _text_of(error.get("error"))
        return kind, message
    if isinstance(error, str):
        return "", error.strip()
    if error is None:
        # Some gateways put the reason at the top level instead.
        kind = _text_of(payload.get("type")) or _text_of(payload.get("code"))
        return kind, _text_of(payload.get("message"))
    # An error of any other shape (a list of them, a number): its words are
    # still in the body, which is all a refusal needs to be classified.
    return "", response.text[:300]


def _refusal(
    kind: str, response: httpx.Response, model: Optional[str] = None, *, label: Optional[str] = None
) -> None:
    """Raise unless *response* says the key (and, for a probe, the model) works."""
    if response.is_success:
        return
    display = label or LABELS.get(kind, kind)
    error_kind, message = _error_of(response)
    text = f"{error_kind} {message}".lower()
    said = f" {message.strip()}" if message.strip() else ""
    if response.status_code in (401, 403):
        # Kimi Code answers 403 for a key whose plan lacks the model, so the
        # body decides: a refusal of the key itself is not a plan problem.
        if any(marker in text for marker in _PLAN_MARKERS) or "access to the model" in text:
            raise KeyUnusable(
                f"{display} accepted the key, but this plan does not include {model or 'that model'}:{said}",
                code="plan_lacks_model",
            )
        raise KeyRejected(f"{display} did not accept this key.{said}")
    if any(marker in text for marker in _QUOTA_MARKERS):
        raise KeyUnusable(
            f"{display} accepted the key, but the account cannot run {model or 'the model'}:"
            f"{said or ' no balance.'} Top up the account or use a key from a plan that includes it.",
            code="quota_exceeded",
        )
    if any(marker in text for marker in _MODEL_MARKERS):
        raise KeyUnusable(
            f"{display} accepted the key, but has no model '{model}':{said}",
            code="model_unavailable",
        )
    if any(marker in text for marker in _PLAN_MARKERS):
        raise KeyUnusable(
            f"{display} accepted the key, but this plan does not include {model or 'that model'}:{said}",
            code="plan_lacks_model",
        )
    if response.status_code in (400, 404, 422) and model is not None:
        raise KeyUnusable(
            f"{display} accepted the key, but refused a request for {model}:{said or f' HTTP {response.status_code}.'}",
            code="bad_request",
        )
    if response.status_code == 429:
        return  # a real rate limit: the key and the model are fine, try later
    # redirects included: they are never followed
    raise ConnectionError(f"{display} answered {response.status_code} when checking the key.")


def listed(kind: str, stored: Optional[dict], label: Optional[str] = None) -> dict:
    """One provider as the interface sees it: what is connected, never the secret."""
    entry = {"kind": kind, "label": label or LABELS.get(kind, kind), "connected": stored is not None}
    if stored is not None:
        entry.update({key: stored[key] for key in ("hint", "status", "updated_at")})
    return entry


def _custom_providers(plans: Plans) -> dict:
    """Admin-configured custom endpoints allowed to take a user's personal key."""
    try:
        config = plans.config()
        providers = getattr(config, "providers", None)
        if providers is None:
            providers = getattr(getattr(config, "config", None), "providers", None)
        return dict(allowed_custom_providers(providers or {}))
    except Exception:  # noqa: BLE001 - a broken config exposes no custom endpoints
        return {}


def _provider_label(kind: str, spec: Any) -> str:
    if isinstance(spec, Mapping):
        return str(spec.get("label") or spec.get("name") or kind)
    return str(getattr(spec, "label", None) or getattr(spec, "name", "") or kind)


def _provider_base_url(spec: Any) -> str:
    if isinstance(spec, Mapping):
        return str(spec.get("base_url") or "").strip().rstrip("/")
    return str(getattr(spec, "base_url", "") or "").strip().rstrip("/")


def register_credential_routes(
    api: APIRouter,
    current_user: Callable[..., Any],
    *,
    plans: Plans,
    vault: Vault,
    spent_micro: Callable[[str, float], int],
    chatgpt: Optional[Any] = None,
    verify: Optional[Callable[..., Any]] = None,
    clock: Callable[[], float] = time.time,
) -> None:
    checks = AttemptLimiter(limit=CHECKS_PER_MINUTE, window=60)

    def entitlement(user: User):
        return plans.resolve(admin=user.is_admin, tier=user.tier)

    @api.get("/api/plan")
    async def plan(user: User = Depends(current_user)) -> JSONResponse:
        mine = entitlement(user)
        now = clock()
        stored = {row["kind"]: row for row in vault.listing(user.id)}
        kinds = [kind for kind in (*PROVIDER_PRESETS, "chatgpt") if kind in mine.own_credentials]
        entries = [listed(kind, stored.get(kind)) for kind in kinds]
        # Custom OpenAI-compatible endpoints declared by the admin: a user may
        # store a separate key for each one allowed by their plan.
        for kind, spec in _custom_providers(plans).items():
            if kind in PROVIDER_PRESETS or not mine.allows_own(kind, custom=True):
                continue
            entries.append(listed(kind, stored.get(kind), label=_provider_label(kind, spec)))
        return JSONResponse({
            "tier": mine.tier,
            "label": mine.label or mine.tier,
            "models": list(mine.models),
            "limits": mine.limits.model_dump(),
            "spent": {
                "day_usd": spent_micro(user.id, utc_day_start(now)) / 1_000_000,
                "month_usd": spent_micro(user.id, utc_month_start(now)) / 1_000_000,
            },
            "vault_enabled": vault.enabled,
            "credentials": entries,
            "chatgpt_available": chatgpt is not None and "chatgpt" in mine.own_credentials,
        })

    @api.put("/api/credentials/{kind}")
    async def store_key(kind: str, body: KeyBody, user: User = Depends(current_user)) -> JSONResponse:
        mine = entitlement(user)
        custom = _custom_providers(plans) if kind not in PROVIDER_PRESETS else {}
        custom_spec = custom.get(kind)
        if kind in PROVIDER_PRESETS:
            allowed = kind in mine.own_credentials
        else:
            allowed = custom_spec is not None and mine.allows_own(kind, custom=True)
        if not allowed:
            raise HTTPException(status.HTTP_403_FORBIDDEN, "Your plan does not take your own key for this provider.")
        base_url = _provider_base_url(custom_spec) if custom_spec is not None else None
        label = _provider_label(kind, custom_spec) if custom_spec is not None else None
        if not vault.enabled:
            raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, NO_VAULT)
        if checks.retry_after(user.id):
            raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, "Too many key checks. Wait a minute.")
        checks.fail(user.id)  # every check counts, good or bad
        secret = body.secret.strip()
        try:
            if custom_spec is not None:
                if verify is not None:
                    await verify(kind, secret)
                else:
                    await verify_key(kind, secret, base_url=base_url, label=label)
            else:
                await (verify or verify_key)(kind, secret)
        except KeyRejected as exc:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from None
        except KeyUnusable as exc:
            # Typed: the panel shows what to fix, and the key is not stored as
            # if it worked - a dead account must not look like a connection.
            return JSONResponse(
                status_code=status.HTTP_402_PAYMENT_REQUIRED,
                content={"detail": str(exc), "code": exc.code},
            )
        except ConnectionError as exc:
            raise HTTPException(status.HTTP_502_BAD_GATEWAY, str(exc)) from None
        try:
            allowed_kinds = (kind,) if custom_spec is not None else ()
            hint = await asyncio.to_thread(
                vault.put_api_key, user.id, kind, secret, allowed_kinds=allowed_kinds
            )
        except VaultUnavailable as exc:
            raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, str(exc)) from None
        return JSONResponse({"kind": kind, "connected": True, "hint": hint, "status": "ok"})

    @api.delete("/api/credentials/{kind}")
    async def remove_credential(kind: str, user: User = Depends(current_user)) -> JSONResponse:
        if kind == "chatgpt" and chatgpt is not None:
            kept = vault.state(user.id, kind)
            if kept is not None:
                await chatgpt.disconnect(kept)  # the stored copy goes either way
        if not vault.delete(user.id, kind):
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Nothing stored for that provider.")
        return JSONResponse({"kind": kind, "connected": False})
