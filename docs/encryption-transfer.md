# Перенос GRC2-пространства на другой сервер

Документ описывает проверяемый перенос **одного пользовательского
пространства** без потери зашифрованных чатов. Операции выполняются только по
явно указанным путям; CLI сам ничего не переносит при `preflight` и `verify`.

## Что обязательно переносить

Переносятся вместе, с сохранением того же `user_id`:

1. Весь data-root пространства: `conversations/`, `conversations/manifest.json`,
   `chat_index.sqlite`, traces, sessions, memory, search, attachments,
   workspace и остальные файлы.
2. `keys.sqlite` — keyring с обёрнутыми DEK. Без него GRC2-файлы не
   расшифровываются даже при правильном ROOT.
3. ROOT — **отдельно от data-root**:
   - single-user: исходный `secrets.key`, права `0600`;
   - multi-user: `GRID_SECRETS_KEY`, первым активный ключ, затем **все прежние
     ключи**, которые могли оборачивать записи keyring.
4. `<target>.transfer-manifest.json` — контрольный manifest, создаваемый рядом
   с target, а не внутри него.

Абсолютный путь не входит в AAD GRC2: перенос, например, из
`/old/server/user` в `/new/server/user` не меняет ключи и не мешает
расшифровке. Но сохранённые `workspace`, `execution_workdir` и
`execution_workdirs` могут указывать на старый сервер. Preflight/verify
показывают такие пути и предлагаемые новые значения; после переезда их нужно
перенастроить в конфигурации/метаданных рабочих пространств.

## Гарантии против потери данных

- Target должен не существовать: существующий каталог не перезаписывается.
- Данные сначала копируются во временный staging-каталог, проверяются и лишь
  затем атомарно публикуются как target.
- SQLite копируется через `sqlite3.Connection.backup`, включая committed WAL.
  Сырые `-wal`, `-shm`, `-journal` не копируются; каждый снимок проходит
  `PRAGMA integrity_check`.
- До публикации сравнивается состояние источника. Любая новая запись в
  пространство во время переноса отменяет публикацию target. Для SQLite
  сравниваются логические online-снимки, поэтому сам checkpoint WAL не считается
  изменением данных. Не нужно останавливать весь сервер, но на время переноса
  конкретного пространства не должно быть активных записей.
- Все неуничтоженные записи keyring разворачиваются; все GRC2-чаты и строки
  каталога реально расшифровываются до и после переноса.
- Неверный/неполный ROOT, отсутствие `keys.sqlite`, повреждённый чат, symlink,
  лишний или отсутствующий файл — fail-closed, без подмены plaintext.
- Источник не удаляется. Удалять его можно только после успешного `verify`,
  контрольного открытия чатов и создания независимой резервной копии.

## 1. Подготовка

Сначала завершите миграцию legacy: `conversations.json` и не-GRC2 `.grc` не
принимаются transfer-workflow. Не копируйте только `conversations/`: одних
чатов без keyring и ROOT недостаточно.

Если `GRID_ENCRYPTION_KEYRING` указывает вне data-root, сначала через
штатную конфигурацию перенесите keyring в `<space_root>/keys.sqlite`.
Автоматический перенос внешнего keyring намеренно не выполняется.

## 2. Preflight на источнике

Single-user:

```bash
.venv/bin/python -m core.crypto.cli preflight \
  --source /old/server/space --mode single-user --user USER_ID \
  --target /new/server/space --json
```

Multi-user:

```bash
# В значении должны быть активный и все прежние ROOT-ключи.
export GRID_SECRETS_KEY='ACTIVE_ROOT,OLD_ROOT_1,OLD_ROOT_2'
.venv/bin/python -m core.crypto.cli preflight \
  --source /old/server/space --mode multi-user --user USER_ID \
  --target /new/server/space --json
```

Проверьте `conversation_count`, `keyring_entries`, `root_key_count` и список
`absolute_paths`. Нулевое число чатов там, где чаты ожидались, — повод
остановиться, а не считать перенос успешным.

## 3. Копирование данных и отдельного ROOT

Single-user:

```bash
.venv/bin/python -m core.crypto.cli transfer \
  --source /old/server/space --target /new/server/space \
  --mode single-user --user USER_ID \
  --root-out /secure/offline/USER_ID.secrets.key --json
```

`root-out` обязан находиться вне source и target. Это отдельный секрет, а не
часть data-архива. Передайте его на новый сервер по независимому защищённому
каналу и установите:

```bash
install -m 0600 /secure/offline/USER_ID.secrets.key \
  /new/server/space/secrets.key
```

Multi-user:

```bash
.venv/bin/python -m core.crypto.cli transfer \
  --source /old/server/space --target /new/server/space \
  --mode multi-user --user USER_ID --json
```

В multi-user `root-out` запрещён. На новом сервере независимо установите тот же
полный `GRID_SECRETS_KEY` через защищённое хранилище конфигурации. Не записывайте
реальные ключи в shell-историю, manifest, чат или репозиторий.

Перенесите также созданный `/new/server/space.transfer-manifest.json`.

## 4. Verify на новом сервере до запуска пространства

Single-user:

```bash
.venv/bin/python -m core.crypto.cli verify \
  --target /new/server/space --mode single-user --user USER_ID \
  --manifest /new/server/space.transfer-manifest.json \
  --root-file /new/server/space/secrets.key --json
```

Multi-user:

```bash
.venv/bin/python -m core.crypto.cli verify \
  --target /new/server/space --mode multi-user --user USER_ID \
  --manifest /new/server/space.transfer-manifest.json --json
```

`verify` проверяет точный состав файлов и SHA-256, поэтому выполняйте его **до**
первого открытия `UserSpace`: штатный запуск может обновить SQLite и индексы.
После успешного verify откройте несколько чатов через обычный GRID и сверьте
содержимое. Для автоматической проверки используется реальный `UserSpace` в
`tests/test_encryption_transfer.py`.

Коды CLI: `0` — успех, `2` — ошибка аргументов, `3` — ROOT недоступен,
`4` — данные/верификация не прошли.

## Перенос всего сервера

Повторите workflow для каждого пользовательского data-root с неизменным
`user_id`. Отдельно перенесите общие компоненты проекта: конфигурацию,
`accounts.db` и другие общие SQLite через online backup, `.beads`, `/user`,
`/project`, вложения и workspaces. Для single-user перенесите отдельно ROOT
каждого пространства; для multi-user — общий полный набор ROOT-ключей.

Не смешивайте keyring и ROOT разных пользователей и не меняйте идентификаторы
пользователей: `user_id` входит в криптографическую привязку GRC2.

## Ограничения

- Symlink внутри source/target отклоняются; такие данные требуют ручного
  разбора, а не молчаливого следования ссылке.
- Transfer не переписывает старые absolute paths внутри сообщений/метаданных:
  это не нужно для расшифровки, но рабочие каталоги надо перенастроить.
- Manifest обнаруживает пропажу/изменение файлов, но не заменяет независимый
  backup и не содержит ROOT.
- Live workspace остаётся plaintext-by-design; перенос не добавляет ему
  шифрование. Его содержимое тем не менее копируется и контролируется manifest.
