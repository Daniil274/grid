# Инструкции проекта: два блока, предложения агента и история

У проекта есть постоянные инструкции из двух текстовых блоков с разными
авторами и разным порядком правок:

- `user_text` — блок владельца. Его правит только владелец (действие `save`).
- `agent_text` — блок агента. Агент не пишет его сам: он предлагает полную
  замену целиком, а блок меняется только после утверждения владельцем
  (`accept`).

Снимок обоих блоков попадает в промпт основного хода владельца один раз на
ход. Агент видит ревизию снимка и может предложить новый агентский блок;
текущий `agent_text` от предложения не меняется.

## Поддержанные пути

### 1. Панель владельца в веб-чате

Пункт меню проекта «Инструкции проекта…» открывает панель:

- редактирование `user_text`; `agent_text` показан только для чтения;
- ожидающие предложения агента с парой «до / после» (до — действующий
  `agent_text`, после — `content` предложения), причиной и автором;
- `accept` / `reject` предложения;
- история ревизий с восстановлением (`restore`);
- защита черновика: подтверждение при закрытии с несохранёнными правками,
  запрет действий поверх грязного черновика, сохранение черновика при `409`
  с кнопкой перезагрузки состояния;
- клиентский и серверный лимит 4000 символов на блок, счётчик длины.

Панель работает через `GET`/`POST /api/projects/{id}/instructions`
(`web_chat/js/net/api.js`: `projectInstructions` /
`saveProjectInstructions`) и локализована (en/ru по локали браузера).

### 2. API владельца

Роуты подключает `web_chat/project_instructions_api.py` в `web_chat/server.py`
только через `current_space` аутентифицированного владельца. Гостевые и
публичные ссылки сюда не ведут, а чужой `project_id` в чужом пространстве
невидим и отвечает `404`.

`GET /api/projects/{project_id}/instructions` и успешный `POST` туда же
возвращают полное состояние:

```text
{revision:int, user_text:str, agent_text:str,
 proposals:[{id, content, reason, author, base_revision}],
 history:[{revision, user_text, agent_text, author}]}
```

`POST` принимает `{base_revision, action, user_text?, proposal_id?,
target_revision?}`, где `action` — `save` | `accept` | `reject` | `restore`:

| Действие | Что меняет | Новая ревизия |
|---|---|---|
| `save` | только `user_text` (значение `user_text` обязательно) | да, если текст изменился |
| `accept` | `agent_text` — текстом принятого предложения целиком | да, если текст изменился; автор ревизии — автор предложения |
| `reject` | ничего; предложение снимается из ожидающих | нет |
| `restore` | оба блока текстами `target_revision` | да, если тексты отличаются от текущих |

`agent_text` в схеме запроса намеренно отсутствует: агентский блок нельзя
перезаписать ни одним действием напрямую, только принятием предложения.

### 3. Снимок на основном ходу (включая lazy)

Trusted host binding ставит только `web_chat.space.UserSpace._build_factory`
(`factory.project_instructions_snapshot` / `factory.project_instructions_propose`).
`core/factory/turns.py` берёт снимок один раз на ход основного пути —
lazy-ходы идут этим же путём по своему чату с `project_id` в metadata, —
и собирает секцию `## Инструкции проекта` в
`core/managers/instructions_builder.py`: после platform-секций и перед
памятью. В секции — `Ревизия: N` (если ревизия известна), блок владельца,
затем блок агента; при двух блоках добавляется правило «блок владельца
приоритетнее агентского при противоречии». Оба блока пустые (после trim) —
секции нет.

Снимок для хода содержит только `{revision, user_text, agent_text}`:
`proposals` и `history` (все прошлые тексты) в фабрику не тянутся. Правка
инструкций применится со следующего хода: секция ставится в instructions
отдельного экземпляра агента хода (`_per_turn_agent` клонирует кешированного
агента сразу после `create_agent`, до установки instructions), поэтому
общий агент между чатами не мутируется и чужая секция в другой чат не течёт.

### 4. Предложение агента инструментом

Штатному `engineer` в обоих шаблонах `coder/config.yaml`
(`examples/coder/config.yaml` и `.grid/config/examples/coder/config.yaml`)
доступен `project_instructions_propose(project_id, base_revision, content,
reason="")`:

