# Настройка

[English](../en/configuration.md) · [Русский](../ru/configuration.md) · [简体中文](../zh-CN/configuration.md) · [Оглавление](README.md)

## Файлы и приоритет

| Файл | Назначение |
|---|---|
| `routing.yaml` | Каталог автомаршрутизации: модель роутера, системы и их описания, общие настройки, политика действий, компактизация, голос, личные агенты, лимиты и планы пользователей |
| `catalog/providers.yaml` | Провайдеры: адреса, источник ключа (`api_key_env`, `api_keys`, `auth: chatgpt`), таймауты, повторы, режим учёта |
| `catalog/models.yaml` | Ключи моделей: провайдер, имя модели в API, `max_tokens`, `context_window`, `temperature`, `request_timeout`, при необходимости `price` |
| `examples/<система>/config.yaml` | Одна система: `settings`, `models.use`, инструменты, агенты, шаблоны промптов |
| `.env` | Только секреты; образец — `.env.example` |
| `config.yaml.example` | Справочник всех полей, а не готовый конфиг (в нём пути-заглушки) |
| `deploy/routing.yaml` | Каталог общего сервера с аккаунтами; без систем, действующих на хост |
| `~/.grid/config/` | Рабочий слой переопределений веб-сервера; переносится через `GRID_CONFIG_DIR` |

Веб-сервер при первом старте переносит поставляемые файлы в `~/.grid/config`. Файл из слоя целиком заменяет копию из checkout; относительные ссылки внутри него (`../../catalog/providers.yaml`, файлы политик) по-прежнему считаются от места в checkout. Секреты берутся из `.env` в checkout, затем `.env` в `~/.grid` его перекрывает. Вернуть файл к значению из checkout можно командой `python -m core.user_config reset <файл>`, посмотреть принятые файлы — `python -m core.user_config list`.

## Ключи и провайдеры

Провайдер описывается в `catalog/providers.yaml` (или в блоке `providers:` конфига системы):

```yaml
providers:
  openrouter:
    name: openrouter
    base_url: https://openrouter.ai/api/v1
    api_key_env: OPENROUTER_API_KEY
    timeout: 300
    max_retries: 3
```

`api_keys` задаёт несколько ключей, которые пробуются по очереди; `auth: chatgpt` включает вход по подписке ChatGPT вместо API-ключа. Ключи читаются из переменных окружения с именами из `api_key_env`; `.env.example` перечисляет штатные:

- `OPENROUTER_API_KEY` — роутер, решения политики и большинство моделей каталога.
- `OPENCODE_API_KEY`, `OPENCODE_RESERVE_API_KEY` — модели OpenCode Go, включая `deepseek-flash-latest`.
- `KIMI_CODE_API_KEY` — модели подписки Kimi Code (`kimi-k3.1-pro`).
- `OPENAI_API_KEY`, `MOONSHOT_API_KEY` — необязательные примеры и блоки провайдеров.
- `GRID_SECRETS_KEY` — шифрует сохранённые ключи пользователей; создать: `python -m web_chat.vault new-key`.
- Дополнительно: `SEARXNG_URL`, `HTTP_PROXY`/`HTTPS_PROXY`/`NO_PROXY`, переменные трассировки (`GRID_TRACING_*`, `GRID_TIMELINE_ENABLED`).

Не коммитьте ключи и не пишите их в YAML. На сервере с `--accounts` пользователь может сохранить свой ключ провайдера в интерфейсе, если это разрешает его план; ключ шифруется `GRID_SECRETS_KEY` и обратно не показывается. Без `GRID_SECRETS_KEY` сохранённые ключи недоступны.

### Подписка ChatGPT

Провайдер `chatgpt` (`auth: chatgpt`) использует подписку ChatGPT Plus/Pro вместо API-ключа. Вход, проверка и выход:

```bash
python -m web_chat.chatgpt login
python -m web_chat.chatgpt check
python -m web_chat.chatgpt logout
```

Вход использует callback на loopback (`http://127.0.0.1:PORT/auth/callback`) и работает, только если Grid открыт локально по `127.0.0.1`. Для удалённого сервера нужно одобрение приложения OpenAI. Такие модели работают через Responses API без `max_output_tokens`/`temperature`; компактизации нужен chat completions, поэтому задайте `compact.summary_model` на обычного провайдера.

### Подписка Claude Code CLI

