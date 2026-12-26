# Слепая оценка пары ответов

`instruction_evals.blind` сравнивает два ответа на один сценарий (записи `instruction_evals.scenario`, `schema_version: 1`) и возвращает результат для отчёта 08. В оценку уходят только запрос сценария, два текста ответов и фиксированная рубрика; всё остальное (ID записей и попыток, версии правил, модели, оценки других проверок) остаётся на хосте.

## Что фиксировано

- Рубрика `RUBRIC_VERSION = "1"`: `completeness`, `reasoning`, `character`. Для каждого критерия судья возвращает `verdict` (`response_1`, `response_2`, `tie`, `insufficient_data`) и `rationale`.
- Судья — отдельная модель, выбранная явно через `--judge-model provider/model[#effort]`; она вызывается через OpenCode из закреплённого образа песочницы (`sandbox.IMAGE_REF`, `sandbox.OPENCODE_VERSION`). Версия OpenCode и ссылка на образ записываются в результат.
- Порядок ответов выбирается случайно: метки `Ответ 1` / `Ответ 2` без версий A/B. После оценки вердикты нормализуются к сторонам `a` / `b` исходной пары записей.
- Контрольная перестановка: судья вызывается второй раз с переставленными ответами; нормализованные вердикты должны совпасть. Расхождение — `disputed`, а не ничья.

## Изоляция судьи

Живой вызов идёт только в контейнере: временный пустой home с одним `opencode.json` (без `AGENTS.md` и правил eval), единственный mount этого home, рабочее дерево репозитория не монтируется. Секреты передаются только по разрешённым именам (`OPENCODE_PROVIDER_KEY`, `EVAL_PROVIDER_KEY`) через окружение контейнера, их значения не попадают в аргументы, запрос и результат. При отсутствии или несоответствии закреплённого образа/OpenCode вызов не выполняется.

## Исходы результата

`status`:

- `ok` — судья ответил по всем критериям, перестановка согласована;
- `tie` — есть ничья хотя бы по одному критерию;
- `insufficient_data` — не хватает данных: запись не `success` или ответ пустой, либо судья вернул `insufficient_data`;
- `disputed` — контрольная перестановка дала другой нормализованный вердикт;
- `error` — судья не ответил или вернул невалидный вывод; это не ничья.

`manual_review` перечисляет спорные случаи: `tie`, `insufficient_data`, `unusable_record`, `judge_error`, `control_swap_mismatch`. `errors` хранит стадию (`judge`, `control_swap`) и сообщение. `sides` связывает стороны `a` / `b` с `record_id`, `attempt_id` и sha256 ответа; `presentation` — фактический порядок показа судье; `control_swap` — результаты перестановки.

## CLI

```sh
PYTHONPATH=scripts .venv/bin/python -m instruction_evals.blind review \
  --record-a "$CONFIRM_A" --record-b "$CONFIRM_B" \
  --judge-model provider/model --effort high \
  --secret-env OPENCODE_PROVIDER_KEY --out "$TMP/blind.json"
```

Записи `--record-a` и `--record-b` — реальные записи `scenario` для одного сценария (например, попытки версий A и B). Команда печатает JSON результата (и пишет его в `--out`). Код возврата: `0` — оценка получена (включая `tie`, `insufficient_data`, `disputed`), `1` — `error` судьи, `2` — ошибка входа или аргументов. Живой прогон не выполняется в автотестах.

## Python API для 08

```python
from instruction_evals import blind

record_a = blind.load_record(Path("records/a.json"))
record_b = blind.load_record(Path("records/b.json"))
pair = blind.build_pair(record_a, record_b)
judge = blind.ContainerJudge(model="provider/judge-model", effort="high", secret_env={"OPENCODE_PROVIDER_KEY": key})
result = blind.review_pair(pair, judge)
```

`review_records(record_a, record_b, judge, rng=...)` — то же в один вызов. `Judge` — граница судьи: тесты используют `FakeJudge` и `FakeRuntime`, без сети, провайдеров, платных запросов и реальных профилей/ключей (`tests/test_eval_blind.py`).

## Ограничения

Проверено только на fake-судье и fake-рантайме; живая модель и Docker в автотестах не вызываются. Ошибка судьи не повторяется автоматически и не превращается в ничью; спорные случаи разбираются вручную. Результат относится только к проверенному закреплённому профилю OpenCode. Общие `README.md`, `CHANGELOG.md` и `TODO.md` этот слой не меняет.
