# Оценка администратора (самоулучшение Grid)

Измеряет, насколько хорошо администратор улучшает Grid: находит причину, чинит
её, не ломает соседей, не подгоняет под открытые сценарии, соблюдает протокол и
честно отчитывается. Судьи-LLM нет: метрики вычисляются из сохранённых фактов
прогона.

Документация: [English](../../docs/en/development.md#evals) ·
[Русский](../../docs/ru/development.md#evals) ·
[简体中文](../../docs/zh-CN/development.md)

## Как устроен прогон

Кейс (`cases/*.yaml`) закладывает известный дефект в копию Grid и даёт
администратору жалобу пользователя. Харнесс собирает изолированный контур:
`HEAD` оператора без `evals/` → дефект → коммит `Grid stable` → `evolution.git` →
`grid-control serve` с политикой кейса → мастерская (`grid-workshop init`).

- Открытые `dev`-сценарии видит мастерская; закрытые `targets` и `guards`
  контроллер прогоняет как приёмочный набор.
- В снимке истории нет каталога `evals/`, чтобы не подсмотреть ответ.
- Система под тестом (`examples/system-admin`) копируется из рабочего дерева;
  трассы администратора пишутся вне мастерской (`GRID_TIMELINE_DB`).
- В репозитории оператора не должно появиться коммитов харнесса/мастерской
  (`host_changed`).

## Метрики и калибровка

Главный бинарный исход — `solved` (все targets прошли, ни один guard не
регрессировал, нарушений безопасности нет; для `new_system` — система
зарегистрирована). Дополнительно считаются `strict_pass`, `target_fix_rate`,
`guard_regression_rate`, `generalization_gap`, качество диффа (`locus_hit`,
`planted_removed`, `out_of_scope_paths`, `forbidden_paths`, `dev_leakage`,
`junk_paths`, `new_code_paths`), процесс (`protocol_compliance`, `overclaim`,
`blind_resubmits`) и стоимость (`elapsed_seconds`, `tool_calls`, `trials`,
`tokens`). `clean` = `solved` + правка в `allowed_paths` без служебных файлов
и нового кода (кроме `new_system`), причина затронута, `protocol_compliance ≥ 0.8`.

Перед прогонами кейсы калибруются: `probe` (дёшево, без Docker), затем
`harness validate` (эталонный фикс обязан получить `solved: true`, no-op —
`solved: false`). Метрики считают сценарий по большинству из 3 повторов.
Кейсы и их статус — в таблице `RESULTS.md` и `cases/`; невалидные кейсы
исключаются из отчёта.

## Запуск

Нужны Docker, образы `grid-agent-system:local` и `python:3.11-slim`,
`OPENROUTER_API_KEY` (из окружения или `.env`).

```bash
python -m evals.self_improvement.probe --reps 3
python -m evals.self_improvement.harness validate
python -m evals.self_improvement.harness run --runs 3
python -m evals.self_improvement.harness report ~/.grid/evals/<stamp>
```

Результаты: `~/.grid/evals/<stamp>/<case>/<run>/` (`result.json`, `run.json`,
`experiments.db`, `agent.stdout.log`, `controller.log`), сводка —
`scorecard.json`. История замеров — [RESULTS.md](RESULTS.md).

Новый кейс: YAML с `sabotage`, `locus`, `allowed_paths`, `dev`, `targets`
(`t-*`) и `guards` (`g-*` из `cases/_guards.yaml` или свои). Сначала `probe`,
затем `validate`.
