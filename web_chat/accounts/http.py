"""Accounts over HTTP: the session cookie, sign-in and sign-up, and the admin API.

:class:`SessionAuth` is the server's ``Identify`` when it has accounts: the
user of a request is the one whose session the ``grid_session`` cookie opens.
The cookie is ``HttpOnly`` (page scripts cannot read it), ``SameSite=Lax`` and,
over HTTPS, ``Secure``.

Routes::

    POST /api/auth/login      {username, password}          -> sets the cookie
    POST /api/auth/register   {invite, username, password}  -> sets the cookie
    POST /api/auth/logout                                    -> clears it
    GET  /api/auth/me
    GET  /api/auth/usage
    POST /api/auth/password   {current, new}

    GET    /api/admin/users              (admins)
    PATCH  /api/admin/users/{id}         {disabled?, role?}
    GET    /api/admin/credential-kinds
    GET    /api/admin/invites
    POST   /api/admin/invites            {role, days, note, credential_kind?, credential_secret?}  -> the code, once
    DELETE /api/admin/invites/{id}

Sign-in and sign-up are rate limited (web_chat.accounts.limits). Hashing a
password takes tens of milliseconds of CPU, so it runs in a worker thread.
"""

from __future__ import annotations

import asyncio
from typing import Any, Awaitable, Callable, Collection, Literal, Optional

from fastapi import APIRouter, Depends, FastAPI, HTTPException, Request, Response, status
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from starlette.requests import HTTPConnection

from web_chat.accounts.limits import AttemptLimiter
from web_chat.accounts.passwords import MAX_LENGTH, WeakPassword
from web_chat.accounts.service import (
    SESSION_MAX_AGE,
    AccountError,
    Accounts,
    SessionRevoked,
    SignInFailed,
    provider_kinds,
)
from web_chat.accounts.services import all_services
from web_chat.identity import Role, User, admins_only
from web_chat.security import OriginGuard, refusal

COOKIE = "grid_session"

#: Failed sign-ins allowed per username and address, and per address, in the window.
PER_ACCOUNT_LIMIT = 5
PER_ADDRESS_LIMIT = 30
LIMIT_WINDOW = 15 * 60


class Credentials(BaseModel):
    username: str = Field(max_length=64)
    password: str = Field(max_length=MAX_LENGTH)


class Registration(Credentials):
    invite: str = Field(min_length=1, max_length=128)


class PasswordChange(BaseModel):
    current: str = Field(max_length=MAX_LENGTH)
    new: str = Field(max_length=MAX_LENGTH)


class UserUpdate(BaseModel):
    disabled: Optional[bool] = None
    role: Optional[Literal["admin", "user"]] = None
    #: A tier of the server's config; "" returns the user to the default tier.
    tier: Optional[str] = Field(default=None, max_length=32)


class PasswordResetBody(BaseModel):
    code: str = Field(min_length=1, max_length=256)
    password: str = Field(max_length=MAX_LENGTH)


class InviteRequest(BaseModel):
    role: Literal["admin", "user", "tester"] = "user"
    #: Тип аккаунта: "tester" (не админ, role остаётся user) или "".
    account_type: Literal["", "tester"] = ""
    #: Служебные назначения tester: embeddings, policy_decisions, stt, tts.
    services: list[str] = Field(default_factory=list, max_length=4)
    tier: str = Field(default="", max_length=32)
    days: float = Field(default=7, gt=0, le=90)
    note: str = Field(default="", max_length=200)
    #: A provider key handed to the invited person, sealed at once and put into
    #: their vault when they join (web_chat.vault); both fields or neither.
    credential_kind: str = Field(default="", max_length=32)
    credential_secret: str = Field(default="", max_length=400)


def user_payload(user: User) -> dict[str, Any]:
    return {
        "id": user.id,
        "username": user.username,
        "role": user.role,
        "tier": user.tier,
        "account_type": user.account_type,
        "is_tester": user.is_tester,
        "is_admin": user.is_admin,
        "services": list(user.services),
    }


