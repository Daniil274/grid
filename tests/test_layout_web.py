"""Раскладка предметных модулей web_chat и совместимость старых путей.

Проверяет, что перенесённые модули лежат в подпакетах ``files``, ``media``
и ``billing``, что старые плоские пути остаются алиасами тех же модулей,
что внутренние импорты web_chat идут на новые пути, а доступ к ресурсам
(корень проекта у voice, статические файлы server) не изменился.
"""

from __future__ import annotations

import ast
import importlib
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
WEB_CHAT = REPO_ROOT / "apps" / "web_chat"

# Старый плоский модуль -> новый подпакет.
MOVED = {
    "uploads": "files",
    "chunked_uploads": "files",
    "attachments": "files",
    "explorer_api": "files",
    "export": "files",
    "export_api": "files",
    "download_origin": "files",
    "views": "files",
    "voice": "media",
    "voice_turns": "media",
    "audio_ingress": "media",
    "media_probe": "media",
    "media_response": "media",
    "ui_document": "media",
    "ui_state": "media",
    "entitlements": "billing",
    "usage": "billing",
    "usage_snapshot": "billing",
    "spend": "billing",
    "prices": "billing",
    "opencode_quota": "billing",
    "chatgpt_quota": "billing",
    "limits": "billing",
    "model_preference": "billing",
}

# Маршрутные функции, которые сервер берёт из перенесённых модулей.
ROUTE_REGISTRARS = {
    ("files", "uploads"): "register_upload_routes",
    ("files", "chunked_uploads"): "register_chunked_upload_routes",
    ("files", "explorer_api"): "register_explorer_routes",
    ("files", "export_api"): "register_export_routes",
    ("files", "export_api"): "register_public_share_routes",
    ("media", "voice"): "register_voice_routes",
    ("media", "voice_turns"): "register_turn_routes",
}


def test_moved_modules_are_in_subject_packages():
    for old, package in MOVED.items():
        canonical = WEB_CHAT / package / f"{old}.py"
        shim = WEB_CHAT / f"{old}.py"
        assert canonical.is_file(), canonical
        assert shim.is_file(), shim
        # В старом файле не должно остаться исходного кода: только шим.
        assert "sys.modules" in shim.read_text(encoding="utf-8")
        assert len(shim.read_text(encoding="utf-8").splitlines()) < 25


def test_old_paths_are_the_same_module_objects():
    for old, package in MOVED.items():
        legacy = importlib.import_module(f"web_chat.{old}")
        canonical = importlib.import_module(f"web_chat.{package}.{old}")
        assert legacy is canonical, old
        assert legacy.__name__ == f"web_chat.{package}.{old}"


def test_old_imports_keep_public_symbols():
    from web_chat import download_origin, export, model_preference, prices, uploads, views
    from web_chat.billing import model_preference as canonical_model_preference
    from web_chat.files import download_origin as canonical_download_origin

    assert uploads.UploadError is importlib.import_module("web_chat.files.uploads").UploadError
    assert callable(views.serialize_message)
    assert callable(export.document_of)
    assert download_origin.meta_tag is canonical_download_origin.meta_tag
    assert prices.main is importlib.import_module("web_chat.billing.prices").main
    assert model_preference.KEY == canonical_model_preference.KEY


def test_internal_imports_use_new_paths_only():
    bad: list[str] = []
    for path in WEB_CHAT.rglob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    parts = alias.name.split(".")
                    if len(parts) >= 2 and parts[0] == "web_chat" and parts[1] in MOVED:
                        bad.append(f"{path.relative_to(REPO_ROOT)}:{node.lineno}: {alias.name}")
            elif isinstance(node, ast.ImportFrom):
                module = node.module or ""
                parts = module.split(".")
                if parts and parts[0] == "web_chat":
                    if len(parts) >= 2 and parts[1] in MOVED:
                        bad.append(f"{path.relative_to(REPO_ROOT)}:{node.lineno}: {module}")
                    elif module == "web_chat" and node.level == 0:
                        for alias in node.names:
                            if alias.name in MOVED:
                                bad.append(f"{path.relative_to(REPO_ROOT)}:{node.lineno}: web_chat.{alias.name}")
    assert not bad, "\n".join(bad)


def test_route_registrars_are_available_on_new_paths():
    for (package, module), name in ROUTE_REGISTRARS.items():
        mod = importlib.import_module(f"web_chat.{package}.{module}")
        assert callable(getattr(mod, name)), f"{package}.{module}.{name}"


def test_voice_resource_root_and_server_static_files():
    from web_chat import server
    from web_chat.media import voice

    assert voice.ROOT_DIR == REPO_ROOT
    assert server.ROOT == WEB_CHAT
    assert (server.ROOT / "index.html").is_file()
    assert (server.ROOT / "js" / "main.js").is_file()


def test_monkeypatch_on_legacy_module_reaches_canonical(monkeypatch):
    from web_chat import uploads
    from web_chat.files import uploads as canonical

    calls: list[object] = []

    def fake(*args, **kwargs):
        calls.append((args, kwargs))
        return (1, "name", 1)

    monkeypatch.setattr(uploads, "open_in_workspace", fake)
    assert canonical.open_in_workspace is fake
    assert canonical.open_in_workspace("space", "file") == (1, "name", 1)
    assert calls


@pytest.mark.parametrize("module", ["web_chat.prices", "web_chat.billing.prices"])
def test_prices_still_runs_as_module(module):
    result = subprocess.run(
        [sys.executable, "-m", module, "--help"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    assert "refresh" in result.stdout