- `content` — новый агентский блок целиком (не правка и не добавка),
  до 4000 символов; `base_revision` — ревизия из снимка текущего хода;
- модель не передаёт автора и не может трогать `user_text`: автор строит
  хост из доверенного контекста запуска (`agent:
agent_id`/`agent_key` контекста хода, fallback `engineering`, префикс
  `agent:` добавляет space binding);
- ответ инструменту намеренно урезан: `{status:"proposed", revision?,
  proposal_id?, pending_proposals?}` — без текстов ревизий и истории;
- это write-инструмент (`TOOL_EFFECTS`/`TOOL_ISOLATION` в `tools/project_tools.py`:
  `effects.write()` / workspace), поэтому `general_purpose` его не получает:
  у него остаются только `project_list`/`project_get`, хотя снимок в его
  промпт на том же ходу попадёт как обычная секция (читать может, предлагать — нет);
- ошибки предложения в веб-пейлоаде помечены ошибкой (`_SOFT_ERROR_TOOLS` в
  `web_chat/payload.py`, в том числе с префиксом `server.`), успешный ответ — нет.

## Хранилище и CAS

- Реализация: `web_chat/project_instructions.py`
  (`read_state(space, project_id)`, `propose(space, project_id, *,
  base_revision, content, reason, author)`, `apply_action(...)`,
  `is_available(space)`), все возвращают dict состояния.
- База — приватная SQLite `project_instructions.sqlite` рядом с
  `projects.json` пространства (файл 0600, каталог при создании 0700), вне
  рабочих каталогов агента; страховка в `db_path()` уводит путь из-под
  workspace, даже если источник пути оказался внутри него.
- Ревизии неизменяемы (INSERT-only, обе текстовые части в каждой); `restore`
  не переписывает прошлое, а добавляет новую ревизию. У предложений меняется
  только статус (`pending` → `accepted`/`rejected`), тексты — нет.
  Свежий проект без базы читается как `{revision: 0, user_text: "",
  agent_text: "", proposals: [], history: []}`; ревизия 0 — начальное пустое
  состояние и допустимый `target_revision`/`base_revision`.
- Каждая запись идёт с CAS: вызывающий называет `base_revision`, транзакция
  берёт процессный lock и `BEGIN IMMEDIATE` (WAL, `synchronous=FULL`,
  `busy_timeout`), и при несовпадении ревизии ничего не пишется
  (`InstructionsConflict`, API `409`). `propose` проверяет CAS при создании
  предложения; `accept` дополнительно требует, чтобы `agent_text` не ушёл
  вперёд от базы предложения, иначе тоже `409`.
- Запись с тем же текстом ревизию не плодит: `save`/`restore` с неизменными
  блоками и `accept` предложения, равного текущему `agent_text`, ревизию не
  создают (предложение при этом помечается принятым).
- Архивный проект: чтение состояния работает как обычно, а `propose` и любое
  действие владельца — нет (`archived`, API `409`, ничего не пишется).

## Защита и изоляция

- API — только владелец этого пространства (`current_space`); чужой проект —
  `404`, не `403`, чтобы не подтверждать существование id.
- Гостевой чат публичной ссылки живёт в пространстве владельца и несёт его
  `project_id`, но инструкции владельца туда не идут: `create_topic`
  (`web_chat/project_share_api.py`) метит корень ветки `created_by_guest`,
  и такой чат (и его ветки) получает снимок `None`, а предложение из него
  отклоняется `unavailable`. Одно гостевое сообщение в чате владельца
  гостевым чат не делает. Нет контекста, нет чата в пространстве или
  `project_id` не находится в сторе этого пространства — снимка тоже нет.
- В protected-режиме payload строки целиком шифруется конвертом GRC2
  (кодек пространства `store_codec`/`chat_codec`, StoreType.OTHER, поле
  `payload` в AAD); открытого текста в файле нет. Если шифрование требуется,
  но кодека нет, хранилище недоступно целиком (`is_available(space)` —
  `False`, API `503`, ход без секции и инструмент `unavailable`), а не
  деградирует в plaintext. Чтение приняло fail-closed и наоборот: plain-строка
  при наличии кодека и GRC2-строка без него — оба `unavailable`; автоматической
  миграции формата нет.
