# Пакетный пилот (`instruction_evals.batch`)

`batch` запускает выборку сценариев на одной версии правил (A) или на обеих (A и B) с одинаковым числом повторов от 3 до 5. Основа — запись попытки и replay из `instruction_evals.scenario`: каждая попытка получает свою новую сессию, копию репозитория, индекс и отдельный каталог `work_dir/<case_id>-<version>-r<repeat>`.

Пилот выбирается только явно: список `pilot` в конфиге. Полный набор автоматически не запускается. Попытки вне `pilot` остаются в отчёте как `skipped`.

Для сравнения A+B с уже собранным результатом A в `plan` и `run` передаётся `--baseline-report` — сохранённый отчёт пилота только с A. Совпадение случаев, `pilot`, числа повторов, `scenario_sha256`, хэша правил A и параметров `plan.parameters` baseline (`kind`, `model`, `effort`, `agent`, `timeout`, `repeats`, `secret_env_names`) с конфигом проверяется до запуска; при расхождении команда завершается ошибкой до платного B. Попытки A переносятся из отчёта как есть, включая `failed` и `skipped`, а заново запускается только B. Файлы baseline не изменяются, пути к записям A пересчитываются относительно нового отчёта. Расход и прогноз нового запуска считают только выполненные сейчас попытки B; расход A остаётся в его попытках и виден в отчёте `08`.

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
- `kind: verification` разрешён только на локальной заглушке `eval-stub/stub` и с пустым `secret_env`: живая модель или имена секретов отклоняются до любых запусков. `measurement` идёт на выбранной модели через переданный env-ключ и отклоняет `eval-stub/stub`. Обе проверки срабатывают при загрузке конфига и повторно перед запуском пилота; никаких платных вызовов без явного `measurement` и ключа.
- `pilot`: непустой список `case_id`, подмножество `scenarios`.

## CLI

```sh
# План без запуска: число попыток и параметры.
PYTHONPATH=scripts .venv/bin/python -m instruction_evals.batch plan --config batch.json

# Пилот: только случаи из pilot, отчёт в новый файл.
PYTHONPATH=scripts .venv/bin/python -m instruction_evals.batch run \
  --config batch.json --report-out batch-report.json

# A+B с повторным использованием сохранённого A: запускается только B.
PYTHONPATH=scripts .venv/bin/python -m instruction_evals.batch run \
  --config batch-ab.json --report-out batch-ab-report.json \
  --baseline-report batch-a-report.json

# Повтор конкретной попытки через существующий replay; исходная запись и отчёт не меняются.
PYTHONPATH=scripts .venv/bin/python -m instruction_evals.batch repeat \
  --report batch-report.json --case safe-confirm --version A --repeat 1 \
  --records-dir records --work-dir attempt-replay
```

Минимальный безопасный пример на `scripts/instruction_evals/examples/safe` (локальная заглушка, без сети и платных моделей) — как в разделе «Сценарий, запись попытки и replay» основного README, только с конфигом выше и `pilot` из одного случая.

Коды возврата: `0` — успех (для `run` нет упавших попыток, для `repeat` новая запись `success`), `1` — запись сохранена, но есть упавшие попытки / статус не `success`, `2` — ошибка конфига, отчёта или аргументов.

## Объединение двух A-only отчётов

Пилот A и остаточная выборка A — две половины одного плана. Я собираю из них единый исходный отчёт A офлайн-функцией `join_baseline_reports` и передаю его в `--baseline-report` для сравнения с B. Исходные отчёты и записи не меняются.

```py
from pathlib import Path

from instruction_evals import batch

batch.join_baseline_reports(
    Path("pilot-a-report.json"),
    Path("rest-a-report.json"),
    report_out=Path("baseline-a-report.json"),
)
```

Обе половины должны быть из одного плана: одинаковые случаи, входы и правила A, модель, effort, профиль и число повторов. `failed` считается выполненной попыткой. Если ячейка выполнена в обоих отчётах или пропущена в обоих, функция падает с `BatchError` и новый файл не создаёт. В объединённом отчёте `plan` полный: все случаи отмечены `pilot`, `pilot_attempts` равен `planned_attempts`, `record_path` пересчитаны относительно нового файла.

## Отчёт

`batch-report.json` содержит:

- `plan`: `planned_attempts`, `pilot_attempts`, параметры запуска и список случаев; с `--baseline-report` ещё `reused_attempts` и `parameters.baseline_report`;
- `attempts`: по каждой запланированной попытке `case_id`, `version`, `repeat`, `outcome` (`completed` — запись `success`, `failed` — запись с другим статусом или ошибка подготовки, `skipped` — не выбрана в пилоте), `status`, `status_reason`, `record_id`, `record_path`, `attempt_id`, `usage`, версии входов (`scenario_sha256`, `rules_sha256`, `profile_snapshot_digest`) и `rule_ids`; перенесённые из baseline попытки A помечены `reused_from_baseline: true` и имеют `record_path` относительно нового отчёта;
- `outcomes`: счётчики `completed`, `failed`, `skipped`;
- `usage`: `attempted`, `with_usage`, `without_usage`, `cost_complete`, `known_cost`, `tokens`, `unknown_usage_attempts`; с `--baseline-report` считает только новые попытки B;
- `forecast`: `full_attempts`, `pilot_attempts`, `basis_attempts`, `complete`, `mean_cost_per_attempt`, `full_cost`, `assumptions`; с `--baseline-report` `full_attempts` — только B.

Расход берётся из `session.usage` записи. Для `verification` это сумма наблюдаемых `step_finish`. Для `measurement` после завершения фаз стоимость читается из одноразовой локальной БД OpenCode (`session_v2`) как сумма дерева сессии: корень совпадает с фактическим id сессии, дочерние сессии учитываются по одному разу; итоговая цена имеет приоритет над наблюдаемой суммой `step_finish`, которая сохраняется в `session.usage.step_finish_cost`, а источник указан в `session.usage.cost_source`. Это локальная оценка OpenCode, а не биллинг провайдера: служебные запросы входят в неё, а скидки, повторы и округление провайдера могут отличаться. Если локальной БД нет или она несовместима, остаётся сумма `step_finish` с `cost_source: step_finish` и ограничением в `session.usage.cost_limitation`; токены сохраняются, известный расход не понижается, неизвестная цена не заменяется нулём. Если в записи usage отсутствует (сбой, таймаут, потеря событий), попытка попадает в `unknown_usage_attempts` и в `without_usage`: это неизвестный расход, а не ноль. В таком случае `cost_complete` и `forecast.complete` — `false`, а `full_cost` и `mean_cost_per_attempt` — `null`; ноль в прогнозе появляется только когда все попытки пилота явно вернули usage (например, заглушка с `cost: 0`).

`record_path` в попытке — путь к самодостаточной записи `03` для отчёта `08`; повтор берёт её через `scenario.replay_record`, создаёт новую запись с `replay_of` и не перезаписывает исходную.

Логика лежит в `scripts/instruction_evals/batch.py`; тесты — `tests/test_eval_batch.py` (fake-runtime, переиспользование baseline A и Docker-gated мини-пилот из 3 попыток на безопасном примере `03`).
