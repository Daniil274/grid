"""PQ backup/recovery CMS: AuthEnvelopedData + KEMRecipientInfo + ML-KEM-768.

Реализация НЕ содержит собственного ASN.1/KEM/CMS: весь разбор и
шифрование/расшифровка выполняются стандартным OpenSSL CLI (>= 3.6.5) с
фиксированным argv (без shell). Профиль конверта (RFC 5083 / RFC 9629 /
RFC 9936, FIPS 203 ML-KEM-768):

- ContentInfo: id-smime-ct-authEnvelopedData (1.2.840.113549.1.9.16.1.23);
- каждый получатель: KEMRecipientInfo (id-smime-ori-kem, 1.2.840.113549.1.9.16.13.3);
- KEM: ML-KEM-768 (2.16.840.1.101.3.4.4.2);
- KDF: HKDF-SHA256 (1.2.840.113549.1.9.16.3.28), kekLength = 32;
- wrap: id-aes256-wrap (2.16.840.1.101.3.4.1.45);
- content encryption: aes-256-gcm (2.16.840.1.101.3.4.1.46).

Capability gate fail-closed: если OpenSSL < 3.6.5, нет ML-KEM-768 или
функциональный self-test не проходит, операции backup/restore запрещены
(исключение ``PqBackupUnavailable``). Никакого fallback на plaintext или
классический CMS нет.

Ключи не генерируются и не сохраняются этим модулем: пути к сертификатам
получателей и приватному ключу восстановления передаются явно. Приватный
ключ восстановления должен быть офлайн, с правами без group/other (0600/0400)
и НЕ внутри data-dir/бэкапа. Временные файлы создаются с umask 077 (0600) в
приватном каталоге 0700 и удаляются в finally.
"""

from __future__ import annotations

import contextlib
import os
import re
import shutil
import stat
import subprocess
import tempfile
import threading
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Mapping, Sequence

from .errors import CryptoError

# --- OID профиля (RFC 5083 / RFC 9629 / RFC 9936 / FIPS 203) ---
OID_AUTH_ENVELOPED_DATA = "1.2.840.113549.1.9.16.1.23"
OID_KEM_RECIPIENT_INFO = "1.2.840.113549.1.9.16.13.3"
OID_ML_KEM_768 = "2.16.840.1.101.3.4.4.2"
OID_HKDF_SHA256 = "1.2.840.113549.1.9.16.3.28"
OID_AES256_WRAP = "2.16.840.1.101.3.4.1.45"
OID_AES256_GCM = "2.16.840.1.101.3.4.1.46"
OID_PKCS7_DATA = "1.2.840.113549.1.7.1"

PROFILE_OIDS: tuple[str, ...] = (
    OID_AUTH_ENVELOPED_DATA,
    OID_KEM_RECIPIENT_INFO,
    OID_ML_KEM_768,
    OID_HKDF_SHA256,
    OID_AES256_WRAP,
    OID_AES256_GCM,
)

# Минимальная безопасная версия: 3.6.0 добавил KEMRecipientInfo/ML-KEM в CMS,
# 3.6.5 включает исправления CVE-2025-15467, CVE-2026-34182, CVE-2026-63072.
MIN_OPENSSL_VERSION = (3, 6, 5)
KEK_LENGTH = 32

_VERSION_RE = re.compile(r"^OpenSSL\s+(\d+)\.(\d+)\.(\d+)(?:\s|$)")
_HEX_DUMP_RE = re.compile(r"^[0-9a-fA-F]{4} - ")

# Маркеры запрещённых/пониженных профилей (проверяются только по
# структурным строкам, без hex-дампов).
_FORBIDDEN_MARKERS = (
    "pkcs7-envelopedData",
    "d.envelopedData",
    "id-smime-ct-envelopedData",
    "d.ktri",
    "d.kari",
    "d.issuerAndSerialNumber",
    "aes-256-cbc",
    "aes-192-cbc",
    "aes-128-cbc",
    "des-ede3-cbc",
    "aes-128-gcm",
    "aes-192-gcm",
    "ML-KEM-512",
    "ML-KEM-1024",
)


