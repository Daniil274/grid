"""CLI миграции и статуса защищённого (GRC2) хранилища пространства.

Запуск::

    python -m core.crypto.cli migrate --root <space_root> --user <user_id>          # dry-run
    python -m core.crypto.cli migrate --root <space_root> --user <user_id> --apply  # применить
    python -m core.crypto.cli status  --root <space_root> --user <user_id>

Безопасный перенос GRC2-пространства на другой сервер/absolute path::

    python -m core.crypto.cli preflight --source <old_root> --mode single-user --user <id>
    python -m core.crypto.cli transfer  --source <old_root> --target <new_root> \\
        --mode single-user --user <id> --root-out <offline_secrets.key>
    python -m core.crypto.cli verify    --target <new_root> --mode single-user \\
        --user <id> --manifest <new_root>.transfer-manifest.json --root-file <new_root>/secrets.key

Для multi-user вместо файла ROOT используется ``GRID_SECRETS_KEY`` со всеми
старыми ключами; перенос данных ROOT в data-архив не включает.

ROOT берётся из ``GRID_SECRETS_KEY`` (multi-user) или ``<root>/secrets.key``
(single-user, 0600). Без ROOT команда завершается fail-closed (код 3).

Коды выхода: 0 — успех; 2 — ошибка аргументов; 3 — protected недоступен
(нет ROOT); 4 — ошибка миграции/верификации.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import List, Mapping, Optional

from .codec import EnvelopeCodec
from .errors import CryptoError
from .keyprovider import resolve_key_provider
from .keyring import Keyring
from .migrate import KNOWN_STORES, MigrationReport, migrate_space
from .transfer import (
    VALID_MODES,
    TransferError,
    TransferRootUnavailable,
    TransferUsageError,
    preflight_transfer,
    transfer_space,
    verify_transfer,
)

EXIT_OK = 0
EXIT_USAGE = 2
EXIT_UNAVAILABLE = 3
EXIT_ERROR = 4


def _build(root: Path, user_id: str, environ: Mapping[str, str]):
    provider = resolve_key_provider(environ, root / "secrets.key", create_file=False)
    if not provider.available:
        raise RuntimeError(
            "No root key: set GRID_SECRETS_KEY or provide "
            f"{root / 'secrets.key'}"
        )
    keyring_path = Path(environ.get("GRID_ENCRYPTION_KEYRING") or (root / "keys.sqlite"))
    keyring = Keyring(keyring_path, provider)
    codec = EnvelopeCodec(keyring, user_id=user_id, scope="chat")
    return provider, keyring, codec


def _cmd_migrate(args: argparse.Namespace, environ: Mapping[str, str]) -> int:
    root = Path(args.root)
    if not root.is_dir():
        print(f"space root does not exist: {root}", file=sys.stderr)
        return EXIT_USAGE
    try:
        _provider, keyring, codec = _build(root, args.user, environ)
    except Exception as exc:  # noqa: BLE001 - unavailable must be explicit
        print(f"protected mode unavailable: {exc}", file=sys.stderr)
        return EXIT_UNAVAILABLE
    try:
        stores: Optional[List[str]] = None
        if args.stores:
            stores = [s.strip() for s in args.stores.split(",") if s.strip()]
            unknown = [s for s in stores if s not in KNOWN_STORES]
            if unknown:
                print(f"unknown store(s): {', '.join(unknown)}", file=sys.stderr)
                return EXIT_USAGE
        report: MigrationReport = migrate_space(
            root,
            user_id=args.user,
            chat_codec=codec,
            apply=bool(args.apply),
            stores=stores,
            environ=environ,
        )
    except CryptoError as exc:
        print(f"migration failed: {exc}", file=sys.stderr)
        return EXIT_ERROR
    finally:
        try:
            keyring.close()
        except Exception:  # noqa: BLE001
            pass
    payload = report.as_dict()
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        mode = "APPLY" if report.apply else "DRY-RUN"
        print(f"[{mode}] root={report.root} user={report.user_id}")
        for store in report.stores:
            print(
                f"  {store.store}: {store.status}"
                f" pending={store.pending} migrated={store.migrated}"
                f" skipped={store.skipped} removed_temp={store.removed_temp}"
                + (f" ({store.detail})" if store.detail else "")
            )
    return EXIT_OK if report.ok else EXIT_ERROR


def _cmd_status(args: argparse.Namespace, environ: Mapping[str, str]) -> int:
    root = Path(args.root)
    if not root.is_dir():
        print(f"space root does not exist: {root}", file=sys.stderr)
        return EXIT_USAGE
    try:
        _provider, keyring, _codec = _build(root, args.user, environ)
    except Exception as exc:  # noqa: BLE001
        print(f"protected mode unavailable: {exc}", file=sys.stderr)
        return EXIT_UNAVAILABLE
    try:
        keyring.close()
    except Exception:  # noqa: BLE001
        pass
    payload = {
        "root": str(root),
        "user_id": args.user,
        "protected_available": True,
        "encryption_mode": environ.get("GRID_ENCRYPTION_MODE", "legacy"),
        "legacy_read": environ.get("GRID_ENCRYPTION_LEGACY_READ", ""),
    }
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print(json.dumps(payload, ensure_ascii=False))
    return EXIT_OK


def _emit_transfer_report(payload: Mapping[str, object], as_json: bool) -> None:
    if as_json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return
    for key, value in payload.items():
        if isinstance(value, list):
            print(f"{key}: {len(value)}")
        else:
            print(f"{key}: {value}")


def _transfer_exit_code(exc: TransferError) -> int:
    if isinstance(exc, TransferUsageError):
        return EXIT_USAGE
    if isinstance(exc, TransferRootUnavailable):
        return EXIT_UNAVAILABLE
    return EXIT_ERROR


def _cmd_preflight(args: argparse.Namespace, environ: Mapping[str, str]) -> int:
    try:
        report = preflight_transfer(
            args.source,
            mode=args.mode,
            user_id=args.user,
            root_file=args.root_file,
            target_root=args.target,
            environ=environ,
        )
    except TransferError as exc:
        print(f"transfer preflight failed: {exc}", file=sys.stderr)
        return _transfer_exit_code(exc)
    _emit_transfer_report(report.as_dict(), args.json)
    return EXIT_OK


def _cmd_transfer(args: argparse.Namespace, environ: Mapping[str, str]) -> int:
    try:
        report = transfer_space(
            args.source,
            args.target,
            mode=args.mode,
            user_id=args.user,
            root_file=args.root_file,
            root_out=args.root_out,
            manifest_path=args.manifest,
            environ=environ,
        )
    except TransferError as exc:
        print(f"transfer failed: {exc}", file=sys.stderr)
        return _transfer_exit_code(exc)
    _emit_transfer_report(report.as_dict(), args.json)
    return EXIT_OK


def _cmd_verify(args: argparse.Namespace, environ: Mapping[str, str]) -> int:
    try:
        report = verify_transfer(
            args.target,
            mode=args.mode,
            user_id=args.user,
            manifest_path=args.manifest,
            root_file=args.root_file,
            environ=environ,
        )
    except TransferError as exc:
        print(f"transfer verify failed: {exc}", file=sys.stderr)
        return _transfer_exit_code(exc)
    _emit_transfer_report(report.as_dict(), args.json)
    return EXIT_OK


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m core.crypto.cli",
        description="GRC2 migration/status for a GRID space",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    migrate = sub.add_parser("migrate", help="dry-run or apply legacy -> GRC2 migration")
    migrate.add_argument("--root", required=True, help="space root (beside conversations.json)")
    migrate.add_argument("--user", required=True, help="user id owning the space")
    migrate.add_argument("--apply", action="store_true", help="apply (default is dry-run)")
    migrate.add_argument(
        "--stores",
        default="",
        help=f"comma-separated stores (default: all of {','.join(KNOWN_STORES)})",
    )
    migrate.add_argument("--json", action="store_true", help="emit JSON report")

    status = sub.add_parser("status", help="check protected availability for a space")
    status.add_argument("--root", required=True)
    status.add_argument("--user", required=True)
    status.add_argument("--json", action="store_true")

    preflight = sub.add_parser("preflight", help="check a GRC2 space before transfer")
    preflight.add_argument("--source", required=True, help="source space root")
    preflight.add_argument("--mode", choices=VALID_MODES, required=True)
    preflight.add_argument("--user", required=True)
    preflight.add_argument("--root-file", default=None, help="single-user secrets.key (source)")
    preflight.add_argument("--target", default=None, help="planned target root (for path hints)")
    preflight.add_argument("--json", action="store_true")

    transfer = sub.add_parser("transfer", help="copy a GRC2 space to a new root (data only)")
    transfer.add_argument("--source", required=True, help="source space root")
    transfer.add_argument("--target", required=True, help="new target root (must not exist)")
    transfer.add_argument("--mode", choices=VALID_MODES, required=True)
    transfer.add_argument("--user", required=True)
    transfer.add_argument("--root-file", default=None, help="single-user secrets.key (source)")
    transfer.add_argument("--root-out", default=None, help="single-user exported ROOT file (0600)")
    transfer.add_argument("--manifest", default=None, help="data manifest path (outside target)")
    transfer.add_argument("--json", action="store_true")

    verify = sub.add_parser("verify", help="verify a transferred GRC2 space on its new root")
    verify.add_argument("--target", required=True, help="target space root")
    verify.add_argument("--mode", choices=VALID_MODES, required=True)
    verify.add_argument("--user", required=True)
    verify.add_argument("--manifest", required=True, help="data manifest path")
    verify.add_argument("--root-file", default=None, help="single-user secrets.key (target)")
    verify.add_argument("--json", action="store_true")
    return parser


def main(
    argv: Optional[List[str]] = None, environ: Optional[Mapping[str, str]] = None
) -> int:
    env = os.environ if environ is None else environ
    parser = build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:  # argparse already printed usage
        return int(exc.code or 0)
    if args.command == "migrate":
        return _cmd_migrate(args, env)
    if args.command == "status":
        return _cmd_status(args, env)
    if args.command == "preflight":
        return _cmd_preflight(args, env)
    if args.command == "transfer":
        return _cmd_transfer(args, env)
    if args.command == "verify":
        return _cmd_verify(args, env)
    parser.print_help()
    return EXIT_USAGE


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
