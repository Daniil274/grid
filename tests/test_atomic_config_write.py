"""Надёжная атомарная запись конфигураций: общий помощник и его потребители."""

from __future__ import annotations

import os
import stat

import pytest

from core import atomic_write
from core.atomic_write import atomic_write_bytes, atomic_write_text
from core.models import model_profiles
from core import system_store


def test_atomic_write_replaces_content_and_leaves_no_temp(tmp_path):
    target = tmp_path / "config.yaml"
    target.write_text("old\n", encoding="utf-8")

    atomic_write_text(target, "new\n")

    assert target.read_text(encoding="utf-8") == "new\n"
    assert list(tmp_path.iterdir()) == [target]


def test_atomic_write_bytes_creates_parent_and_writes_raw_bytes(tmp_path):
    target = tmp_path / "nested" / "data.bin"

    atomic_write_bytes(target, b"\x00\xffdata")

    assert target.read_bytes() == b"\x00\xffdata"
    assert not list(target.parent.glob("*.tmp"))


def test_failed_replace_keeps_old_content_mode_and_removes_temp(tmp_path, monkeypatch):
    target = tmp_path / "config.yaml"
    target.write_text("old\n", encoding="utf-8")
    target.chmod(0o640)

    def refuse(source, destination):
        raise OSError("replace failed")

    monkeypatch.setattr(atomic_write.os, "replace", refuse)
    with pytest.raises(OSError, match="replace failed"):
        atomic_write_text(target, "new\n")

    assert target.read_text(encoding="utf-8") == "old\n"
    assert stat.S_IMODE(target.stat().st_mode) == 0o640
    assert list(tmp_path.iterdir()) == [target]


def test_failed_fsync_keeps_old_content_and_removes_temp(tmp_path, monkeypatch):
    target = tmp_path / "config.yaml"
    target.write_text("old\n", encoding="utf-8")

    def fail_fsync(fd):
        raise OSError("disk full")

    monkeypatch.setattr(atomic_write.os, "fsync", fail_fsync)
    with pytest.raises(OSError, match="disk full"):
        atomic_write_text(target, "new\n")

    assert target.read_text(encoding="utf-8") == "old\n"
    assert list(tmp_path.iterdir()) == [target]


def test_existing_permissions_are_preserved(tmp_path):
    target = tmp_path / "config.yaml"
    target.write_text("old\n", encoding="utf-8")
    target.chmod(0o604)

    atomic_write_text(target, "new\n")

    assert stat.S_IMODE(target.stat().st_mode) == 0o604


def test_fsyncs_file_and_directory_where_available(tmp_path, monkeypatch):
    target = tmp_path / "config.yaml"
    seen = []
    real_fsync = os.fsync

    def recording_fsync(fd):
        mode = os.fstat(fd).st_mode
        seen.append(stat.S_ISDIR(mode))
        real_fsync(fd)

    monkeypatch.setattr(atomic_write.os, "fsync", recording_fsync)
    atomic_write_text(target, "content\n")

    assert seen, "запись должна вызывать fsync"
    assert False in seen, "fsync файла обязателен"
    if os.name == "posix":
        assert True in seen, "fsync директории обязателен там, где доступен"


def test_system_store_write_is_atomic(tmp_path, monkeypatch):
    target = tmp_path / "system.yaml"
    target.write_text("old: true\n", encoding="utf-8")

    system_store._write(target, "new: true\n")
    assert target.read_text(encoding="utf-8") == "new: true\n"
    assert list(tmp_path.iterdir()) == [target]

    def refuse(source, destination):
        raise OSError("boom")

    monkeypatch.setattr(atomic_write.os, "replace", refuse)
    with pytest.raises(OSError, match="boom"):
        system_store._write(target, "lost: true\n")
    assert target.read_text(encoding="utf-8") == "new: true\n"
    assert list(tmp_path.iterdir()) == [target]


def test_model_profiles_write_is_atomic(tmp_path, monkeypatch):
    target = tmp_path / "model_profiles.json"
    target.write_text('{"old": true}', encoding="utf-8")

    model_profiles._atomic_write(target, {"profiles": {}, "active": "custom"})
    assert model_profiles._read_json(target) == {"profiles": {}, "active": "custom"}
    assert list(tmp_path.iterdir()) == [target]

    def refuse(source, destination):
        raise OSError("boom")

    monkeypatch.setattr(atomic_write.os, "replace", refuse)
    with pytest.raises(OSError, match="boom"):
        model_profiles._atomic_write(target, {"profiles": {"x": 1}, "active": "custom"})
    assert model_profiles._read_json(target) == {"profiles": {}, "active": "custom"}
    assert list(tmp_path.iterdir()) == [target]
