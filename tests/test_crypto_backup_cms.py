"""Тесты PQ backup/recovery CMS (AuthEnvelopedData + KEMRecipientInfo + ML-KEM-768).

Реальные roundtrip/negative тесты используют изолированный OpenSSL 3.6.5 из
/workspace/ossl36 (если бинарь и библиотеки доступны); системный OpenSSL
3.5.7 обязан давать unavailable без fallback.

Тесты не генерируют ключи через production-код (его нет): ключи/сертификаты
для тестов создаются напрямую OpenSSL CLI во временных каталогах pytest.
"""

from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from core.crypto import backup_cms as bc

REPO_ROOT = Path(__file__).resolve().parents[1]
OSSL36_ROOT = Path("/workspace/ossl36")
OSSL36_BIN = OSSL36_ROOT / "root/usr/bin/openssl"
OSSL36_LIB = OSSL36_ROOT / "root/usr/lib/x86_64-linux-gnu"
OSSL36_CONF = OSSL36_ROOT / "root/etc/ssl/openssl.cnf"


def _ossl36_ready() -> bool:
    return OSSL36_BIN.is_file() and OSSL36_LIB.is_dir() and OSSL36_CONF.is_file()


requires_ossl36 = pytest.mark.skipif(
    not _ossl36_ready(), reason="isolated OpenSSL 3.6.5 (/workspace/ossl36) is not available"
)


@pytest.fixture(autouse=True)
def _clear_cache():
    bc.clear_capability_cache()
    yield
    bc.clear_capability_cache()


@pytest.fixture
def rt() -> bc.OpensslRuntime:
    if not _ossl36_ready():
        pytest.skip("isolated OpenSSL 3.6.5 (/workspace/ossl36) is not available")
    return bc.OpensslRuntime(
        openssl_bin=str(OSSL36_BIN),
        ld_library_path=str(OSSL36_LIB),
        openssl_conf=str(OSSL36_CONF),
    )


def _ossl_run(rt: bc.OpensslRuntime, args: list[str], *, cwd: Path, check: bool = True):
    proc = subprocess.run(
        [rt.openssl_bin, *args],
        cwd=str(cwd),
        env=rt.env(),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        shell=False,
        timeout=120,
        preexec_fn=lambda: os.umask(0o077),
    )
    if check and proc.returncode != 0:
        raise AssertionError(
            f"openssl {args} failed rc={proc.returncode}: {proc.stderr.decode(errors='replace')}"
        )
    return proc


def _make_ca(rt: bc.OpensslRuntime, directory: Path) -> tuple[Path, Path]:
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    ca_key = directory / "ca.key"
    ca_crt = directory / "ca.crt"
    _ossl_run(rt, ["genpkey", "-algorithm", "ED25519", "-out", str(ca_key)], cwd=directory)
    _ossl_run(
        rt,
        [
            "req", "-x509", "-new", "-key", str(ca_key),
            "-subj", "/CN=grid-test-ca", "-days", "2", "-out", str(ca_crt),
        ],
        cwd=directory,
    )
    os.chmod(ca_key, 0o600)
    return ca_key, ca_crt


def _make_mlkem_recipient(
    rt: bc.OpensslRuntime, directory: Path, name: str, ca_key: Path, ca_crt: Path
) -> tuple[Path, Path]:
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    key = directory / f"{name}.key"
    pub = directory / f"{name}.pub"
    csr = directory / f"{name}.csr"
    ext = directory / "ext.cnf"
    cert = directory / f"{name}.crt"
    _ossl_run(rt, ["genpkey", "-algorithm", "ML-KEM-768", "-out", str(key)], cwd=directory)
    os.chmod(key, 0o600)
    _ossl_run(rt, ["pkey", "-in", str(key), "-pubout", "-out", str(pub)], cwd=directory)
    _ossl_run(
        rt,
        ["req", "-new", "-key", str(ca_key), "-subj", f"/CN={name}", "-out", str(csr)],
        cwd=directory,
    )
    ext.write_text(
        "keyUsage=critical,keyEncipherment\n"
        "subjectKeyIdentifier=hash\n"
        "authorityKeyIdentifier=keyid\n",
        encoding="ascii",
    )
    _ossl_run(
        rt,
        [
            "x509", "-req", "-in", str(csr), "-CA", str(ca_crt), "-CAkey", str(ca_key),
            "-CAcreateserial", "-days", "2", "-force_pubkey", str(pub),
            "-extfile", str(ext), "-out", str(cert),
        ],
        cwd=directory,
    )
    return key, cert


