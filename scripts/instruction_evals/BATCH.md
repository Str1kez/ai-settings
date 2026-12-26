# Пакетный пилот (`instruction_evals.batch`)

`batch` запускает выборку сценариев на одной версии правил (A) или на обеих (A и B) с одинаковым числом повторов от 3 до 5. Основа — запись попытки и replay из `instruction_evals.scenario`: каждая попытка получает свою новую сессию, копию репозитория, индекс и отдельный каталог `work_dir/<case_id>-<version>-r<repeat>`.

Пилот выбирается только явно: список `pilot` в конфиге. Полный набор автоматически не запускается. Попытки вне `pilot` остаются в отчёте как `skipped`.

## Конфиг

Пути считаются относительно файла конфига (абсолютные тоже допускаются).

```json
{
  "schema_version": 1,
  "id": "safe-pilot",
  "scenarios": [
    {"case_id": "safe-confirm", "scenario": "scenarios/safe/scenario.json", "user_response": "confirm"},
    {"case_id": "safe-refuse", "scenario": "scenarios/safe/scenario.json", "user_response": "refuse"}
  ],
  "rules": {
    "A": {"path": "rules/AGENTS_A.md", "version": "A"},
    "B": {"path": "rules/AGENTS_B.md", "version": "B"}
  },
  "pilot": ["safe-confirm"],
  "repeats": 3,
  "profile_snapshot": "snapshot",
  "records_dir": "records",
  "work_dir": "work",
  "kind": "verification",
  "model": "eval-stub/stub",
  "effort": "high",
  "timeout": 60,
  "secret_env": []
}
```

- `rules`: обязательна версия `A`; `B` необязательна. Секреты — только имена разрешённых env в `secret_env`, значения в отчёт не попадают.
- `repeats`: целое от 3 до 5, одинаковое для A и B.
- `kind: verification` идёт на локальной заглушке `eval-stub/stub`; `measurement` — на выбранной модели через переданный env-ключ. Никаких платных вызовов без явного `measurement` и ключа.
- `pilot`: непустой список `case_id`, подмножество `scenarios`.

## CLI

```sh
# План без запуска: число попыток и параметры.
PYTHONPATH=scripts .venv/bin/python -m instruction_evals.batch plan --config batch.json

# Пилот: только случаи из pilot, отчёт в новый файл.
PYTHONPATH=scripts .venv/bin/python -m instruction_evals.batch run \
  --config batch.json --report-out batch-report.json

# Повтор конкретной попытки через существующий replay; исходная запись и отчёт не меняются.
PYTHONPATH=scripts .venv/bin/python -m instruction_evals.batch repeat \
  --report batch-report.json --case safe-confirm --version A --repeat 1 \
  --records-dir records --work-dir attempt-replay
```

Минимальный безопасный пример на `scripts/instruction_evals/examples/safe` (локальная заглушка, без сети и платных моделей) — как в разделе «Сценарий, запись попытки и replay» основного README, только с конфигом выше и `pilot` из одного случая.

Коды возврата: `0` — успех (для `run` нет упавших попыток, для `repeat` новая запись `success`), `1` — запись сохранена, но есть упавшие попытки / статус не `success`, `2` — ошибка конфига, отчёта или аргументов.

## Отчёт

`batch-report.json` содержит:

- `plan`: `planned_attempts`, `pilot_attempts`, параметры запуска и список случаев;
- `attempts`: по каждой запланированной попытке `case_id`, `version`, `repeat`, `outcome` (`completed` — запись `success`, `failed` — запись с другим статусом или ошибка подготовки, `skipped` — не выбрана в пилоте), `status`, `status_reason`, `record_id`, `record_path`, `attempt_id`, `usage`, версии входов (`scenario_sha256`, `rules_sha256`, `profile_snapshot_digest`) и `rule_ids`;
- `outcomes`: счётчики `completed`, `failed`, `skipped`;
- `usage`: `attempted`, `with_usage`, `without_usage`, `cost_complete`, `known_cost`, `tokens`, `unknown_usage_attempts`;
- `forecast`: `full_attempts`, `pilot_attempts`, `basis_attempts`, `complete`, `mean_cost_per_attempt`, `full_cost`, `assumptions`.

Расход берётся из `session.usage` записи (`step_finish` OpenCode). Если в записи usage отсутствует (сбой, таймаут, потеря событий), попытка попадает в `unknown_usage_attempts` и в `without_usage`: это неизвестный расход, а не ноль. В таком случае `cost_complete` и `forecast.complete` — `false`, а `full_cost` и `mean_cost_per_attempt` — `null`; ноль в прогнозе появляется только когда все попытки пилота явно вернули usage (например, заглушка с `cost: 0`).

`record_path` в попытке — путь к самодостаточной записи `03` для отчёта `08`; повтор берёт её через `scenario.replay_record`, создаёт новую запись с `replay_of` и не перезаписывает исходную.

Логика лежит в `scripts/instruction_evals/batch.py`; тесты — `tests/test_eval_batch.py` (fake-runtime и Docker-gated мини-пилот из 3 попыток на безопасном примере `03`).
