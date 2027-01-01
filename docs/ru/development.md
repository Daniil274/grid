# Разработка

[English](../en/development.md) · [Русский](../ru/development.md) · [简体中文](../zh-CN/development.md) · [Оглавление](README.md)

Локальная среда, карта исходников, тесты и проверки, CI/CD, выпуск версии и evals. Установка и эксплуатация — в [deployment.md](deployment.md) и [maintenance.md](maintenance.md).

## Локальная среда

```bash
python -m venv .venv
. .venv/bin/activate          # Windows PowerShell: .\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
python -m pip install -e ".[dev]"
cp .env.example .env
```

Требования: Python 3.11+ (CI проверяет 3.11 и 3.12), Git, ripgrep для `grep_tool`, Node.js 22 для JS-тестов. `pytest.ini` для локального запуска останавливается на первых ошибках (`-x --maxfail=2`); CI переопределяет это через `-o addopts=""`.

Запуск из исходников:

```bash
grid-web-chat --unsafe-single-user --routing routing.yaml --path . --host 127.0.0.1 --port 8000
agent-chat --config examples/coder/config.yaml
grid --help
grid-timeline --help
python -m context_inspector --help
```

Тестовые и отладочные запуски не направляйте на боевые данные и `.env`; live-проверки (Docker-контейнеры, настоящий nginx, боевой сервер) в обычные изменения не входят.

## Карта исходников

