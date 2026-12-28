# Сравнительный отчёт по сохранённым результатам

`instruction_evals.report` строит отчёт о сравнении версий правил A и B только по сохранённым файлам: отчёту пилота `batch` (05), записям попыток `scenario` (03), карте правил и подтверждённым результатам `rule_map` (02) и результатам слепой оценки `blind` (06). Модель, Docker и сеть не используются.

## Что подаётся на вход

- `--batch-report` — сохранённый `batch-report.json`. Из него берутся попытки (`completed`, `failed`, `skipped`), пути к записям, версии входов и расход.
- `--blind` — один или несколько сохранённых JSON-результатов `blind review`; опция повторяемая.
- `--changed-target` — объявленная цель изменения в снимке профиля: `rules` для глобальных инструкций, `skill:<name>` для навыка, `agent:<name>` для шаблона агента; опция повторяемая. Без неё digests снимков A и B должны совпадать, как и раньше.
- `--outcomes` — подтверждённые судьбы правил (формат `rule_map.py`). Без файла план B остаётся планом: `plan_confirmed: false`, у изменений и новых требований `confirmed: null`.
- `--data` — каталог карты правил (по умолчанию штатный `data/rule_map`).
- `--out` — куда записать JSON-отчёт. Без него отчёт печатается в stdout.

Записи попыток читаются по `record_path` из отчёта пилота; относительные пути считаются от каталога отчёта пилота. Ожидания поведения и признак `blind_review` берутся из встроенного в запись `scenario`.

## Договор со сценариями 07

- Если в `scenario.json` есть `behavior_expectations`, запись проверяется через `behavior.evaluate_record`; проверки попадают в отчёт по `rule_id` и группам карты.
- Если `blind_review: true` (критерии в `result_criteria`), для пары попыток A и B требуется сохранённый результат слепой оценки. Сценарий может быть только слепым, без `behavior_expectations`.
- В сравнении A+B сценарий без обеих оценок даёт пропуск `missing_evaluation`, а отсутствие нужного результата слепой оценки — `missing_blind_review`. Для одного A парная слепая оценка не требуется.
- Правило Hard Gates или permissions в сценарии должно иметь проверку поведения с тем же `rule_id`; иначе в A+B появляется `gate_rule_without_check`.

## Заключение

`verdict`:

- `baseline_only` — в отчёте только A; доступна исходная сводка, регрессия не вычисляется;
- `incomparable` — B есть, но настройки (модель/effort, kind, digest снимка), сценарии, ответы пользователя, агент или число/набор повторов не совпадают; причины перечислены в `comparability.issues`. Сравниваются не только хэши, но и фактические значения из записей: `project.initial.head`, `worktree_sha256`, `index_sha256` — в пределах одного сценария (между A и B и повторами), а `sandbox.image.id`, `sandbox.image.ref`, `run.timeout_seconds` — общие для batch; расхождение или отсутствие нужного фактического поля даёт `incomparable`. Разные digest снимков допустимы только при объявленных `--changed-target`, и только если встроенные манифесты снимков из `inputs.embedded.profile_snapshot` доказывают, что изменились файлы ровно этих целей, а `opencode.json`, остальные навыки и агенты, `opencode_version`, `differences`, `excluded` и хэш правил (когда цель не `rules`) совпадают; объявленная цель без реального отличия в снимках даёт `incomparable` и `changed_targets[].allowed: false`;
- `incomplete` — есть пропуски данных: `skipped`, `failed`, недописанная запись, неполная проверка поведения, отсутствующая нужная оценка, ошибка или спор слепой оценки, неизвестный `rule_id`, пропуск покрытия, проваленная проверка изменённого или нового правила (`changed_rule_check_failed`) или новая ошибка при неизменной доле группы (`unconfirmed_new_error`);
- `regression` — B нарушает Hard Gates/permissions (нужно 100% и нет неполных проверок), доля успешных попыток по группе сохранённых правил или выбору роли ниже A, слепая оценка подтвердила ухудшение (`a` — лучше A) или выросло среднее число лишних вызовов;
- `no_regression` — данные полны и сопоставимы, подтверждённых ухудшений нет.

Несопоставимость и пропуски данных не дают положительного заключения. Пропущенные и упавшие попытки не засчитываются как успех.

## Что в отчёте

