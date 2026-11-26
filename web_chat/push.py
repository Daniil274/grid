"""Web Push: the notification that reaches a phone with Grid's page asleep.

A page can show a system notification only while it runs. A phone freezes the
page the moment the browser goes to the background - iOS at once, Android
after a few minutes - so nothing in the page (a timer, a stream, an event)
notices that an agent finished. The notification has to start on the server,
and the way there is Web Push: the browser is given a subscription, the server
signs a message with the deployment's VAPID key and hands it to the browser's
push service, and the service worker (`web_chat/sw.js`) shows what arrives -
even when the page is not running.

What is stored is one subscription per browser installed on the user's device:
``{endpoint, keys}`` exactly as ``PushSubscription.toJSON()`` gives it. The
endpoint is the identity - subscribing again from the same browser replaces,
never doubles, it.

The VAPID keys are the deployment's (`push/vapid.json` beside the config), not
a user's: they identify this server to the push services, and the browser binds
its subscription to the public half. Losing them means every device has to
subscribe again, so they are written once and kept.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import threading
import time
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any, Callable, Iterable, Optional

logger = logging.getLogger("grid.web_chat.push")

#: The contact the push services may write to; required by the VAPID spec.
VAPID_SUBJECT = os.environ.get("GRID_VAPID_SUBJECT", "mailto:grid@localhost")

#: How much of an answer a notification's body carries.
PREVIEW_CHARS = 160


def _b64url(raw: bytes) -> str:
    import base64

    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def preview(text: Any, limit: int = PREVIEW_CHARS) -> str:
    """The first line of an answer, short enough for a notification."""
    line = " ".join(str(text or "").split())
    return line if len(line) <= limit else f"{line[: limit - 1].rstrip()}…"


# -- keys -------------------------------------------------------------------


class VapidKeyError(RuntimeError):
    """The keys at ``vapid.json`` are there but cannot be used as they are.

    Making a new pair instead would be the quiet disaster: every browser
    subscribed with the old public half, so losing it makes every device go
    silent until it subscribes again - and nothing says why. The file is left
    exactly as it is, to be looked at.
    """


@dataclass(frozen=True)
class VapidKeys:
    """The deployment's signing key: the private half stays on the server."""

    #: base64url of the uncompressed point - what the browser subscribes with.
    public: str
    #: The PEM the sender signs with.
    private: str


def load_vapid_keys(path: Path) -> VapidKeys:
    """The keys kept at *path*, made and written once when there are none.

    A missing file is a deployment nobody has subscribed on yet: a pair is made
    and written, once. A file that exists but cannot be read, is not the record
    of a pair, holds a private key that does not parse, or whose public half
    does not belong to that private key raises :class:`VapidKeyError` - never
    overwriting it. Replacing it silently would strand every existing
    subscription (the browser bound its endpoint to the old public key), which
    is worse than a loud error.
    """
    path = Path(path)
    try:
        stored = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return _make_and_keep_vapid_keys(path)
    except OSError as error:
        raise VapidKeyError(
            f"The VAPID keys at {path} cannot be read ({error}); left untouched."
        ) from error

    try:
        record = json.loads(stored)
    except ValueError as error:
        raise VapidKeyError(
            f"The VAPID keys at {path} are not valid JSON ({error}); left untouched."
        ) from error
    public = record.get("public_key") if isinstance(record, dict) else None
    private = record.get("private_key") if isinstance(record, dict) else None
    if (
        not isinstance(public, str)
        or not public
        or not isinstance(private, str)
        or not private
    ):
        raise VapidKeyError(
            f"The VAPID keys at {path} carry no 'public_key'/'private_key' pair; "
            "left untouched."
        )
    keys = VapidKeys(public=public, private=private)
    _check_vapid_pair(keys, path)
    return keys


def _check_vapid_pair(keys: VapidKeys, path: Path) -> None:
    """Whether the PEM parses and *keys.public* really is its public half."""
    from cryptography.hazmat.primitives import serialization

    try:
        signer = vapid(keys)
    except Exception as error:  # not a P-256 private key, or not a PEM at all
        raise VapidKeyError(
            f"The private key in {path} cannot be read as a P-256 key ({error}); "
            "left untouched."
        ) from error
    point = signer.public_key.public_bytes(
        serialization.Encoding.X962,
        serialization.PublicFormat.UncompressedPoint,
    )
    if _b64url(point) != keys.public:
        raise VapidKeyError(
            f"The public_key in {path} is not the public half of its private_key; "
            "a browser subscribing with it could never decrypt a push. Left untouched."
        )


