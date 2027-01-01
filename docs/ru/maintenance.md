# Эксплуатация и обслуживание

[English](../en/maintenance.md) · [Русский](../ru/maintenance.md) · [简体中文](../zh-CN/maintenance.md) · [Оглавление](README.md)

Ежедневные проверки, резервное копирование и восстановление, шифрование, обновление и откат, управляемый перезапуск, диагностика и опциональный BBR-источник загрузок. Установка и режимы — в [deployment.md](deployment.md), тесты и релизы — в [development.md](development.md). Ни одна команда ниже не запускается автоматически.

## Ежедневные проверки

```bash
systemctl status grid-web-chat
journalctl -u grid-web-chat -n 200 --no-pager
curl -fsS http://127.0.0.1:8000/ -o /dev/null -w '%{http_code}\n'
# для контейнера:
docker ps --filter name=grid-agent
docker info --format '{{.CgroupDriver}}'
# состояние системы и cgroup (после установки слайсов):
systemctl status grid-server.slice grid-users.slice
```

- Сервер отвечает на `/` только после старта; healthcheck образа делает то же самое каждые 30 с.
- `grid-web-chat accounts list` показывает пользователей и открытые приглашения; администратор видит расходы и лимиты в панели Accounts.
- Диск: данные сервера и рабочая папка растут с чатами, вложениями, checkpoints, `trash/`, `reviews/`, `shares/`, SQLite-базами. Следите за свободным местом до заполнения диска.
- Ошибки запуска видны в `journalctl`: отсутствие Docker backend (fail closed), отсутствие/неверный ключ хранилища (`KeyMissing`), занятый порт, неверный Host/Origin.

## Данные и резервное копирование

### Что лежит где

- `--data-dir` (многопользовательский сервер, по умолчанию `~/.grid/web`; в Docker `/data`; в systemd `/var/lib/grid-web`): `accounts.db` (SQLite WAL), `users/<id>/` (пространства: чаты, проекты, загрузки, логи, память), `reviews/`, `shares/`, `systems/activity.json` и `systems/submissions/`, `devices/`, `lazy.db`, `telegram.db`, `usage.db`, `perf_history.sqlite`, `server_restart.json`.
- В сервисе `deploy/grid-web-chat.service` конфигурация оператора живёт отдельно: `GRID_CONFIG_DIR=/var/lib/grid-web/config`; `.env` — в `/var/lib/grid-web/.env`. Код в `/opt/grid` состояние не держит.
- Однопользовательский сервер: чаты в каталоге рядом с `logs/context.json` (или в `logs/`), `secrets.key` (0600) там же или в каталоге логов, память в `.grid/memory.sqlite` рабочей папки, timeline в `GRID_TIMELINE_DB` (по умолчанию `.grid/timeline.db`).
- Зашифрованное хранилище защищённого (GRC2) режима: `keys.sqlite` (по умолчанию рядом с разговорами или `GRID_ENCRYPTION_KEYRING`) и файлы хранилищ.

### Снимок

1. Остановите запись штатно (для согласованной копии — остановите сервис; при работающем сервере копируйте SQLite через backup, а не `cp` файла WAL):

```bash
sudo systemctl stop grid-web-chat
# или для однопользовательского/ручного запуска: остановить процесс штатно
```

2. Сделайте копию данных и конфигурации, сохранив права:

```bash
sudo tar -C /var/lib/grid-web -czf /backup/grid-web-$(date +%F-%H%M).tar.gz accounts.db users reviews shares systems devices config .env
# пример: только данные сервера
sudo tar -C /var/lib/grid-web -czf /backup/grid-data-$(date +%F-%H%M).tar.gz accounts.db users reviews shares systems devices
```

В раскладке systemd `/var/lib/grid-web` сам является каталогом данных сервера, поэтому архив перечисляет его содержимое напрямую (подкаталога `data` нет); необязательные хранилища `lazy.db`, `telegram.db`, `usage.db` и `perf_history.sqlite` добавляйте, если они есть.

Для живой SQLite-базы допустимо `sqlite3 accounts.db ".backup '/backup/accounts.db'"`; сам каталог `users/` и `shares/` всё равно снимайте согласованно.

3. **Ключи — отдельно от копии данных.** `GRID_SECRETS_KEY` из `.env`, однопользовательский `secrets.key` и `keys.sqlite` защищённого режима положите в отдельное защищённое хранилище. Без ключа зашифрованные диалоги, ключи пользователей и защищённые хранилища не читаются; `GRID_SECRETS_KEY` в тот же архив, что и `accounts.db`, сводит шифрование на нет.

