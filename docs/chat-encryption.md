# Защищённый режим хранения (GRC2)

Документ описывает фактическую композицию protected-режима web-чата: что
шифруется на runtime-пути, чем задаётся корневой ключ, как мигрировать старые
данные и что **не** входит в защищённый периметр.

## Включение и флаги

| Переменная | Значение | Смысл |
|---|---|---|
| `GRID_ENCRYPTION_MODE` | `protected` | Включить GRC2 для пространства. Любое другое значение — legacy-режим (поведение по умолчанию). |
| `GRID_ENCRYPTION_REQUIRED` | `1` | Запретить запуск без protected-режима и без ROOT (fail-closed). |
| `GRID_ENCRYPTION_LEGACY_READ` | `1` | Явное окно чтения legacy (GRC1/plaintext) на время миграции. По умолчанию legacy-файл в protected-режиме отклоняется (`DowngradeError`). |
| `GRID_ENCRYPTION_KEYRING` | путь | Переопределить путь к `keys.sqlite` (по умолчанию `<space_root>/keys.sqlite`). |
| `GRID_ENCRYPTION_ALLOW_PLAINTEXT_TIMELINE` | `1` | Явно разрешить открытый глобальный timeline. Без этого флага в protected+required режиме оба runtime-пути timeline не подключаются. |

`GRID_ENCRYPTION_REQUIRED=1` без `GRID_ENCRYPTION_MODE=protected` — ошибка
конфигурации: пространство не собирается (`EncryptionUnavailable`).

В required-режиме старт также отклоняется при наличии неперенесённого
`conversations.json`, его `*.migrated-*`/`*.migrating` хвостов или legacy-строк
каталога. Для контролируемого окна миграции нужно явно задать
`GRID_ENCRYPTION_LEGACY_READ=1`; после перешифровки окно следует закрыть.
Sealed GRC1 в этом окне читается как из multi-user `GRID_SECRETS_KEY`, так и
из single-user `secrets.key` (включая прежние ключи через запятую).

## Корневой ключ (ROOT)

ROOT — 256 бит; из него через HKDF выводятся отпечаток, per-user KEK и
обёртки DEK. Источник выбирается `core.crypto.resolve_key_provider`:

* **multi-user** (`--accounts`): `GRID_SECRETS_KEY` (список ключей через
  запятую: первый активный, остальные для чтения после ротации);
* **single-user** (`--unsafe-single-user`): файл `<space_root>/secrets.key`
  (права `0600`), который создаёт `web_chat.vault.local_vault`. В
  `config.yaml.example` `settings.logs_directory` указывает на
  `<working_directory>/logs`, поэтому каталог записей и корень пространства
  совпадают. Если `settings.logs_directory` не задан и каталог записей не
  совпадает с каталогом разговоров, protected-режим не находит ROOT и
  отказывает fail-closed, а не пишет plaintext.

Проверки:

* нет ROOT → `EncryptionUnavailable` при сборке `UserSpace`;
* неверный ROOT (другой ключ) → `KeyringDecryptError` / `CryptoError` при
  чтении, без тихого отката к plaintext;
* `keys.sqlite` хранит только обёрнутые DEK; `PRAGMA secure_delete=ON`.

## Что защищено на runtime-пути

Один `KeyProvider`/`Keyring`/`EnvelopeCodec` создаётся в
`web_chat.encryption.build_space_encryption` и передаётся во все адаптеры
`UserSpace`:

* **разговоры** — `ConversationStore` пишет `<id>.grc` в формате GRC2
  (AAD привязан к `user_id`, `context_id`, `rev`);
* **каталог чатов** — `ContextCatalog` шифрует `metadata` и `first_user`,
  plaintext `text` пустой, поиск идёт по exact blind-index (`chats_blind`);
* **trace-шаги** — `TraceStepStore` шифрует payload шагов (GRC2);
* **память агента** — `SQLiteMemoryBackend` через `AgentFactory.memory_codec`
  шифрует содержимое/метаданные записей;
* **сессии агента** — `FileSQLiteSession` через `AgentFactory.session_codec`
  шифрует `message_data` строк (префикс `g2:`);
* **поисковый индекс** — `ProtectedSearchProfile` включает защищённый профиль
  `SearchStore`; индекс не содержит plaintext, поиск только точный lexical
  (`degraded_reason="protected_exact_only"` для `hybrid`/`semantic`);
* **шары** — `WebChatServer` открывает `ShareStore` и `ProjectShareStore`
  через `open_share_store(..., protected=...)`; публичные токены и
  owner-индекс (`*.g2`, `_index/*.g2`) не содержат plaintext.
* **ротация ROOT** — каталог и память перестраивают свои keyed/blind
  производные по fingerprint активного ROOT; поисковый профиль также включает
  fingerprint ROOT, поэтому старый blind-index очищается и требует reindex.

