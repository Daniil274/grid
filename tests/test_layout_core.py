"""Проверки структуры core после переноса плоских модулей в подпакеты.

Тест фиксирует три свойства рефакторинга:
1) модули реально лежат в предметных подпакетах, а каталоги не пустые;
2) старые пути импорта работают через шимы и дают те же объекты модулей;
3) внутренние импорты core направлены на новые пути.
"""

from __future__ import annotations

import ast
import importlib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CORE = ROOT / "src" / "grid" / "core"

# старый модуль -> новый модуль
MOVED = {
    "core.tracker_lifecycle": "core.tracker.lifecycle",
    "core.tracker_operations": "core.tracker.operations",
    "core.tracker_service": "core.tracker.service",
    "core.context": "core.conversation.context",
    "core.context_budget": "core.conversation.context_budget",
    "core.conversation_catalog": "core.conversation.conversation_catalog",
    "core.conversation_store": "core.conversation.conversation_store",
    "core.instruction_snapshot": "core.conversation.instruction_snapshot",
    "core.decisions": "core.conversation.decisions",
    "core.checkpoints": "core.conversation.checkpoints",
    "core.claude_model": "core.models.claude_model",
    "core.claude_cli": "core.models.claude_cli",
    "core.vision_model": "core.models.vision_model",
    "core.responses_model": "core.models.responses_model",
    "core.fallback_model": "core.models.fallback_model",
    "core.bounded_model": "core.models.bounded_model",
    "core.model_access": "core.models.model_access",
    "core.model_catalog": "core.models.model_catalog",
    "core.model_profiles": "core.models.model_profiles",
    "core.model_registry": "core.models.model_registry",
    "core.modalities": "core.models.modalities",
    "core.image_window": "core.models.image_window",
    "core.generated_images": "core.models.generated_images",
}

OLD_TOP_LEVEL = {old.split(".")[1] for old in MOVED}

# представительные объекты, чья идентичность должна сохраниться
REPRESENTATIVES = {
    "core.tracker_lifecycle": "LeaseKeeper",
    "core.tracker_operations": "OperationError",
    "core.tracker_service": "create_bead",
    "core.context": "ContextManager",
    "core.context_budget": "request_tokens",
    "core.conversation_catalog": "ContextCatalog",
    "core.conversation_store": "ConversationStore",
    "core.instruction_snapshot": "ProjectInstructionsSnapshot",
    "core.decisions": "DecisionsModel",
    "core.checkpoints": "Checkpoints",
    "core.model_registry": "ModelRegistry",
    "core.model_profiles": "ModelProfiles",
    "core.model_catalog": "ModalityCatalog",
    "core.model_access": "ModelAccess",
    "core.modalities": "modality_of_mime",
    "core.claude_cli": "ClaudeCodeRunner",
    "core.claude_model": "ClaudeCodeModel",
    "core.responses_model": "StreamedOutputResponsesModel",
    "core.vision_model": "VisionChatCompletionsModel",
    "core.fallback_model": "FallbackModel",
    "core.bounded_model": "BoundedModel",
    "core.image_window": "limit_images",
    "core.generated_images": "ImageCollector",
}


def _module_path(name: str) -> Path:
    parts = name.split(".")[1:]
    return CORE.joinpath(*parts).with_suffix(".py")


def test_moved_modules_live_in_new_packages() -> None:
    for old, new in MOVED.items():
        assert _module_path(new).is_file(), f"нет нового модуля {new}"
        assert _module_path(old).is_file(), f"нет шима на старом пути {old}"
        assert new.rsplit(".", 1)[0] in {"core.tracker", "core.conversation", "core.models"}
        assert new != old


def test_subpackages_are_not_empty() -> None:
    for package in ("tracker", "conversation", "models"):
        directory = CORE / package
        assert directory.is_dir()
        assert (directory / "__init__.py").is_file()
        assert any(p.suffix == ".py" for p in directory.iterdir() if p.is_file())

    empty = [
        str(path.relative_to(ROOT))
        for path in CORE.rglob("*")
        if path.is_dir() and path.name != "__pycache__" and not any(path.iterdir())
    ]
    assert empty == [], f"пустые каталоги в core: {empty}"


def test_moved_module_assets_follow_module() -> None:
    from core.models import model_catalog

    assert model_catalog.SNAPSHOT.is_file()
    assert model_catalog.SNAPSHOT.parent == CORE / "models"


def test_old_imports_are_aliases_with_same_object_identity() -> None:
    for old, new in MOVED.items():
        old_module = importlib.import_module(old)
        new_module = importlib.import_module(new)
        assert old_module is new_module, f"{old} должен быть алиасом {new}"
        symbol = REPRESENTATIVES.get(old)
        if symbol:
            assert getattr(old_module, symbol) is getattr(new_module, symbol)


def test_core_internal_imports_use_new_paths() -> None:
    bad: list[str] = []
    for path in sorted(CORE.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    top = alias.name.split(".")[1] if alias.name.startswith("core.") else ""
                    if alias.name.startswith("core.") and top in OLD_TOP_LEVEL:
                        bad.append(f"{path.relative_to(ROOT)}: import {alias.name}")
            elif isinstance(node, ast.ImportFrom) and node.module:
                if node.module == "core":
                    for alias in node.names:
                        if alias.name in OLD_TOP_LEVEL:
                            bad.append(f"{path.relative_to(ROOT)}: from core import {alias.name}")
                elif node.module.startswith("core."):
                    top = node.module.split(".")[1]
                    if top in OLD_TOP_LEVEL:
                        bad.append(f"{path.relative_to(ROOT)}: from {node.module} import ...")
    assert bad == [], "внутренние импорты core всё ещё указывают на старые пути:\n" + "\n".join(bad)