@pytest.fixture
def recipient(rt, tmp_path):
    ca_dir = tmp_path / "ca"
    ca_key, ca_crt = _make_ca(rt, ca_dir)
    key, cert = _make_mlkem_recipient(rt, tmp_path / "recipients", "alice", ca_key, ca_crt)
    return {"key": key, "cert": cert, "ca_key": ca_key, "ca_crt": ca_crt, "rt": rt}


@pytest.fixture
def second_recipient(rt, recipient, tmp_path):
    key, cert = _make_mlkem_recipient(
        rt, tmp_path / "recipients", "bob", recipient["ca_key"], recipient["ca_crt"]
    )
    return {"key": key, "cert": cert, "rt": rt}


def _payload(path: Path, data: bytes = b"GRID-SECRET-ARCHIVE-MARKER-0123456789") -> Path:
    path.write_bytes(data)
    os.chmod(path, 0o600)
    return path


# ---------------------------------------------------------------------------
# Capability gate
# ---------------------------------------------------------------------------
@requires_ossl36
def test_capability_ossl36_available(rt):
    cap = bc.pq_cms_capability(rt)
    assert cap.available is True
    assert cap.version == "3.6.5"
    assert cap.reason == "ok"
    assert set(bc.PROFILE_OIDS).issubset(set(cap.oids))
    assert "1.2.840.113549.1.9.16.1.23" in cap.oids
    assert "2.16.840.1.101.3.4.4.2" in cap.oids


@requires_ossl36
def test_capability_rfc9936_vector(rt):
    cap = bc.pq_cms_capability(rt, conformance_dir=OSSL36_ROOT)
    assert cap.available is True
    assert cap.rfc9936_verified is True


@requires_ossl36
def test_capability_rfc9936_vector_missing_dir(rt, tmp_path):
    cap = bc.pq_cms_capability(rt, conformance_dir=tmp_path, use_cache=False)
    assert cap.available is False
    assert cap.reason == "rfc9936_vector_failed"


def test_capability_missing_binary():
    cap = bc.pq_cms_capability(bc.OpensslRuntime(openssl_bin="/nonexistent/openssl"))
    assert cap.available is False
    assert cap.reason == "openssl_not_found"


def test_capability_system_openssl_unavailable_without_fallback(tmp_path):
    system_bin = shutil.which("openssl")
    if not system_bin:
        pytest.skip("system openssl not installed")
    cap = bc.pq_cms_capability(bc.OpensslRuntime(openssl_bin=system_bin), use_cache=False)
    version = subprocess.run(
        [system_bin, "version"], capture_output=True, text=True, check=True
    ).stdout
    if version.startswith("OpenSSL 3.6.5") or version.startswith("OpenSSL 3.6.6") or version.startswith("OpenSSL 4."):
        pytest.skip("system openssl is new enough; unavailable path cannot be asserted")
    assert cap.available is False
    assert cap.reason in {"openssl_too_old", "ml_kem_missing"}
    # Никакого тихого fallback: seal обязан отказать и не создать выход.
    workdir = tmp_path / "sys"
    workdir.mkdir(mode=0o700)
    try:
        src = _payload(workdir / "data.bin")
        out = workdir / "backup.cms"
        with pytest.raises(bc.PqBackupUnavailable):
            bc.seal_backup(
                src, out, [src], runtime=bc.OpensslRuntime(openssl_bin=system_bin)
            )
        assert not out.exists()
        with pytest.raises(bc.PqBackupUnavailable):
            bc.open_backup(
                src, workdir / "out.bin", src, runtime=bc.OpensslRuntime(openssl_bin=system_bin)
            )
        assert not (workdir / "out.bin").exists()
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


