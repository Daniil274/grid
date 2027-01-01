# Развёртывание

[English](../en/deployment.md) · [Русский](../ru/deployment.md) · [简体中文](../zh-CN/deployment.md) · [Оглавление](README.md)

Выкладка Grid: локальная установка, контейнеры, сайт для нескольких пользователей за HTTPS-прокси, секреты и границы изоляции. Обслуживание и обновление — в [maintenance.md](maintenance.md), разработка и тесты — в [development.md](development.md).

## Требования

- Python 3.11 или новее, Git;
- API-ключ хотя бы одного провайдера моделей;
- Docker — для контейнерного запуска и для режима `--accounts`: там агенты каждого пользователя работают в его контейнере;
- ripgrep (`rg`) — для поиска по файлам (`grep_tool`);
- FFmpeg — для голосового канала Telegram и обработки медиа;
- Node.js 22 — только для тестов интерфейса при разработке.

## Локальная установка

```bash
git clone https://github.com/Daniil274/grid.git
cd grid
python -m venv .venv
. .venv/bin/activate          # Windows PowerShell: .\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
python -m pip install -e .
```

Для разработки и тестов: `python -m pip install -e ".[dev]"`. Опциональные группы: `.[node]` (Playwright), `.[voice]` (распознавание речи), `.[search]` (numpy для dense-поиска).

Создайте `.env` из примера:

```bash
cp .env.example .env          # Windows PowerShell: Copy-Item .env.example .env
```

Укажите в нём ключи провайдеров. Каталог агентных систем лежит в `examples/<система>/config.yaml`; `routing.yaml` перечисляет системы для роутера и общие настройки; `config.yaml.example` — справочник параметров. Секреты в `config.yaml`, образ и Git не добавляются.

Запуск:

```bash
# сайт для нескольких пользователей (вход обязателен)
grid-web-chat --accounts --data-dir ~/.grid/web --routing routing.yaml \
  --allowed-origin https://chat.example.com --host 127.0.0.1 --port 8000

# один локальный пользователь без входа (только loopback!)
grid-web-chat --unsafe-single-user --routing routing.yaml --path . --host 127.0.0.1 --port 8000

# одна система без каталога маршрутизации
grid-web-chat --unsafe-single-user --config examples/coder/config.yaml --host 127.0.0.1 --port 8000
```

Сервер не стартует без явного выбора режима: `--accounts` или `--unsafe-single-user`. `--unsafe-single-user` делает каждое соединение локальным администратором; он допустим только на машине без чужого доступа. Для доступа других людей используйте `--accounts`.

Пути по умолчанию:

- данные многопользовательского сервера: `--data-dir` (по умолчанию `~/.grid/web`): `accounts.db`, `users/<id>/`, `reviews/`, `shares/`, `systems/`, `devices/`, `lazy.db`, `telegram.db`, `usage.db`, `perf_history.sqlite`, `server_restart.json`;
- конфигурация оператора: `GRID_CONFIG_DIR` (по умолчанию `~/.grid/config`); при первом старте туда копируются штатные каталоги и системные конфиги;
- рабочая папка: `--path`, а с `--accounts` — пространство пользователя внутри `--data-dir`;
- логи: каталог логов системы (для `--accounts` — внутри пространства/данных), `action_policy.log`, журналы ходов.

## Docker

Образ `Dockerfile` содержит Grid, web-интерфейс, Git, FFmpeg и шрифты DejaVu. Код монтировать не нужно; `.dockerignore` не пускает в контекст `.env`, логи, трассировки и локальные базы.

```bash
docker build -t grid-agent-system .
```

Образ по умолчанию запускает **безопасный режим с аккаунтами**:

```bash
docker run --rm -it \
  --env-file .env \
  -p 127.0.0.1:8000:8000 \
  -v /srv/grid/data:/data \
  grid-agent-system
```

