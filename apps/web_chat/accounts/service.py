"""Accounts: who may sign in, for how long, and who may admit whom.

The rules, all in one place:

- A user joins only with an invite, which an admin makes (or the operator,
  from the command line: ``grid-web-chat accounts``). The invite fixes the new
  user's role and plan (tier), expires, and admits one person: spending it and creating the
  user are one transaction.
- Signing in gives a session token, kept by the browser in a cookie. A
  session lasts :data:`SESSION_IDLE` past its last use and never more than
  :data:`SESSION_MAX_AGE` in all. Signing out, a password change, disabling the
  user or a role change ends sessions at once: the next request finds none,
  and a chat or device socket revalidates the session it opened with before
  acting (see :meth:`web_chat.accounts.http.SessionAuth.revalidator`).
- A failed sign-in says only that the name or the password is wrong, and a
  missing user costs the same time as a wrong password.
- The server always keeps an active admin: the last one cannot be disabled or
  demoted.

Every method is synchronous and quick apart from password hashing (tens of
milliseconds of CPU); the HTTP layer runs those off the event loop.
"""

from __future__ import annotations

import re
import sqlite3
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Callable, Iterable, Optional

from web_chat.accounts import passwords, tokens
from web_chat.accounts.services import (
    TESTER,
    decode_services,
    encode_services,
    parse_services,
)
from web_chat.accounts.store import AccountStore, InviteRecord, UserRecord
from web_chat.identity import ROLES, Role, User

SESSION_IDLE = 14 * 24 * 3600
SESSION_MAX_AGE = 90 * 24 * 3600
#: A session's expiry moves on at most this often, so reads rarely write.
SESSION_TOUCH_INTERVAL = 3600
INVITE_TTL = 7 * 24 * 3600
MAX_INVITE_TTL = 90 * 24 * 3600
#: Одноразовое восстановление пароля живёт не дольше 30 дней.
PASSWORD_RESET_TTL = 30 * 24 * 3600
#: A key handed over with an invite is sealed under this name and nothing else.
INVITE_BINDING = "invite"
#: A key shorter than this says nothing of itself in a hint.
MIN_SECRET_FOR_HINT = 12

USERNAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{2,31}")
#: A tier is named in the server's config; here only its spelling is checked.
TIER = re.compile(r"[a-z][a-z0-9_-]{0,31}")


class AccountError(ValueError):
    """A request the rules refuse; the message is safe to show the user."""


class SignInFailed(AccountError):
    pass


class SessionRevoked(Exception):
    """The session a long-lived socket was opened with no longer identifies a user.

    Raised by a revalidation callable (see
    :meth:`web_chat.accounts.http.SessionAuth.revalidator`) when the cookie
    that opened a socket opens no session any more: it was signed out,
    expired, or ended by disabling the account, a role or a password change.
    The socket is then closed with ``1008`` instead of acting on the user's
    behalf.
    """


@dataclass(frozen=True)
class Invite:
    """An invite as an admin sees it; the code itself is shown only once."""

    id: str
    role: Role
    tier: str
    note: str
    created_at: float
    expires_at: float
    used_by: Optional[str]
    used_at: Optional[float]
    #: The provider preset of the key the invite hands over; "" for none.
    credential_kind: str = ""
    #: What may be said about that key: its kind and last characters, never the secret.
    credential_hint: str = ""
    #: Тип аккаунта приглашённого: "" или "tester".
    account_type: str = ""
    #: Служебные назначения, выданные админом (только для tester).
    services: tuple[str, ...] = ()

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "role": self.role,
            "tier": self.tier,
            "note": self.note,
            "created_at": self.created_at,
            "expires_at": self.expires_at,
            "used_by": self.used_by,
            "used_at": self.used_at,
            "credential_kind": self.credential_kind,
            "credential_hint": self.credential_hint,
            "account_type": self.account_type,
            "services": list(self.services),
        }


@dataclass(frozen=True)
class Account:
    """A user as an admin sees it."""

    user: User
    disabled: bool
    created_at: float
    turns_today: int = 0
    tokens_today: int = 0
    account_type: str = ""
    services: tuple[str, ...] = ()

    def to_dict(self) -> dict:
        return {
            "id": self.user.id,
            "username": self.user.username,
            "role": self.user.role,
            "tier": self.user.tier,
            "disabled": self.disabled,
            "created_at": self.created_at,
            "turns_today": self.turns_today,
            "tokens_today": self.tokens_today,
            "account_type": self.account_type,
            "services": list(self.services),
        }


