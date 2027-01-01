"""Единый источник штатных дефолтов конфигурации и проверка дрейфа.

Каноническим источником значений по умолчанию считаются файлы в корне
репозитория:

* ``routing.yaml`` — каталог систем для обычной установки;
* ``deploy/routing.yaml`` — тот же каталог для сервера с аккаунтами:
  выводится из ``routing.yaml`` удалением систем, действующих на хост
  (``HOST_ONLY_SYSTEMS``), и пересчётом путей относительно ``deploy/``;
* ``catalog/models.yaml``, ``catalog/providers.yaml``, ``policies/*.yaml``
  и ``examples/*/{config,action-policy}.yaml``.

Каталог ``.grid/config`` — опубликованное зеркало штатных шаблонов. Он не
правится руками: ``scripts/check_config.py --sync`` пересобирает его из
канонических файлов, а ``scripts/check_config.py`` проверяет дрейф.

Порядок явных overrides (от более сильного к более слабому) сохранён как в
runtime:

1. Пользовательский слой ``~/.grid/config`` (``GRID_CONFIG_DIR``): файл слоя
   целиком заменяет документ checkout и имеет приоритет над штатным дефолтом.
2. Явные ссылки внутри документа: ``providers_file``/``models_file`` (или
   inline-объявления ``providers``/``models`` и ``refine``) сильнее переменных
   окружения и поиска каталога по умолчанию.
3. Переменные окружения ``GRID_PROVIDERS_FILE``/``GRID_MODELS_FILE`` — когда
   документ использует ``use``/``refine`` без явной ссылки.
4. Обнаруженный ``catalog/*.yaml``: поиск вверх от каталога конфига, затем
   слой оператора, затем checkout.
5. Штатные дефолты checkout.

Секреты: переменные процесса сильнее checkout ``.env``, а ``~/.grid/.env``
перекрывает и их (так устроены ``load_dotenv`` в точках входа).
"""

from __future__ import annotations

import copy
import os
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Sequence

import yaml

from core.paths import project_root

#: Корень checkout, чьи файлы являются штатными дефолтами.
PROJECT_ROOT = project_root(__file__)

#: Каталог опубликованного зеркала шаблонов (относительно корня).
MIRROR_DIR = ".grid/config"

#: Системы, которые есть только в обычной установке и вырезаются из deploy-каталога.
HOST_ONLY_SYSTEMS = frozenset({"desktop", "video"})

#: Шаблоны путей, попадающих в зеркало ``.grid/config``.
MIRROR_PATTERNS = (
    "routing.yaml",
    "deploy/routing.yaml",
    "catalog/models.yaml",
    "catalog/providers.yaml",
    "policies/action-policy.yaml",
    "examples/*/config.yaml",
    "examples/*/action-policy.yaml",
)

#: Ключи документа, чьи относительные пути пересчитываются для deploy-каталога.
_RELATIVE_PATH_KEYS = ("providers_file", "models_file")
_POLICY_PATH_KEYS = ("policy_file", "system_file")


def _read_yaml(path: Path) -> Any:
    return yaml.safe_load(path.read_text(encoding="utf-8")) or {}


def canonical_files(root: Path = PROJECT_ROOT) -> List[Path]:
    """Все канонические YAML-файлы дефолтов (без зеркала и runtime-данных)."""
    base = Path(root)
    found: List[Path] = []
    for relative in (
        "routing.yaml",
        "deploy/routing.yaml",
        "policies/action-policy.yaml",
    ):
        path = base / relative
        if path.is_file():
            found.append(path)
    for directory in ("catalog", "policies", "examples"):
        root_dir = base / directory
        if root_dir.is_dir():
            found.extend(sorted(root_dir.glob("**/*.yaml")))
    return sorted(set(found))


def mirrored_files(root: Path = PROJECT_ROOT) -> List[Path]:
    """Файлы, которые должны существовать в ``.grid/config`` (относительные пути)."""
    base = Path(root)
    relatives: List[Path] = []
    for pattern in MIRROR_PATTERNS:
        if any(char in pattern for char in "*?["):
            relatives.extend(path.relative_to(base) for path in sorted(base.glob(pattern)))
        else:
            path = base / pattern
            if path.is_file():
                relatives.append(Path(pattern))
    return sorted(set(relatives))