- `--accounts --data-dir /data`: вход обязателен, неявного администратора нет.
- Сервер работает от uid 1000 (`grid`); смонтированный том должен быть доступен ему на запись: `mkdir -p /srv/grid/data && sudo chown 1000:1000 /srv/grid/data`.
- Агентам нужен Docker backend: без доступного демона сервер **не стартует** (fail closed). Образ не монтирует Docker socket сам. Варианты: смонтировать `/var/run/docker.sock` (участие в группе docker эквивалентно root на хосте), поднять отдельный демон (DinD) или запустить с `--trusted-users` для полностью доверенных пользователей без контейнеров.
- Агенты пользователей работают в образе песочницы `grid-agent:latest` (`isolation.image`): соберите его один раз на хосте, чтобы тот же демон Docker его видел: `docker build -t grid-agent:latest docker/agent` (из checkout).
- Первый администратор: `docker run --rm -it -v /srv/grid/data:/data grid-agent-system accounts --data-dir /data create-admin --username admin` (пароль спрашивается в консоли; `--data-dir` — параметр `accounts` и ставится до подкоманды).
- `-p 127.0.0.1:8000:8000` публикует порт только на loopback; с аккаунтами можно шире, но перед сервером всё равно нужен HTTPS-прокси.

### Compose: локальный режим

`docker-compose.yml` — явный локальный режим одного пользователя: `grid-web-chat --unsafe-single-user --routing /app/routing.yaml --path /workspace`, порт опубликован только на `127.0.0.1:8000`.

```bash
docker compose up --build
# с удалённой машины — через туннель: ssh -L 8000:127.0.0.1:8000 user@server
```

Рабочая папка — `GRID_WORKSPACE` (по умолчанию текущий каталог) в `/workspace`. На Linux под root: `mkdir -p /srv/grid/workspace && chown 1000:1000 /srv/grid/workspace`, затем `GRID_WORKSPACE=/srv/grid/workspace docker compose up --build`.

Не ставьте перед `--unsafe-single-user` публичный прокси: HTTPS не добавляет аутентификацию.

Профиль `evolution` (`docker compose --profile evolution up workshop`) запускает мастерскую самоулучшения; контроллер `grid-control serve` должен работать на хосте (см. раздел ниже и [maintenance.md](maintenance.md)).

## Сайт для нескольких пользователей

### systemd

Юнит `deploy/grid-web-chat.service` рассчитан на код в `/opt/grid` с `.venv` и состояние в `/var/lib/grid-web`. Установите слайсы и юнит:

```bash
# код и виртуальное окружение в /opt/grid (читаемы пользователем сервиса)
sudo git clone https://github.com/Daniil274/grid.git /opt/grid
sudo python3 -m venv /opt/grid/.venv
sudo /opt/grid/.venv/bin/python -m pip install /opt/grid
# пользователь сервиса и его каталог состояния
sudo useradd --system --home-dir /var/lib/grid-web --shell /usr/sbin/nologin grid
sudo usermod -aG docker grid
sudo install -d -o grid -g grid /var/lib/grid-web /var/lib/grid-web/config
# юнит, слайсы и образ песочницы для контейнеров пользователей
sudo install -m 644 deploy/grid-web-chat.service deploy/grid-server.slice deploy/grid-users.slice /etc/systemd/system/
docker build -t grid-agent:latest docker/agent
sudo systemctl daemon-reload
```

Секреты положите в `/var/lib/grid-web/.env` (владелец `grid`, права 600; юнит читает его через `EnvironmentFile=-/var/lib/grid-web/.env`), а имя сайта задайте в юните и Caddyfile до запуска:

```bash
sudo systemctl enable --now grid-web-chat
systemctl status grid-web-chat --no-pager
```