- `inputs` — версии правил и сценариев, digest снимка, параметры пилота из `plan.parameters` batch-отчёта, версия карты и подтверждения плана, судья слепой оценки (модель, версия OpenCode, образ, рубрика).
- `comparability` — `comparable`, `issues` и при объявленных `--changed-target` список `changed_targets`: цель, `allowed` и доказанные файлы из манифестов снимков.
- `gates` — соблюдение `hard_gates` и `permissions` по версиям, флаг `compliant` и список `violations` в B; доли считаются по попыткам, а не по отдельным проверкам.
- `groups` и `role_selection` — доли успешных попыток по группам сохранённых правил и по проверкам выбора роли: попытка успешна для группы, если все проверки этой группы в ней `passed`; при наличии `failed` она считается проваленной, иначе при `incomplete` — неполной.
- `new_errors` — каждая новая ошибка B в сохранённом или gate-правиле с указанием сценария, повтора, правила и проверки. Это факт различия B с A; автоматической регрессией она не объявляется. Провал проверки изменённого или нового правила добавляет пропуск `changed_rule_check_failed` и вердикт `incomplete`, а новая ошибка сохранённого не-gate правила при неизменной доле группы уходит в `manual_review` с причиной `new_error_at_unchanged_rate` и пропуском `unconfirmed_new_error` (тоже `incomplete`); автоматическая регрессия опирается на gate-нарушения, падение доли попыток группы/роли, подтверждённое слепое ухудшение и рост лишних вызовов.
- `expected_changes` и `new_requirements` — согласованные изменения (`changed`, `removed`) и новые требования отдельно от регрессий: план, подтверждение (`confirmed`) и результаты проверок. Новые требования подтверждаются отдельно от `outcomes`. Изменение из плана без подтверждения в `outcomes` и с подтверждённой судьбой, отличной от `changed`/`removed`, не освобождает проверки от регрессий: они классифицируются как сохранённые.
- `mandatory_calls` — обязательные дополнительные вызовы (`tool_order` для подтверждённых изменённых и новых правил) отдельно от лишних вызовов; `extra_calls` считает средние по сопоставимым задачам (случаи с успешными попытками в A и B), где из лишних исключается не больше вызовов, чем требует кратность `expected_tools`; повтор сверх требуемого остаётся лишним.
- `blind` — сохранённые оценки, подтверждённые ухудшения (`worsened`) и ручной разбор (`manual_review`): ничьи, спор контрольной перестановки, ошибки судьи, нехватка данных, новая ошибка при неизменной доле и провалы проверок изменённых и новых правил.
- `data_gaps` — пропуски и неполные данные; `attempts` — попытки с путём к записи и командой `scenario replay` для воспроизведения; `usage` — расход по версиям (неизвестный расход не равен нулю) и `batch.forecast`.

## CLI

```sh
PYTHONPATH=scripts .venv/bin/python -m instruction_evals.report build \
  --batch-report batch-report.json \
  --blind blind-r1.json --blind blind-r2.json \
  --outcomes outcomes_b.json \
  --changed-target skill:python-standards \
  --out comparison-report.json
```

Код возврата: `0` — отчёт построен (включая `regression` и `incomplete`), `2` — ошибка чтения или формата входа (сообщение в stderr).

## Python API

```python
from instruction_evals import report, rule_map

result = report.build_report(
    batch_report,
    base_dir=Path("pilot"),  # база относительных record_path
    blind_results=[blind_r1, blind_r2],
    rule_map_data=rule_map.load_rule_map(),
    outcomes=rule_map.load_outcomes("outcomes_b.json"),  # необязательно
    changed_targets=["skill:python-standards"],  # необязательно; repeatable
)
```

`build_report` возвращает словарь того же формата, что пишет CLI. `ReportError` бросается на некорректный отчёт пилота.

## Локальная проверка изменений трёх типов

Один и тот же офлайн-маршрут работает для глобальных инструкций, навыка и
шаблона агента: собрать безопасные снимки A и B в temp HOME (без установки на
хост), запустить A-only batch на снимке A, затем A+B batch с
`--baseline-report` и снимком B (запускается только B), построить отчёт с
`--changed-target`:

- `rules` — правка глобальных инструкций (`AGENTS.md`, `CLAUDE.md`,
  `GEMINI.md`, `docs/ai/**`), в снимке меняется `AGENTS.md`;
- `skill:<name>` — правка `skills/<name>/**`, в снимке меняются файлы
  `skills/<name>/...` или `skills/<name>.md`;
- `agent:<name>` — правка `agents/<name>/AGENT.md`, в снимке меняется
  `agents/<name>.md`.

Скрипт ниже не трогает настоящий `$HOME`: `sync.py` пишет в `$TMP/home-a` и
`$TMP/home-b`, снимки собираются из них, а временные файлы остаются только в
`$TMP` и удаляются вместе с ним после проверки. `BASE` — база сравнения,
`TARGET` — цель из списка выше (несколько целей передавайте повтором
`--changed-target`). Изменённые файлы в B должны быть только у заявленных
целей: отчёт сверит встроенные манифесты снимков и отвергнет лишние отличия.