4. Запустите сервис обратно и проверьте вход.

### Восстановление

```bash
sudo systemctl stop grid-web-chat
sudo tar -C /var/lib/grid-web -xzf /backup/grid-web-YYYY-MM-DD-HHMM.tar.gz
sudo chown -R grid:grid /var/lib/grid-web
# верните GRID_SECRETS_KEY / secrets.key / keys.sqlite на их места с правами 0600
sudo systemctl start grid-web-chat
```

Проверьте: сервер стартует, старые диалоги открываются, зашифрованные чаты читаются, новый ход работает. Если файл хранилища зашифрован неизвестным ключом, пространство не стартует с `KeyMissing` — верните правильный ключ, файлы не трогайте. Повреждённый чат уходит в `<id>.grc.unreadable`, повреждённый `projects.json` — в `projects.json.unreadable-<дата>`; оба можно исправить из копии.

## Шифрование и ключи

- **Хранилище чатов**: файл на чат `<data>/conversations/<id>.grc` (gzip); при заданном `GRID_SECRETS_KEY` дополнительно шифруется AES-GCM (ключ выводится через HKDF). Каталог полон только с `manifest.json`. Потеря ключа = потеря зашифрованных чатов.
- **Секреты пользователей**: ключи провайдеров шифруются Fernet ключом `GRID_SECRETS_KEY` и лежат в `accounts.db`; в интерфейс не возвращаются. `python -m web_chat.vault new-key` печатает новый ключ. Ротация: новый ключ первым, старые через запятую; читаются все, шифрует первый.
- **Защищённый режим GRC2** (`apps/web_chat/encryption.py`): `GRID_ENCRYPTION_MODE=protected` включает GRC2; `GRID_ENCRYPTION_REQUIRED=1` требует его (fail-closed без ROOT или в legacy); `GRID_ENCRYPTION_LEGACY_READ=1` открывает явное окно чтения legacy на время миграции; `GRID_ENCRYPTION_KEYRING` задаёт путь к `keys.sqlite`. Корень ключа: multi-user — `GRID_SECRETS_KEY`, single-user — `secrets.key` (0600).
- **Миграция/статус** (с ROOT в окружении или `secrets.key`; без него код выхода 3):

```bash
python -m core.crypto.cli status  --root <space_root> --user <user_id>
python -m core.crypto.cli migrate --root <space_root> --user <user_id>          # dry-run
python -m core.crypto.cli migrate --root <space_root> --user <user_id> --apply
```

- **Перенос пространства** на другой путь/сервер: `preflight`, `transfer`, `verify` из `core.crypto.cli`; ROOT в data-архив не входит. Часть артефактов остаётся plaintext by design (timeline, checkpoints, trash, exports, uploads, конфиги систем/агентов, логи, legacy-строки, shares/search при миграции) — это не выдаётся за защищённое; список в `apps/web_chat/encryption.py` (`PLAINTEXT_BY_DESIGN`). В protected+required timeline не подключается без `GRID_ENCRYPTION_ALLOW_PLAINTEXT_TIMELINE=1`.
- **PQ-резервные копии** (`python -m core.crypto.backup_cli`, CMS AuthEnvelopedData + ML-KEM-768): нужен OpenSSL >= 3.6.5 с ML-KEM-768; без capability операции запрещены (fail-closed, без fallback). Приватный ключ восстановления (`--key`) — офлайн, права 0600/0400, вне data-dir и бэкапа:

```bash
python -m core.crypto.backup_cli capability
python -m core.crypto.backup_cli seal --in archive.tar --out backup.cms --recipient recovery.crt --openssl-bin /path/to/openssl
python -m core.crypto.backup_cli open --in backup.cms --out archive.tar --key /offline/recovery.key --openssl-bin /path/to/openssl
```

- **Откат на версию без каталога чатов**: остановить сервер, `python -m core.conversation.conversation_store export <data>/conversations <data>/conversations.json` (с тем же `GRID_SECRETS_KEY`; существующий файл не перезаписывается), убрать каталог `<data>/conversations` в сторону, запустить прежнюю версию.

## Обновление и откат

Версия 0.2.0 подготовлена (`releases/manifest.json`: `current=0.2.0`, `status=prepared`), но не активирована. Манифест — машинная запись реализованного поведения; активация — контролируемое действие оператора.

Порядок безопасного обновления:

