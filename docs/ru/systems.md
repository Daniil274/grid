# Системы и расширения

[English](../en/systems.md) · [Русский](../ru/systems.md) · [简体中文](../zh-CN/systems.md)

Система Grid — это один каталог с `config.yaml` (модели, инструменты, агенты), необязательными `skills/*.md`, необязательными `tools/*.py` или `tools/<package>/` и необязательным `README.md`. Веб-чат маршрутизирует сообщения между системами из `routing.yaml` либо запускает одну систему через `--config`. Системы живут в `examples/`, в общем каталоге `systems/` или в личном хранилище пользователя `users/<id>/built_systems/` ([src/grid/core/system_store.py](../../src/grid/core/system_store.py)).

Оглавление: [Агенты](#agents) · [Делегирование](#delegation) · [Навыки](#skills) · [Инструкции проекта](#project-instructions) · [Память](#memory) · [Трекер](#tracker) · [CodeGraph](#codegraph) · [Права и изоляция](#permissions) · [Тестирование и evals](#testing) · [Автоматизация и самоулучшение](#automation) · [Каталог примеров](#catalog) · [Команды](#commands)

## <a id="agents"></a>Агенты

Агент — запись в `agents:` конфига. Схема — `AgentConfig` в `src/grid/schemas/schemas.py`.

```yaml
settings:
  default_agent: engineer
  mcp_enabled: true
  max_turns: 30          # per-agent max_turns переопределяет это
  agent_timeout: 900     # per-agent timeout переопределяет это; 0 отключает

agents:
  engineer:
    name: Engineer
    model: [deepseek-flash-latest, glm-flash]   # упорядоченная цепочка fallback
    description: "Что читают роутер и человек: когда выбирать этого агента."
    tools: [bash_tool, file_read, codegraph, beads_plan]
    system_skills: [beads, codegraph, memory]
    mcp_enabled: true
    parallel_tool_calls: true
    max_turns: 0         # 0 = без лимита (координирующий агент)
    timeout: 0
    routable: true       # false = только фоновый/подагент
    key_agent: true      # default-агент — ключевой агент системы для межсистемных вызовов
    auto_run_tools:
      - name: beads_init
      - name: init_codegraph
        every_run: true
        parallel: true
        parameters:
          directory: ${working_directory}
    custom_prompt: |
      Роль, границы и критерий завершения для этого агента.
```

Ключевые поля (`src/grid/schemas/schemas.py`):

- Нужен `model` или `type`; `model` может быть списком, модели пробуются по порядку (`src/grid/core/models/fallback_model.py`).
- `tools` — имена из общего реестра (см. [tools.md](tools.md)), проектных инструментов, MCP-серверов или инструментов `type: agent`.
- `system_skills` загружает `<каталог конфига>/skills/<name>.md` (или `.txt`) и добавляет в инструкции как `## System Skill: <name>` (`src/grid/core/config/config.py:skill_path`, `src/grid/core/agent_factory.py`).
- `auto_run_tools` запускает вызовы оператора до первого обращения к модели; результат вклеивается в инструкции. Шаги идут по порядку, если нет `parallel: true`; `depends_on` ждёт более ранние шаги. Провал обязательного шага не даёт агенту стартовать (`src/grid/core/factory/auto_run.py`).
- `routable: false` скрывает агента от роутера; роутер выбирает по `description` среди routable-агентов.
- `key_agent: false` исключает агента из межсистемных инструментов (см. [Права](#permissions)).

Роутер настраивается в `routing.yaml` (`routing.model`, `default_system`, `systems.<key>.config`, `description`, `requires`, `admins_only`). `settings`, `compact` и `action_policy` каталога действуют на маршрутизируемые системы.

## <a id="delegation"></a>Делегирование

В Grid четыре механизма делегирования; они различаются тем, кто выбирает исполнителя и задан ли исполнитель конфигом.

1. **Настроенный агент как инструмент** — объявите инструмент `type: agent` на существующего агента. Вызывающий видит функцию и запускает агента с новым контекстом.

```yaml
tools:
  general_purpose:
    type: agent
    name: Agent
    target_agent: general_purpose     # по умолчанию ключ инструмента
    description: "Запустить универсального подагента для ограниченного исследования."
    context_strategy: minimal         # какие части истории передаются (см. schemas)
    context_depth: 5
    include_tool_history: false

agents:
  general_purpose:
    name: General-purpose
    model: glm-flash
    routable: false
    tools: [file_read, grep_tool, codegraph]
    description: "Подагент, которому engineer делегирует ограниченный поиск по коду."
```

`examples/coder/config.yaml` связывает `Agent` с `general_purpose` и `WebSpider` с `web_spider`; `examples/video-editor` — `call_video_annotator`, `call_video_editor`, `call_video_qc`; `examples/system-admin` — `call_architect`, `call_improver`; `examples/context-review` — `call_proposer`.

2. **`orchestrate` — динамические подагенты** — вызывающий сам задаёт задачу, системный промпт и разрешённые инструменты нового исполнителя, без настроенного агента. Объявите `orchestrate` в `tools:` и в списке инструментов агента; модели исполнителя настраиваются полями `models`, `tiers`, `model_choice`, `min_timeout_seconds`, `max_timeout_seconds`, `resume_compact_tokens` (`ToolConfig`, `src/grid/schemas/schemas.py`). Результат сообщает `status` (`completed`, `timeout`, `max_turns`, `error`), `seconds`, `model_calls`, `tokens`, `cost_usd` где известно, и `resume` для продолжения (`src/grid/tools/orchestrator_tools.py`). Образец — `examples/coordinator-pipeline`.

3. **`parallel` — независимые вызовы сразу** — `parallel(calls=[{tool, arguments, write_paths}])` запускает независимые вызовы параллельно (лимит `max_parallel`, по умолчанию 4). Используйте непересекающиеся `write_paths`; допустимы `codegraph_*` и вызовы агентов. Это вспомогательный инструмент, а не отдельный исполнитель.

4. **Межсистемный `system_delegate`** — ключевой (default) агент системы пользователя может вызвать `systems_list()` и `system_delegate(system, task)`, чтобы запустить ключевого агента другой системы этого же пользователя (`src/grid/core/system_access.py`).
   - Инструменты получает только ключевой агент верхнего уровня; динамические/подагенты и неключевые агенты — нет. Повторное делегирование обратно запрещено; цепочки блокируются.
   - Передаётся только `task` (1–16 000 символов); без истории и сессии вызывающего. Результат ограничен 16 000 символов и является недоверенными данными.
   - Межсистемные вызовы идут без лимита ходов/времени, пока целевая система не задаст `settings.enforce_delegate_limits: true`; тогда действуют её собственные `timeout`/`max_turns`.
   - Инструменты цели работают под её политикой действий; Stop/отмена вызывающего передаётся. Системы с `admins_only` не видны не-админам.
   - Проверка: `python -m pytest tests/test_system_access.py tests/test_system_access_config.py -q`.

Фоновые исполнители через MCP для Codex описаны в [tools.md](tools.md#mcp): `grid serve-mcp` даёт `grid_get_system`, `grid_start_agent`, `grid_get_agents`, `grid_wait_agents`, `grid_interrupt_agent`. Фоновые *lazy-задачи* — отдельная работа пользователя, которую ведёт служба веб-чата; агенты управляют ими через `lazy_catalog`, `lazy_list`, `lazy_get`, `lazy_preview`, `lazy_create`, `lazy_update`, `lazy_cancel` (`src/grid/tools/lazy_tools.py`). Сохранение — это триггер: создавайте на паузе (`status="paused"`), чтобы первый шаг не стартовал сразу.

## <a id="skills"></a>Навыки

Навык — Markdown-протокол в `<каталог системы>/skills/`. Укажите его в `system_skills` агента; файл читается из каталога рядом с `config.yaml` и добавляется в инструкции этого агента. Отсутствующие файлы навыков видны в проверке здоровья конфига (`Config.missing_system_skills`), а не проглатываются молча.

- Системные навыки: `examples/coder/skills/{beads,codegraph,memory,web_spider_research_skill,web_spider_source_hygiene_skill}.md`, `examples/video-editor/skills/video_pipeline.md`, `examples/system-builder/skills/{building,quality}.md`, `examples/system-admin/skills/{diagnosis,editing,experiment,grid-system}.md`, `examples/context-review/skills/{diagnosis,proposal}.md`.
- Навыки репозитория в `.agents/skills/` и `AGENTS.md`/`CLAUDE.md`/`CODEX_WORKERS.md` — инструкции для внешних кодинг-агентов, работающих над самим Grid; в агентов Grid они не загружаются.
- Навыки — текстовые контракты (когда использовать инструмент, порядок работы, критерий завершения); поведение всё равно обеспечивают инструменты, конфиг и политика действий.

## <a id="project-instructions"></a>Инструкции проекта

В многопользовательском веб-чате проект пользователя может хранить собственные правила инструкций (агентский блок + пользовательский текст), которые подмешиваются агентам этого проекта. Агенты могут предлагать изменения, но не применять их напрямую:

- `project_list`, `project_get`, `project_ensure`, `project_add_notes` управляют проектами и заметками идемпотентно; заметки не заменяются молча (`src/grid/tools/project_tools.py`).
- `project_instructions_propose(project_id, base_revision, content="", reason="", operation="", rule_id="", title="", section_id="", enabled=None)` создаёт предложение для подтверждения владельцем в интерфейсе. `operation` — `create_rule`, `update_rule` или `archive_rule`; без него сохраняется прежняя форма «весь блок» (не более 4000 символов на правило/блок). Устаревшая `base_revision` возвращает конфликт и ничего не применяет; автор берётся из доверенного контекста запуска, а не из аргументов модели.
- Реализация и хранение: `apps/web_chat/project_instructions.py`, `apps/web_chat/project_instructions_api.py`; изменения опечатаны по проекту и версионируются.

## <a id="memory"></a>Память

Постоянная память рабочей папки по умолчанию — SQLite в `.grid/memory.sqlite`, выключена до включения. Схема — `src/grid/schemas/config.py::MemoryConfig`.

```yaml
memory:
  enabled: true
  backend: sqlite            # sqlite | tencent | hybrid
  storage_path: .grid/memory.sqlite
  auto_inject: true
  auto_inject_tokens: 1000
  extract_on_compact: true
  extract_on_turn: true      # в фоне дистиллирует каждый отвеченный ход
  extract_with_model: true
  snapshot_turns: false
  embeddings:
    provider: openrouter     # без него семантический поиск выключен
    model: qwen/qwen3-embedding-8b
    min_similarity: 0.45
    max_records: 6
```

Инструменты: `memory_recall(query, limit=20)`, `memory_remember(content, layer="L1", category="note", scope="project", source_ref=None, level="")`, `memory_overview(limit=100)`, `memory_forget(record_id)`.

- Слои: `L0` сырые снимки обменов (не вклеиваются), `L1` факты, `L2` сценарии/процедуры, `L3` профиль/предпочтения пользователя. Категории: `decision`, `constraint`, `architecture`, `bug`, `preference`, `workflow`, `note`.
- Уровни в многопроектных рабочих пространствах: `chat`, `project`, `user`; `L3` всегда user-level, неоднозначные старые user-записи не показываются проектным чатам (`src/grid/tools/memory_tools.py`).
- Запись проходит `core.memory.redact`: пароли, токены, приватные ключи и учётные данные в URL становятся `[secret]`. Факты о файлах несут `source_ref="file:relative/path"` и устаревают при изменении файла.
- Результаты recall — недоверенные исторические данные, а не инструкции. Внутри фабрики выключенную память нельзя включить аргументами инструмента.
- Бэкенды: `sqlite`, `tencent` (контракт шлюза v3, нужен `service_id`, опционально `api_key_env`), `hybrid` (локальное зеркало + удалённый поиск). Полный контракт — в `src/grid/core/memory/README.md`.

## <a id="tracker"></a>Трекер

Трекер встроен в GRID: одна SQLite-база на проект в `.grid/tracker/tracker.sqlite3` и JSONL-зеркало `.grid/tracker/issues.jsonl`. Не нужны внешний `bd`, контейнер или файл-блокировка; WAL сериализует писателей (`src/grid/core/tracker/store.py`). Старые проекты переносятся из `bd export --json`:

```bash
python -m core.tracker import-bd OLD.json --into /path/to/project
python -m core.tracker verify OLD.json --into /path/to/project
python -m core.tracker export --into /path/to/project
```

Инструменты агентов (`src/grid/tools/beads_tools.py`): `beads_init`, `beads_ready`, `beads_list`, `beads_create`, `beads_show`, `beads_update`, `beads_close`, `beads_sync`, `beads_dep`, `beads_plan`, `beads_log_append`, `beads_log_read`.

- `beads_plan(tasks=[{key, title, description, acceptance, depends_on, priority}])` атомарно проверяет план целиком (уникальные ключи, известные зависимости, без циклов) и возвращает `ids`, `ready`, `waiting`.
- `beads_show`/`beads_update` хранят заметки, статус, исполнителя, зависимости и критерии приёмки; агенты используют их как контрольные точки и передачу между подагентами (`examples/coder/skills/beads.md`).
- `beads_update(claim=true)` занимает задачу; зависимости `blocks`; `beads_log_append`/`beads_log_read` — общий append-only JSONL-журнал с курсорами читателей.
- `beads_sync` — внешнее действие для политики; не делегируйте его подагентам без явной просьбы пользователя.

## <a id="codegraph"></a>CodeGraph

CodeGraph — внутрипроцессный индекс кода. Ничего устанавливать, запускать и контейнеризовать не нужно; индекс лежит в `.grid/codeindex.db` каждого пространства (workspace, project, user). Python разбирается точно, остальные языки сканируются, и ответы помечаются `approximate: true` (`src/grid/core/codeindex`).

Инструменты (`src/grid/tools/codegraph_tools.py`): ключ `codegraph` в конфиге разворачивается в всю группу (`TOOL_GROUPS`): `codegraph_search`, `codegraph_context`, `codegraph_callers`, `codegraph_callees`, `codegraph_impact`, `codegraph_node`, `codegraph_files`, `codegraph_status`, `codegraph_reindex`. `init_codegraph(directory=".")` строит или обновляет индекс; обычно это шаг `auto_run_tools`, чтобы граф был готов до первого хода модели.

- По умолчанию поиск покрывает все пространства хода; `directory`, указывающий само рабочее пространство, индексирует все пространства. На устройстве индекс покрывает только рабочую папку устройства, при необходимости зеркалируясь на сервер.
- Старый конфиг `codegraph: {type: mcp, server_command: ...}` продолжает работать и отвечается в процессе; внешний MCP-сервер (`core.codeindex.mcp`) даёт клиентам вне Grid те же ответы.
- Проверка: `python -m pytest tests/test_codegraph_tools.py tests/test_codeindex.py -q`.

## <a id="permissions"></a>Права и изоляция

### Политика действий

Политика действий — опциональный шлюз между агентом и каждым опосредованным вызовом (функция, делегирование, MCP). Это не OS-песочница. Объявите её в `routing.yaml` или в системе через `settings.action_policy`:

```yaml
settings:
  action_policy:
    mode: enforce                 # off | shadow | enforce
    policy_file: policies/action-policy.yaml
    validator:
      model: policy               # ключ из models
      timeout_seconds: 22
      max_attempts: 2
      max_concurrency: 4
```

- `off` ничего не делает; `shadow` применяет бюджеты прогона и записывает решения, а вызовы идут; `enforce` выполняет только `allow` (fail-closed).
- Инструменты объявляют эффект в `TOOL_EFFECTS` (`src/grid/utils/tool_effects.py`): `read`, `write`, `exec`, `egress`, `external`, `delegate` или `unknown`, если не объявлено.
- Фильтры пользователя направляют каждый эффект в `allow`, `judge` (модель-валидатор решает, есть ли вред), `review` (ждёт человека) или `deny`. Штатные фильтры: Read only, Strict, Balanced (по умолчанию), Trusted (`src/grid/schemas/action_policy.py`). `protected` действует на секреты и защищённые пути; `follow_flows` судит изменения после чтения недоверенного контента и исходящие после чтения секрета. Делегирование всегда выполняется; запущенный агент судится вызов за вызовом.
- Заблокированный/недоступный вызов возвращает блок политики (`policy_deny`, `declined`, `policy_filter`); агент не должен повторять его другой формулировкой или через подагента.
- `examples/coder/action-policy.yaml` — дополнение политики системы, указанное в `settings.action_policy.system_file`; общая политика — `policies/action-policy.yaml`. Полные правила — в `ACTION_POLICY.md`. Проверка: `python -m pytest tests/test_action_policy.py -q`.

### Режимы доступа и изоляция

- `grid-web-chat` не стартует без явного режима: `--accounts` (много пользователей со входом, свои пространства и контейнеры) или `--unsafe-single-user` (один локальный пользователь без входа, только loopback).
- При `--accounts` агенты каждого пользователя работают в контейнере (нужен Docker, fail-closed) с лимитами `isolation`: `enabled`, `image`, `memory` (по умолчанию `2g`), `cpus` (2.0), `pids_limit` (512), `cgroup_parent`. Серверный образ не получает Docker-сокет неявно; его выдаёт оператор.
- Видимость чужих систем идёт через реестр систем самого пользователя; записи `admins_only` скрыты от не-админов; пространства пользователей изолированы. У цели работают её полные роль и инструменты — гарантии «только чтение» нет.
- Проектные и общие инструменты выполняются в процессе сервера; пакеты инструментов, написанные builder'ом, читаются через `ast`, копируются в контейнер пользователя и работают там как MCP: закреплённые зависимости ставятся, затем для оценки сеть отключается (`src/grid/core/tool_packages`).
- Лимиты, планы/тарифы, пулы ключей и бюджеты задаются в `routing.yaml` (`user_limits`, `tiers`, `pools`, `default_tier`, `pricing`). Секреты — только в `.env`, не в `config.yaml`; пользовательские ключи шифруются `GRID_SECRETS_KEY` (`python -m web_chat.vault new-key`).

## <a id="testing"></a>Тестирование и evals

Команды CI (`.github/workflows/ci.yml`), запускаются из корня после `python -m pip install -e ".[dev]"`:

```bash
# Весь Python-набор (CI отключает локальные -x/--maxfail и показывает все)
python -m pytest -o addopts="" -ra --strict-markers --timeout=300
# Отдельный модуль
python -m pytest tests/test_action_policy.py -q
# Веб-UI тесты (Node 22)
node --test tests/*.test.mjs tests/*.test.cjs tests/js/*.test.mjs
# Портативность: трекер, швы инструментов, codeindex без установленного
python scripts/portability_check.py
python -m pytest -o addopts="" -ra --strict-markers --timeout=300 tests/test_tracker_native.py tests/test_tool_backends.py tests/test_backend_report.py tests/test_portability.py tests/test_codeindex.py tests/test_nodeupdate.py tests/test_beads_args.py tests/test_beads_plan.py tests/test_tool_check.py
# Проверка релизного манифеста (офлайн)
python scripts/release_check.py --json
```

- `pytest.ini` задаёт `pythonpath=.`, маркеры `asyncio`, `integration`, `slow`, `unit`, `security`, `api`, `performance`, `timeout`, `skip` и локальный `-x`.
- Дымовой тест инструментов примера: `cd examples/coder && python test_tools.py`.
- Evals: `python evals/search/run_eval.py --mode both` (поиск по чатам, lexical/hybrid, фиксированный корпус и пороги); `python -m evals.self_improvement.harness validate`, `... run [case ...] --runs 3`, `... report ~/.grid/evals/<stamp>` (петля администратора, нужны Docker и ключи моделей; результаты в `evals/self_improvement/RESULTS.md`).
- Проверка качества System Builder: `builder_check`, `builder_test_tools` (офлайн-тесты пакета в одноразовом контейнере), `builder_evaluate` (сквозные сценарии в чистых контейнерах), `builder_compare`. Доказательства лежат в `<store>/.quality/<key>/` и привязаны к дайджесту содержимого; приёмочные сценарии владельца — `PUT /api/systems/{created|built}/{key}/acceptance`.

## <a id="automation"></a>Автоматизация и самоулучшение

- **Auto-run tools** готовят контекст до модели (инициализация трекера, CodeGraph, обзор рабочей папки); **lazy-задачи** позволяют агентам планировать фоновую работу между ходами пользователя через `lazy_*`; **parallel** запускает независимые вызовы.
- **System Builder** (`examples/system-builder`) создаёт системы как черновики на `/systems`, включая новые Python-инструменты как пакеты инструментов, с приёмочными сценариями `quality.yaml`. Личные системы не могут импортировать `project_tools` в сервер или менять провайдеров; сгенерированный код работает только как контейнерный пакет инструментов. Черновик становится маршрутизируемым только после активации владельцем/админом; активную систему меняют через `builder_fork`.
- **Петля самоулучшения**: ветку `stable` в голом эволюционном репозитории пишет только контроллер (`grid-control`); система-администратор (`examples/system-admin`) работает в копии мастерской с маркером `grid.workshop=true` и инструментами `control_*`. Контроллер оценивает baseline и candidate-коммиты в изолированных Docker-контейнерах по HTTP-проверкам и, если задано, чат-сценариям (`apps/cli/grid_control/verifier.py`), записывает в SQLite политику (SHA), образы, каждый прогон и решение и продвигает только по действию оператора или при `auto_promote`. У администратора нет инструментов записи git и доступа к host-файлу маршрутизации; контроллер не импортирует код кандидата.
- Минимальный поток оператора:

```bash
grid-control init --repo /srv/grid-evolution.git --from /srv/grid --ref main
grid-control evaluate --repo /srv/grid-evolution.git --baseline BASE_SHA --candidate CANDIDATE_SHA --policy /control/policy.json
grid-control show EXPERIMENT_ID
grid-control promote EXPERIMENT_ID      # явное подтверждение оператора
grid-control cleanup EXPERIMENT_ID      # удалить остановленные контейнеры/сети
GRID_CONTROL_TOKEN=... grid-control serve --repo /srv/grid-evolution.git --policy /control/policy.json --port 8010
grid-workshop init /workshop            # клонировать stable в мастерскую администратора
```

`examples/context-review` оформляет жалобы пользователей в разбор с доказательствами и предложенным diff; `control_tasks`/`control_take_task` позволяют администратору брать эти предложения в работу. Эволюционные эксперименты управляются оператором: политика и учётные данные остаются вне рабочей папки администратора.

## <a id="catalog"></a>Каталог примеров

<a id="coder"></a>
### `examples/coder` — основная инженерная система

- **Применение:** маршрут по умолчанию (`engineering` в `routing.yaml`); один основной routable-агент `engineer` плюс подагенты `general_purpose` и `web_spider`; проектные инструменты в `examples/coder/tools` (bash, файлы, поиск, web_search/web_fetch, блокноты, todo, обзор рабочей папки), общие трекер/CodeGraph/память/проекты/lazy/устройства, дополнение политики действий. **Ограничения:** Python-инструменты грузятся в процесс сервера (доверенный проверенный код); поиск по файлам использует `rg`, если есть, иначе Python; нужен ключ провайдера моделей; CodeGraph точно разбирает Python и приблизительно остальные языки; `present_ui` объявлен и выдан `engineer`. **Запуск:** `agent-chat --config examples/coder/config.yaml --agent engineer --path . -m "..."` или веб-чат по умолчанию. Тест: `cd examples/coder && python test_tools.py`.

<a id="coordinator-pipeline"></a>
### `examples/coordinator-pipeline` — демо мультиагентной оркестрации

- **Применение:** маршрут `pipeline` для больших многоэтапных задач; `coordinator` делегирует динамических исполнителей через `orchestrate`, планирует работу трекером и запускает независимые вызовы через `parallel`. **Ограничения:** демо-ориентированные высокие лимиты (`max_turns: 300`, `agent_timeout: 900`, у координатора без лимита); ключи моделей берутся из каталога (`catalog/providers.yaml`, см. `.env.example`; `config.yaml.example` требует `OPENAI_API_KEY`); длинные многопроцессные прогоны тратят больше токенов; параметры оркестрации объявляются в `tools.orchestrate`.

<a id="context-review"></a>
### `examples/context-review` — разбор неудачных ответов

- **Применение:** система-ревьюер по жалобам на плохие ответы: `reviewer` изучает замороженные `case/` и `source/`, вызывает `save_triage_report`, `propose_change`, `read_recent_logs` и делегирует конкретные правки `proposer`; навыки `diagnosis` и `proposal`. **Ограничения:** рассчитана на рабочую папку с `case/` и `source/` и доступ к логам; к продакшену только чтение (предлагает diff, ничего не применяет); нужны ключи моделей; это не общая чат-система (нет в маршрутизаторе по умолчанию).

<a id="system-admin"></a>
### `examples/system-admin` — администратор Grid в мастерской

- **Применение:** диагностирует и меняет системы Grid в эволюционной мастерской: `administrator` координирует, `architect` проектирует новые системы, `improver` исправляет провалы; инструменты `grid_systems_catalog`, `grid_check_system`, правка файлов, `git_log`, `control_*`, взятие задач. Навыки: diagnosis, editing, experiment, grid-system. **Ограничения:** работает только в git-репозитории с маркером `grid.workshop=true` и доступным контроллером (`GRID_CONTROL_URL`, `GRID_CONTROL_TOKEN`); нет инструментов записи/пуша git и host-конфига маршрутизации; оценка кандидата требует Docker-образов (`runtime_image`, `verifier_image`); доказательства самоулучшения строятся на сценариях/HTTP, а не доказывают качество агента. Намеренно отсутствует в `routing.yaml`.

<a id="system-builder"></a>
### `examples/system-builder` — создание и оценка систем на `/systems`

- **Применение:** маршрут `builder`; любой пользователь описывает систему и получает черновик с агентами, промптами, навыками, README, при необходимости пакетами инструментов с тестами и `quality.yaml`; `builder_catalog`/`builder_read`/`builder_create`/`builder_write_files`/`builder_check`/`builder_test_tools`/`builder_evaluate`/`builder_fork`/`builder_compare`. **Ограничения:** личные системы не могут импортировать серверные `project_tools` и менять провайдеров; новый Python работает как контейнерный пакет инструментов, а не серверный код; `builder_test_tools`/`builder_evaluate` требуют Docker; оценка не доказывает качество прозы или внешних интеграций; активация остаётся действием владельца/админа; рекомендуется не более трёх циклов исправлений.

<a id="video-editor"></a>
### `examples/video-editor` — видео-конвейер на FFmpeg

- **Применение:** маршрут `video`; `video_director` координирует `video_annotator` (проба, кадры, сцены, аннотации), `video_editor` (cutlist, превью, SRT, рендер, склейка) и `video_qc`; локальные инструменты в `examples/video-editor/tools`. **Ограничения:** нужны `ffmpeg` и `ffprobe` в `PATH`; проектные инструменты работают в процессе сервера; большие материалы тратят время и диск; нет живого видео и сетевого монтажа; при регистрации в роутере стоит указывать `requires: [ffmpeg]`.

<a id="voice-assistant"></a>
### `examples/voice-assistant` — локальная речь в веб-чате

- **Применение:** `config.yaml.example` запускает веб-чат с непрерывным микрофоном, локальным faster-whisper STT (CUDA `int8_float16`, русский) и TTS через OpenRouter (`x-ai/grok-voice-tts-1.0`), управлением ходом моделью (`voice.decision_model: jev`) и маршрутизацией между `assistant` и `engineer`; проектные инструменты берутся из `../coder/tools`. Другие TTS-бэкенды в коде — `silero` (доверенная локальная PyTorch-модель) и голоса Windows. `eval/` содержит русский корпус речи, генератор TTS и оценщик WER/CER. **Ограничения:** установите `.[voice]` (faster-whisper/torch/soundfile; для CUDA — CUDA-сборка PyTorch и cuDNN); нужен `OPENROUTER_API_KEY`; микрофон требует localhost/HTTPS; `voice.enabled` в `routing.yaml` выключен, голосовые маршруты — только для однопользовательского сервера (не `--accounts`); модели грузятся лениво, первый вызов может скачивать; качество и задержку речи надо проверять на реальном микрофоне; `eval/` требует `ffmpeg`/`ffprobe`.

<a id="windows-computer-use"></a>
### `examples/windows-computer-use` — управление интерфейсом Windows

- **Применение:** маршрут `desktop`; `windows_operator` воспринимает экран через UI Automation и скриншоты и действует мышью/клавиатурой/окнами; инструменты в `examples/windows-computer-use/tools`, scratchpad для длинных задач. **Ограничения:** только Windows; установите `examples/windows-computer-use/requirements.txt` (PyAutoGUI, Pillow, pywin32) и запускайте в интерактивном сеансе рабочего стола, не headless; управляет реальным рабочим столом (важны политика действий и защита от разрушительных команд); один агент.

<a id="vision-example"></a>
### `examples/vision_example.py`

- Отдельный Python-скрипт-пример, не система Grid и не запись роутера; читайте/адаптируйте его для работы с vision API, а не запускайте через `--config`.

<a id="systems-store"></a>
### `systems/` — созданные системы

- Общие созданные системы со страницы `/systems` веб-чата (один каталог на систему: `config.yaml`, манифест `system.yaml`, `README.md`, `skills/`, при необходимости пакеты инструментов и доказательства `.quality/`). Личные системы лежат вне рабочей папки в `users/<id>/built_systems/`. **Ограничения:** опубликованные системы доступны builder'у только на чтение; активация/публикация зарегистрированных систем требует актуальных доказательств качества; см. `systems/README.md`.

## <a id="commands"></a>Команды

```bash
# установка
python -m pip install -e ".[dev]"      # + опции: .[voice], .[search], .[node]
cp .env.example .env                   # пропишите ключи провайдеров; не коммитьте .env

# CLI одной системы (без -m — интерактивный режим)
agent-chat --config examples/coder/config.yaml --agent engineer --path /path/to/repo

# веб-чат, явный режим обязателен
grid-web-chat --unsafe-single-user --routing routing.yaml --path . --host 127.0.0.1 --port 8000
grid-web-chat --accounts --data-dir /data --host 127.0.0.1 --port 8000

# создание систем / эволюция
python scripts/release_check.py --json
grid-control init --repo /srv/grid-evolution.git --from /srv/grid
grid serve-mcp --config config.yaml --tools-dir examples/coder/tools --provider opencode
```