@requires_ossl36
def test_capability_cache_and_clear(rt):
    first = bc.pq_cms_capability(rt)
    second = bc.pq_cms_capability(rt)
    assert first is second
    bc.clear_capability_cache()
    third = bc.pq_cms_capability(rt)
    assert third is not first
    assert third.available is True


# ---------------------------------------------------------------------------
# Roundtrip / multi-recipient
# ---------------------------------------------------------------------------
@requires_ossl36
def test_seal_open_roundtrip(recipient, tmp_path):
    rt = recipient["rt"]
    payload = b"GRID-SECRET-ARCHIVE-MARKER-0123456789\x00\x01\xff" * 4
    src = _payload(tmp_path / "archive.tar", payload)
    sealed = tmp_path / "backup.cms"
    opened = tmp_path / "restored.tar"

    info = bc.seal_backup(src, sealed, [recipient["cert"]], runtime=rt)
    assert info.recipients == 1
    assert info.content_type == "authEnvelopedData"
    assert info.kem == "ML-KEM-768"
    assert info.kdf == "HKDF-SHA256"
    assert info.wrap == "id-aes256-wrap"
    assert info.content_algorithm == "aes-256-gcm"
    assert info.kek_length == 32
    assert stat.S_IMODE(sealed.stat().st_mode) == 0o600
    blob = sealed.read_bytes()
    assert b"GRID-SECRET-ARCHIVE-MARKER" not in blob
    assert b"PRIVATE KEY" not in blob
    # Приватный ключ не попал в бэкап.
    assert recipient["key"].read_bytes() not in blob

    bc.open_backup(sealed, opened, recipient["key"], runtime=rt)
    assert opened.read_bytes() == payload
    assert stat.S_IMODE(opened.stat().st_mode) == 0o600


@requires_ossl36
def test_seal_open_multi_recipient(recipient, second_recipient, tmp_path):
    rt = recipient["rt"]
    src = _payload(tmp_path / "archive.bin", b"multi-recipient-payload")
    sealed = tmp_path / "backup.cms"
    info = bc.seal_backup(
        src, sealed, [recipient["cert"], second_recipient["cert"]], runtime=rt
    )
    assert info.recipients == 2
    assert bc.inspect_backup(sealed, runtime=rt).recipients == 2

    for who in (recipient, second_recipient):
        out = tmp_path / f"out-{who['key'].stem}.bin"
        bc.open_backup(sealed, out, who["key"], runtime=rt)
        assert out.read_bytes() == b"multi-recipient-payload"


# ---------------------------------------------------------------------------
# Негативы: неверный ключ, tamper, downgrade, unknown suite
# ---------------------------------------------------------------------------
@requires_ossl36
def test_wrong_key_rejected(recipient, second_recipient, tmp_path):
    rt = recipient["rt"]
    src = _payload(tmp_path / "archive.bin")
    sealed = tmp_path / "backup.cms"
    bc.seal_backup(src, sealed, [recipient["cert"]], runtime=rt)
    out = tmp_path / "out.bin"
    with pytest.raises(bc.PqBackupDecryptError):
        bc.open_backup(sealed, out, second_recipient["key"], runtime=rt)
    assert not out.exists()


@requires_ossl36
@pytest.mark.parametrize("tamper_offset", [-1, -17])
def test_tampered_envelope_rejected(recipient, tmp_path, tamper_offset):
    rt = recipient["rt"]
    src = _payload(tmp_path / "archive.bin")
    sealed = tmp_path / "backup.cms"
    bc.seal_backup(src, sealed, [recipient["cert"]], runtime=rt)
    data = bytearray(sealed.read_bytes())
    data[tamper_offset] ^= 0x01
    tampered = tmp_path / "tampered.cms"
    tampered.write_bytes(bytes(data))
    out = tmp_path / "out.bin"
    with pytest.raises(bc.PqBackupError):
        bc.open_backup(tampered, out, recipient["key"], runtime=rt)
    assert not out.exists()