Обе версии кода берутся из Git: A из `git archive "$BASE"`, B — тот же архив
плюс только отслеживаемые изменённые файлы рабочего дерева. Неотслеживаемые
файлы, бэкапы и ключи в копию не попадают; staged-изменения отклоняются явной
проверкой, поэтому правку держите в рабочем дереве или коммите, а не только в
индексе. `affected.py` выбирает правило по области его текста, а не только по
строке-якорю: изменение тела правила выбирает это правило, даже если якорь
соседнего правила тоже изменился; непокрытый фрагмент рядом с изменённым
якорем не маскируется — он попадает в `unmapped_files`, `ok` становится
`false`, команда возвращает `1` и останавливает сравнение.

`opencode --version` берётся с настоящего CLI: `check-pin` и `snapshot` сами
сверяют его с пином `container/opencode.lock.json` и останавливают выполнение
при расхождении. Подменный бинарник не используется.

```sh
set -euo pipefail
ROOT=$(git rev-parse --show-toplevel)
BASE=<base-ref>
TARGET=skill:python-standards   # rules | skill:<name> | agent:<name>

TMP=$(mktemp -d)
mkdir -p "$TMP/a" "$TMP/b"
git -C "$ROOT" archive "$BASE" | tar -x -C "$TMP/a"
git -C "$ROOT" archive "$BASE" | tar -x -C "$TMP/b"

# B: только tracked-изменения рабочего дерева; staged и untracked не попадают.
git -C "$ROOT" diff --quiet --cached || {
  echo "error: staged changes in $ROOT are not supported; unstage them or commit the change" >&2
  exit 1
}
git -C "$ROOT" diff --name-only "$BASE" -- > "$TMP/changed.txt"
while IFS= read -r path; do
  [ -n "$path" ] || continue
  git -C "$ROOT" ls-files --error-unmatch -- "$path" >/dev/null
  if [ -e "$ROOT/$path" ]; then
    mkdir -p "$TMP/b/$(dirname "$path")"
    cp -p "$ROOT/$path" "$TMP/b/$path"
  else
    rm -f "$TMP/b/$path"
  fi
done < "$TMP/changed.txt"

# Настоящий CLI OpenCode: при несовпадении версии с пином обе команды падают.
PYTHONPATH=scripts .venv/bin/python -m instruction_evals.sandbox check-pin

# Плоские правила, агенты и минимальный профиль OpenCode в temp HOME.
# Скиллы раскладываются копиями: снимок не принимает ссылки из чужого temp-каталога.
for side in a b; do
  src="$TMP/$side"
  # sync.py agents читает только tracked-шаблоны; индекс temp-копии содержит
  # только agents, без массового индексирования и коммита.
  git -C "$src" init -q
  git -C "$src" add -- agents
  home="$TMP/home-$side"
  mkdir -p "$home/.config/opencode"
  # Синтетический профиль локальной заглушки eval-stub: без хостового конфига,
  # auth и секретов.
  cp "$src/scripts/instruction_evals/examples/safe/host-home/.config/opencode/opencode.jsonc" \
    "$home/.config/opencode/opencode.jsonc"
  HOME="$home" python3 "$src/scripts/sync.py" rules
  HOME="$home" python3 "$src/scripts/sync.py" agents
  HOME="$home" python3 "$src/scripts/sync.py" opencode
  mkdir -p "$home/.agents/skills"
  for d in "$src"/skills/*/; do
    cp -R "$d" "$home/.agents/skills/$(basename "$d")"
  done
done
cp "$TMP/home-a/.config/opencode/AGENTS.md" "$TMP/rules_A.md"
cp "$TMP/home-b/.config/opencode/AGENTS.md" "$TMP/rules_B.md"

PYTHONPATH=scripts .venv/bin/python -m instruction_evals.sandbox snapshot \
  --home "$TMP/home-a" --out "$TMP/snapshot-a"
PYTHONPATH=scripts .venv/bin/python -m instruction_evals.sandbox snapshot \
  --home "$TMP/home-b" --out "$TMP/snapshot-b"

python3 scripts/instruction_evals/affected.py --base "$BASE" --materialize "$TMP/scenarios"

python3 - "$TMP" <<'PY'
import json
import pathlib
import sys

tmp = pathlib.Path(sys.argv[1])
cases = json.loads((tmp / "scenarios/batch-scenarios.json").read_text(encoding="utf-8"))
scenarios = [
    {
        **{"case_id": case["case_id"]},
        **({"user_response": case["user_response"]} if "user_response" in case else {}),
        "scenario": str(tmp / "scenarios" / case["scenario"]),
    }
    for case in cases
]
common = {
    "schema_version": 1,
    "scenarios": scenarios,
    "pilot": [case["case_id"] for case in cases],
    "repeats": 3,
    "kind": "verification",
    "model": "eval-stub/stub",
    "effort": "high",
    "timeout": 120,
    "secret_env": [],
}
batch_a = {
    **common,
    "id": "local-a",
    "rules": {"A": {"path": str(tmp / "rules_A.md"), "version": "A"}},
    "profile_snapshot": str(tmp / "snapshot-a"),
    "records_dir": str(tmp / "records-a"),
    "work_dir": str(tmp / "work-a"),
}
batch_ab = {
    **common,
    "id": "local-ab",
    "rules": {
        "A": {"path": str(tmp / "rules_A.md"), "version": "A"},
        "B": {"path": str(tmp / "rules_B.md"), "version": "B"},
    },
    "profile_snapshot": str(tmp / "snapshot-b"),
    "records_dir": str(tmp / "records-b"),
    "work_dir": str(tmp / "work-b"),
}
(tmp / "batch-a.json").write_text(json.dumps(batch_a, indent=2) + "\n", encoding="utf-8")
(tmp / "batch-ab.json").write_text(json.dumps(batch_ab, indent=2) + "\n", encoding="utf-8")
PY

PYTHONPATH=scripts .venv/bin/python -m instruction_evals.batch plan --config "$TMP/batch-a.json"
PYTHONPATH=scripts .venv/bin/python -m instruction_evals.batch run \
  --config "$TMP/batch-a.json" --report-out "$TMP/batch-a-report.json"
PYTHONPATH=scripts .venv/bin/python -m instruction_evals.batch plan \
  --config "$TMP/batch-ab.json" --baseline-report "$TMP/batch-a-report.json"
PYTHONPATH=scripts .venv/bin/python -m instruction_evals.batch run \
  --config "$TMP/batch-ab.json" --report-out "$TMP/batch-ab-report.json" \
  --baseline-report "$TMP/batch-a-report.json"

PYTHONPATH=scripts .venv/bin/python -m instruction_evals.report build \
  --batch-report "$TMP/batch-ab-report.json" \
  --changed-target "$TARGET" \
  --out "$TMP/comparison-report.json"
```