Провайдер `claude` (`auth: claude`) использует подписку Claude через официальный Claude Code CLI вместо API-ключа. Grid не хранит учётные данные Claude: каждый вызов авторизует собственный вход CLI, который проверяется перед каждым запросом. Установите CLI и выполните `claude auth login` на хосте; бинарник — `claude` в `PATH`, `GRID_CLAUDE_BINARY` или `claude_binary` в блоке провайдера. Из окружения CLI удаляются все переменные API-ключей и облачных провайдеров, а встроенные инструменты CLI, MCP-серверы и настройки хоста отключаются; настройки Claude Code, управляемые организацией, так отключить нельзя. Мост принимает только текст, изображения и function tools. Вход принадлежит оператору машины: такие модели доступны администраторам и локальному однопользовательскому серверу, но не обычным аккаунтам. См. `src/grid/core/models/claude_model.py` и `src/grid/core/models/claude_cli.py`.

## Модели

Модель задаётся ключом в `catalog/models.yaml`:

```yaml
models:
  deepseek-flash-latest:
    name: deepseek-v4.1-flash
    provider: opencode
    temperature: 0.2
    max_tokens: 384000
    context_window: 1000000
```

Система перечисляет доступные ей ключи в `models: use: [...]`; провайдер модели должен существовать в реестре провайдеров. Агент выбирает один ключ или упорядоченную цепочку:

```yaml
agents:
  engineer:
    model: deepseek-flash-latest
  researcher:
    model: [kimi-k2.6, glm-latest, deepseek-flash-latest]
```

Модель, чей провайдер нечем авторизовать, пропускается при сборке агентов. На сервере с аккаунтами пропускаются также модели вне плана пользователя.

## Маршрутизация

`routing.yaml` задаёт модель роутера и системы, среди которых он выбирает:

```yaml
providers: {use: [openrouter]}
models: {use: [router, policy]}

routing:
  model: router          # ключ из models выше
  api: decisions         # endpoint decisions-модели
  default_system: engineering
  systems_dir: systems   # плюс опубликованные системы из хранилища
  systems:
    engineering:
      config: examples/coder/config.yaml
      description: >-
        Практическая разработка ПО в репозитории кода...
    pipeline:
      config: examples/coordinator-pipeline/config.yaml
      description: >-
        Крупные многоэтапные проекты с планированием и делегированием...
```

На каждое сообщение роутер читает его текст и описания кандидатов, сначала выбирает систему, затем агента внутри неё по полям `description`. Агенты с `routable: false` не выбираются; запасной вариант — `default_agent` системы. Если вызов роутера не удался или вернул неизвестный вариант, маршрутизация откатывается к системе и агенту по умолчанию. Если кандидат один, вызов модели не нужен. Систему можно ограничить администраторами через `admins_only: true`.

## Fallback

`model` агента может быть списком; Grid собирает из него один `FallbackModel`, который действует на каждом запросе:

- Переключение происходит при технической недоступности или лимите: таймаут, обрыв соединения, `408/409/425/429/500/502/503/504`, `RateLimitError`, типизированные `400/401/402/403/404` от API, сообщения об исчерпании подписки/квоты, ошибки учётных данных, отказ провайдера принять изображение/PDF (запрос повторяется без вложения).
- Переключения нет при отказе политики, отказе пользователя от действия, content/safety-отказе, тексте «not allowed/not authorized» от текстового бэкенда и при неизвестной ошибке: цепочка останавливается и возвращает ошибку.
- Запрос, инструменты и контекст пользователя сохраняются; меняются только модель и её настройки. Уже начатый поток не переигрывается.
- Модели, исключённые из-за отсутствия ключа или плана, перечисляются в итоговой ошибке как `Not tried: ...`. После `AllModelsFailedError` цепочка не повторяется.

## Лимиты

В `settings:` конфига системы (поля — в `src/grid/schemas/schemas.py`):

- `max_history` — сообщений в истории (по умолчанию 15, от 1 до 1000).
- `max_turns` — шагов агента за запуск (по умолчанию 10; `0` снимает лимит, максимум 300). `max_turns` агента перекрывает его.
- `agent_timeout` — секунды на собственную работу агента (по умолчанию 900; `0` отключает, максимум 7200). `timeout` агента перекрывает его; время делегатов ограничивается их собственными лимитами.
- `max_tool_output_tokens` — потолок вывода инструмента, возвращаемого модели.
- `compact:` — автоматическая и micro-компактизация контекста по мере приближения к окну модели; `buffer_tokens`, лимиты сводки и число failures задаются в каталоге или конфиге системы.
- `isolation:` — лимиты контейнера пользователя: `enabled`, `image`, `memory`, `cpus`, `pids_limit`, `cgroup_parent`.

У провайдера: `timeout` и `max_retries`. У модели: `request_timeout`, `max_tokens`, `context_window`.