@requires_ossl36
def test_downgrade_enveloped_data_cbc_rejected(recipient, tmp_path):
    rt = recipient["rt"]
    src = _payload(tmp_path / "archive.bin")
    cbc = tmp_path / "cbc.der"
    _ossl_run(
        rt,
        [
            "cms", "-encrypt", "-binary", "-aes-256-cbc", "-keyid",
            "-in", str(src), "-outform", "DER", "-out", str(cbc),
            "-recip", str(recipient["cert"]),
        ],
        cwd=tmp_path,
    )
    with pytest.raises(bc.PqBackupFormatError):
        bc.inspect_backup(cbc, runtime=rt)
    out = tmp_path / "out.bin"
    with pytest.raises(bc.PqBackupFormatError):
        bc.open_backup(cbc, out, recipient["key"], runtime=rt)
    assert not out.exists()


@requires_ossl36
def test_rfc9936_mlkem512_vector_rejected_by_profile(recipient):
    # Вектор RFC 9936 Appendix C — ML-KEM-512/AES-128-GCM: не наш профиль.
    vector = OSSL36_ROOT / "rfc9936_cms.der"
    if not vector.is_file():
        pytest.skip("RFC 9936 vector not present")
    with pytest.raises(bc.PqBackupFormatError):
        bc.inspect_backup(vector, runtime=recipient["rt"])


@requires_ossl36
def test_unknown_mlkem_suite_rejected(recipient, tmp_path):
    rt = recipient["rt"]
    src = _payload(tmp_path / "archive.bin")
    sealed = tmp_path / "backup.cms"
    bc.seal_backup(src, sealed, [recipient["cert"]], runtime=rt)
    blob = sealed.read_bytes()
    # OID ML-KEM-768: 06 09 60 86 48 01 65 03 04 04 02 -> последний байт 01 (ML-KEM-512).
    old = bytes.fromhex("0609608648016503040402")
    new = bytes.fromhex("0609608648016503040401")
    assert blob.count(old) == 1
    bad = tmp_path / "bad-suite.cms"
    bad.write_bytes(blob.replace(old, new))
    with pytest.raises(bc.PqBackupFormatError):
        bc.inspect_backup(bad, runtime=rt)


@requires_ossl36
def test_unknown_content_oid_rejected(recipient, tmp_path):
    rt = recipient["rt"]
    src = _payload(tmp_path / "archive.bin")
    sealed = tmp_path / "backup.cms"
    bc.seal_backup(src, sealed, [recipient["cert"]], runtime=rt)
    blob = sealed.read_bytes()
    # OID aes-256-gcm: 06 09 60 86 48 01 65 03 04 01 2e -> неизвестный 0x63.
    old = bytes.fromhex("060960864801650304012e")
    new = bytes.fromhex("0609608648016503040163")
    assert blob.count(old) == 1
    bad = tmp_path / "bad-content.cms"
    bad.write_bytes(blob.replace(old, new))
    with pytest.raises(bc.PqBackupFormatError):
        bc.inspect_backup(bad, runtime=rt)


@requires_ossl36
def test_garbage_and_plaintext_rejected(recipient, tmp_path):
    rt = recipient["rt"]
    garbage = tmp_path / "garbage.der"
    garbage.write_bytes(b"not a cms envelope at all")
    with pytest.raises(bc.PqBackupFormatError):
        bc.inspect_backup(garbage, runtime=rt)
    empty = tmp_path / "empty.der"
    empty.write_bytes(b"")
    with pytest.raises(bc.PqBackupFormatError):
        bc.inspect_backup(empty, runtime=rt)