@dataclass(frozen=True)
class PasswordReset:
    """Выданная админом ссылка/код восстановления; сам код показывается один раз."""

    user_id: str
    created_at: float
    expires_at: float

    def to_dict(self) -> dict:
        return {
            "user_id": self.user_id,
            "created_at": self.created_at,
            "expires_at": self.expires_at,
        }


def check_tier(tier: str) -> str:
    """The tier as stored ("" is the server's default), or AccountError."""
    if tier and not TIER.fullmatch(tier):
        raise AccountError("A tier name is lowercase letters, digits, '_' or '-', starting with a letter.")
    return tier


def check_account_type(account_type: str) -> str:
    """Тип аккаунта: "" или "tester". Tester — не роль, а отдельное поле при role=user."""
    value = (account_type or "").strip().lower()
    if value in ("", "user"):
        return ""
    if value == TESTER:
        return TESTER
    raise AccountError(f"Unknown account type {account_type!r}: use tester or leave empty.")


def check_services(services: Iterable[str], *, account_type: str) -> tuple[str, ...]:
    """Служебные назначения: только tester; иначе AccountError."""
    try:
        cleaned = parse_services(services)
    except ValueError as exc:
        raise AccountError(str(exc)) from None
    if cleaned and account_type != TESTER:
        raise AccountError("Service assignments are available only to tester accounts.")
    return cleaned


def check_username(username: str) -> str:
    """The username as stored, or AccountError saying what is wrong with it."""
    if not USERNAME.fullmatch(username):
        raise AccountError(
            "A username is 3-32 characters: letters, digits, '_', '.' or '-', starting with a letter or digit."
        )
    return username


def provider_kinds() -> dict:
    """The provider presets a key may be for: kind -> the name a person sees."""
    from core.credentials import PROVIDER_PRESETS
    from web_chat.credentials_api import LABELS

    return {kind: LABELS.get(kind, kind) for kind in PROVIDER_PRESETS}


def credential_hint(kind: str, secret: str) -> str:
    """What an admin's list says about a handed-over key: the preset and the last characters."""
    from web_chat.credentials_api import LABELS

    label = LABELS.get(kind, kind)
    return f"{label} · …{secret[-4:]}" if len(secret) >= MIN_SECRET_FOR_HINT else label


def _invite_binding(invite_id: str, kind: str) -> str:
    """The vault binding of an invite's key: that invite, that kind, and no other."""
    return f"{INVITE_BINDING}:{invite_id}|{kind}"


def _check_invite_credential(kind: str, secret: str) -> tuple[str, str]:
    """The (kind, secret) an invite may carry: both or neither, a known preset, a plausible key."""
    kind, secret = (kind or "").strip(), secret or ""
    if not kind and not secret:
        return "", ""
    if not kind or not secret:
        raise AccountError("An invite's key needs both its provider and the key itself.")
    from core.credentials import PROVIDER_PRESETS

    if kind not in PROVIDER_PRESETS:
        raise AccountError(f"Unknown provider {kind!r}: choose one of {', '.join(sorted(PROVIDER_PRESETS))}.")
    if len(secret) < 8 or len(secret) > 400:
        raise AccountError("A provider key is 8-400 characters.")
    if any(char.isspace() for char in secret):
        raise AccountError("A provider key holds no spaces.")
    return kind, secret