def _make_and_keep_vapid_keys(path: Path) -> VapidKeys:
    """Write the deployment's first pair at *path*; one made meanwhile wins."""
    keys = _new_vapid_keys()
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(
        f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp"
    )
    temporary.write_text(
        json.dumps({"public_key": keys.public, "private_key": keys.private}, indent=2),
        encoding="utf-8",
    )
    os.chmod(temporary, 0o600)
    try:
        # Not os.replace: two servers starting at once must not overwrite each
        # other's pair - their browsers subscribed with the loser's public key.
        os.link(temporary, path)
    except FileExistsError:
        return load_vapid_keys(path)
    except OSError:
        os.replace(temporary, path)  # a filesystem without hard links
    finally:
        try:
            temporary.unlink()
        except OSError:
            pass
    logger.info("Made the deployment's VAPID keys: %s", path)
    return keys


def _new_vapid_keys() -> VapidKeys:
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec

    private = ec.generate_private_key(ec.SECP256R1())
    pem = private.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode("ascii")
    point = private.public_key().public_bytes(
        serialization.Encoding.X962,
        serialization.PublicFormat.UncompressedPoint,
    )
    return VapidKeys(public=_b64url(point), private=pem)


@lru_cache(maxsize=16)
def _vapid_for_pem(private_pem: str) -> Any:
    """One parsed signer per private key: PEM parsing is not free."""
    from py_vapid import Vapid

    return Vapid.from_pem(private_pem.encode("ascii"))


def vapid(keys: VapidKeys) -> Any:
    """The ``Vapid`` that signs with *keys*, parsed once and shared.

    pywebpush takes either a PEM *string* or a ``Vapid``; a string goes through
    ``Vapid.from_string``, which reads it as base64url DER and dies on a PEM
    with an ASN.1 error ("invalid length"). A parsed instance is the path that
    works.

    One instance is safe to share between threads: ``Vapid.sign`` copies the
    claims and only reads the key. What must stay per call is the *claims*
    dict - pywebpush writes ``aud`` and ``exp`` into it.
    """
    return _vapid_for_pem(keys.private)


# -- subscriptions ----------------------------------------------------------