# ---------------------------------------------------------------------------
# Обработка путей/ключей и отсутствие хранения приватного ключа
# ---------------------------------------------------------------------------
@requires_ossl36
def test_private_key_permissions_enforced(recipient, tmp_path):
    rt = recipient["rt"]
    src = _payload(tmp_path / "archive.bin")
    sealed = tmp_path / "backup.cms"
    bc.seal_backup(src, sealed, [recipient["cert"]], runtime=rt)
    loose = tmp_path / "loose.key"
    shutil.copyfile(recipient["key"], loose)
    os.chmod(loose, 0o644)
    out = tmp_path / "out.bin"
    with pytest.raises(bc.PqBackupUsageError):
        bc.open_backup(sealed, out, loose, runtime=rt)
    assert not out.exists()


@requires_ossl36
def test_usage_errors(recipient, tmp_path):
    rt = recipient["rt"]
    src = _payload(tmp_path / "archive.bin")
    sealed = tmp_path / "backup.cms"

    with pytest.raises(bc.PqBackupUsageError):
        bc.seal_backup(src, sealed, [], runtime=rt)
    with pytest.raises(bc.PqBackupUsageError):
        bc.seal_backup(src, sealed, [tmp_path / "missing.crt"], runtime=rt)
    with pytest.raises(bc.PqBackupUsageError):
        bc.seal_backup(tmp_path / "missing.bin", sealed, [recipient["cert"]], runtime=rt)
    with pytest.raises(bc.PqBackupUsageError):
        bc.seal_backup(src, src, [recipient["cert"]], runtime=rt)

    bc.seal_backup(src, sealed, [recipient["cert"]], runtime=rt)
    with pytest.raises(bc.PqBackupUsageError):
        bc.seal_backup(src, sealed, [recipient["cert"]], runtime=rt)  # output exists
    with pytest.raises(bc.PqBackupUsageError):
        bc.open_backup(sealed, sealed, recipient["key"], runtime=rt)
    with pytest.raises(bc.PqBackupUsageError):
        bc.open_backup(sealed, tmp_path / "out.bin", tmp_path / "missing.key", runtime=rt)


@requires_ossl36
def test_no_private_key_written_to_data_dir(recipient, tmp_path):
    rt = recipient["rt"]
    data_dir = tmp_path / "data"
    data_dir.mkdir(mode=0o700)
    src = _payload(data_dir / "archive.bin")
    sealed = data_dir / "backup.cms"
    bc.seal_backup(src, sealed, [recipient["cert"]], runtime=rt)
    # В data-dir появился только бэкап; приватный ключ не создавался/не копировался.
    assert sorted(p.name for p in data_dir.iterdir()) == ["archive.bin", "backup.cms"]
    opened = tmp_path / "restored.bin"
    bc.open_backup(sealed, opened, recipient["key"], runtime=rt)
    assert opened.read_bytes() == src.read_bytes()
    assert sorted(p.name for p in data_dir.iterdir()) == ["archive.bin", "backup.cms"]


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def _cli_env() -> dict[str, str]:
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONPATH": str(REPO_ROOT),
        "LC_ALL": "C",
    }
    return env


def _run_cli(args: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "core.crypto.backup_cli", *args],
        cwd=str(REPO_ROOT),
        env=_cli_env(),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        shell=False,
        timeout=180,
    )


def _runtime_args(rt: bc.OpensslRuntime) -> list[str]:
    return [
        "--openssl-bin", rt.openssl_bin,
        "--openssl-lib-dir", rt.ld_library_path or "",
        "--openssl-conf", rt.openssl_conf or "",
    ]


