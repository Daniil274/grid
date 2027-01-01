# Инструменты

[English](../en/tools.md) · [Русский](../ru/tools.md) · [简体中文](../zh-CN/tools.md)

Инструменты — то, что вызывают агенты. Grid загружает Python-функции (общие, проектные или пакетные), MCP-серверы и другие настроенные агенты как инструменты. Каждый вызов при включённой политике проверяется ею; инструмент объявляет, что делает, а не определяется по имени (`src/grid/utils/tool_effects.py`).

Оглавление: [Объявление в конфиге](#declaration) · [Общий реестр](#registry) · [Проектные инструменты](#project-tools) · [Пакеты инструментов](#tool-packages) · [Каталог общих инструментов](#catalog) · [MCP](#mcp) · [Инструменты-агенты и оркестрация](#agent-tools) · [Эффекты и политика](#policy) · [Тестирование](#testing)

## <a id="declaration"></a>Объявление инструментов в `config.yaml`

Каждый инструмент, доступный агенту, объявляется в `tools:`; список `tools:` агента называет ключи из этого раздела. Схема — `ToolConfig` в `src/grid/schemas/schemas.py`:

```yaml
tools:
  # 1. общий function-инструмент (реестр src/grid/tools/*_tools.py)
  file_read:
    type: function
    description: "Прочитать файл рабочей папки"
  codegraph:                    # TOOL_GROUPS разворачивается во все codegraph_*
    type: function

  # 2. проектный инструмент (из settings.project_tools.tools_directory)
  bash_tool:
    type: function

  # 3. функция пакета инструментов (работает в контейнере пользователя)
  word_count:
    type: function
    name: word_count
    tool_package: tools/words

  # 4. целый пакет как один MCP-сервер
  words:
    type: mcp
    tool_package: tools/words
    description: "Считать и сравнивать слова в файлах рабочей папки"

  # 5. внешний MCP-сервер через stdio
  terminal:
    type: mcp
    server_command: ["npx", "@modelcontextprotocol/server-filesystem", "/workspace"]
    env_vars:
      MCP_LOG_LEVEL: "info"
    add_working_directory: true
    prompt_addition: "Используй этот сервер для доступа к файлам."

  # 6. другой настроенный агент как инструмент
  call_reviewer:
    type: agent
    name: call_reviewer
    target_agent: reviewer
    description: "Попросить агента-ревьюера проверить находку."
    context_strategy: minimal
    include_tool_history: false

  # 7. оркестрация / параллельность
  orchestrate:
    type: function
  parallel:
    type: function
    max_parallel: 4
```

Полезные общие настройки: `settings.mcp_enabled` (главный выключатель MCP), `settings.max_tool_output_tokens` / `max_tool_output`, `settings.tools_common_rules` (текст-подсказка о работе с инструментами), `settings.project_tools` (ниже).

## <a id="registry"></a>Общий реестр инструментов

`src/grid/tools/function_tools.py` автоматически находит каждый `src/grid/tools/*_tools.py` и загружает его словарь `FOO_TOOLS` (`FOO` — имя модуля заглавными). `file_tools` и `git_tools` грузятся сразу, остальные лениво. Модуль объявляет:

- `*_TOOLS` — `{имя: FunctionTool}` для конфигов;
- `TOOL_GROUPS` — необязательный ключ-группа, разворачивающийся в список имён (например `{"codegraph": [...]}`);
- `TOOL_EFFECTS` — что делает инструмент для политики (`read`, `write`, `exec`, `egress`, `external`, `delegate`; имена аргументов пути/команды);
- `TOOL_ISOLATION` — где он работает (`workspace`, `container`, `systems` из `utils.tool_isolation`);
- `TOOL_REQUIREMENTS` — внешние программы/бэкенды для проверки здоровья (`utils.tool_requirements.Requires`);
- `TOOL_EXECUTES_ON_DEVICE` — инструменты, работающие на устройстве чата, а не на сервере;
- `TOOL_BACKENDS` — отчёт об исполнителе для здоровья.

Чтобы добавить общий инструмент: создайте `src/grid/tools/<name>_tools.py`, декорируйте функции `@function_tool` из `agents`, экспортируйте `NAME_TOOLS`, объявите эффекты и изоляцию. Проверка: `python -m pytest tests/test_tool_check.py tests/test_tool_backends.py -q`.

## <a id="project-tools"></a>Проектные инструменты

Проектные инструменты — Python-модули в каталоге самой системы (обычно `./tools`), импортируемые в процесс сервера при загрузке системы. Включаются в `config.yaml`:

```yaml
settings:
  project_tools:
    enabled: true
    tools_directory: "./tools"
    base_tools: []          # необязательные дополнительные общие инструменты
```

Загрузчик сканирует `*.py` в `tools_directory` (пропуская имена на `_`), импортирует модуль и регистрирует функции, являющиеся `FunctionTool` из `agents`, обёрнутыми функциями или callable из этого модуля. Он также собирает `TOOL_REQUIREMENTS`, `TOOL_ISOLATION`, `TOOL_EFFECTS` и `TOOL_EXECUTES_ON_DEVICE`. Модули, затеняющие пакет верхнего уровня, импортируются под уникальным внутренним именем, поэтому несколько систем могут жить в одном процессе (`src/grid/core/managers/project_tools_loader.py`).

Пример модуля:

```python
from agents import function_tool
from utils import tool_effects as effects
from utils.tool_isolation import WORKSPACE

@function_tool
def word_count(path: str) -> str:
    """Считать слова в текстовом файле рабочей папки."""
    ...

TOOL_ISOLATION = {"word_count": WORKSPACE}
TOOL_EFFECTS = {"word_count": effects.read("path")}
TOOL_REQUIREMENTS = {}
```

`examples/coder/tools/`, `examples/video-editor/tools/`, `examples/windows-computer-use/tools/` и `examples/context-review/tools/` — проектные инструменты. Они выполняются в **процессе сервера** с правами файловой системы пространства: сюда идёт только проверенный доверенный код. Вызовы всё равно проходят политику действий через объявленные эффекты. Личные системы из веб-чата не могут импортировать проектные инструменты (`src/grid/core/system_store.py`).

## <a id="tool-packages"></a>Пакеты инструментов (сгенерированный/недоверенный Python)

Пакет инструментов — каталог Python-модулей с функциями `@tool`, `test_*.py` рядом и необязательным `requirements.txt` с закреплёнными версиями. Сервер его не импортирует: читает через `ast` для проверок, копирует вместе с рантаймом (`grid_tool.py`) в контейнер пользователя, ставит закреплённые зависимости и запускает там как MCP-сервер; каждый вызов проходит политику действий (`src/grid/core/tool_packages/__init__.py`).

```python
# tools/words/word_tools.py
from grid_tool import tool

@tool(read_only=True)
def word_count(path: str, unique: bool = False) -> dict:
    """Считать слова в файле рабочей папки.

    Args:
        path: файл относительно рабочей папки
        unique: считать различные слова
    """
    ...
```

```python
# tools/words/test_word_tools.py
from word_tools import word_count

def test_count(tmp_path):
    p = tmp_path / "a.txt"; p.write_text("a b a")
    assert word_count(str(p))["words"] == 3
```

Объявите пакет одним MCP-инструментом (`type: mcp, tool_package: tools/words`) или отдельные функции отдельным агентам (`type: function, name: word_count, tool_package: tools/words`). Ограничения пакета: 60 файлов, 512 КиБ на файл, 2 МиБ всего; зависимости закрепляются на одну версию. Тесты идут офлайн в одноразовом контейнере (`builder_test_tools`); на однопользовательском сервере без изоляции пакет может работать из кэша хоста (`~/.grid/tool-packages`).

## <a id="catalog"></a>Каталог общих инструментов

Инструменты из `src/grid/tools/*.py` (модуль → инструменты):

| Модуль | Инструменты | Примечания |
|---|---|---|
| `file_tools` | `file_read`, `file_write`, `file_append`, `file_list`, `file_search`, `file_content_search`, `file_edit_patch`, `file_replace`, `file_delete` | ограничены рабочей папкой; read/write по аргументу пути |
| `git_tools` | `git_log` | читает историю; нужен `git` в PATH; изоляция container |
| `beads_tools` | `beads_init`, `beads_ready`, `beads_list`, `beads_create`, `beads_show`, `beads_update`, `beads_close`, `beads_sync`, `beads_dep`, `beads_plan`, `beads_log_append`, `beads_log_read` | встроенный SQLite-трекер (`.grid/tracker/tracker.sqlite3`) |
| `codegraph_tools` | `init_codegraph`, `codegraph_search`, `codegraph_context`, `codegraph_callers`, `codegraph_callees`, `codegraph_impact`, `codegraph_node`, `codegraph_files`, `codegraph_status`, `codegraph_reindex` | внутрипроцессный индекс (`.grid/codeindex.db`); ключ-группа `codegraph` |
| `memory_tools` | `memory_recall`, `memory_remember`, `memory_overview`, `memory_forget` | память рабочей папки/пользователя; recall — недоверенное чтение |
| `project_tools` | `project_list`, `project_get`, `project_ensure`, `project_add_notes`, `project_instructions_propose` | проекты веб-чата; только предложения |
| `system_access_tools` | `systems_list`, `system_delegate` | только ключевой агент; у цели работают её полные инструменты |
| `orchestrator_tools` | `orchestrate` | динамические подагенты; модели в `ToolConfig` |
| `parallel_tools` | `parallel` | параллельные независимые вызовы; лимит `max_parallel` |
| `lazy_tools` | `lazy_catalog`, `lazy_list`, `lazy_get`, `lazy_preview`, `lazy_create`, `lazy_update`, `lazy_cancel` | фоновые lazy-задачи; create/update/cancel будят службу |
| `control_tools` | `control_begin`, `control_diff`, `control_revert`, `control_trial`, `control_scenarios`, `control_submit`, `control_status`, `control_tasks`, `control_take_task` | только эволюционная мастерская; нужен маркер `grid.workshop=true` |
| `device_tools` | `devices`, `device_look`, `device_do`, `device_run`, `device_start`, `device_stop` | ПК/телефоны пользователя и браузерные машины; результат — недоверенный контент |
| `history_tools` | `chat_history` | чаты самого пользователя для задач ревью |
| `message_tools` | `say_public` | подагент говорит публично во время прогона (автоматически добавляется динамическим агентам) |
| `ui_tools` | `present_ui` | проверенный декларативный UI-документ в ответе |
| `vision_tools` | `crop_image` | обрезать скриншот для приближения |
| `system_builder_tools` | `builder_catalog`, `builder_tool_set`, `builder_read`, `builder_check`, `builder_create`, `builder_write`, `builder_write_files`, `builder_delete`, `builder_describe`, `builder_test_tools`, `builder_evaluate`, `builder_fork`, `builder_compare` | только хранилище систем; права владельца/админа через `BuilderAccess` |
| `grid_systems_tools` | `grid_systems_catalog`, `grid_check_system` | каталог и проверка здоровья систем |

Проектные инструменты живут при своих системах и в таблицу не входят: `examples/coder/tools` (bash, file_edit/file_read/file_write/file_append, glob_tool, grep_tool, web_search, web_fetch, notebook_*, todo_*, workspace_overview), `examples/video-editor/tools` (`video_probe`, `video_sample_frames`, `video_detect_scenes`, `video_create_annotation_template`, `video_build_cutlist`, `video_make_preview`, `video_write_srt`, `video_render_cutlist`, `video_concat`, `video_export_review_report`, `list_files`, `read_file`, `write_file`), `examples/windows-computer-use/tools` (`perceive`, `click`, `type_into`, `hotkey`, `scroll`, `drag`, `list_windows`, `focus_window`, `active_window`, `scratchpad_write/read/append`), `examples/context-review/tools` (`propose_change`, `save_triage_report`, `read_recent_logs`).

## <a id="mcp"></a>MCP

Grid — MCP-**клиент** для настроенных серверов и минимальный MCP-**сервер** для воркеров Codex.

Сторона клиента:

- `type: mcp` + `server_command` запускает stdio MCP-сервер; `env_vars` передаются; `add_working_directory` добавляет рабочую папку хода; `prompt_addition` добавляется в инструкции агента при объявлении инструмента; `settings.mcp_enabled` (и `mcp_enabled` агента) должны быть включены.
- Сервер, который не стартовал, помечает запрошенные инструменты недоступными; проверка конфига показывает отсутствующие инструменты/серверы (`src/grid/core/managers/mcp_manager.py`, `src/grid/core/factory/mcp.py`).
- Оператор может задать эффект для имён MCP-инструментов: `tool_effects: {"codegraph_*": read}` в политике действий; необъявленные MCP-инструменты — `unknown` и обычно судятся.
- `codegraph` особый: старое объявление `type: mcp, server_command: [..., "-m", "core.codeindex.mcp", ...]` распознаётся и отвечается в процессе нативными инструментами; дочерний процесс не запускается.
- Пакеты инструментов поднимаются как MCP по stdio в контейнере (`grid_tool.py serve <package>`).

Сторона сервера для внешних кодинг-агентов:

```bash
grid serve-mcp --config config.yaml --tools-dir examples/coder/tools --provider opencode \
  --workdir /path/to/repo --max-concurrency 4 --default-timeout 300 --max-timeout 900
```

Этот stdio MCP-сервер (`apps/cli/grid_mcp.py`, имя сервера `grid-codex-workers`) даёт `grid_get_system` (ключи моделей, инструменты воркера, лимиты, двухшаговый контракт запуска), `grid_start_agent(model, task, tools, timeout_seconds?)`, `grid_get_agents`, `grid_wait_agents`, `grid_interrupt_agent`. Он позволяет Codex запускать фоновых воркеров Grid. Для прочих внешних клиентов `python -m core.codeindex.mcp --path .` отдаёт индекс CodeGraph; нужен интерпретатор, способный импортировать `core`.

## <a id="agent-tools"></a>Инструменты-агенты и оркестрация

- `type: agent` — запускает настроенного агента (`src/grid/schemas/schemas.py::ToolConfig`: `target_agent`, `context_strategy`, `context_depth`, `include_tool_history`). Проза подагента — лишь результат инструмента; `say_public` — способ сказать людям (автоматически добавляется динамическим агентам).
- `orchestrate` — вызывающий создаёт исполнителя в рантайме: задачу, системный промпт и разрешённые инструменты. Настройки инструмента: `models` (упорядоченная цепочка fallback), `tiers` (именованные цепочки, выбор по `tier`), `model_choice` (разрешить выбор ключа `model`, список в инструкциях), `min_timeout_seconds` (по умолчанию 600), `max_timeout_seconds`, `resume_compact_tokens` (по умолчанию 50 000). У воркера нет настроенного агента, роутер не может выбрать его пользователю; вызывающий получает статус/использование/resume.
- `parallel` — `parallel(calls=[{tool, arguments, write_paths}])` запускает независимые вызовы параллельно (`max_parallel`, по умолчанию 4); используйте непересекающиеся `write_paths`; не применяйте к зависимым шагам.
- Межсистемный `system_delegate` описан в [systems.md](systems.md#delegation); доступен только ключевому агенту верхнего уровня и никогда подагентам или динамическим исполнителям.
- `control_*` требуют копию мастерской; они никогда не отдают модели Docker или команды хоста.

## <a id="policy"></a>Эффекты и политика действий

Каждый опосредованный вызов (функция, делегирование, MCP) маршрутизируется до выполнения. Эффект объявляется в модуле инструмента (`TOOL_EFFECTS`); инструмент без объявления — `unknown` и обычно судится. Виды эффектов (`src/grid/utils/tool_effects.py`): `read`, `write`, `exec`, `egress`, `external`, `delegate`.

- Политика настраивается в `routing.yaml` (`settings.action_policy`) или конфиге системы; режимы `off`, `shadow`, `enforce`. В `enforce` выполняется только `allow`; блокировки fail-closed (`src/grid/core/action_policy.py`).
- Фильтр пользователя направляет эффекты: `allow`, `judge` (модель-валидатор спрашивает, будет ли вред, на который пользователь не соглашался), `review` (ждёт человека), `deny`; `protected` — секреты/защищённые пути; `follow_flows` отслеживает недоверенный ввод и чтение секретов. Делегирование всегда выполняется, запущенный агент судится вызов за вызовом.
- Файлы политики: общий `policies/action-policy.yaml`; дополнение системы через `settings.action_policy.system_file` (например `examples/coder/action-policy.yaml`, `examples/coordinator-pipeline/action-policy.yaml`).
- Личные системы пользователя не могут менять фильтры, защищённые пути или эффекты инструментов (`src/grid/core/system_store.py::privatize_document`); их MCP-инструменты судятся, если оператор не объявил их.
- Точечная проверка: `python -m pytest tests/test_action_policy.py -q`; правила и фильтры — в `ACTION_POLICY.md`.

## <a id="testing"></a>Тестирование инструментов

```bash
# дымовой тест проектных инструментов (пример coder)
cd examples/coder && python test_tools.py
# общий реестр / здоровье бэкендов
python -m pytest tests/test_tool_check.py tests/test_tool_backends.py tests/test_backend_report.py -q
# пакеты инструментов и system builder
python -m pytest tests/test_tool_packages.py tests/test_system_builder.py tests/test_system_quality.py tests/test_system_hub.py -q
# политика действий
python -m pytest tests/test_action_policy.py -q
```

Тесты с Docker (`test_tool_packages.py`, интеграция песочницы) используют образ `grid-agent:latest`, если он установлен; иначе пропускаются. У пакетов инструментов есть свои `test_*.py`, их запускает `builder_test_tools` в контейнере без сети. Отчёты здоровья (`python scripts/portability_check.py`, `tool_check`) показывают отсутствующие внешние программы через `TOOL_REQUIREMENTS`.