class Accounts:
    """The accounts service over an :class:`AccountStore`."""

    def __init__(
        self,
        store: AccountStore,
        *,
        vault: Optional[object] = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        """``vault`` (web_chat.vault.Vault) keeps the keys an invite hands over and
        receives them when the invited person joins; without it, an invite may
        carry no key."""
        self._store = store
        self._vault = vault
        self._clock = clock

    @property
    def store(self) -> AccountStore:
        """The accounts database, for what lives beside the accounts (web_chat.vault)."""
        return self._store

    @property
    def vault(self) -> Optional[object]:
        """The vault keys are sealed in, if this server has one."""
        return self._vault

    # -- users ---------------------------------------------------------------------
    def create_user(self, username: str, password: str, role: Role = "user", tier: str = "",
                    account_type: str = "", services: Iterable[str] = ()) -> User:
        """Create a user directly: the operator's bootstrap and tests."""
        if str(role) == "tester":
            role, account_type = "user", "tester"
        account_type = check_account_type(account_type)
        if role == "admin" and account_type:
            raise AccountError("An admin account cannot be a tester.")
        services = check_services(services, account_type=account_type)
        password_hash = self._new_password_hash(username, password)
        with self._store.transaction():
            return self._add_user(username, password_hash, role, tier, account_type, services)

    @staticmethod
    def _new_password_hash(username: str, password: str) -> str:
        """Check a new user's name and password, then hash - outside any transaction,
        so the slow hash never holds the database."""
        passwords.check_strength(password, username=check_username(username))
        return passwords.hash_password(password)

    def _add_user(self, username: str, password_hash: str, role: Role, tier: str = "",
                  account_type: str = "", services: Iterable[str] = ()) -> User:
        if str(role) == "tester":
            role, account_type = "user", "tester"
        if role not in ROLES:
            raise AccountError(f"Unknown role {role!r}.")
        account_type = check_account_type(account_type)
        if role == "admin" and account_type:
            raise AccountError("An admin account cannot be a tester.")
        services = check_services(services, account_type=account_type)
        user = User(
            id=uuid.uuid4().hex,
            username=check_username(username),
            role=role,
            tier=check_tier(tier),
            account_type=account_type,
            services=services,
        )
        try:
            self._store.add_user(
                user, password_hash, self._clock(),
                account_type=account_type, services=services,
            )
        except sqlite3.IntegrityError:
            raise AccountError("That username is taken.") from None
        return user

    def find_user(self, username: str) -> Optional[User]:
        """The user called *username* (any case), or None."""
        record = self._store.user_by_name(username) if USERNAME.fullmatch(username) else None
        return record.user if record else None

    def user(self, user_id: str) -> Optional[User]:
        """The user with id *user_id*, or None."""
        record = self._store.user_by_id(user_id)
        return record.user if record else None

    def tier_of(self, user_id: str) -> str:
        """The tier the user is on now ("" for the server's default); read fresh,
        so an admin's change applies to the user's next turn."""
        record = self._store.user_by_id(user_id)
        return record.user.tier if record else ""

    def services_of(self, user_id: str) -> tuple[str, ...]:
        """Служебные назначения пользователя, прочитанные из БД (только tester)."""
        record = self._store.user_by_id(user_id)
        if record is None or not record.user.is_tester:
            return ()
        return record.services

    def has_service(self, user_id: str, service: str) -> bool:
        """Выдано ли пользователю конкретное служебное назначение."""
        from web_chat.accounts.services import normalize_service
        name = normalize_service(service)
        return name is not None and name in self.services_of(user_id)

    def has_users(self) -> bool:
        return self._store.count_users() > 0

    # -- the one-time early-version notice -----------------------------------------
    def early_notice_seen(self, user_id: str) -> bool:
        """Whether the user has already seen the one-time early-version notice."""
        return self._store.early_notice_seen(user_id)

    def mark_early_notice_seen(self, user_id: str) -> None:
        """Record that the user saw the notice; a second call changes nothing."""
        self._store.mark_early_notice_seen(user_id, self._clock())

    def accounts(self) -> list[Account]:
        day = self._today()
        turns = self._store.turns_by_user(day)
        tokens = self._store.tokens_by_user(day)
        return [
            Account(
                r.user, r.disabled, r.created_at,
                turns.get(r.user.id, 0), tokens.get(r.user.id, 0),
                r.account_type, r.services,
            )
            for r in self._store.users()
        ]

    # -- usage ---------------------------------------------------------------------
    def count_turn(self, user_id: str, limit: Optional[int]) -> bool:
        """Count a turn the user starts now, unless the day's *limit* is reached;
        whether it was counted (and may start). Days are UTC."""
        return self._store.count_turn(user_id, self._today(), limit)

    def turns_today(self, user_id: str) -> int:
        return self._store.turns_on(user_id, self._today())

    def count_tokens(self, user_id: str, tokens_in: int, tokens_out: int) -> None:
        """Add a finished turn's tokens (input and output) to the user's day."""
        self._store.add_tokens(user_id, self._today(), tokens_in, tokens_out)

    def usage_history(self) -> list[dict]:
        return self._store.usage_history()

    def tokens_today(self, user_id: str) -> int:
        return self._store.tokens_on(user_id, self._today())

    def usage_today(self, user_id: str) -> dict[str, int]:
        """The user's day so far: turns started and tokens spent (input, output)."""
        turns, tokens_in, tokens_out = self._store.usage_on(user_id, self._today())
        return {"turns": turns, "tokens_in": tokens_in, "tokens_out": tokens_out}

    def usage_totals(self, user_id: str) -> dict[str, int]:
        """The user's all-time turns started and tokens spent (input, output)."""
        turns, tokens_in, tokens_out = self._store.usage_totals(user_id)
        return {"turns": turns, "tokens_in": tokens_in, "tokens_out": tokens_out}

    def _today(self) -> str:
        return datetime.fromtimestamp(self._clock(), timezone.utc).date().isoformat()

    def set_disabled(self, actor: User, user_id: str, disabled: bool) -> None:
        """Disable or re-enable a user; disabling ends the user's sessions."""
        if disabled and user_id == actor.id:
            raise AccountError("You cannot disable your own account.")
        with self._store.transaction():
            record = self._existing(user_id)
            if disabled and record.user.is_admin and not record.disabled:
                self._keep_an_admin()
            self._store.set_disabled(user_id, disabled)
            if disabled:
                self._store.delete_sessions_of(user_id)

    def set_role(self, actor: User, user_id: str, role: Role) -> None:
        """Change a user's role; the user signs in again with it."""
        if role not in ROLES:
            raise AccountError(f"Unknown role {role!r}.")
        with self._store.transaction():
            record = self._existing(user_id)
            if record.user.role == role:
                return
            if record.user.is_admin and not record.disabled:
                self._keep_an_admin()
            self._store.set_role(user_id, role)
            if role == "admin":
                # Админ не может быть tester: тип и назначения снимаются.
                self._store.set_account_type(user_id, "")
                self._store.set_services(user_id, ())
            self._store.delete_sessions_of(user_id)

    def set_tier(self, user_id: str, tier: str) -> None:
        """Move a user to another plan ("" returns them to the server's default)."""
        check_tier(tier)
        with self._store.transaction():
            self._existing(user_id)
            self._store.set_tier(user_id, tier)

    def _keep_an_admin(self) -> None:
        if self._store.count_active_admins() <= 1:
            raise AccountError("The server needs at least one active admin.")

    def _existing(self, user_id: str) -> UserRecord:
        record = self._store.user_by_id(user_id)
        if record is None:
            raise AccountError("No such user.")
        return record

    # -- invites -------------------------------------------------------------------
    def create_invite(
        self,
        created_by: Optional[User],
        *,
        role: Role = "user",
        tier: str = "",
        ttl: float = INVITE_TTL,
        note: str = "",
        credential_kind: str = "",
        credential_secret: str = "",
        account_type: str = "",
        services: Iterable[str] = (),
    ) -> tuple[str, Invite]:
        """A new invite: (the code to hand over, the invite as listed).

        ``credential_kind``/``credential_secret`` hand the invited person a
        provider key: it is sealed now, under the invite, and put into the new
        user's vault when they join. The secret is never stored in the clear and
        never read back.
        """
        if str(role) == "tester":
            role, account_type = "user", "tester"
        if role not in ROLES:
            raise AccountError(f"Unknown role {role!r}.")
        account_type = check_account_type(account_type)
        if role == "admin" and account_type:
            raise AccountError("An admin account cannot be a tester.")
        services = check_services(services, account_type=account_type)
        if not 0 < ttl <= MAX_INVITE_TTL:
            raise AccountError(f"An invite lasts between a second and {MAX_INVITE_TTL // 86400} days.")
        credential_kind, credential_secret = _check_invite_credential(credential_kind, credential_secret)
        invite_id = uuid.uuid4().hex
        sealed = None
        hint = ""
        if credential_kind:
            vault = self._vault
            if vault is None or not getattr(vault, "enabled", False):
                raise AccountError(
                    "This server cannot store credentials: the operator has not set GRID_SECRETS_KEY. "
                    "Create the invite without a key."
                )
            sealed = vault.seal_for(_invite_binding(invite_id, credential_kind), {
                "type": "api_key",
                "secret": credential_secret,
            })
            hint = credential_hint(credential_kind, credential_secret)
        now = self._clock()
        record = InviteRecord(
            id=invite_id,
            role=role,
            tier=check_tier(tier),
            note=note.strip()[:200],
            created_by=created_by.id if created_by else None,
            created_at=now,
            expires_at=now + ttl,
            used_by=None,
            used_at=None,
            credential_kind=credential_kind,
            credential_hint=hint,
            credential_sealed=sealed,
            account_type=account_type,
            services=services,
        )
        code = tokens.new_secret()
        self._store.add_invite(record, tokens.digest(code))
        return code, _invite(record)

    def invites(self) -> list[Invite]:
        return [_invite(record) for record in self._store.invites()]

    def revoke_invite(self, invite_id: str) -> bool:
        """Delete an unused invite; False when there is none by that id."""
        return self._store.delete_invite(invite_id)

    def register(self, code: str, username: str, password: str) -> User:
        """Join with an invite: the user is created and the invite spent together.

        A key the invite carries goes into the new user's vault in the same
        transaction: a vault that refuses it leaves no user behind and the invite
        unspent.
        """
        password_hash = self._new_password_hash(username, password)
        with self._store.transaction():
            invite = self._store.invite_by_code(tokens.digest(code))
            if invite is None or invite.used_at is not None or invite.expires_at <= self._clock():
                raise AccountError("This invite is not valid. Ask for a new one.")
            user = self._add_user(
                username, password_hash, invite.role, invite.tier,
                invite.account_type, invite.services,
            )
            if invite.credential_kind:
                self._hand_over_credential(invite, user)
            if not self._store.mark_invite_used(invite.id, user.id, self._clock()):
                raise AccountError("This invite is not valid. Ask for a new one.")
            return user

    def _hand_over_credential(self, invite: InviteRecord, user: User) -> None:
        """Put the invite's sealed key into *user*'s vault; AccountError if it cannot open."""
        vault = self._vault
        if vault is None:
            raise AccountError(
                "This server cannot store credentials: the operator has not set GRID_SECRETS_KEY. "
                "Ask for an invite without a key."
            )
        payload = vault.open_for(_invite_binding(invite.id, invite.credential_kind), invite.credential_sealed)
        secret = (payload or {}).get("secret")
        if not secret:
            raise AccountError(
                "The key this invite carries cannot be opened on this server "
                "(GRID_SECRETS_KEY changed?). Ask the admin for a new invite."
            )
        try:
            vault.put_api_key(user.id, invite.credential_kind, secret)
        except ValueError as exc:  # unknown preset or store refusal
            raise AccountError(f"The key this invite carries cannot be stored: {exc}") from None

    # -- sessions ------------------------------------------------------------------
    def sign_in(self, username: str, password: str) -> tuple[User, str]:
        """(the user, a new session token), or SignInFailed."""
        record = self._store.user_by_name(username) if USERNAME.fullmatch(username) else None
        # A missing user is checked against a dummy hash: same cost, same answer.
        matched = passwords.verify_password(password, record.password_hash if record else passwords.dummy_hash())
        if record is None or not matched:
            raise SignInFailed("Wrong username or password.")
        if record.disabled:
            raise SignInFailed("This account is disabled.")
        if passwords.needs_rehash(record.password_hash):
            self._store.set_password_hash(record.user.id, passwords.hash_password(password))
        return record.user, self.open_session(record.user.id)

    def open_session(self, user_id: str) -> str:
        """A new session token for *user_id*: after sign-in or sign-up."""
        token = tokens.new_secret()
        now = self._clock()
        self._store.add_session(tokens.digest(token), user_id, now, now + SESSION_IDLE)
        return token

    def user_for_session(self, token: str) -> Optional[User]:
        """The signed-in user of *token*, or None when it opens no session."""
        token_hash = tokens.digest(token)
        session = self._store.session(token_hash)
        now = self._clock()
        if session is None:
            return None
        if session.expires_at <= now:
            self._store.delete_session(token_hash)
            return None
        record = self._store.user_by_id(session.user_id)
        if record is None or record.disabled:
            return None
        if now - session.last_seen >= SESSION_TOUCH_INTERVAL:
            expires_at = min(now + SESSION_IDLE, session.created_at + SESSION_MAX_AGE)
            self._store.touch_session(token_hash, now, expires_at)
        return record.user

    def sign_out(self, token: str) -> None:
        self._store.delete_session(tokens.digest(token))

    def change_password(self, user: User, current: str, new: str, *, token: str) -> None:
        """Set a new password; every other session of the user ends."""
        record = self._existing(user.id)
        if not passwords.verify_password(current, record.password_hash):
            raise AccountError("The current password is wrong.")
        passwords.check_strength(new, username=record.user.username)
        new_hash = passwords.hash_password(new)
        with self._store.transaction():
            self._store.set_password_hash(user.id, new_hash)
            self._store.delete_sessions_of(user.id, except_hash=tokens.digest(token))

    # -- one-time password reset ---------------------------------------------------
    def request_password_reset(
        self, actor: User, user_id: str, *, ttl: float = PASSWORD_RESET_TTL
    ) -> tuple[str, PasswordReset]:
        """Админ выдаёт одноразовый код/ссылку восстановления (живёт до 30 дней)."""
        if not actor.is_admin:
            raise AccountError("Only an admin can issue a password reset.")
        if not 0 < ttl <= PASSWORD_RESET_TTL:
            raise AccountError("A password reset lasts between a second and 30 days.")
        record = self._existing(user_id)
        now = self._clock()
        code = tokens.new_secret()
        reset = PasswordReset(user_id=record.user.id, created_at=now, expires_at=now + ttl)
        with self._store.transaction():
            # Прежние неиспользованные ссылки перестают работать.
            self._store.delete_password_resets_of(user_id, only_unused=True)
            self._store.add_password_reset(
                tokens.digest(code), user_id, actor.id, now, now + ttl
            )
        return code, reset

    def reset_password(self, code: str, new_password: str) -> User:
        """Одноразово сменить пароль по коду; все сессии отзываются. Без plaintext."""
        token_hash = tokens.digest(code)
        row = self._store.password_reset(token_hash)
        now = self._clock()
        if row is None or row.used_at is not None or row.expires_at <= now:
            raise AccountError("This password reset link is invalid or has expired. Ask an admin for a new one.")
        record = self._store.user_by_id(row.user_id)
        if record is None:
            raise AccountError("This password reset link is invalid or has expired. Ask an admin for a new one.")
        passwords.check_strength(new_password, username=record.user.username)
        new_hash = passwords.hash_password(new_password)
        with self._store.transaction():
            if not self._store.mark_password_reset_used(token_hash, now):
                raise AccountError("This password reset link has already been used.")
            self._store.set_password_hash(record.user.id, new_hash)
            self._store.delete_sessions_of(record.user.id)
        return record.user

    def purge_expired_password_resets(self) -> int:
        return self._store.delete_expired_password_resets(self._clock())

    # -- separate accounting for tester service calls -------------------------------
    def count_service_usage(self, user_id: str, service: str, *, calls: int = 1,
                            tokens_in: int = 0, tokens_out: int = 0) -> None:
        from web_chat.accounts.services import normalize_service
        name = normalize_service(service)
        if name is None:
            raise AccountError(f"Unknown service {service!r}.")
        self._store.add_service_usage(
            user_id, self._today(), name,
            calls=max(0, int(calls)), tokens_in=max(0, int(tokens_in)), tokens_out=max(0, int(tokens_out)),
        )

    def service_usage(self, user_id: str) -> dict[str, dict[str, int]]:
        """Отдельный учёт служебных вызовов tester по назначениям (всего)."""
        totals: dict[str, dict[str, int]] = {}
        for row in self._store.service_usage(user_id):
            item = totals.setdefault(row["service"], {"calls": 0, "tokens_in": 0, "tokens_out": 0})
            item["calls"] += int(row["calls"])
            item["tokens_in"] += int(row["tokens_in"])
            item["tokens_out"] += int(row["tokens_out"])
        return totals

    def purge_expired_sessions(self) -> int:
        return self._store.delete_expired_sessions(self._clock())


def _invite(record: InviteRecord) -> Invite:
    return Invite(
        id=record.id,
        role=record.role,
        tier=record.tier,
        note=record.note,
        created_at=record.created_at,
        expires_at=record.expires_at,
        used_by=record.used_by,
        used_at=record.used_at,
        credential_kind=record.credential_kind,
        credential_hint=record.credential_hint,
        account_type=record.account_type,
        services=record.services,
    )
