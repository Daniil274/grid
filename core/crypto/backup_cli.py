"""CLI для PQ backup/recovery CMS (AuthEnvelopedData + ML-KEM-768).

Отдельная команда, не генерирующая и не сохраняющая приватные ключи.
Пути к сертификатам получателей (seal) и приватному ключу восстановления
(open) передаются явно. Ключ восстановления должен быть офлайн, с правами
0600/0400, вне data-dir/бэкапа.

Примеры:
    python -m core.crypto.backup_cli capability
    python -m core.crypto.backup_cli seal --in archive.tar --out backup.cms \\
        --recipient recovery.crt --openssl-bin /path/to/openssl
    python -m core.crypto.backup_cli open --in backup.cms --out archive.tar \\
        --key /offline/recovery.key --openssl-bin /path/to/openssl

Коды выхода: 0 — успех; 2 — ошибка аргументов; 3 — capability unavailable;
4 — неверная/пониженная CMS-структура; 5 — провал расшифровки; 1 — прочее.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Sequence

from .backup_cms import (
    OpensslRuntime,
    PqBackupDecryptError,
    PqBackupError,
    PqBackupFormatError,
    PqBackupUnavailable,
    PqBackupUsageError,
    inspect_backup,
    open_backup,
    pq_cms_capability,
    runtime_from_env,
    seal_backup,
)

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_USAGE = 2
EXIT_UNAVAILABLE = 3
EXIT_FORMAT = 4
EXIT_DECRYPT = 5


def _add_runtime_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--openssl-bin",
        default=None,
        help="Путь/имя OpenSSL CLI (>=3.6.5); по умолчанию GRID_OPENSSL_BIN или openssl",
    )
    parser.add_argument(
        "--openssl-lib-dir",
        default=None,
        help="Каталог библиотек (LD_LIBRARY_PATH); по умолчанию GRID_OPENSSL_LD_LIBRARY_PATH",
    )
    parser.add_argument(
        "--openssl-conf",
        default=None,
        help="Путь к openssl.cnf; по умолчанию GRID_OPENSSL_CONF",
    )


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="grid-pq-backup",
        description="PQ backup/recovery CMS: AuthEnvelopedData + KEMRecipientInfo + ML-KEM-768",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    cap = sub.add_parser("capability", help="Проверить доступность стандартного PQ CMS-профиля")
    _add_runtime_options(cap)
    cap.add_argument(
        "--conformance-dir",
        default=None,
        help="Каталог с вектором RFC 9936 Appendix C (rfc9936_cms.der, rfc9936_bob512.key)",
    )

    inspect = sub.add_parser("inspect", help="Проверить DER/CMS-структуру конверта без расшифровки")
    _add_runtime_options(inspect)
    inspect.add_argument("--in", dest="input", required=True, help="Входной CMS DER")

    seal = sub.add_parser("seal", help="Зашифровать файл для ML-KEM-768 получателей")
    _add_runtime_options(seal)
    seal.add_argument("--in", dest="input", required=True, help="Входной файл (архив)")
    seal.add_argument("--out", dest="output", required=True, help="Выходной CMS DER")
    seal.add_argument(
        "--recipient",
        action="append",
        required=True,
        help="Сертификат получателя ML-KEM-768 (можно несколько раз)",
    )

    open_cmd = sub.add_parser("open", help="Проверить профиль и расшифровать CMS-бэкап")
    _add_runtime_options(open_cmd)
    open_cmd.add_argument("--in", dest="input", required=True, help="Входной CMS DER")
    open_cmd.add_argument("--out", dest="output", required=True, help="Выходной файл (архив)")
    open_cmd.add_argument(
        "--key",
        dest="key",
        required=True,
        help="Явный путь к приватному ключу восстановления ML-KEM-768 (0600/0400, офлайн)",
    )
    return parser


def _runtime_from_args(args: argparse.Namespace) -> OpensslRuntime:
    base = runtime_from_env()
    return OpensslRuntime(
        openssl_bin=args.openssl_bin if args.openssl_bin is not None else base.openssl_bin,
        ld_library_path=(
            args.openssl_lib_dir if args.openssl_lib_dir is not None else base.ld_library_path
        ),
        openssl_conf=args.openssl_conf if args.openssl_conf is not None else base.openssl_conf,
    )


def _print_json(payload: dict[str, object]) -> None:
    print(json.dumps(payload, ensure_ascii=False, sort_keys=True))


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_parser()
    try:
        args = parser.parse_args(list(argv) if argv is not None else None)
    except SystemExit as exc:
        # argparse уже вывел сообщение; сохраняем его код (0 для --help).
        return int(exc.code) if isinstance(exc.code, int) else EXIT_USAGE

    runtime = _runtime_from_args(args)
    try:
        if args.command == "capability":
            conformance = Path(args.conformance_dir) if args.conformance_dir else None
            capability = pq_cms_capability(runtime, conformance_dir=conformance)
            _print_json(capability.as_dict())
            return EXIT_OK if capability.available else EXIT_UNAVAILABLE

        if args.command == "inspect":
            info = inspect_backup(args.input, runtime=runtime)
            _print_json({"inspected": True, **info.as_dict()})
            return EXIT_OK

        if args.command == "seal":
            info = seal_backup(args.input, args.output, args.recipient, runtime=runtime)
            _print_json({"sealed": True, **info.as_dict()})
            return EXIT_OK

        if args.command == "open":
            open_backup(args.input, args.output, args.key, runtime=runtime)
            _print_json({"opened": True})
            return EXIT_OK
    except PqBackupUnavailable as exc:
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_UNAVAILABLE
    except PqBackupUsageError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_USAGE
    except PqBackupFormatError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_FORMAT
    except PqBackupDecryptError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_DECRYPT
    except PqBackupError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_ERROR
    except OSError:
        print("error: filesystem_error", file=sys.stderr)
        return EXIT_ERROR
    return EXIT_ERROR


if __name__ == "__main__":
    raise SystemExit(main())
