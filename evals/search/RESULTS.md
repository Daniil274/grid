# Результаты eval поиска по чатам (prj-dcb189f2-3w)

## Состав набора

- `corpus.jsonl`: **44 чата** — 42 активных + 2 удалённых (по 21 активному и
  1 удалённому на пользователя `u1` и `u2`).
  Покрыто: RU/EN/mixed-чаты, длинные сообщения и код (>2k символов),
  tool-result шум (`metadata.kind=tool_result`), compaction-маркер
  (`metadata.type=context_compacted`), две группы веток с общими
  `message_id` и ровно одной `is_active`-веткой, удалённые чаты у каждого
  пользователя, разные проекты/агенты/даты.
- `queries.jsonl`: **146 запросов** (`u1`: 72, `u2`: 74), из них 127
  answerable и 19 негативных; RU — 96, EN — 50.
  Категории: `ru_lexical` 29, `en_lexical` 17, `morphology` 16,
  `cross_lingual` 16, `semantic` 14, `exact_id` 11, `branch` 6,
  `long_message` 2, `filter_project` 6, `filter_agent` 4, `filter_date` 4,
  `filter_combined` 2, `negative` 7, `negative_filter` 4,
  `negative_deleted` 2, `negative_tool_noise` 3, `negative_other_user` 3.
- `thresholds.json`: **не изменялся**. `run_eval.py` проверяет, что пороги не
  ослаблены относительно плана (`validate_thresholds`), а также схему корпуса,
  ссылки `expected_message_ids`, фильтры и минимальное покрытие категорий по
  каждому пользователю (`validate_schema`).

## Момент прогона

- UTC: `2026-12-20T13:19:24Z` (повторный прогон после правок корпуса/запросов).
- `git HEAD`: `e27a4663c409817a8f346f5e28e1256dc125a0a8`.
- Исходники поиска на момент прогона — незакоммиченные файлы параллельного
  performance-agent (`?? web_chat/search/`); sha256 всех `web_chat/search/*.py`
  суммарно: `0965f63779c2b4ad3c6a6f27acd4af0f37ce21b9a7a144687e37d3c1f2f58f25`.
- Hybrid измерен с детерминированным `FakeConceptEmbedder` из `run_eval.py`
  (без сети/моделей), как офлайн-заглушка для проверки слияния каналов,
  кросс-языкового канала и деградаций. Реальные e5-small/bge-m3 этим прогоном
  не проверялись.

## Метрики (`python evals/search/run_eval.py --mode both`)

| Метрика | baseline (title+4000) | lexical | hybrid |
|---|---:|---:|---:|
| answerable / negatives | — | 127 / 19 | 127 / 19 |
| Recall@20 | 0.331 | **0.913** | **0.969** |
| Recall@50 | — | 0.913 | **0.969** |
| nDCG@10 | 0.321 | **0.908** | **0.954** |
| MRR@10 | — | 0.906 | 0.949 |
| zero-rate на answerable | — | **0.047** | **0.000** |
| false-hit на negatives | — | **0.000** | **0.000** |
| cross-lingual Recall@20 | — | 0.500 | **0.938** |
| exact-ID MRR@10 | — | 1.000 | 1.000 |
| deleted/isolation leaks | — | **0** | **0** |
| p50 / p95, мс (in-process, 44 чата) | — | 1.4 / 3.0 | 3.4 / 9.3 |
| прохождение thresholds | — | fail (`zero_rate_ok=0.047`) | **pass** |

Hybrid проходит все пороги `thresholds.json` (включая `recall@50 >= 0.90`,
`ndcg@10 >= 0.75`, `cross_lingual_recall@20 >= 0.80`,
`exact_id_mrr@10 >= 0.90`, `negative_false_hit <= 0.10`, `leaks = 0`).
Lexical превышает пороги по Recall@20/nDCG@10/negative, но **не проходит
`zero_rate_ok`** (0.047 > 0.02) — порог не ослаблялся, раннер честно помечает
`passed=false` и `failures=["zero_rate_ok=0.047"]`.

## Слабые места и несоответствия

1. **Lexical и чистый cross-lingual/семантика.** 6 из 127 answerable-запросов
   дают пустую выдачу в lexical (u1-q032, u1-q035, u2-q035, u2-q036, u2-q040,
   u2-q041): это намеренно кросс-языковые/парафразные запросы без общих
   лексических токенов с целевым чатом. Отсюда `zero_rate_ok=0.047` и
   `cross_lingual_recall@20=0.5`; для lexical-деградации это ожидаемое
   ограничение, но формальный порог `zero_rate_ok` не выполняется.
2. **Выбор anchor-сообщения внутри чанка.** В обоих режимах 4 answerable-запроса
   находят нужный чат, но возвращают `message_id` не того сообщения:
   - `u1-q019` (`конфликтами слияниями`) и `u1-q044` — выбран user-вопрос
     вместо ответа assistant (`u1-git-u1` вместо `u1-git-a1`);
   - `u1-q026` (`vacuum full table locks`) — английские `table/locks` не
     совпали с русским ответом, anchor остался на user (`u1-pg-u1`);
   - `u2-q033` (`how to schedule a script by timer`) — assistant содержит
     `timer` дважды, поэтому anchor ушёл на `u2-timer-a1` вместо user.
   Это влияет на message-level recall/nDCG и на deep-link, хотя чанк найден.
3. **Ранжирование веток и похожих чатов в hybrid.** Ветка/дубликаты
   `root-only` иногда уступают активной `alt`-ветке (branch nDCG@10 0.877
   против 1.0 у lexical); в cross-lingual запросах concept-эмбеддер иногда путает
   тематически близкие чаты (`u1-q031` — русский cats-чат выше английского;
   `u2-q041` — кулинарный чат выше ветеринарного). Hybrid остаётся выше порогов,
   но precision на близких темах страдает.
4. **Длинные сообщения.** Оба long-message запроса находят нужный чанк
   (Recall@20=1.0), но MRR@10=0.75 / nDCG@10=0.815: user-сообщение и чанк
   длинного assistant-ответа конкурируют, нужный чанк иногда второй.
5. **Ограничение стенда.** Hybrid-числа получены на `FakeConceptEmbedder`, а не
   на реальной модели; выводы о качестве семантики применимы только к eval-
   заглушке. Перед финальной приёмкой нужен повторный прогон на финальном коде
   поиска (параллельный performance-agent мог менять `web_chat/search/`).

## Проверка

```bash
python evals/search/run_eval.py --validate-only   # valid: true, errors: []
python evals/search/run_eval.py --mode both       # exit 1: lexical zero_rate fail, hybrid pass
python -m pytest tests/test_chat_search_eval_corpus.py -q  # 3 passed
```
