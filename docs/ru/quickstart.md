# Быстрый старт

[English](../en/quickstart.md) · [Русский](../ru/quickstart.md) · [简体中文](../zh-CN/quickstart.md) · [Оглавление](README.md)

Этот маршрут ведёт от чистого checkout до первого ответа модели: сначала в CLI, затем в браузере. Команды сверены с `apps/cli/agent_chat.py`, `apps/web_chat/__main__.py` и `pyproject.toml`.

## Что нужно

- Python 3.11 или новее (`pyproject.toml`, `requires-python`).
- Git.
- Ключ каждого используемого провайдера моделей: `OPENROUTER_API_KEY` для роутера и решений политики, `OPENCODE_API_KEY` для модели инженерной системы по умолчанию. Остальные провайдеры перечислены в `.env.example`.
- По желанию: `rg` (ripgrep) ускоряет поиск по файлам; без него `grep_tool` использует более медленный поиск на Python.
- По желанию: Docker для контейнерной изоляции и веб-сервера с `--accounts`; `ffmpeg` для видео и голоса.

## Установка из чистого checkout

Linux и macOS (POSIX shell):

```bash
git clone https://github.com/Daniil274/grid.git
cd grid
python3 -m venv .venv
. .venv/bin/activate
python -m pip install --upgrade pip
python -m pip install -e .
```

Windows PowerShell:

```powershell
git clone https://github.com/Daniil274/grid.git
cd grid
py -3 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
python -m pip install -e .
```

Если PowerShell запрещает запуск скрипта активации, разрешите его только для этой сессии: `Set-ExecutionPolicy -Scope Process RemoteSigned`.

Для разработки поставьте зависимости тестов и линтера:

```bash
python -m pip install -e ".[dev]"
```

Необязательные дополнения: `node` (драйвер браузера для `grid_node`), `voice` (речь), `search` (ускоренный dense-поиск по чатам). Ставятся так же: `python -m pip install -e ".[node]"` и т. п.

Проверьте, что точки входа работают:

```bash
agent-chat --help
grid-web-chat --help
```

Если консольных команд нет в `PATH`, используйте `python apps/cli/agent_chat.py --help` (корневой `agent_chat.py` — шим совместимости) и `python -m web_chat --help`.

## Ключи

Скопируйте шаблон окружения и заполните нужных провайдеров:

```bash
cp .env.example .env          # PowerShell: Copy-Item .env.example .env
```

В `.env` укажите как минимум:

- `OPENROUTER_API_KEY` — поставляемый `routing.yaml` использует его для роутера и валидатора политики через `catalog/providers.yaml`.
- `OPENCODE_API_KEY` — нужен модели `deepseek-flash-latest` инженерной системы.

Не кладите ключи в `config.yaml`, YAML-конфиги или Git. CLI читает `.env` в checkout, затем `~/.grid/.env`, который его перекрывает. Пользователь сервера с аккаунтами может также сохранить свой ключ в интерфейсе; он шифруется ключом `GRID_SECRETS_KEY`, подробнее — в разделе [Настройка](configuration.md).

## Первый ответ в CLI

Автомаршрутизация читает `routing.yaml`, выбирает систему и агента под каждое сообщение и начинает с системы по умолчанию (`engineering`):

```bash
agent-chat --routing routing.yaml --path . -m "Поздоровайся одним предложением."
```

Чтобы запустить одну систему без маршрутизации, передайте её конфиг. Примеры в репозитории — рабочие системы; корневой `config.yaml.example` — справочник полей, а не готовый конфиг:

```bash
agent-chat --config examples/coder/config.yaml --path . -m "Поздоровайся одним предложением."
```

Без `-m` команда `agent-chat` открывает интерактивную сессию. `--path .` делает текущий каталог рабочей папкой агента.

## Первый ответ в браузере

Запустите веб-интерфейс одного пользователя на loopback:

```bash
grid-web-chat --unsafe-single-user --routing routing.yaml --path . --host 127.0.0.1 --port 8000
```

Откройте <http://127.0.0.1:8000>. `--unsafe-single-user` работает без входа: любое соединение действует как локальный администратор. Используйте это только на машине, куда не могут достучаться другие. Для нескольких пользователей есть `--accounts` (вход и отдельные контейнеры); без одного из двух флагов сервер не стартует.

При первом старте веб-сервера поставляемые каталоги и конфиги систем копируются в рабочий слой `~/.grid/config` (`GRID_CONFIG_DIR` переносит его). Файлы там подменяют копии из checkout при чтении, и правки из интерфейса пишутся туда же; checkout остаётся набором значений по умолчанию. `.env` рядом со слоем (`~/.grid/.env`) перекрывает `.env` из checkout.

## Запуск из Docker

`docker compose up --build` собирает образ и запускает веб-чат одного пользователя на `127.0.0.1:8000`; ключи положите в `.env` заранее. Сервер с аккаунтами, HTTPS и systemd описаны в главе [Развёртывание](deployment.md).

## Частые ошибки запуска

| Симптом | Что делать |
|---|---|
| `ModuleNotFoundError` или команда не найдена | Активируйте виртуальное окружение и повторите `python -m pip install -e .` |
| `Choose who may use this server` | Передайте `--unsafe-single-user` (только локально) или `--accounts` |
| `--path sets the single user's workspace; with --accounts every user has their own.` | Уберите `--path` при запуске с `--accounts`: у каждого пользователя своё пространство в `--data-dir` |
| HTTP 400 на всех страницах за прокси | Добавьте `--allowed-origin https://ваш.сайт` и при необходимости `--trusted-host ваш.сайт` |
| `--accounts` не стартует без Docker | Запустите Docker или используйте `--trusted-users` только на полностью доверенной машине |
| `config.yaml` не найден | Используйте `--routing routing.yaml` или `--config examples/<система>/config.yaml` |
| Модель пропущена как недоступная | Нет ключа её провайдера или модели нет в плане пользователя; см. [Настройка](configuration.md) |

Остальные ошибки, ключи, модели, маршрутизация, fallback и лимиты разобраны в главе [Настройка](configuration.md).