- В legacy-режиме (без protected) строки хранятся открытым JSON в том же
  приватном файле 0600 — это осознанное ограничение, а не шифрование.
- Тексты снимка не пишутся ни в debug/metadata/логи (секция помечена
  `redact_in_debug`: наружу — только длина, в логе при сбое — только тип
  ошибки без содержимого), ни в память, ни в историю хода; в модель они
  уходят одним ходом только в составе instructions.

## Ограничения и неподдержанные пути

- Только основной ход веб-чата через `UserSpace` (включая lazy его же путём)
  и только там, где factory получил trusted binding. Автономные factory без
  пользовательской идентичности (`grid_mcp.build_supervisor`, `agent_chat`,
  `core/system_evaluation`) binding не имеют: снимка нет, инструмент отвечает
  `unavailable`. Пути исполнения, не идущие через основной ход, снимок не
  получают — это отдельный будущий шаг, а не тихий fallback.
- Только `engineer` может предлагать; агент не может править `user_text`,
  предлагать частичную правку или дописку в `agent_text` (только полная
  замена), удалять ревизии/предложения или применять своё предложение сам.
- Лимиты: 4000 символов — `user_text`, `agent_text`/`content` предложения
  (проверяется и в хранилище, и в инструменте до вызова binding, и в UI);
  `base_revision`/`target_revision` — неотрицательные целые. Отдельного
  лимита у `reason` нет.
- Одна база на пространство: рассинхрон между серверами с разным приватным
  layout инструкции не синхронизирует. Гарантии гонок — внутрипроцессный lock
  плюс `BEGIN IMMEDIATE` между процессами на том же файле.
- Запущенный сервер и открытые сессии держат старые модули/конфиги: после
  обновления нужен перезапуск сервера и новый чат, идущий ход снимок
  посреди хода не подхватит.

## Ошибки

API маппит коды хранилища в HTTP: `400` — validation (длиннее лимита, нет
обязательного поля действия, неизвестное действие), `404` — проект/ревизия/
предложение не найдены (в том числе уже принятое/отклонённое предложение
повторно не применяется), `409` — CAS-конфликт, архивный проект или
ушедший вперёд `agent_text` базы предложения, `503` — хранилище недоступно
(protected без кодека, нет пути, нечитаемая/повреждённая строка). Инструмент
агента отдаёт те же коды в `{error, code, isError:true}` (`archived`,
`conflict`, `not_found`, `proposal_not_found`, `validation`, `unavailable`;
превышение лимита и пустой `project_id` инструмент отсекает сам как `invalid`),
без путей, трейсов и текстов проекта в сообщении.

## Проверки

```bash
/workspace/venv/bin/python -m pytest tests/test_project_tools.py \
  tests/test_web_tool_payload.py tests/test_project_instruction_runtime.py \
  tests/test_project_instructions_api.py \
  tests/test_projects_api.py tests/test_projects_store.py \
  tests/test_agent_streaming.py tests/test_memory_integration.py \
  tests/test_context_inspector.py tests/test_web_ui_routes.py -q
node --check web_chat/js/ui/project-instructions.js
node --test tests/js/project-instructions.test.mjs
```

## Где что лежит

| Часть | Файлы |
|---|---|
| Хранилище, CAS, `is_available` | `web_chat/project_instructions.py` |
| API владельца | `web_chat/project_instructions_api.py`, wiring в `web_chat/server.py` |
| Trusted binding, guest-отсечение | `web_chat/space.py` |
| Снимок на ход, per-turn агент | `core/factory/turns.py`, `core/agent_factory.py`, `core/managers/instructions_builder.py`, `core/config/prompt_sections.py` |
| Инструмент агента | `tools/project_tools.py`, регистрация в обоих `examples/coder/config.yaml` / `.grid/config/examples/coder/config.yaml`, soft-error в `web_chat/payload.py` |
| Панель и меню | `web_chat/js/ui/project-instructions.js`, `web_chat/js/ui/sidebar.js`, `web_chat/js/net/api.js`, `web_chat/styles/projects.css` |
| Тесты | `tests/test_project_instructions_api.py`, `tests/test_project_instruction_runtime.py`, `tests/test_project_tools.py`, `tests/test_web_tool_payload.py`, `tests/js/project-instructions.test.mjs` |