Тесты `tests/test_encryption_integration.py` проверяют настоящий `UserSpace`,
а не только env-флаги: пишут чат, каталог, trace, память, сессию, индекс и
шары, читают обратно и сканируют все файлы пространства (включая `-wal` и
`-shm`) на отсутствие контрольного plaintext. Там же проверяются single-user
`secrets.key`, multi-user `GRID_SECRETS_KEY`, отсутствие/неверный ROOT,
изоляция protected-поиска и public/owner-потоки шар.

## Явно не защищено (unsupported)

Эти пути **не** используют codec в текущем runtime и не должны считаться
защищёнными:

* **timeline** — глобальный `core.tracing.tracer.get_tracer()` не привязан к
  владельцу/пространству по умолчанию; `ExecutionTracer` умеет opt-in codec,
  но серверный runtime-путь его не подключает. В protected+required режиме
  plaintext timeline отключён и в `AgentFactory`, и в глобальном
  `configure_tracing_from_env`, кроме явного opt-in флагом выше;
* **uploads / workspace** — живые файлы рабочей папки и загрузки остаются
  plaintext-by-design; `ColdBlobStore`/`ChunkedBlobCodec` — opt-in адаптеры,
  которые сервер не включает;
* **legacy-строки памяти, trace-шагов и сессий** — читаются явно, но
  автоматическая миграция in-place не поддержана (перешифровка — вручную:
  перезапись записи/новые сообщения);
* **поисковый индекс** — защищённый профиль строится заново (purge +
  reindex), in-place миграции нет;
* **шары** — `protected ShareStore` мигрирует legacy-файлы токенов при
  открытии, отдельной CLI-миграции нет.
* **checkpoints / trash / exports** — shadow-git снимки, удалённые пространства
  и явные выгрузки не проходят через общий GRC2 codec;
* **agents / systems / projects** — JSON конфигурации личных агентов,
  пользовательских систем и проектов не считаются зашифрованной перепиской;
* **logs** — журналы и поля вне подключённых codec-адаптеров не входят в
  защищённый периметр.

Эти же статусы возвращает CLI миграции (`status: "unsupported"` и пояснение
`detail`), чтобы отчёт не выдавал неподдержанное за защищённое.

## Миграция legacy → GRC2

CLI: `python -m core.crypto.cli` (`core/crypto/cli.py`).

```bash
# только отчёт, ничего не меняет
python -m core.crypto.cli migrate --root <space_root> --user <user_id>

# применить (идемпотентно, переживает обрыв)
python -m core.crypto.cli migrate --root <space_root> --user <user_id> --apply

# только выбранные хранилища / JSON
python -m core.crypto.cli migrate --root <space_root> --user <user_id> \
  --stores conversations,catalog --json

# доступность protected-режима
python -m core.crypto.cli status --root <space_root> --user <user_id>
```

* **dry-run** (по умолчанию) показывает `pending` для `conversations` и
  `catalog`, не трогая файлы и `*.migrate.tmp`;
* **apply** переводит разговоры через `ConversationStore.migrate_legacy`
  (verify-before-delete, атомарная замена, чистка stale `*.migrate.tmp`) и
  перешифровывает legacy-строки каталога. Single-file `conversations.json`,
  его `*.migrated-*` и `*.migrating` переносятся в GRC2 только после проверки
  покрытия всех chat id; plaintext-источник сначала переименовывается в
  `*.migrating` и удаляется лишь после повторной проверки, поэтому обрыв не
  требует повторного ручного переноса. После каталога выполняется
  `optimize` FTS + `VACUUM` + `wal_checkpoint(TRUNCATE)`, чтобы старый
  plaintext не остался в свободных страницах, FTS-сегментах и WAL;
* **single-user sealed GRC1** — CLI берёт исходный secret material из
  `<space_root>/secrets.key`, если `GRID_SECRETS_KEY` не задан; это тот же
  источник, который использует runtime `legacy_read`;
* **resume** — после обрыва между записью и заменой повторный `--apply`
  доводит миграцию до конца; уже готовые GRC2-файлы попадают в `skipped`;
* **идемпотентность** — повторный `--apply` возвращает `skipped` и не меняет
  файлы;
* без ROOT команда завершается кодом 3 (fail-closed); коды выхода: `0` —
  успех, `2` — ошибка аргументов, `3` — protected недоступен, `4` — ошибка
  миграции/верификации.
* **ошибка одного хранилища** не прерывает отчёт остальных: повреждённый
  legacy-файл даёт `status="error"` у `conversations`, а независимый каталог
  всё равно мигрирует; CLI возвращает код 4 без traceback.

Тесты `tests/test_encryption_migration.py` покрывают dry-run, apply,
идемпотентность, resume после оборванной замены, отказ protected-хранилища
читать legacy без `GRID_ENCRYPTION_LEGACY_READ=1`, CLI (включая single-user
`secrets.key` и коды выхода) и отсутствие plaintext в файлах каталога/WAL
после миграции.

## Перенос на другой сервер

Preflight, консистентный SQLite snapshot, отдельный перенос ROOT и послемовая
проверка всех чатов описаны в [encryption-transfer.md](encryption-transfer.md).
Переносить только `conversations/` нельзя: нужны весь data-root, `keys.sqlite`,
тот же `user_id` и отдельно полный набор ROOT-ключей.
