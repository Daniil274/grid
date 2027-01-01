# Документация Grid

[English](../en/README.md) · [Русский](../ru/README.md) · [简体中文](../zh-CN/README.md)

Grid запускает системы из AI-агентов: один YAML-конфиг описывает агентов, их модели, инструменты и промпты; каталог маршрутизации выбирает систему и агента для каждого сообщения; веб-чат и CLI исполняют их и хранят диалоги, рабочие папки, логи и трассы.

## С чего начать

| Задача | Глава |
|---|---|
| Чистый checkout, Python/venv в Linux, macOS или Windows, ключи, первый ответ | [Быстрый старт](quickstart.md) |
| Провайдеры, ключи, модели, маршрутизация, fallback, лимиты, вход и частые ошибки | [Настройка](configuration.md) |
| Рабочий каталог, файлы, вложения, память, трекер задач и индекс кода | [Рабочая папка](workspace.md) |
| MCP-серверы, поиск в интернете, Telegram и устройства | [Интеграции](integrations.md) |
| Устройство конфига системы, примеры, личные и опубликованные системы | [Системы](systems.md) |
| Встроенные, проектные и пакетные инструменты, права на вызовы | [Инструменты](tools.md) |
| Docker-образ, systemd и Caddy, сервер с аккаунтами | [Развёртывание](deployment.md) |
| Логи, трассы, резервные копии, обновления и перезапуск | [Обслуживание](maintenance.md) |
| Тесты, линтер, устройство репозитория, границы миграции и выпуск версий | [Разработка](development.md#layout) |

## Точки входа компонентов

Краткие README рядом с кодом, вне этого руководства:

| Компонент | README |
|---|---|
| Примеры систем | [coder](../../examples/coder/README.md), [context-review](../../examples/context-review/README.md), [system-admin](../../examples/system-admin/README.md), [system-builder](../../examples/system-builder/README.md), [video-editor](../../examples/video-editor/README.md), [voice-assistant](../../examples/voice-assistant/README.md) и его [eval](../../examples/voice-assistant/eval/README.md), [windows-computer-use](../../examples/windows-computer-use/README.md) |
| Хранилище систем | [systems/README.md](../../systems/README.md) |
| Память | [src/grid/core/memory/README.md](../../src/grid/core/memory/README.md) |
| BBR ingress | [deploy/bbr-ingress/README.md](../../deploy/bbr-ingress/README.md), [PILOT.md](../../deploy/bbr-ingress/PILOT.md) |
| Оценки самоулучшения | [evals/self_improvement/README.md](../../evals/self_improvement/README.md) |