class PushStore:
    """The subscriptions of one user's browsers, in a small JSON file.

    A phone replaces its subscription from time to time (a reinstall, an
    expired endpoint); the endpoint is the identity, so adding the same one
    again keeps a single record.
    """

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self._lock = threading.Lock()

    def _read(self) -> list[dict[str, Any]]:
        try:
            stored = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return []
        items = stored.get("subscriptions") if isinstance(stored, dict) else stored
        return [item for item in items or [] if isinstance(item, dict) and item.get("endpoint")]

    def _write(self, items: list[dict[str, Any]]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.path.with_name(f".{self.path.name}.{os.getpid()}.tmp")
        temporary.write_text(json.dumps({"subscriptions": items}, indent=2), encoding="utf-8")
        os.chmod(temporary, 0o600)
        os.replace(temporary, self.path)

    def all(self) -> list[dict[str, Any]]:
        with self._lock:
            return self._read()

    def add(self, subscription: dict[str, Any]) -> bool:
        """Keep *subscription*; False when it carries no endpoint."""
        endpoint = subscription.get("endpoint") if isinstance(subscription, dict) else None
        if not isinstance(endpoint, str) or not endpoint:
            return False
        record = {
            "endpoint": endpoint,
            "keys": subscription.get("keys") or {},
            "created_at": time.time(),
        }
        with self._lock:
            items = [item for item in self._read() if item.get("endpoint") != endpoint]
            items.append(record)
            self._write(items)
        return True

    def remove(self, endpoint: str) -> bool:
        with self._lock:
            items = self._read()
            kept = [item for item in items if item.get("endpoint") != endpoint]
            if len(kept) == len(items):
                return False
            self._write(kept)
        return True

    def __len__(self) -> int:
        return len(self.all())


# -- what a notification says -----------------------------------------------


def answer_message(
    *,
    context_id: str,
    title: str,
    text: str = "",
    agent: str = "",
    stamp: Optional[float] = None,
) -> dict[str, Any]:
    """An agent finished a turn with an answer.

    The tag carries the moment: a browser replaces a notification of the same
    tag silently - no banner, no sound - so one tag per chat would turn every
    answer after the first into an update nobody ever saw arrive.
    """
    stamp = time.time() if stamp is None else stamp
    name = title or "New chat"
    who = f"{name} · {agent}" if agent else name
    line = preview(text)
    return {
        "type": "answer",
        "title": "The agent has answered",
        "body": f"{name}: {line}" if line else f"“{who}” finished; open the chat to read it.",
        "tag": f"answer-{context_id}-{int(stamp * 1000)}",
        "contextId": context_id,
        "timestamp": int(stamp * 1000),
        "chat": name,
    }


def approval_message(*, context_id: str, title: str, tool: str, approval_id: str) -> dict[str, Any]:
    """An agent's call waits for the user's Allow/Decline."""
    name = title or "New chat"
    return {
        "type": "approval",
        "title": "An agent waits for your approval",
        "body": f"{name}: {tool}",
        "tag": f"approval-{approval_id}",
        "contextId": context_id,
        "timestamp": int(time.time() * 1000),
        "chat": name,
        "sticky": True,
    }


# -- sending ----------------------------------------------------------------


def _webpush(subscription: dict[str, Any], data: str, keys: VapidKeys) -> None:
    """Hand one message to the browser's push service (pywebpush).

    The key goes over as a parsed ``Vapid``, not as the PEM string: pywebpush
    reads a bare string as base64url DER (``Vapid.from_string``) and fails with
    an ASN.1 error, so every notification was lost with only a warning in the
    log. The claims are a fresh dict each call - pywebpush writes ``aud`` and
    ``exp`` into the one it is given.
    """
    from pywebpush import webpush

    webpush(
        subscription_info=subscription,
        data=data,
        vapid_private_key=vapid(keys),
        vapid_claims={"sub": VAPID_SUBJECT},
        timeout=10,
    )


def _gone(error: Exception) -> bool:
    """Whether the push service says this subscription is dead for good."""
    response = getattr(error, "response", None)
    code = getattr(response, "status_code", None)
    return code in (404, 410)


class PushSender:
    """Sends one user's notifications to every browser they subscribed with.

    ``send`` is injectable so the wiring (who is told, what is dropped, what is
    retried) is tested without a push service or the network.
    """

    def __init__(
        self,
        store: PushStore,
        keys: VapidKeys,
        *,
        send: Optional[Callable[[dict[str, Any], str, VapidKeys], None]] = None,
    ) -> None:
        self.store = store
        self.keys = keys
        self._send = send or _webpush

    @property
    def public_key(self) -> str:
        return self.keys.public

    def notify(self, message: dict[str, Any]) -> int:
        """Send *message* to every subscription; the count that got it."""
        subscriptions = self.store.all()
        if not subscriptions:
            return 0
        data = json.dumps(message, ensure_ascii=False)
        delivered = 0
        for subscription in subscriptions:
            try:
                self._send(subscription, data, self.keys)
            except Exception as error:  # one dead browser must not stop the rest
                if _gone(error):
                    self.store.remove(subscription["endpoint"])
                    logger.info("Push subscription expired; dropped it: %s", subscription["endpoint"])
                    continue
                logger.warning("Push to %s failed: %s", subscription.get("endpoint"), error)
                continue
            delivered += 1
        return delivered

    async def anotify(self, message: dict[str, Any]) -> int:
        """``notify`` off the event loop: signing and the network are slow."""
        return await asyncio.to_thread(self.notify, message)


def sender_for(directory: Path, user_id: str, *, send=None) -> PushSender:
    """The sender of one user's browsers, under *directory* (the config's)."""
    directory = Path(directory) / "push"
    keys = load_vapid_keys(directory / "vapid.json")
    return PushSender(PushStore(directory / f"user_{user_id}.json"), keys, send=send)