def mirror_path(relative: Path, root: Path = PROJECT_ROOT) -> Path:
    """Куда в зеркале попадает канонический файл *relative*."""
    return Path(root) / MIRROR_DIR / relative


def _positive_paths(document: Mapping[str, Any]) -> Iterable[tuple]:
    """Все (раздел, ключ, путь) документа, которые нужно пересчитать для deploy/."""
    for key in _RELATIVE_PATH_KEYS:
        value = document.get(key)
        if isinstance(value, str) and value.strip() and not Path(value).is_absolute():
            yield ("root", key, value)
    settings = document.get("settings") or {}
    policy = settings.get("action_policy") if isinstance(settings, Mapping) else None
    if isinstance(policy, Mapping):
        for key in _POLICY_PATH_KEYS:
            value = policy.get(key)
            if isinstance(value, str) and value.strip() and not Path(value).is_absolute():
                yield ("settings.action_policy", key, value)
    routing = document.get("routing") or {}
    if isinstance(routing, Mapping):
        value = routing.get("systems_dir")
        if isinstance(value, str) and value.strip() and not Path(value).is_absolute():
            yield ("routing", "systems_dir", value)
        systems = routing.get("systems") or {}
        if isinstance(systems, Mapping):
            for name, spec in systems.items():
                if name in HOST_ONLY_SYSTEMS:
                    continue
                if not isinstance(spec, Mapping):
                    continue
                value = spec.get("config")
                if isinstance(value, str) and value.strip() and not Path(value).is_absolute():
                    yield (f"routing.systems.{name}", "config", value)


def _set_at(document: Dict[str, Any], section: str, key: str, value: str) -> None:
    if section == "root":
        document[key] = value
        return
    target: Any = document
    for part in section.split("."):
        if part == "systems" and isinstance(target, dict) and "systems" in target:
            target = target["systems"]
            continue
        target = target[part]
    target[key] = value


def _rebase(value: str, from_dir: Path) -> str:
    """Пересчитать относительный путь из корня в каталог ``deploy/`` (posix)."""
    rel = Path(value)
    rebased = os.path.relpath(rel.as_posix(), start=from_dir.as_posix())
    return Path(rebased).as_posix()


def derive_deploy_document(main: Mapping[str, Any]) -> Dict[str, Any]:
    """Построить документ ``deploy/routing.yaml`` из ``routing.yaml``.

    Удаляются только host-only системы (``HOST_ONLY_SYSTEMS``) и относительные
    пути пересчитываются от ``deploy/``; остальные поля обязаны совпадать.
    """
    server = copy.deepcopy(dict(main))
    routing = server.get("routing")
    if isinstance(routing, dict) and isinstance(routing.get("systems"), dict):
        systems = routing["systems"]
        for name in list(systems):
            if name in HOST_ONLY_SYSTEMS:
                del systems[name]
    for section, key, value in list(_positive_paths(main)):
        rebased = _rebase(value, Path("deploy"))
        _set_at(server, section, key, rebased)
    return server


def _diff_mapping(left: Any, right: Any, path: str = "") -> List[str]:
    """Небольшой рекурсивный diff для понятного сообщения о дрейфе."""
    changes: List[str] = []
    if isinstance(left, Mapping) and isinstance(right, Mapping):
        for key in sorted(set(left) | set(right), key=str):
            here = f"{path}.{key}" if path else str(key)
            if key not in left:
                changes.append(f"{here}: лишний ключ в проверяемом файле")
            elif key not in right:
                changes.append(f"{here}: ключ отсутствует")
            else:
                changes.extend(_diff_mapping(left[key], right[key], here))
        return changes
    if left != right:
        changes.append(f"{path or '<root>'}: {left!r} != {right!r}")
    return changes