class PqBackupError(CryptoError):
    """Базовая ошибка PQ backup/recovery CMS."""

    code = "pq_backup_error"


class PqBackupUnavailable(PqBackupError):
    """Capability gate не пройден: стандартный PQ-профиль недоступен."""

    code = "pq_backup_unavailable"


class PqBackupUsageError(PqBackupError):
    """Некорректные аргументы/пути вызова."""

    code = "pq_backup_usage_error"


class PqBackupFormatError(PqBackupError):
    """DER/CMS-структура не соответствует разрешённому PQ-профилю."""

    code = "pq_backup_format_error"


class PqBackupDecryptError(PqBackupError):
    """Провал расшифровки/аутентификации CMS (неверный ключ или подмена)."""

    code = "pq_backup_decrypt_error"


@dataclass(frozen=True)
class OpensslRuntime:
    """Явное описание запуска OpenSSL CLI (бинарь + библиотеки/конфиг)."""

    openssl_bin: str = "openssl"
    ld_library_path: str | None = None
    openssl_conf: str | None = None

    def env(self) -> dict[str, str]:
        """Минимальное окружение для subprocess (без наследования секретов)."""
        env = {
            "PATH": "/usr/local/bin:/usr/bin:/bin",
            "LC_ALL": "C",
            "LANG": "C",
        }
        if self.ld_library_path:
            env["LD_LIBRARY_PATH"] = self.ld_library_path
        if self.openssl_conf:
            env["OPENSSL_CONF"] = self.openssl_conf
        return env


def runtime_from_env(environ: Mapping[str, str] | None = None) -> OpensslRuntime:
    """Собрать OpensslRuntime из переменных GRID_OPENSSL_* (если заданы)."""
    env = os.environ if environ is None else environ
    return OpensslRuntime(
        openssl_bin=env.get("GRID_OPENSSL_BIN") or "openssl",
        ld_library_path=env.get("GRID_OPENSSL_LD_LIBRARY_PATH") or None,
        openssl_conf=env.get("GRID_OPENSSL_CONF") or None,
    )


@dataclass(frozen=True)
class PqCmsCapability:
    """Результат capability-check стандартного PQ CMS-профиля."""

    available: bool
    version: str | None
    reason: str
    openssl_bin: str
    oids: tuple[str, ...] = ()
    rfc9936_verified: bool = False

    def as_dict(self) -> dict[str, object]:
        return {
            "available": self.available,
            "version": self.version,
            "reason": self.reason,
            "openssl_bin": self.openssl_bin,
            "oids": list(self.oids),
            "rfc9936_verified": self.rfc9936_verified,
        }


@dataclass(frozen=True)
class CmsBackupInfo:
    """Проверенная структура CMS-конверта (без расшифровки)."""

    recipients: int
    content_type: str = "authEnvelopedData"
    kem: str = "ML-KEM-768"
    kdf: str = "HKDF-SHA256"
    wrap: str = "id-aes256-wrap"
    content_algorithm: str = "aes-256-gcm"
    kek_length: int = KEK_LENGTH

    def as_dict(self) -> dict[str, object]:
        return {
            "recipients": self.recipients,
            "content_type": self.content_type,
            "kem": self.kem,
            "kdf": self.kdf,
            "wrap": self.wrap,
            "content_algorithm": self.content_algorithm,
            "kek_length": self.kek_length,
        }


# ---------------------------------------------------------------------------
# Кэш capability-check (на процесс)
# ---------------------------------------------------------------------------
_CAPABILITY_CACHE: dict[tuple[str, str | None, str | None, str | None], PqCmsCapability] = {}
_CAPABILITY_LOCK = threading.Lock()


def clear_capability_cache() -> None:
    """Сбросить кэш capability-check (нужно тестам/при смене окружения)."""
    with _CAPABILITY_LOCK:
        _CAPABILITY_CACHE.clear()


def _coerce_runtime(runtime: OpensslRuntime | str | os.PathLike[str] | None) -> OpensslRuntime:
    if runtime is None:
        return runtime_from_env()
    if isinstance(runtime, OpensslRuntime):
        return runtime
    return OpensslRuntime(openssl_bin=os.fspath(runtime))