def usage_payload(accounts: Accounts, user: User) -> dict[str, Any]:
    """The user's own use of this server: today's and all-time turns and tokens."""
    return {
        "today": accounts.usage_today(user.id),
        "total": accounts.usage_totals(user.id),
        "services": accounts.service_usage(user.id),
    }


class SessionAuth:
    """Identifies users by their session cookie and serves the account routes."""

    def __init__(
        self,
        accounts: Accounts,
        *,
        secure_cookies: Optional[bool] = None,
        limiter_factory: Callable[..., AttemptLimiter] = AttemptLimiter,
        tiers: Optional[Callable[[], Collection[str]]] = None,
        verify_key: Optional[Callable[[str, str], Awaitable[None]]] = None,
    ) -> None:
        """``secure_cookies`` None marks the cookie Secure exactly when the
        request came over HTTPS. ``tiers`` lists the tier names the server's
        config defines; admins may assign only those. ``verify_key(kind, secret)``
        asks the provider whether a key an invite hands over works
        (web_chat.credentials_api.verify_key); without it the key is sealed
        unverified - a server that cannot reach the internet keeps working."""
        self.accounts = accounts
        self._tiers = tiers
        self._verify_key = verify_key
        self._secure_cookies = secure_cookies
        self._per_account = limiter_factory(limit=PER_ACCOUNT_LIMIT, window=LIMIT_WINDOW)
        self._per_address = limiter_factory(limit=PER_ADDRESS_LIMIT, window=LIMIT_WINDOW)

    def tier_names(self) -> list[str]:
        return sorted(self._tiers()) if self._tiers is not None else []

    def _check_tier(self, tier: str) -> None:
        if tier and self._tiers is not None and tier not in self._tiers():
            raise AccountError(f"Unknown tier {tier!r}. Defined: {', '.join(self.tier_names()) or 'none'}.")

    async def _check_invite_key(self, kind: str, secret: str) -> str:
        """Check a key an invite hands over; the note the admin's answer carries.

        A provider that says no is a refusal. A provider that cannot be reached
        or answers oddly is not: the invite is still made, and the answer says
        the key was not checked - an operator without internet is not stuck.
        """
        from core.credentials import PROVIDER_PRESETS

        if not kind and not secret:
            return ""
        if not kind or not secret:
            raise AccountError("An invite's key needs both its provider and the key itself.")
        if kind not in PROVIDER_PRESETS:
            raise AccountError(f"Unknown provider {kind!r}.")
        if self._verify_key is None:
            return ""
        try:
            await self._verify_key(kind, secret)
        except AccountError:
            raise
        except Exception as exc:  # noqa: BLE001 - KeyRejected, KeyUnusable, httpx errors alike
            name = type(exc).__name__
            if name in {"KeyRejected", "KeyUnusable"}:
                raise AccountError(str(exc) or "The provider does not accept this key.") from None
            return "the key was not checked: the provider could not be reached"
        return "the key works"
    # -- identification --------------------------------------------------------------
    def user_of(self, connection: HTTPConnection) -> Optional[User]:
        """The signed-in user of *connection*, or None."""
        token = connection.cookies.get(COOKIE)
        return self.accounts.user_for_session(token) if token else None

    async def identify(self, connection: HTTPConnection) -> User:
        user = self.user_of(connection)
        if user is None:
            raise refusal(connection, status.HTTP_401_UNAUTHORIZED, "Sign in to continue")
        return user

    def maintain(self) -> None:
        """Periodic upkeep: expired sessions and stale failure counts go."""
        self.accounts.purge_expired_sessions()
        self.accounts.purge_expired_password_resets()
        self._per_account.prune()
        self._per_address.prune()

    def revalidator(self, connection: HTTPConnection) -> Callable[[], Awaitable[User]]:
        """A callable that asks again whether *connection* is still signed in.

        A websocket is identified once, at its handshake, but it can stay open
        for days. This reads the same cookie again on every call, so a session
        ended by sign-out, expiry, disabling the account or a role/password
        change stops the socket. Raises :class:`SessionRevoked` when the
        cookie opens no session (or a disabled account).
        """

        async def authorize() -> User:
            user = self.user_of(connection)
            if user is None:
                raise SessionRevoked("The session ended")
            return user

        return authorize

    # -- cookie ----------------------------------------------------------------------
    def _set_cookie(self, request: Request, response: Response, token: str) -> None:
        secure = self._secure_cookies if self._secure_cookies is not None else request.url.scheme == "https"
        response.set_cookie(
            COOKIE, token, max_age=SESSION_MAX_AGE, httponly=True, samesite="lax", secure=secure, path="/"
        )

    @staticmethod
    def _clear_cookie(response: Response) -> None:
        response.delete_cookie(COOKIE, path="/", httponly=True, samesite="lax")

    # -- rate limits -----------------------------------------------------------------
    def _limit_keys(self, request: Request, username: str) -> tuple[str, str]:
        address = request.client.host if request.client else "unknown"
        return f"{address}|{username.casefold()}", address

    def _refuse_when_limited(self, keys: tuple[str, str]) -> None:
        wait = max(self._per_account.retry_after(keys[0]), self._per_address.retry_after(keys[1]))
        if wait > 0:
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail="Too many failed attempts. Try again later.",
                headers={"Retry-After": str(int(wait) + 1)},
            )

    def _failed(self, keys: tuple[str, str]) -> None:
        self._per_account.fail(keys[0])
        self._per_address.fail(keys[1])

    # -- routes ----------------------------------------------------------------------
    def register_routes(self, app: FastAPI, *, guard: OriginGuard, current_user: Callable[..., Any]) -> None:
        """Add the auth and admin routes. *current_user* identifies the caller
        (the server's dependency, origin check included)."""

        async def same_site(request: Request) -> None:
            guard.check(request)

        admin = admins_only(current_user)

        public = APIRouter(prefix="/api/auth", dependencies=[Depends(same_site)])
        signed_in = APIRouter(prefix="/api/auth", dependencies=[Depends(current_user)])
        admins = APIRouter(prefix="/api/admin", dependencies=[Depends(admin)])

        @public.post("/login")
        async def login(body: Credentials, request: Request) -> JSONResponse:
            keys = self._limit_keys(request, body.username)
            self._refuse_when_limited(keys)
            try:
                user, token = await asyncio.to_thread(self.accounts.sign_in, body.username, body.password)
            except SignInFailed as exc:
                self._failed(keys)
                raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail=str(exc)) from None
            self._per_account.forget(keys[0])
            response = JSONResponse(user_payload(user))
            self._set_cookie(request, response, token)
            return response

        @public.post("/register")
        async def register(body: Registration, request: Request) -> JSONResponse:
            keys = self._limit_keys(request, body.username)
            self._refuse_when_limited(keys)
            try:
                user = await asyncio.to_thread(self.accounts.register, body.invite, body.username, body.password)
            except (AccountError, WeakPassword) as exc:
                self._failed(keys)
                raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from None
            response = JSONResponse(user_payload(user), status_code=status.HTTP_201_CREATED)
            self._set_cookie(request, response, self.accounts.open_session(user.id))
            return response

        @public.post("/logout")
        async def logout(request: Request) -> JSONResponse:
            token = request.cookies.get(COOKIE)
            if token:
                self.accounts.sign_out(token)
            response = JSONResponse({"ok": True})
            self._clear_cookie(response)
            return response

        @signed_in.get("/me")
        async def me(user: User = Depends(current_user)) -> JSONResponse:
            return JSONResponse({**user_payload(user), "usage": usage_payload(self.accounts, user)})

        @signed_in.get("/usage")
        async def usage(user: User = Depends(current_user)) -> JSONResponse:
            """The signed-in user's own stats; refreshed by the client after every turn."""
            return JSONResponse(usage_payload(self.accounts, user))

        @signed_in.post("/password")
        async def change_password(
            body: PasswordChange, request: Request, user: User = Depends(current_user)
        ) -> JSONResponse:
            token = request.cookies.get(COOKIE, "")
            try:
                await asyncio.to_thread(self.accounts.change_password, user, body.current, body.new, token=token)
            except (AccountError, WeakPassword) as exc:
                raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from None
            return JSONResponse({"ok": True})

        @public.post("/reset-password")
        async def reset_password(body: PasswordResetBody, request: Request) -> JSONResponse:
            """Одноразовая смена пароля по коду/ссылке; все сессии отзываются."""
            address = request.client.host if request.client else "unknown"
            keys = (f"{address}|reset|{body.code[:16]}", address)
            self._refuse_when_limited(keys)
            try:
                await asyncio.to_thread(self.accounts.reset_password, body.code, body.password)
            except (AccountError, WeakPassword) as exc:
                self._failed(keys)
                raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from None
            self._per_account.forget(keys[0])
            response = JSONResponse({"ok": True})
            self._clear_cookie(response)
            return response

        @admins.get("/users")
        async def list_users() -> JSONResponse:
            return JSONResponse([account.to_dict() for account in self.accounts.accounts()])

        @admins.patch("/users/{user_id}")
        async def update_user(user_id: str, body: UserUpdate, actor: User = Depends(admin)) -> JSONResponse:
            try:
                if body.role is not None:
                    self.accounts.set_role(actor, user_id, body.role)
                if body.tier is not None:
                    self._check_tier(body.tier)
                    self.accounts.set_tier(user_id, body.tier)
                if body.disabled is not None:
                    self.accounts.set_disabled(actor, user_id, body.disabled)
            except AccountError as exc:
                raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from None
            return JSONResponse({"ok": True})

        @admins.get("/tiers")
        async def list_tiers() -> JSONResponse:
            """The plans an admin may put a user or an invite on; empty when the config defines none."""
            return JSONResponse({"tiers": self.tier_names()})

        @admins.get("/services")
        async def list_services() -> JSONResponse:
            """Четыре служебных назначения tester для формы инвайта."""
            return JSONResponse({"services": all_services()})

        @admins.get("/invites")
        async def list_invites() -> JSONResponse:
            return JSONResponse([invite.to_dict() for invite in self.accounts.invites()])

        @admins.get("/credential-kinds")
        async def credential_kinds() -> JSONResponse:
            """The providers an invite's key may be for: kind -> the name a person sees."""
            return JSONResponse({"kinds": provider_kinds()})

        @admins.post("/invites")
        async def create_invite(body: InviteRequest, actor: User = Depends(admin)) -> JSONResponse:
            role: Role = "user" if body.role == "tester" else body.role
            account_type = "tester" if body.role == "tester" else body.account_type
            note = ""
            try:
                self._check_tier(body.tier)
                note = await self._check_invite_key(body.credential_kind, body.credential_secret)
                code, invite = self.accounts.create_invite(
                    actor,
                    role=role,
                    account_type=account_type,
                    services=body.services,
                    tier=body.tier,
                    ttl=body.days * 86400,
                    note=body.note,
                    credential_kind=body.credential_kind,
                    credential_secret=body.credential_secret,
                )
            except AccountError as exc:
                raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from None
            return JSONResponse(
                {**invite.to_dict(), "code": code, "credential_note": note},
                status_code=status.HTTP_201_CREATED,
            )

        @admins.delete("/invites/{invite_id}")
        async def revoke_invite(invite_id: str) -> JSONResponse:
            if not self.accounts.revoke_invite(invite_id):
                raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="No unused invite by that id")
            return JSONResponse({"ok": True})

        @admins.post("/users/{user_id}/password-reset")
        async def create_password_reset(user_id: str, actor: User = Depends(admin)) -> JSONResponse:
            """Одноразовая ссылка/код восстановления на 30 дней; код показывается один раз."""
            try:
                code, reset = await asyncio.to_thread(
                    self.accounts.request_password_reset, actor, user_id
                )
            except AccountError as exc:
                raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from None
            return JSONResponse(
                {**reset.to_dict(), "code": code, "link": f"/login#reset={code}"},
                status_code=status.HTTP_201_CREATED,
            )

        for router in (public, signed_in, admins):
            app.include_router(router)