1. **Резервная копия** по разделу выше, ключи отдельно.
2. **Просмотр изменений**: `CHANGELOG.md`, `releases/manifest.json`, diff конфигурации; оцените, какие диалоги перестанут продолжаться.
3. **Проверка выпуска** (подробнее в [development.md](development.md#тесты-и-проверки)):

```bash
python scripts/release_check.py --json
python -m pytest -q tests/test_revision_compatibility.py tests/test_context_migration.py
```

4. **Остановите запись** штатно и обновите код/образ. Для systemd: замените `/opt/grid`, обновите `.venv` (`python -m pip install -e .`), `sudo systemctl restart grid-web-chat`. Для Docker: соберите новый образ или возьмите опубликованный тег, пересоздайте контейнер с тем же томом `/data` и `.env`. После обновления кода окружение переустанавливается (например, для экспорта PDF/Word нужны `reportlab` и `python-docx`).
5. **Проверьте после старта**: сервер поднят, старые диалоги открываются для чтения, новый диалог закрепляется и продолжается, отказов с неожиданным `code` нет, журналы без секретов.

Поведение ревизий: с 0.2.0 новый диалог закрепляется за неизменяемым манифестом ревизии при первом ходе (точная версия Grid, digest'ы контрактов history/checkpoint/runtime/tools, minor-серия Python, digest конфигурации). Изменение конфигурации/промпта/skill/tool-пакета даёт отказ, а не тихую работу в другом окружении. Диалоги до 0.2.0 — legacy: читаются, не продолжаются, миграции нет. Reference-only bootstrap создаёт новый пустой закреплённый диалог со ссылкой на старый (GET dry-run, POST с `plan_token` и `confirm: true`); старый диалог не переписывается. Replay и exactly-once не заявляются; полномочия определяет action policy.

**Откат**:

- код возвращается на предыдущую версию с копией данных; 0.2.0 не переписывает старые диалоги;
- внешние действия (push, деплой, отправка сообщений) вслепую не откатываются — разбирайте отдельно;
- не удаляйте и не переписывайте каталог диалогов/манифесты, чтобы «совместить» версии; сначала копия и проверка на копии;
- после окна отката старые сборки выводятся из эксплуатации; постоянное сосуществование контрактов не поддерживается.

## Перезапуск сервера

Кнопка **Accounts → Server → Restart server** доступна администратору при запуске через `grid-web-chat` или `python -m web_chat`. Встроенное ASGI-приложение без обработчика показывает кнопку недоступной. API проверяет роль и Origin и не принимает команду/имя сервиса от клиента.

Порядок: сервер перестаёт принимать новую работу; текущие запросы останавливаются **после шага** (ответ модели и инструменты завершаются, результаты сохраняются в SDK-сессии; принудительного тайм-аута нет); в `<data-dir>/server_restart.json` (без аккаунтов — в каталоге логов) атомарно пишутся пользователь, чат, `run_id` и способ продолжения; ошибка записи отменяет выключение; процесс перезапускается тем же Python с `-m web_chat` и прежними аргументами; при старте сохранённые запросы продолжаются тем же агентом и сессией, даже если браузер закрыт. Продолжение не тратит ещё один дневной лимит; очередь сообщений выполняется далее.

Ограничения: это механизм кнопки, а не `kill -9`, потери питания, перезагрузки ОС или прямого `systemctl restart`. Обрыв между внешним действием и записью результата оставляет неизвестный исход — такие вызовы автоматически не повторяются. Ошибки восстановления видны в панели сервера и журнале; неуспешные записи сохраняются для следующего запуска.

## Диагностика

| Симптом | Где смотреть / что проверить |
|---|---|
| Сервер не стартует | `journalctl -u grid-web-chat -n 200 --no-pager`; причина в логе: нет Docker backend, `KeyMissing`, порт занят, неверный `GRID_SECRETS_KEY` |
| 400 до входа | Host не перечислен: смена домена требует правки `deploy/Caddyfile` и `--allowed-origin` (и/или `--trusted-host`) вместе |
| 401/403 у API | Origin не в `--allowed-origin`; сессия отозвана/истекла; прокси на другой машине не в `--forwarded-allow-ips` |
| Ошибки TLS/прокси | `nginx -t`/`caddy validate --config ...`, журналы прокси; для больших файлов сжатие должно быть выключено |
| Контейнер пользователя не поднимается | `docker ps -a`, `docker logs`, `docker info`; проверьте cgroup driver, лимиты `isolation.*`, доступность образа песочницы |
| Медленный чат под нагрузкой | `systemctl status grid-server.slice grid-users.slice`; проверьте `CPUQuota`/`MemoryHigh` в `grid-users.slice`, `GRID_TOOL_THREADS`, `GRID_TOOL_SLOTS_PER_USER` |
| Запросы «зависли» после остановки | панель сервера/журнал; файл `server_restart.json`; незавершённые вызовы инструментов с неизвестным исходом не повторяйте |
| Политика блокирует действия | `action_policy.log` в каталоге логов; режим audit/block в политике |
| Трассы и ходы | `grid-timeline` (БД `GRID_TIMELINE_DB`), панель Usage, логи пространства |

Полезно перед разбором: `grid-web-chat --help`, `grid-web-chat accounts --help`, `grid-web-chat --accounts ... --port`; не запускайте диагностические команды на боевых данных без копии.

## Опциональный BBR origin загрузок

Это **выключенный по умолчанию staging-opt-in**: обычная выгрузка остаётся прежней и байт-в-байт идентичной. BBR применяется только к клиентскому сокету в отдельном network namespace; глобальные sysctl, живой nginx на :80/:443, Grid и его маршруты не меняются. Источник только проксирует в живой nginx по TLS (с проверкой сертификата) и отдаёт лишь `GET`/`HEAD /api/workspace/files/<path>`; авторизация, cookie, `Range`/`If-Range`/`ETag`/`Content-Range` и ошибки остаются за живым nginx и Grid. Подробности и результаты измерений — в `deploy/bbr-ingress/README.md` и `deploy/bbr-ingress/PILOT.md`.

### Обязательные параметры (без значений по умолчанию)

`setup.sh` требует непустые `SERVER_NAME`, `CORS_ORIGINS`, `TLS_CERT`, `TLS_KEY` конкретной инсталляции. `CORS_ORIGINS` — точный список `scheme://host[:port]` (без `*`), обычно origin страницы, откуда идёт загрузка. Значения передаются извне — окружением команды, deployment-секретом или systemd drop-in (`Environment=`/`EnvironmentFile=`), без правки живых конфигов nginx/Grid. Без любого из них `setup.sh` завершается **до** привилегированных действий и ничего не создаёт; `live-auth.sh` проверяет те же параметры (плюс `ORIGIN`) так же рано; `verify.sh` домен не требует.

### Включение (вручную, только staging)

```bash
cd deploy/bbr-ingress
sudo SERVER_NAME=grid.test \
  CORS_ORIGINS="https://grid.test https://grid.test:19443" \
  TLS_CERT=/etc/ssl/grid.test/fullchain.pem \
  TLS_KEY=/etc/ssl/grid.test/privkey.pem \
  IFACE=ens3 ./setup.sh
sudo ./start.sh
sudo ./verify.sh        # все строки PASS, живой nginx не тронут
```

`setup.sh` проверяет: BBR есть в ядре, `ip_forward=1` (сам его не включает), host CC равен `cubic`, интерфейс существует, namespace/nft/порт ещё не заняты, сертификат покрывает `SERVER_NAME`, живой nginx слушает :443; сохраняет baseline конфигов и времени старта мастера nginx в `/run/bbr-ingress`.

Проверка канала без входа: анонимный запрос к файлу должен вернуть 401 живого приложения, чужой путь — 404. Клиентская часть включается только на staging: `GRID_DOWNLOAD_ORIGIN=https://grid.test:18443` для staged-инстанса либо импорт `enable({origin})` из `deploy/bbr-ingress/client/bbr-download.js` на тестовой странице. Клиент принимает только `https`-origin того же хоста (другой порт) и при сетевой ошибке/`421/502/503/504` повторяет исходный URL; `401/403/404` не переносит. `stop.sh` останавливает origin, сохраняя namespace/DNAT, и проверяет fallback.

Тесты без живой инсталляции:

```bash
deploy/bbr-ingress/tests/early-refusal.sh     # безопасный ранний отказ без параметров
deploy/bbr-ingress/tests/download-origin.sh   # герметичный namespace + stub authorizer
node --experimental-default-type=module --test tests/bbr_download_client.test.mjs
# live-auth.sh запускать только с параметрами живой инсталляции и только анонимным чтением
```

### Откат

```bash
cd deploy/bbr-ingress
sudo ./stop.sh
sudo ./teardown.sh          # namespace, veth, nft-таблица, FORWARD-правила, state
sudo ./verify-off.sh        # все PASS: порт закрыт, host CC cubic, живой nginx не тронут
```

Откат затрагивает только объекты `/run/bbr-ingress` и таблицу `bbr-ingress`; живой nginx, Grid и host sysctls не менялись. `TCP_CONGESTION` наследуется слушающим сокетом: после смены CC слушатель пересоздаётся полным перезапуском nginx (не reload). Не включайте BBR глобально ради этого канала — он для этого и не нужен.