def _resolve_binary(runtime: OpensslRuntime) -> str | None:
    """Найти исполняемый файл openssl (явный путь или через PATH)."""
    candidate = os.fspath(runtime.openssl_bin)
    if os.sep in candidate or (os.altsep and os.altsep in candidate):
        path = Path(candidate)
        if path.is_file() and os.access(path, os.X_OK):
            return str(path)
        return None
    found = shutil.which(candidate, path=os.environ.get("PATH", "/usr/bin:/bin"))
    if found and os.access(found, os.X_OK):
        return found
    return None


def _set_umask() -> None:
    # Дочерний процесс создаёт временные файлы только владельцу (0600).
    os.umask(0o077)


def _run_openssl(
    runtime: OpensslRuntime,
    args: Sequence[str],
    *,
    timeout: int = 120,
) -> subprocess.CompletedProcess[bytes]:
    """Запустить OpenSSL CLI фиксированным argv без shell."""
    binary = _resolve_binary(runtime)
    if binary is None:
        raise PqBackupUnavailable("openssl_binary_not_found")
    try:
        return subprocess.run(
            [binary, *args],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=runtime.env(),
            shell=False,
            timeout=timeout,
            preexec_fn=_set_umask if os.name == "posix" else None,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise PqBackupError("openssl_invocation_failed") from exc


@contextlib.contextmanager
def _private_tempdir(prefix: str = "grid-pq-cms-"):
    """Приватный временный каталог 0700 с гарантированной очисткой."""
    directory = Path(tempfile.mkdtemp(prefix=prefix))
    try:
        os.chmod(directory, 0o700)
        yield directory
    finally:
        shutil.rmtree(directory, ignore_errors=True)


def _write_private_file(path: Path, data: bytes) -> None:
    """Записать файл с правами 0600 (создаётся заново)."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        os.write(fd, data)
    finally:
        os.close(fd)


def _parse_version(output: str) -> tuple[int, int, int] | None:
    first = output.strip().splitlines()[0] if output.strip() else ""
    match = _VERSION_RE.match(first)
    if not match:
        return None
    return int(match.group(1)), int(match.group(2)), int(match.group(3))


def _kem_algorithms_ok(output: str) -> bool:
    return "ML-KEM-768" in output and OID_ML_KEM_768 in output


# ---------------------------------------------------------------------------
# Строгий разбор `openssl cms -cmsout -print`
# ---------------------------------------------------------------------------
def _parse_cms_print(text: str) -> CmsBackupInfo:
    """Проверить, что вывод print описывает ровно разрешённый PQ-профиль."""
    raw_lines = [line.strip() for line in text.splitlines()]
    # Игнорируем строки hex/ASN.1-дампов: они содержат произвольные байты.
    lines = [line for line in raw_lines if line and not _HEX_DUMP_RE.match(line)]
    structural = "\n".join(lines)

    for marker in _FORBIDDEN_MARKERS:
        if marker in structural:
            raise PqBackupFormatError("forbidden_cms_profile")

    content_types: list[str] = []
    ori_types: list[str] = []
    algorithms: list[str] = []
    kek_lengths: list[str] = []
    subject_key_ids = 0
    ori_blocks = 0

    for line in lines:
        if line.startswith("contentType:"):
            content_types.append(line)
        elif line.startswith("oriType:"):
            ori_types.append(line)
        elif line.startswith("algorithm:"):
            algorithms.append(line)
        elif line.startswith("kekLength:"):
            kek_lengths.append(line)
        elif line.startswith("d.subjectKeyIdentifier:"):
            subject_key_ids += 1
        elif line == "d.ori:":
            ori_blocks += 1

    required_lines = (
        f"contentType: id-smime-ct-authEnvelopedData ({OID_AUTH_ENVELOPED_DATA})",
        f"contentType: pkcs7-data ({OID_PKCS7_DATA})",
    )
    for required in required_lines:
        if required not in content_types:
            raise PqBackupFormatError("unexpected_content_type")

    for required in ("d.authEnvelopedData:", "authEncryptedContentInfo:", "encryptedContent:", "mac:"):
        if required not in lines:
            raise PqBackupFormatError("incomplete_auth_enveloped_data")

    expected_ori = f"oriType: id-smime-ori-kem ({OID_KEM_RECIPIENT_INFO})"
    if not ori_types or any(item != expected_ori for item in ori_types):
        raise PqBackupFormatError("unexpected_recipient_info")

    recipients = len(ori_types)
    if ori_blocks != recipients:
        raise PqBackupFormatError("recipient_info_mismatch")
    # Профиль требует -keyid: у каждого получателя subjectKeyIdentifier.
    if subject_key_ids != recipients:
        raise PqBackupFormatError("missing_subject_key_identifier")

    expected_algorithms = Counter(
        {
            f"algorithm: ML-KEM-768 ({OID_ML_KEM_768})": recipients,
            f"algorithm: HKDF-SHA256 ({OID_HKDF_SHA256})": recipients,
            f"algorithm: id-aes256-wrap ({OID_AES256_WRAP})": recipients,
            f"algorithm: aes-256-gcm ({OID_AES256_GCM})": 1,
        }
    )
    if Counter(algorithms) != expected_algorithms:
        raise PqBackupFormatError("unexpected_algorithm_suite")

    if len(kek_lengths) != recipients or any(item != f"kekLength: {KEK_LENGTH}" for item in kek_lengths):
        raise PqBackupFormatError("unexpected_kek_length")

    return CmsBackupInfo(recipients=recipients)


def _inspect_envelope(path: Path, runtime: OpensslRuntime, *, timeout: int = 120) -> CmsBackupInfo:
    """Внутренняя проверка структуры без повторного capability gate."""
    if not path.exists():
        raise PqBackupUsageError("input_missing")
    if not path.is_file():
        raise PqBackupUsageError("input_not_file")
    if path.stat().st_size == 0:
        raise PqBackupFormatError("empty_envelope")

    proc = _run_openssl(
        runtime,
        ["cms", "-cmsout", "-inform", "DER", "-in", str(path), "-print"],
        timeout=timeout,
    )
    if proc.returncode != 0:
        raise PqBackupFormatError("cms_parse_failed")
    text = proc.stdout.decode("utf-8", errors="replace")
    return _parse_cms_print(text)


# ---------------------------------------------------------------------------
# Capability gate
# ---------------------------------------------------------------------------
def _cms_kem_selftest(runtime: OpensslRuntime) -> bool:
    """Функциональный self-test в приватном временном каталоге 0700."""
    try:
        with _private_tempdir("grid-pq-cms-selftest-") as workdir:
            rec_key = workdir / "rec.key"
            rec_pub = workdir / "rec.pub"
            ca_key = workdir / "ca.key"
            ca_crt = workdir / "ca.crt"
            csr = workdir / "rec.csr"
            ext = workdir / "ext.cnf"
            rec_crt = workdir / "rec.crt"
            message = workdir / "message.bin"
            envelope = workdir / "envelope.der"
            decrypted = workdir / "decrypted.bin"
            tampered = workdir / "tampered.der"
            payload = b"grid-pq-cms-selftest-payload"

            _write_private_file(message, payload)
            _write_private_file(
                ext,
                b"keyUsage=critical,keyEncipherment\n"
                b"subjectKeyIdentifier=hash\n"
                b"authorityKeyIdentifier=keyid\n",
            )

            steps: tuple[list[str], ...] = (
                ["genpkey", "-algorithm", "ML-KEM-768", "-out", str(rec_key)],
                ["pkey", "-in", str(rec_key), "-pubout", "-out", str(rec_pub)],
                ["genpkey", "-algorithm", "ED25519", "-out", str(ca_key)],
                [
                    "req", "-x509", "-new", "-key", str(ca_key),
                    "-subj", "/CN=grid-pq-cms-selftest-ca", "-days", "2",
                    "-out", str(ca_crt),
                ],
                [
                    "req", "-new", "-key", str(ca_key),
                    "-subj", "/CN=grid-pq-cms-selftest", "-out", str(csr),
                ],
                [
                    "x509", "-req", "-in", str(csr), "-CA", str(ca_crt),
                    "-CAkey", str(ca_key), "-CAcreateserial", "-days", "2",
                    "-force_pubkey", str(rec_pub), "-extfile", str(ext),
                    "-out", str(rec_crt),
                ],
                [
                    "cms", "-encrypt", "-binary", "-aes-256-gcm", "-keyid",
                    "-in", str(message), "-outform", "DER", "-out", str(envelope),
                    "-recip", str(rec_crt), "-recip_kdf", "HKDF-SHA256",
                ],
            )
            for args in steps:
                if _run_openssl(runtime, args, timeout=60).returncode != 0:
                    return False

            try:
                _inspect_envelope(envelope, runtime, timeout=60)
            except PqBackupError:
                return False

            proc = _run_openssl(
                runtime,
                [
                    "cms", "-decrypt", "-binary", "-inform", "DER",
                    "-in", str(envelope), "-inkey", str(rec_key),
                    "-out", str(decrypted),
                ],
                timeout=60,
            )
            if proc.returncode != 0 or not decrypted.is_file() or decrypted.read_bytes() != payload:
                return False

            # Подмена последнего байта (тег GCM) должна приводить к отказу.
            data = bytearray(envelope.read_bytes())
            data[-1] ^= 0x01
            _write_private_file(tampered, bytes(data))
            bad = _run_openssl(
                runtime,
                [
                    "cms", "-decrypt", "-binary", "-inform", "DER",
                    "-in", str(tampered), "-inkey", str(rec_key),
                    "-out", str(workdir / "tampered.out"),
                ],
                timeout=60,
            )
            if bad.returncode == 0:
                return False
            return True
    except (OSError, PqBackupError):
        return False


def _rfc9936_vector_ok(runtime: OpensslRuntime, conformance_dir: Path) -> bool:
    """Опциональная проверка RFC 9936 Appendix C вектора (ML-KEM-512/AES-128-GCM)."""
    vector = conformance_dir / "rfc9936_cms.der"
    key = conformance_dir / "rfc9936_bob512.key"
    if not vector.is_file() or not key.is_file():
        return False
    try:
        with _private_tempdir("grid-pq-cms-rfc9936-") as workdir:
            out = workdir / "plain.txt"
            proc = _run_openssl(
                runtime,
                [
                    "cms", "-decrypt", "-binary", "-inform", "DER",
                    "-in", str(vector), "-inkey", str(key), "-out", str(out),
                ],
                timeout=60,
            )
            return proc.returncode == 0 and out.is_file() and out.read_bytes() == b"Hello, world!"
    except (OSError, PqBackupError):
        return False


def pq_cms_capability(
    runtime: OpensslRuntime | str | os.PathLike[str] | None = None,
    *,
    ld_library_path: str | None = None,
    openssl_conf: str | None = None,
    conformance_dir: str | os.PathLike[str] | None = None,
    use_cache: bool = True,
    timeout: int = 60,
) -> PqCmsCapability:
    """Проверить доступность стандартного PQ CMS-профиля (fail-closed).

    Порядок проверок:
    1) openssl найден и запускается;
    2) версия >= 3.6.5 (иначе reason="openssl_too_old");
    3) `list -kem-algorithms` содержит ML-KEM-768 (иначе "ml_kem_missing");
    4) функциональный self-test encrypt/print/decrypt/tamper
       (иначе "cms_kem_selftest_failed");
    5) если задан conformance_dir — расшифровка вектора RFC 9936 Appendix C
       (иначе "rfc9936_vector_failed").
    """
    if isinstance(runtime, OpensslRuntime):
        rt = runtime
    elif runtime is None:
        rt = OpensslRuntime(
            openssl_bin="openssl",
            ld_library_path=ld_library_path,
            openssl_conf=openssl_conf,
        )
    else:
        rt = OpensslRuntime(
            openssl_bin=os.fspath(runtime),
            ld_library_path=ld_library_path,
            openssl_conf=openssl_conf,
        )
    conf_str = os.fspath(conformance_dir) if conformance_dir is not None else None
    cache_key = (os.fspath(rt.openssl_bin), rt.ld_library_path, rt.openssl_conf, conf_str)
    if use_cache:
        with _CAPABILITY_LOCK:
            cached = _CAPABILITY_CACHE.get(cache_key)
        if cached is not None:
            return cached

    def finish(
        available: bool,
        version: str | None,
        reason: str,
        *,
        oids: tuple[str, ...] = (),
        rfc9936_verified: bool = False,
    ) -> PqCmsCapability:
        cap = PqCmsCapability(
            available=available,
            version=version,
            reason=reason,
            openssl_bin=os.fspath(rt.openssl_bin),
            oids=oids,
            rfc9936_verified=rfc9936_verified,
        )
        if use_cache:
            with _CAPABILITY_LOCK:
                _CAPABILITY_CACHE[cache_key] = cap
        return cap

    if _resolve_binary(rt) is None:
        return finish(False, None, "openssl_not_found")

    try:
        version_proc = _run_openssl(rt, ["version"], timeout=timeout)
    except PqBackupError:
        return finish(False, None, "openssl_invocation_failed")
    if version_proc.returncode != 0:
        return finish(False, None, "openssl_version_failed")
    version_output = version_proc.stdout.decode("utf-8", errors="replace")
    parsed = _parse_version(version_output)
    if parsed is None:
        return finish(False, None, "openssl_version_unparseable")
    version_str = "%d.%d.%d" % parsed
    if parsed < MIN_OPENSSL_VERSION:
        return finish(False, version_str, "openssl_too_old")

    try:
        kem_proc = _run_openssl(rt, ["list", "-kem-algorithms"], timeout=timeout)
    except PqBackupError:
        return finish(False, version_str, "openssl_invocation_failed")
    if kem_proc.returncode != 0:
        return finish(False, version_str, "ml_kem_missing")
    kem_output = kem_proc.stdout.decode("utf-8", errors="replace")
    if not _kem_algorithms_ok(kem_output):
        return finish(False, version_str, "ml_kem_missing")

    if not _cms_kem_selftest(rt):
        return finish(False, version_str, "cms_kem_selftest_failed")

    rfc_verified = False
    if conformance_dir is not None:
        if not _rfc9936_vector_ok(rt, Path(conformance_dir)):
            return finish(False, version_str, "rfc9936_vector_failed")
        rfc_verified = True

    return finish(True, version_str, "ok", oids=PROFILE_OIDS, rfc9936_verified=rfc_verified)


def _require_available(runtime: OpensslRuntime) -> PqCmsCapability:
    cap = pq_cms_capability(runtime)
    if not cap.available:
        found = cap.version if cap.version else "unknown"
        raise PqBackupUnavailable(
            f"{cap.reason}: OpenSSL>=3.6.5 with ML-KEM-768 CMS required (found {found})"
        )
    return cap


# ---------------------------------------------------------------------------
# Публичные операции seal/open/inspect
# ---------------------------------------------------------------------------
def _validate_input_file(path: Path, code: str = "input_missing") -> None:
    if not path.exists():
        raise PqBackupUsageError(code)
    if not path.is_file():
        raise PqBackupUsageError(code)
    if path.stat().st_size == 0:
        raise PqBackupUsageError(code)


def _validate_private_key(path: Path) -> None:
    _validate_input_file(path, "private_key_missing")
    if os.name == "posix":
        mode = stat.S_IMODE(path.stat().st_mode)
        # Приватный ключ не должен быть доступен группе/остальным.
        if mode & 0o077:
            raise PqBackupUsageError("insecure_private_key_permissions")


def _check_output_path(destination: Path, forbidden: Iterable[Path]) -> None:
    if destination.exists() or destination.is_symlink():
        raise PqBackupUsageError("output_exists")
    parent = destination.parent if str(destination.parent) else Path(".")
    if not parent.is_dir():
        raise PqBackupUsageError("output_parent_missing")
    resolved = destination.resolve()
    for path in forbidden:
        if resolved == path.resolve():
            raise PqBackupUsageError("output_conflicts_with_input")


def _temp_output_path(destination: Path) -> Path:
    parent = destination.parent if str(destination.parent) else Path(".")
    fd, name = tempfile.mkstemp(prefix=".grid-pq-cms-", dir=parent)
    os.close(fd)
    os.chmod(name, 0o600)
    return Path(name)


def inspect_backup(
    input_path: str | os.PathLike[str],
    *,
    runtime: OpensslRuntime | str | os.PathLike[str] | None = None,
    timeout: int = 120,
) -> CmsBackupInfo:
    """Проверить DER/CMS-структуру конверта без расшифровки (с gate)."""
    rt = _coerce_runtime(runtime)
    _require_available(rt)
    return _inspect_envelope(Path(input_path), rt, timeout=timeout)


def seal_backup(
    input_path: str | os.PathLike[str],
    output_path: str | os.PathLike[str],
    recipient_certs: Sequence[str | os.PathLike[str]],
    *,
    runtime: OpensslRuntime | str | os.PathLike[str] | None = None,
    timeout: int = 120,
) -> CmsBackupInfo:
    """Зашифровать файл в CMS AuthEnvelopedData для ML-KEM-768 получателей.

    ``recipient_certs`` — явные пути к X.509-сертификатам ML-KEM-768 с
    keyEncipherment + SKI (подписаны офлайн CA). Приватные ключи сюда не
    передаются. Результат — бинарный DER; права 0600; запись атомарная.
    """
    rt = _coerce_runtime(runtime)
    _require_available(rt)

    source = Path(input_path)
    destination = Path(output_path)
    _validate_input_file(source, "input_missing")
    if not recipient_certs:
        raise PqBackupUsageError("no_recipients")
    certs = [Path(cert) for cert in recipient_certs]
    for cert in certs:
        _validate_input_file(cert, "recipient_cert_missing")
    _check_output_path(destination, forbidden=[source, *certs])

    args: list[str] = [
        "cms", "-encrypt", "-binary", "-aes-256-gcm", "-keyid",
        "-outform", "DER", "-in", str(source),
    ]
    for cert in certs:
        args.extend(["-recip", str(cert), "-recip_kdf", "HKDF-SHA256"])

    temp_path = _temp_output_path(destination)
    try:
        proc = _run_openssl(rt, [*args, "-out", str(temp_path)], timeout=timeout)
        if proc.returncode != 0:
            raise PqBackupError("cms_encrypt_failed")
        info = _inspect_envelope(temp_path, rt, timeout=timeout)
        os.replace(temp_path, destination)
        os.chmod(destination, 0o600)
        return info
    finally:
        with contextlib.suppress(OSError):
            if temp_path.exists():
                temp_path.unlink()


def open_backup(
    input_path: str | os.PathLike[str],
    output_path: str | os.PathLike[str],
    private_key_path: str | os.PathLike[str],
    *,
    runtime: OpensslRuntime | str | os.PathLike[str] | None = None,
    timeout: int = 120,
) -> None:
    """Проверить профиль и расшифровать CMS-бэкап приватным ключом ML-KEM-768.

    До расшифровки выполняется строгая проверка DER/структуры/OID: конверт
    обязан быть AuthEnvelopedData + KEMRecipientInfo + ML-KEM-768 +
    HKDF-SHA256 + id-aes256-wrap + aes-256-gcm. CBC/EnvelopedData/неизвестные
    suite отклоняются. Приватный ключ передаётся только явным путём (0600/0400)
    и не копируется/не генерируется.
    """
    rt = _coerce_runtime(runtime)
    _require_available(rt)

    source = Path(input_path)
    destination = Path(output_path)
    private_key = Path(private_key_path)
    _validate_input_file(source, "input_missing")
    _validate_private_key(private_key)
    _check_output_path(destination, forbidden=[source, private_key])

    # Обязательная проверка профиля до расшифровки (anti-downgrade).
    _inspect_envelope(source, rt, timeout=timeout)

    temp_path = _temp_output_path(destination)
    try:
        proc = _run_openssl(
            rt,
            [
                "cms", "-decrypt", "-binary", "-inform", "DER",
                "-in", str(source), "-inkey", str(private_key),
                "-out", str(temp_path),
            ],
            timeout=timeout,
        )
        if proc.returncode != 0:
            raise PqBackupDecryptError("cms_decrypt_failed")
        os.replace(temp_path, destination)
        os.chmod(destination, 0o600)
    finally:
        with contextlib.suppress(OSError):
            if temp_path.exists():
                temp_path.unlink()