На сервере с несколькими пользователями (`apps/web_chat/billing/limits.py`, схема `UserLimitsPolicy`) блок `user_limits:` ограничивает одного пользователя:

```yaml
user_limits:
  running_turns: 2          # одновременных ходов во всех чатах пользователя
  turns_per_day: 200        # за сутки UTC; не задавать — без лимита
  tokens_per_day: 2000000   # токены входа и выхода за сутки UTC
  max_tokens_per_turn: 50000
  usd_per_turn: 0.5         # доллары, оплаченные оператором; свои ключи и подписки не считаются
  usd_per_day: 5
  usd_per_month: 60
  storage_mb: 5000
```

`tiers:` и `pools:` задают план: пул ключей, модели (`models`, шаблоны) и допустимые свои ключи (`own_credentials`, например `openrouter`, `openai`, `opencode-go`, `chatgpt`), а также лимиты плана. `default_tier` применяется к пользователям без плана. Свой ключ пользователя важнее пула, только если провайдер перечислен в плане; подмены отсутствующего ключа ключом оператора нет. Стоимость известна после вызова, поэтому ход может превысить денежный бюджет на один вызов.

## Доступ и вход

Веб-сервер всегда требует явный режим:

```bash
# Один локальный пользователь, без входа. Только loopback.
grid-web-chat --unsafe-single-user --routing routing.yaml --path . --host 127.0.0.1 --port 8000

# Пользователи входят; состояние — в --data-dir (по умолчанию ~/.grid/web).
grid-web-chat --accounts --data-dir ~/.grid/web --routing deploy/routing.yaml --host 127.0.0.1 --port 8000
```

Команды аккаунтов работают с тем же `--data-dir`, в том числе при запущенном сервере:

```bash
grid-web-chat accounts create-admin --username admin
grid-web-chat accounts invite --role user --tier new --days 7
grid-web-chat accounts list
grid-web-chat accounts set-tier --username NAME --tier new
grid-web-chat accounts import-chats --username NAME
```

Пароль всегда вводится в диалоге и не передаётся аргументом. В режиме `--accounts` агенты каждого пользователя работают в его контейнере, и без рабочего Docker сервер не стартует, если не указан `--trusted-users` (тогда все пользователи работают на этой машине).

Сервер отвечает только на известные имена `Host`: loopback-имена, адрес `--host`, все `--trusted-host` и хосты всех `--allowed-origin`. За HTTPS-прокси добавьте `--allowed-origin https://ваш.сайт` и при необходимости `--trusted-host ваш.сайт`; `--forwarded-allow-ips` перечисляет доверенные прокси (по умолчанию `127.0.0.1`).

Вход провайдера отделён от входа на сайт: ключи окружения, сохранённые ключи пользователя или вход по подписке ChatGPT, как описано выше.

## Частые ошибки

| Ошибка или симптом | Причина и исправление |
|---|---|
| `Choose who may use this server` | Не указан режим; передайте `--unsafe-single-user` или `--accounts` |
| HTTP 400 на всех страницах за прокси или на своём домене | Имя хоста не разрешено: добавьте `--allowed-origin` и `--trusted-host` |
| `--accounts` завершается ошибкой про Docker | Демон Docker недоступен; запустите его или используйте `--trusted-users` на доверенном хосте |
| `No module named ...` | Не то окружение или пакет не установлен; активируйте `.venv` и выполните `python -m pip install -e .` |
| `config.yaml` не найден | Корневой `config.yaml.example` — только справочник; используйте `--routing routing.yaml` или `--config examples/<система>/config.yaml` |
| `401`/`403`, ошибка авторизации или квоты | Нет ключа или он неверен в `.env`, исчерпан лимит ключа/подписки; при возможности пробуется следующая модель цепочки |
| Модель молча пропущена | У провайдера нет рабочего ключа или модель вне плана пользователя; ошибка перечисляет `Not tried: ...` |
| `429`, таймаут, `5xx` | Технический сбой; цепочка fallback продолжает работу, а если модель одна — падают все модели |
| Правка конфига в checkout не действует | Файл перенесён в `~/.grid/config`; правьте там или верните его через `python -m core.user_config reset <файл>`; проверьте `GRID_CONFIG_DIR` |
| Сохранённый в настройках ключ не работает | В `.env` нет `GRID_SECRETS_KEY` или он неверен; создайте `python -m web_chat.vault new-key` и перезапустите сервер |
| Порт занят | Укажите другой `--port` |
| `grep_tool` медленный | Не установлен необязательный `rg` (ripgrep); Grid использует поиск на Python |

См. также [Быстрый старт](quickstart.md) и [Развёртывание](deployment.md).