Слайсы задают общий cgroup для всех контейнеров (`GRID_CGROUP_PARENT=grid-users.slice`) и отдельный вес для сервера (`Slice=grid-server.slice`). `grid-users.slice` ограничивает сумму CPU/памяти/процессов всех контейнеров; размеры подберите под машину. Для Docker нужен systemd cgroup driver (`docker info --format '{{.CgroupDriver}}'`); при `cgroupfs` задайте подходящий путь в `GRID_CGROUP_PARENT` и настройте лимиты отдельно.

Юнит запускает:

```bash
grid-web-chat --accounts --routing deploy/routing.yaml \
  --data-dir /var/lib/grid-web \
  --allowed-origin https://chat.example.com \
  --host 127.0.0.1 --port 8000 --secure-cookies
```

Переменные: `GRID_CONFIG_DIR=/var/lib/grid-web/config`, `EnvironmentFile=-/var/lib/grid-web/.env`, `GRID_CGROUP_PARENT=grid-users.slice`. Сервер ходит под пользователем `grid`, ему нужен доступ к Docker (юнит добавляет группу `docker`; это эквивалент root — выкладывайте на выделенный хост/VM).

### HTTPS-прокси

`deploy/Caddyfile` обслуживает `chat.example.com` с автоматическим сертификатом, websockets и пробросом Host как есть; сервер слушает `127.0.0.1:8000`.

- Имя сайта должно быть и в Caddyfile, и в `--allowed-origin` юнита. Имя, которое прокси пересылает, но сервер не перечисляет, получает 400 до страницы, входа и websocket. Меняйте оба файла вместе.
- Прокси на другой машине перечислите в `--forwarded-allow-ips`; по умолчанию доверяется `127.0.0.1`. Так реальный адрес клиента доходит до лимита попыток входа, а cookie получает `Secure` (с `--secure-cookies`).
- Пути файлов и загрузок исключены из сжатия в Caddyfile: сжатие ломает resumable-загрузки и `206 Partial Content`.
- Дополнительные имена хоста можно добавить через `--trusted-host`. Loopback-имена и адрес `--host` принимаются всегда.
- Пример установки Caddy: `sudo cp deploy/Caddyfile /etc/caddy/Caddyfile` (замените домен), `sudo systemctl reload caddy`.

### Пользователи, приглашения и планы

Регистрация только по приглашению. Команды работают с тем же `--data-dir`, что и сервер, в том числе при запущенном сервере:

```bash
grid-web-chat accounts create-admin --username admin      # пароль спрашивается в консоли
grid-web-chat accounts invite --days 7 --note "name"      # код для /login#invite=...
grid-web-chat accounts invite --tier friend --role user
grid-web-chat accounts list
grid-web-chat accounts set-tier --username NAME --tier TIER
grid-web-chat accounts import-chats --username admin --routing routing.yaml --path .
```

Для команд с `--data-dir` указывайте то же значение, что у сервера, и ставьте его до подкоманды: `grid-web-chat accounts --data-dir /var/lib/grid-web create-admin --username admin`. `import-chats` копирует чаты и SDK-сессии прежнего однопользовательского сервера в пространство пользователя, исходные файлы не трогает; в непустое пространство ничего не пишет.

Планы (`tiers`, `pools`, `pricing` в `routing.yaml`) задают, чьим ключом платить, какие модели доступны и лимиты `usd_per_turn`/`usd_per_day`/`usd_per_month`; `user_limits` ограничивает одновременные ходы, ходы и токены за сутки (UTC) и токены на ход. Свой ключ пользователя хранится в `accounts.db` зашифрованным ключом `GRID_SECRETS_KEY` и никогда не возвращается в интерфейс. Без `GRID_SECRETS_KEY` хранилище ключей выключено, сервер работает.

### Сеть и изоляция