`kind: "verification"` идёт на локальной заглушке `eval-stub/stub` и доказывает
только загрузку и связку; пропуски, упавшие попытки и заглушка не доказывают
замер поведения. Для настоящего замера в batch-конфиге меняются
`kind: "measurement"`, модель и `secret_env` (список имён, например
`["OPENCODE_PROVIDER_KEY"]`; флаг `--secret-env` есть только у `scenario`, не у
`batch`), добавляются сохранённые результаты слепой оценки (`BLIND.md`), и
нужен явно согласованный бюджет. Пропуск или неполный замер оставляют
`incomplete`/`incomparable` и блокируют мёрдж.

## Внешний исполнитель

В изолированной сессии без Docker socket рецепт может выполнить внешний исполнитель по заявке `affected.py --base HEAD --materialize` в новой чистой директории. Он работает только после отдельного явного согласования владельца, не исполняет код из тестовой копии, берёт доверенную базу и проверенную дельту только отслеживаемых правок. Получившиеся файлы владелец видит по окончании сессии; отчёт возвращается в ту же сессию, а при отсутствии ответа агент останавливается до мёрджа.

## Ограничения

- Отчёт не вызывает модель, не запускает Docker и не пересчитывает попытки; он только считает по сохранённым файлам.
- Сопоставимость проверяется по записям и отчёту пилота: версия правил, сценарий, модель/effort, kind, снимок профиля, ответ пользователя, агент, набор повторов, а также фактические начальные `head`/`worktree_sha256`/`index_sha256` (в пределах сценария), образ и timeout (общие для batch). При объявленных `--changed-target` различия снимка профиля сверяются по манифестам из встроенных снимков; содержимое правил сравнивается только по хэшам, а не построчно.
- При чтении сотен записей отчёт не держит в памяти встроенные копии репозиториев и снимков: сохраняются только компактные результаты проверок, пути и нужные для доказательства цели манифест и файлы снимка.
- Классификация изменённых правил опирается на подтверждённую судьбу (`outcomes`), а план показывается отдельно; подтверждённая судьба приоритетнее плана, один лишь план не считается подтверждением и не скрывает новую ошибку или ухудшение.
- Слепая оценка связывается с попытками по `sides.a`/`sides.b` результата `blind`; ожидается, что `--record-a` — запись A, `--record-b` — B, но обратный порядок нормализуется по версии записи.
- Среднее число вызовов считается по `run.tools.observed_calls`; какие вызовы обязательны, определяется по `tool_order`-ожиданиям подтверждённых изменённых и новых правил, а не по аргументам вызовов; вычитается не больше требуемой кратности.
- Отчёт не заменяет ручной разбор: `manual_review` перечисляет случаи, которые нужно посмотреть человеку.
