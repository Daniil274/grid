"""Кэш разбора и архивов пакетов инструментов: содержимое, сбои, параллельность."""

import asyncio
import os
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

import core.tool_packages as packages

MODULE = '''from grid_tool import tool


@tool(read_only=True)
def count(text: str = "a b a") -> int:
    """Count things in the text."""
    return len(text.split())
'''


@pytest.fixture(autouse=True)
def clean_caches():
    with packages._cache_lock:
        packages._analyze_cache.clear()
        packages._archive_digests.clear()
        packages._archive_blobs.clear()
        packages._archive_blob_bytes = 0
    yield
    with packages._cache_lock:
        packages._analyze_cache.clear()
        packages._archive_digests.clear()
        packages._archive_blobs.clear()
        packages._archive_blob_bytes = 0


def make_package(root: Path, name: str = "counting", source: str = MODULE) -> Path:
    package = root / name
    package.mkdir(parents=True)
    (package / f"{name}.py").write_text(source, encoding="utf-8")
    return package


def test_unchanged_package_is_parsed_once_and_copies_are_independent(tmp_path, monkeypatch):
    package = make_package(tmp_path)
    calls = []
    real_parse = packages.ast.parse

    def counting_parse(*args, **kwargs):
        calls.append(1)
        return real_parse(*args, **kwargs)

    monkeypatch.setattr(packages.ast, "parse", counting_parse)
    first = packages.analyze(package)
    assert len(calls) == 1
    first.tools[0].params.append({"name": "mutated"})
    first.issues.append("mutated")
    first.files[0]["bytes"] = -1

    second = packages.analyze(package)
    assert len(calls) == 1  # разбор AST не повторялся
    assert second.tools[0].params[0]["name"] == "text"
    assert second.issues == []
    assert second.files[0]["bytes"] > 0
    assert second is not first and second.tools is not first.tools


def test_content_change_with_same_size_and_mtime_is_seen_by_all_views(tmp_path):
    package = make_package(tmp_path)
    path = package / "counting.py"
    before_info = packages.analyze(package)
    before_digest = packages.digest(package)
    before_archive = packages.archive_digest(package)
    stat = path.stat()
    assert "Count things" in path.read_text(encoding="utf-8")

    changed = path.read_text(encoding="utf-8").replace("Count things", "Count thinqs")
    assert len(changed) == len(path.read_text(encoding="utf-8"))
    path.write_text(changed, encoding="utf-8")
    os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns))
    assert path.stat().st_mtime_ns == stat.st_mtime_ns
    assert path.stat().st_size == stat.st_size

    after_info = packages.analyze(package)
    assert after_info.tools[0].description == "Count thinqs in the text."
    assert after_info.tools[0].description != before_info.tools[0].description
    assert packages.digest(package) != before_digest
    assert packages.archive_digest(package) != before_archive


def test_errors_are_not_cached(tmp_path):
    package = make_package(tmp_path)
    (package / "broken.py").write_text("def f(:\n", encoding="utf-8")
    first = packages.analyze(package)
    assert any("invalid syntax" in issue for issue in first.issues)
    second = packages.analyze(package)
    assert any("invalid syntax" in issue for issue in second.issues)
    assert first is not second

    (package / "broken.py").unlink()
    assert packages.analyze(package).issues == []


def test_caches_stay_bounded(tmp_path, monkeypatch):
    monkeypatch.setattr(packages, "_ANALYZE_CACHE_LIMIT", 2)
    monkeypatch.setattr(packages, "_ARCHIVE_DIGEST_LIMIT", 2)
    monkeypatch.setattr(packages, "_ARCHIVE_BLOB_LIMIT", 1)
    for number in range(4):
        package = make_package(tmp_path, f"pkg{number}", MODULE + f"\n# {number}\n")
        assert packages.analyze(package).issues == []
        packages.archive_digest(package)
    assert len(packages._analyze_cache) <= 2
    assert len(packages._archive_digests) <= 2
    assert len(packages._archive_blobs) <= 1
    assert packages._archive_blob_bytes <= packages._ARCHIVE_BLOB_BYTES


def test_archive_blob_cache_is_bounded_by_bytes_and_skips_oversized(tmp_path, monkeypatch):
    packages.archive_digest(make_package(tmp_path, "pkg0", MODULE + "\n# 0\n"))
    package = make_package(tmp_path, "pkg1", MODULE + "\n# 1\n")
    packages.archive_digest(package)
    blob_size = len(packages.package_archive(package)[0])

    # Общий бюджет байт меньше двух архивов: старый блоб вытесняется.
    monkeypatch.setattr(packages, "_ARCHIVE_BLOB_BYTES", blob_size + 1)
    packages.archive_digest(make_package(tmp_path, "pkg2", MODULE + "\n# 2\n"))
    assert packages._archive_blob_bytes <= blob_size + 1
    assert len(packages._archive_blobs) == 1

    # Архив больше допустимого не держим в памяти, но digest остаётся в кэше.
    with packages._cache_lock:
        packages._archive_blobs.clear()
        packages._archive_blob_bytes = 0
    monkeypatch.setattr(packages, "_ARCHIVE_BLOB_BYTES", 10)
    packages.archive_digest(make_package(tmp_path, "pkg3", MODULE + "\n# 3\n"))
    assert packages._archive_blobs == {}
    assert packages._archive_blob_bytes == 0
    assert packages._archive_digests


def test_archive_failure_is_retried(tmp_path, monkeypatch):
    package = make_package(tmp_path)
    calls = []

    def flaky_archive(path):
        calls.append(path)
        if len(calls) == 1:
            raise RuntimeError("disk error")
        return b"archive", "digest-after-fix"

    monkeypatch.setattr(packages, "package_archive", flaky_archive)
    with pytest.raises(RuntimeError, match="disk error"):
        packages.archive_digest(package)
    assert packages.archive_digest(package) == "digest-after-fix"
    assert packages.archive_digest(package) == "digest-after-fix"
    assert len(calls) == 2