В `--accounts` агенты каждого пользователя работают в его контейнере независимо от `isolation.enabled`. Ограничения одного контейнера: `isolation.memory` (по умолчанию `2g`), `isolation.cpus` (`2`), `isolation.pids_limit` (`512`); общие — слайсы из `deploy/`. Пользователь получает свою bridge-сеть (`grid.network.tenant`, `enable_icc=false`). Это изоляция пользователей друг от друга, **не** полная песочница от хоста: шлюз Docker, опубликованные на хосте порты и `169.254.169.254` (cloud metadata) из контейнера достижимы. Закрывайте их firewall-правилами хоста или `internal`-сетью с egress-прокси.

Прокси-переменные (`HTTP_PROXY`, `HTTPS_PROXY`, `ALL_PROXY` и строчные) передаются в контейнеры; loopback-адрес переписывается на `host.docker.internal`, поэтому прокси должен слушать адрес шлюза или `0.0.0.0`.

## Переменные окружения и секреты

| Переменная | Назначение |
|---|---|
| `OPENCODE_API_KEY`, `OPENROUTER_API_KEY`, `KIMI_CODE_API_KEY`, `OPENAI_API_KEY` | ключи провайдеров моделей из `.env.example` |
| `GRID_SECRETS_KEY` | ключ шифрования секретов пользователей и хранилищ; `python -m web_chat.vault new-key`; несколько через запятую — для ротации (первый шифрует, старые читаются) |
| `GRID_CONFIG_DIR` | каталог конфигурации оператора (по умолчанию `~/.grid/config`) |
| `GRID_CGROUP_PARENT` | общий cgroup для контейнеров (`grid-users.slice`) |
| `GRID_TIMELINE_DB` | путь к timeline.db (`grid-timeline`), по умолчанию `.grid/timeline.db` |
| `GRID_DOWNLOAD_ORIGIN` | опциональный источник выгрузки (только `https://`), выключен по умолчанию; см. [maintenance.md](maintenance.md#опциональный-bbr-origin-загрузок) |
| `GRID_CONTROL_URL`, `GRID_CONTROL_TASK_TOKEN`, `GRID_CONTROL_TOKEN` | связь с контроллером самоулучшения; task token открывает только task-маршруты |
| `GRID_TRACING_TYPE`, `GRID_TRACING_LEVEL`, `GRID_TRACING_FILE`, `GRID_TRACING_ENDPOINT` | трассировка (`console`, `file`, `http`, `disabled`) |
| `SEARXNG_URL`, `SEARXNG_MAX_CONCURRENCY` | свой SearXNG для `web_search` |
| `GRID_TOOL_THREADS`, `GRID_TOOL_SLOTS_PER_USER` | пул инструментов сервера (по умолчанию 32) и слотов на пользователя (4) |
| `GRID_ENCRYPTION_MODE`, `GRID_ENCRYPTION_REQUIRED`, `GRID_ENCRYPTION_LEGACY_READ`, `GRID_ENCRYPTION_KEYRING` | защищённый (GRC2) режим хранения, см. [maintenance.md](maintenance.md#шифрование-и-ключи) |

Правила: `.env` не коммитится и не попадает в образ; ключи не пишутся в `config.yaml`; `.env` передаётся серверу целиком, поэтому не держите в нём лишних секретов. `GRID_SECRETS_KEY` и `secrets.key` однопользовательского сервера храните отдельно от резервных копий данных.

## Границы ответственности

- Политика действий (`ACTION_POLICY.md`, `policies/action-policy.yaml`) может работать в режиме аудита или блокировки, но дополняет, а не заменяет контейнеры, права файлов, firewall и контроль внешних сервисов.
- `grid-control serve` слушает plain HTTP и передаёт токен в заголовке `Authorization`: держите его на loopback или за TLS/защищённым транспортом.
- `/node/pair` защищён одноразовым кодом с TTL, `/node/connect` требует bearer-токен устройства.
- Отзыв сессии действует на новые команды и живые соединения (idle-проверка раз в 30 с); уже запущенный ход автоматически не отменяется.
- Перезапуск, резервные копии, обновление и BBR — [maintenance.md](maintenance.md).