| Путь | Назначение |
|---|---|
| `src/grid/core/` | ядро агентов: конфиг (`config/`), фабрики и ходы (`factory/`), контекст/чекпоинты (`context.py`, `checkpoints.py`), действия и политики (`action_policy.py`, `factory/policy.py`), модели (`model_*`, `fallback_model.py`, `metering.py`, `pricing.py`), память (`memory/`), трекер (`tracker/`), индекс кода (`codeindex/`), инструменты (`tool_backends/`, `tool_packages/`), изоляция (`managers/container_manager.py`), компактизация (`compact/`), lazy-режим (`lazy/`), трассировка (`tracing/`), устройства (`devices/`), крипто (`crypto/`), ревизии (`revisions.py`) |
| `src/grid/core/application/` | сборка runtime-поддержки приложения |
| `src/grid/utils/` | общие утилиты: пути (`grid_paths.py`), ограничение файлов (`confined_fs.py`), лимиты процессов (`process_limits.py`), потоки инструментов (`tool_threads.py`), изоляция инструментов (`tool_isolation.py`), логгер, патчи текста |
| `src/grid/tools/` | инструменты агентов (файлы, git, поиск, память, трекер, устройства, кодовая карта, UI, vision) и их рантайм (`runtime/`) |
| `src/grid/schemas/` | Pydantic-схемы конфигурации и контрактов |
| `apps/web_chat/` | веб-чат: FastAPI/uvicorn сервер (`server.py`, `__main__.py`), пространства (`space.py`, `spaces.py`), аккаунты (`accounts/`), чаты и хранилище, загрузки, экспорт, поиск (`search/`), review, Telegram (`telegram/`), devices, голос, push, JS/CSS/HTML интерфейса |
| `apps/cli/agent_chat.py` | диалоговый CLI (`agent-chat`), одноразовые запросы `--message` |
| `apps/cli/grid.py` | служебные команды `grid`, включая `grid serve-mcp` |
| `apps/cli/grid_mcp.py` | MCP-сервер запуска Grid workers из совместимого клиента |
| `apps/cli/grid_control/` | контроллер самоулучшения: сервис, политика, верификатор, Docker-контейнеры экспериментов, хранилище |
| `apps/cli/timeline/`, `apps/cli/context_inspector/` | просмотр трасс выполнения и сохранённого контекста |
| `apps/node/grid_node/`, `apps/node/grid_node_go/` | узел устройства (Python-сторона с драйвером браузера; Go-узел) |
| `scripts/` | офлайн-проверки и утилиты: `release_check.py`, `portability_check.py`, `wheel_check.py`, `check_docs.py`, `check_config.py`, `bench_memory_search.py` |
| `examples/`, `systems/` | примеры агентных систем с `config.yaml`, скиллами и eval; пользовательские/опубликованные системы |
| `deploy/` | systemd-юнит и слайсы, Caddyfile, маршрутизация, опциональный BBR-ingress |
| `docker/` | образы песочницы (`agent/Dockerfile`) и браузерной машины |
| `policies/`, `ACTION_POLICY.md` | политика действий (аудит/блокировка) |
| `evals/` | оценка поиска чатов и самоулучшения (`evals/search`, `evals/self_improvement`) |
| `tests/` | pytest-тесты, JS-тесты (`.test.mjs`, `.test.cjs`, `tests/js/`) |
| `releases/manifest.json`, `src/grid/core/__init__.py` | машинный манифест выпуска и `__version__` |
| `core/`, `utils/`, `tools/`, `schemas/`, `web_chat/`, `grid_control/`, `timeline/`, `context_inspector/`, `grid_node/`, `agent_chat.py`, `grid.py`, `grid_mcp.py` | тонкие шимы совместимости в checkout; см. [Раскладка репозитория и границы миграции](#layout) |
| `CHANGELOG.md`, `AGENTS.md`, `CODEX_WORKERS.md`, `CLAUDE.md` | история изменений и инструкции агентов (не удалять при правках документации) |

Точки входа важных подсистем: `apps/web_chat/__main__.py` (аргументы и режимы сервера), `apps/web_chat/accounts/cli.py` (команды оператора), `src/grid/core/factory/turns.py` (ревизионный gate перед внешними операциями), `src/grid/core/revisions.py` (контракты и манифест ревизии), `src/grid/core/conversation/conversation_store.py` (хранилище чатов), `src/grid/core/crypto/` (GRC2, перенос, PQ-бэкап), `src/grid/utils/process_limits.py` (cgroup), `apps/web_chat/files/download_origin.py` и `deploy/bbr-ingress/` (opt-in BBR).

## <a id="layout"></a>Раскладка репозитория и границы миграции

- Библиотека лежит в `src/grid/`: `core/`, `tools/`, `utils/`, `schemas/`; приложения — в `apps/web_chat/`, `apps/cli/` (`agent_chat.py`, `grid.py`, `grid_mcp.py`, `grid_control/`, `timeline/`, `context_inspector/`) и `apps/node/` (`grid_node/`, `grid_node_go/`). Копий и симлинков нет: у каждой реализации один физический файл.
- Корневые пакеты (`core/`, `utils/`, `tools/`, `schemas/`, `web_chat/`, `grid_control/`, `timeline/`, `context_inspector/`, `grid_node/`) и корневые модули `agent_chat.py`, `grid.py`, `grid_mcp.py` — тонкие шимы совместимости в checkout. Они перенаправляют импорты, запуск модулей через `python -m ...` и прямой запуск скриптов на новые пути; `tools/release_check.py` и `tools/portability_check.py` — тонкие обёртки над `scripts/`. В wheel эти шимы и обёртки не поставляются: `pyproject.toml` отображает `src/grid` и `apps/...` обратно в исторические имена модулей верхнего уровня (`core`, `tools`, `utils`, `schemas`, `web_chat`, `grid_node`, модули CLI), поэтому импорты и консольные команды после установки не меняются (`agent-chat`, `grid`, `grid-web-chat`, `grid-timeline`, `grid-control`, `grid-workshop`).
- `src/grid/core/paths.py` определяет корень проекта, корень библиотеки и пути приложений для checkout и установленного wheel, учитывая `__file__` и Windows. `resolve_tools_directory` переписывает только относительный шаблон `../../tools/...` в `src/grid/tools/...` для checkout; пользовательский каталог `./tools` не трогается.
- Docker и Go: `docker/browser-machine/Dockerfile` копирует `apps/node/grid_node`, его `.dockerignore` разрешает этот путь, а `apps/node/grid_node_go/build.sh` пишет бинарники в `dist/grid-node`. Сервер ищет бинарники ноды в `dist/grid-node`, `apps/node/grid_node/bin` (checkout) и `grid_node/bin` (wheel) либо в `GRID_NODE_BIN_DIR`.
- Границы миграции: корневые шимы оставлены намеренно для старых импортов и путей; не добавляйте код в них — библиотечный код кладите в `src/grid/`, приложения в `apps/`. Не полагайтесь на симлинки (Windows и wheel их не сохраняют). Wheel исключает корневые обёртки и `scripts/`; это проверяет `python scripts/wheel_check.py`.

## Тесты и проверки

Локально:

```bash
pytest -q
node --test tests/*.test.mjs tests/*.test.cjs tests/js/*.test.mjs
ruff check . --select E9,F63,F7,F82 --output-format github
python scripts/portability_check.py
python scripts/release_check.py --json
python scripts/check_docs.py
```

Полный прогон как в CI (все ошибки, маркеры, таймаут):

```bash
python -m pytest -o addopts="" -ra --strict-markers --timeout=300
```

Фокусные наборы:

```bash
python -m pytest -q tests/test_revision_compatibility.py tests/test_context_migration.py
python -m pytest -q tests/test_memory_core.py tests/test_config.py
node --test tests/web_chat_reference.test.mjs
deploy/bbr-ingress/tests/early-refusal.sh
deploy/bbr-ingress/tests/download-origin.sh
node --experimental-default-type=module --test tests/bbr_download_client.test.mjs
python evals/search/run_eval.py --validate-only
```

Границы проверок:

- `ruff` в CI проверяет только ошибки времени выполнения (`E9,F63,F7,F82`), стиль не гейтится;
- pytest в CI идёт на Python 3.11 и 3.12; `portable`-задача проверяет Ubuntu/macOS/Windows с намеренно спрятанными внешними программами (без bd, Docker, Node, Git) через `scripts/portability_check.py` и фокусные тесты трекера/бэкендов/портируемости;
- JS-тесты — Node 22, включая `tests/js/`;
- образы собираются в CI; для `grid-agent` проверяется запуск от `agent`, `rg` и `git` в `/workspace` без capabilities;
- `scripts/release_check.py` офлайн и без зависимостей, поэтому в CI запускается до установки пакетов;
- `early-refusal.sh` и `download-origin.sh` безопасны без root/живого nginx; `live-auth.sh` требует параметры живой инсталляции и шлёт только анонимное чтение; реальные Docker/Playwright/браузерные проверки в CI не входят — не выдавайте их за проверенные;
- никаких live-запусков, перезапусков боевого сервера, правок боевых конфигов и секретов в рамках обычных изменений.

## CI/CD и выпуск

`.github/workflows/ci.yml` (pull request, push в `feature/**`, `fix/**`, `refactor/**`, `workflow_dispatch`, вызов из CD):

- `lint` — ruff только по ошибкам;
- `release` — чистый checkout (`test ! -e .env`, `test ! -e config.yaml`), офлайн `python scripts/release_check.py --json` до установки зависимостей, затем фокусные тесты ревизий;
- `test` — pytest на 3.11 и 3.12;
- `portable` — проверка на Ubuntu/macOS/Windows без внешних инструментов;
- `js` — Node 22 тесты интерфейса;
- `images` — сборка `grid-agent-system` (`.`) и `grid-agent` (`docker/agent`) и проверка инструментов песочницы.

`.github/workflows/cd.yml` (push в `main`/`master`, теги `v*`, `workflow_dispatch`): сначала вызывает CI целиком, затем собирает пакет (`python -m build`) и образы в GHCR (`ghcr.io/<owner>/grid-agent-system`, `ghcr.io/<owner>/grid-agent`). Для тега `v1.2.3` теги образов: `1.2.3`, `1.2`, `latest`, `sha-<коммит>`; тег сверяется с `releases/manifest.json` (`current`) и `core.__version__`; создаётся GitHub Release с пакетом и заметками из коммитов.

Выпуск версии:

1. Обновите `src/grid/core/__init__.py` и запись в `releases/manifest.json` (версия, дата, изменения, тесты, контракты ревизий); убедитесь, что `status`/`activation` честно описывают состояние (0.2.0 — `prepared`, не активирована).
2. `python scripts/release_check.py --json` — `ok: true`, `failed: []`; проверяются схема, отсутствие секретов, уникальность версий, `current == core.__version__`, digest'ы контрактов, `permissions_authority=action_policy`, `legacy_conversations=read-only`, `repin=never`, отсутствие replay/exactly-once, существование файлов тестов.
3. Полные проверки и чистый checkout без боевого `.env`.
4. `git tag v1.2.3 && git push <remote> v1.2.3` — CD публикует пакет, образы и релиз. Push выполняется только по просьбе владельца.
5. Активация на сервере — вручную по [maintenance.md](maintenance.md#обновление-и-откат): резервная копия → просмотр → перезапуск → проверка. Автоматической активации нет.

Правила, которые нельзя обходить: не подменяйте digest'ы и манифест ради публикации; расхождение — сигнал; не коммитьте `.env`, `config.yaml` с секретами, логи, базы и ключи; старые небезопасные сборки выводятся из эксплуатации после проверки новой.

## Evals

### Поиск по чатам

`evals/search/` — воспроизводимый RU/EN eval (корпус `corpus.jsonl`, запросы `queries.jsonl`, пороги `thresholds.json`, результаты `RESULTS.md`). Hybrid по умолчанию использует детерминированный concept-эмбеддер без сети и моделей; eval проверяет изоляцию пользователей, ветки, удалённые чаты, tool-шум и не даёт ослабить пороги.

```bash
python evals/search/run_eval.py --validate-only
python evals/search/run_eval.py --mode both
```

### Самоулучшение администратора

`evals/self_improvement/` — оценка того, насколько хорошо администратор улучшает Grid (результат, качество диффа, процесс, стоимость); судьи-LLM нет, метрики считаются из сохранённых фактов прогона. Нужны Docker, образы `grid-agent-system:local` и `python:3.11-slim`, `OPENROUTER_API_KEY` (из окружения или `.env`).

```bash
python -m evals.self_improvement.probe --reps 3
python -m evals.self_improvement.harness validate
python -m evals.self_improvement.harness run --runs 3
python -m evals.self_improvement.harness report ~/.grid/evals/<stamp>
```

Результаты пишутся в `~/.grid/evals/<stamp>/<case>/<run>/` (`result.json`, `run.json`, `experiments.db`, логи, `scorecard.json`). Подробности кейсов и метрик — в `evals/self_improvement/README.md` и `RESULTS.md`.

## Границы изменений

- Не меняйте контракты ревизий и digest'ы без осознанного выпуска: это сломает совместимость сохранённых диалогов.
- Правки изоляции, политики и крипто требуют соответствующих тестов и честного описания границ (контейнер — не полная песочница от хоста; политика дополняет изоляцию).
- Документация ведётся на трёх языках: `docs/{en,ru,zh-CN}/{deployment,maintenance,development}.md`; компонентные README — краткие точки входа со ссылками на языки.
- Секреты, live-состояние и боевые данные в тесты и примеры не попадают.