def test_concurrent_analysis_and_archives_are_single_flight(tmp_path, monkeypatch):
    package = make_package(tmp_path)
    real_parse = packages.ast.parse
    parses = []
    archive_calls = []

    def slow_parse(*args, **kwargs):
        parses.append(1)
        time.sleep(0.05)
        return real_parse(*args, **kwargs)

    def slow_archive(path):
        archive_calls.append(path)
        time.sleep(0.05)
        return b"data", "one-digest"

    monkeypatch.setattr(packages.ast, "parse", slow_parse)
    with ThreadPoolExecutor(max_workers=5) as pool:
        infos = list(pool.map(lambda _: packages.analyze(package), range(5)))
    assert all(info.issues == [] for info in infos)
    assert len(parses) == 1

    monkeypatch.setattr(packages, "package_archive", slow_archive)
    with ThreadPoolExecutor(max_workers=5) as pool:
        digests = list(pool.map(lambda _: packages.archive_digest(package), range(5)))
    assert digests == ["one-digest"] * 5
    assert len(archive_calls) == 1
    assert packages._analyze_locks == {}
    assert packages._archive_lock_map == {}
    assert packages._digest_lock_map == {}


def test_concurrent_container_preparation_runs_once_and_checks_marker_again(tmp_path, monkeypatch):
    package = make_package(tmp_path)
    calls = []
    ready = {"value": False}

    async def fake_run(args, *, stdin=None, timeout=60.0, raw=False):
        calls.append(list(args))
        await asyncio.sleep(0.01)
        if args[:3] == ["docker", "exec", "cid"] and "test" in args:
            return (0 if ready["value"] else 1), "", ""
        if args[:4] == ["docker", "cp", "-", "cid:/opt/grid-tools"] or args[:3] == ["docker", "cp", "-"]:
            ready["value"] = True
        return 0, "", ""

    monkeypatch.setattr(packages, "_run", fake_run)

    async def scenario():
        gathered = await asyncio.gather(
            *(packages.ensure_in_container("cid", package) for _ in range(6))
        )
        assert len({deployment.root for deployment in gathered}) == 1
        # Следующий вызов после завершения снова проверяет целостность в контейнере.
        await packages.ensure_in_container("cid", package)

    asyncio.run(scenario())
    copies = [call for call in calls if call[:3] == ["docker", "cp", "-"]]
    checks = [call for call in calls if "test" in call]
    assert len(copies) == 1
    assert len(checks) == 2


def test_failed_preparation_is_not_remembered_and_next_attempt_works(tmp_path, monkeypatch):
    package = make_package(tmp_path)
    (package / "requirements.txt").write_text("tabulate==0.9.0\n", encoding="utf-8")
    monkeypatch.setattr(packages, "HOST_CACHE", tmp_path / "cache")
    calls = []
    attempts = {"pip": 0}

    async def fake_run(args, *, stdin=None, timeout=60.0, raw=False):
        calls.append(list(args))
        if "-m" in args and "pip" in args:
            attempts["pip"] += 1
            if attempts["pip"] == 1:
                return 1, "", "index unavailable"
        return 0, "", ""

    monkeypatch.setattr(packages, "_run", fake_run)

    with pytest.raises(packages.PackageError, match="installing tabulate"):
        asyncio.run(packages.ensure_on_host(package))
    deployment = asyncio.run(packages.ensure_on_host(package))
    assert (Path(deployment.root) / ".ready").is_file()
    assert attempts["pip"] == 2


def test_concurrent_host_preparation_runs_once_and_rechecks_ready(tmp_path, monkeypatch):
    package = make_package(tmp_path)
    (package / "requirements.txt").write_text("tabulate==0.9.0\n", encoding="utf-8")
    monkeypatch.setattr(packages, "HOST_CACHE", tmp_path / "cache")
    pip_calls = []

    async def fake_run(args, *, stdin=None, timeout=60.0, raw=False):
        if "-m" in args and "pip" in args:
            pip_calls.append(list(args))
            await asyncio.sleep(0.02)
        return 0, "", ""

    monkeypatch.setattr(packages, "_run", fake_run)

    async def scenario():
        deployments = await asyncio.gather(
            *(packages.ensure_on_host(package) for _ in range(5))
        )
        assert len({deployment.root for deployment in deployments}) == 1
        root = Path(deployments[0].root)
        assert (root / ".ready").is_file()
        # Потеря метки готовности замечается: пакет готовится заново, а не считается прежним.
        (root / ".ready").unlink()
        await packages.ensure_on_host(package)
        assert (root / ".ready").is_file()

    asyncio.run(scenario())
    assert len(pip_calls) == 2


def test_concurrent_ensure_analysis_is_cached(tmp_path, monkeypatch):
    package = make_package(tmp_path)
    parses = []
    real_parse = packages.ast.parse

    def counting_parse(*args, **kwargs):
        parses.append(1)
        return real_parse(*args, **kwargs)

    async def fake_run(args, *, stdin=None, timeout=60.0, raw=False):
        return 1, "", ""

    monkeypatch.setattr(packages.ast, "parse", counting_parse)
    monkeypatch.setattr(packages, "HOST_CACHE", tmp_path / "cache")
    monkeypatch.setattr(packages, "_run", fake_run)

    async def scenario():
        return await asyncio.gather(*(packages.ensure_on_host(package) for _ in range(4)))

    asyncio.run(scenario())
    assert len(parses) == 1
    assert packages._analyze_locks == {}