def provider_env_keys(document: Mapping[str, Any]) -> List[str]:
    """Имена переменных окружения с ключами провайдеров из ``catalog/providers.yaml``."""
    keys: List[str] = []

    def _add(value: Any) -> None:
        if isinstance(value, str) and value.strip() and value not in keys:
            keys.append(value.strip())

    providers = document.get("providers") if isinstance(document, Mapping) else None
    if not isinstance(providers, Mapping):
        return keys
    for provider in providers.values():
        if not isinstance(provider, Mapping):
            continue
        _add(provider.get("api_key_env"))
        for item in provider.get("api_keys") or ():
            if isinstance(item, Mapping):
                _add(item.get("api_key_env"))
    return keys


def env_example_assignments(text: str) -> List[str]:
    """Активные (не закомментированные) имена переменных в ``.env.example``."""
    names: List[str] = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        name = line.split("=", 1)[0].strip()
        if name:
            names.append(name)
    return names


def check(root: Path = PROJECT_ROOT) -> List[Dict[str, Any]]:
    """Все проверки источника дефолтов и дрейфа производных файлов."""
    base = Path(root)
    results: List[Dict[str, Any]] = []

    # 1. Зеркало .grid/config совпадает с каноническими файлами.
    expected = mirrored_files(base)
    missing: List[str] = []
    outdated: List[str] = []
    for relative in expected:
        source = base / relative
        mirror = mirror_path(relative, base)
        if not mirror.is_file():
            missing.append(str(relative))
            continue
        if source.read_bytes() != mirror.read_bytes():
            outdated.append(str(relative))
    mirror_root = base / MIRROR_DIR
    extra: List[str] = []
    if mirror_root.is_dir():
        for path in sorted(mirror_root.rglob("*.yaml")):
            relative = path.relative_to(mirror_root)
            if relative not in expected:
                extra.append(str(relative))
    ok = not (missing or outdated or extra)
    details = []
    if missing:
        details.append("нет в зеркале: " + ", ".join(missing))
    if outdated:
        details.append("устарели: " + ", ".join(outdated))
    if extra:
        details.append("лишние в зеркале: " + ", ".join(extra))
    results.append({
        "check": "mirror.canonical",
        "ok": ok,
        "detail": "; ".join(details) if details else f"{len(expected)} файлов совпадают",
    })

    # 2. deploy/routing.yaml выводится из routing.yaml.
    main_path = base / "routing.yaml"
    server_path = base / "deploy" / "routing.yaml"
    if main_path.is_file() and server_path.is_file():
        main_doc = _read_yaml(main_path)
        server_doc = _read_yaml(server_path)
        derived = derive_deploy_document(main_doc)
        changes = _diff_mapping(server_doc, derived)
        results.append({
            "check": "deploy.routing",
            "ok": not changes,
            "detail": "; ".join(changes[:5]) if changes else "совпадает с производным от routing.yaml",
        })
    else:
        results.append({
            "check": "deploy.routing",
            "ok": False,
            "detail": "routing.yaml или deploy/routing.yaml отсутствует",
        })

    # 3. .env.example содержит все ключи провайдеров из каталога.
    providers_path = base / "catalog" / "providers.yaml"
    env_path = base / ".env.example"
    if providers_path.is_file() and env_path.is_file():
        env_keys = env_example_assignments(env_path.read_text(encoding="utf-8"))
        required = provider_env_keys(_read_yaml(providers_path))
        missing_env = [key for key in required if key not in env_keys]
        results.append({
            "check": "env.example",
            "ok": not missing_env,
            "detail": "нет в .env.example: " + ", ".join(missing_env) if missing_env
            else f"все {len(required)} ключей провайдеров объявлены",
        })
    else:
        results.append({
            "check": "env.example",
            "ok": False,
            "detail": "catalog/providers.yaml или .env.example отсутствует",
        })

    return results


def sync_mirror(root: Path = PROJECT_ROOT) -> List[Path]:
    """Пересобрать ``.grid/config`` из канонических файлов; вернуть изменённые."""
    base = Path(root)
    changed: List[Path] = []
    for relative in mirrored_files(base):
        source = base / relative
        mirror = mirror_path(relative, base)
        content = source.read_bytes()
        if mirror.is_file() and mirror.read_bytes() == content:
            continue
        mirror.parent.mkdir(parents=True, exist_ok=True)
        mirror.write_bytes(content)
        changed.append(mirror)
    return changed