@requires_ossl36
def test_cli_capability_and_roundtrip(recipient, tmp_path):
    rt = recipient["rt"]
    cap = _run_cli(["capability", *_runtime_args(rt)])
    assert cap.returncode == 0, cap.stderr
    payload = json.loads(cap.stdout)
    assert payload["available"] is True
    assert payload["version"] == "3.6.5"

    src = _payload(tmp_path / "archive.bin", b"cli-roundtrip-payload")
    sealed = tmp_path / "backup.cms"
    opened = tmp_path / "restored.bin"
    seal = _run_cli([
        "seal", *_runtime_args(rt),
        "--in", str(src), "--out", str(sealed), "--recipient", str(recipient["cert"]),
    ])
    assert seal.returncode == 0, seal.stderr
    assert json.loads(seal.stdout)["sealed"] is True

    inspect = _run_cli(["inspect", *_runtime_args(rt), "--in", str(sealed)])
    assert inspect.returncode == 0, inspect.stderr
    assert json.loads(inspect.stdout)["recipients"] == 1

    opened_proc = _run_cli([
        "open", *_runtime_args(rt),
        "--in", str(sealed), "--out", str(opened), "--key", str(recipient["key"]),
    ])
    assert opened_proc.returncode == 0, opened_proc.stderr
    assert json.loads(opened_proc.stdout)["opened"] is True
    assert opened.read_bytes() == b"cli-roundtrip-payload"


@requires_ossl36
def test_cli_system_openssl_unavailable(recipient, tmp_path):
    system_bin = shutil.which("openssl")
    if not system_bin:
        pytest.skip("system openssl not installed")
    rt_sys = bc.OpensslRuntime(openssl_bin=system_bin)
    cap = _run_cli(["capability", "--openssl-bin", system_bin])
    version = subprocess.run(
        [system_bin, "version"], capture_output=True, text=True, check=True
    ).stdout
    if version.startswith("OpenSSL 3.6.5") or version.startswith("OpenSSL 3.6.6") or version.startswith("OpenSSL 4."):
        pytest.skip("system openssl is new enough")
    assert cap.returncode == 3
    assert json.loads(cap.stdout)["available"] is False

    src = _payload(tmp_path / "archive.bin")
    sealed = tmp_path / "backup.cms"
    proc = _run_cli([
        "seal", "--openssl-bin", system_bin,
        "--in", str(src), "--out", str(sealed), "--recipient", str(recipient["cert"]),
    ])
    assert proc.returncode == 3
    assert not sealed.exists()


@requires_ossl36
def test_cli_downgrade_rejected_with_format_exit(recipient, tmp_path):
    rt = recipient["rt"]
    src = _payload(tmp_path / "archive.bin")
    cbc = tmp_path / "cbc.der"
    _ossl_run(
        rt,
        [
            "cms", "-encrypt", "-binary", "-aes-256-cbc", "-keyid",
            "-in", str(src), "-outform", "DER", "-out", str(cbc),
            "-recip", str(recipient["cert"]),
        ],
        cwd=tmp_path,
    )
    out = tmp_path / "out.bin"
    proc = _run_cli([
        "open", *_runtime_args(rt),
        "--in", str(cbc), "--out", str(out), "--key", str(recipient["key"]),
    ])
    assert proc.returncode == 4
    assert not out.exists()


@requires_ossl36
def test_cli_wrong_key_decrypt_exit(recipient, second_recipient, tmp_path):
    rt = recipient["rt"]
    src = _payload(tmp_path / "archive.bin")
    sealed = tmp_path / "backup.cms"
    bc.seal_backup(src, sealed, [recipient["cert"]], runtime=rt)
    out = tmp_path / "out.bin"
    proc = _run_cli([
        "open", *_runtime_args(rt),
        "--in", str(sealed), "--out", str(out), "--key", str(second_recipient["key"]),
    ])
    assert proc.returncode == 5
    assert not out.exists()


@requires_ossl36
def test_cli_usage_errors(recipient, tmp_path):
    rt = recipient["rt"]
    proc = _run_cli(["open", *_runtime_args(rt), "--in", str(tmp_path / "x"), "--out", str(tmp_path / "y")])
    assert proc.returncode == 2  # отсутствует --key
    proc = _run_cli(["seal", *_runtime_args(rt)])
    assert proc.returncode == 2
