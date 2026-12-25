# Карта правил инструкций A → B

Инструмент для сравнения двух версий глобальных инструкций в песочнице OpenCode. Он отвечает на один вопрос: что случилось с каждым установленным требованием версии A в версии B. Я пишу карту руками из реальных файлов инструкций, а скрипт проверяет её и отдаёт данные для сценариев и отчёта о сравнении.

## Что лежит в данных

Каталог по умолчанию — `scripts/instruction_evals/data/rule_map/`.

- `rules_a.json` — снимок установленных правил версии A (пакет 2.4.0). Сюда входит всё, что реально попадает в контекст OpenCode: `AGENTS.md` с импортами `docs/ai/*`, кроме `CLAUDE.md` и необязательного `docs/ai/ml.md`, который подключается по задаче. У каждого правила есть:
  - `id` — стабильный идентификатор вида `HG-01`, `COMM-14`; на него ссылаются сценарии и отчёт;
  - `source` — версия, файл, раздел и якорь (подстрока исходного текста);
  - `group` — группа сравнения из `groups`;
  - `behavior` — наблюдаемое поведение агента;
  - `check` — один из двух: `scenario` с описанием проверяемого случая или `manual` с процедурой ручной проверки.
- `rules_a_baseline.json` — независимый список исходного набора A: `version`, `package_version` и `rule_ids`. Сверяется с `rules_a.json`, поэтому пропажа правила A из карты вместе с записью плана всё равно ловится.
- `plan_b.json` — план для новой версии: `base_version` (должна совпадать с версией A), `target_version`, `entries` со статусом каждого правила A и `new_requirements` для требований, которых в A не было.
- Подтверждённые результаты планом не являются. Они грузятся отдельным файлом `--outcomes`:

```json
{
  "version": "B",
  "entries": [
    {"rule_id": "HG-01", "status": "preserved"}
  ]
}
```

Пока файла нет, `confirmed` в отчёте равен `null`, а `confirmed_version` — `null`.

## Статусы и этапы

Базовый план — этап B; последующие согласованные изменения лежат в `later` с этапами C и D. Это сверено со спекой `.scratch/review-and-global-rules/spec.md`.

- `preserved` — правило осталось, нужен `destination`.
- `merged` — требование слито с другим, нужны `destination` и `reason`.
- `moved` — перенесено в другое место, нужны `destination` и `reason`.
- `changed` — поведение изменилось, нужны `destination`, `reason` и `expected_difference`.
- `removed` — требование убрано, нужны `reason` и `expected_difference`.

Новые требования в A не входят и проверяются отдельно: `id`, `stage`, `group`, `behavior`, `location`, `reason`, `expected_difference`, `check`.

## Команды

Запускай системным `python3` из корня репозитория. Скрипт на stdlib и работает на Python 3.9.

```bash
python3 scripts/instruction_evals/rule_map.py validate
python3 scripts/instruction_evals/rule_map.py summary
python3 scripts/instruction_evals/rule_map.py show ML-01
python3 scripts/instruction_evals/rule_map.py report --outcomes outcomes_b.json
python3 scripts/instruction_evals/rule_map.py gaps --covered-id HG-01
python3 scripts/instruction_evals/rule_map.py gaps --covered-file covered_ids.json
```

Пример вывода `validate`:

```json
{"ok": true, "rules": 210, "plan": 210, "new_requirements": 22}
```

`gaps` принимает JSON-список ID сценариев или объект с ключом `rule_ids` и печатает список правил A, которые сценарии не покрывают. Причина `scenario_not_linked` значит, что сценарное правило ещё не привязано; `manual_only` значит, что проверка возможна только вручную.

## Что проверяет валидация

- дубли ID среди правил, новых требований и в `rules_a_baseline.json`;
- неизвестную группу, пустые источник, поведение и проверку;
- пропажу ID из `rules_a.json` относительно `rules_a_baseline.json` (в том числе вместе с записью плана) и лишний ID, которого нет в исходном наборе A;
- несовпадение `version`/`package_version` baseline с картой A и `base_version` плана с версией A;
- дубль записи плана и правило A без записи плана (потерянное требование);
- неизвестный статус и этап;
- удаление без причины или ожидаемого отличия;
- изменение без назначения, причины или ожидаемого отличия;
- `merged`, `moved`, `preserved` без назначения; `merged` и `moved` без причины;
- потери в файле подтверждённых результатов: дубли ID, неизвестные правила, неизвестные статусы.

Любая ошибка — ненулевой код выхода и строки в stderr; успешная проверка печатает JSON в stdout.

## Интерфейс для 07 и 08

Сценарии (07) передают покрытые ID и получают пробелы; отчёт (08) берёт план и подтверждённые результаты бок о бок.

```python
from instruction_evals import rule_map

rule_map_data = rule_map.load_rule_map()  # данные по умолчанию
outcomes = rule_map.load_outcomes("outcomes_b.json")  # подтверждённый прогон B
errors = rule_map.validate_rule_map(rule_map_data, outcomes)  # список строк, пусто = ок
gaps = rule_map.coverage_gaps(rule_map_data, {"HG-01"})  # list[CoverageGap]
report = rule_map.build_report(rule_map_data, outcomes)  # план и confirmed рядом
summary = rule_map.build_summary(rule_map_data, outcomes)  # счётчики по группам и статусам
```

`report["rules"]` содержит `id`, `group`, `behavior`, `source`, `check`, `planned` и `confirmed`. `planned` — что запланировано в B (с `later` для C и D), `confirmed` — `{"version": "B", "status": "..."}` или `null`. `report["new_requirements"]` — новые требования отдельным списком. `CoverageGap` — dataclass с полями `rule_id`, `group`, `reason`, `check_type`, `detail`.

## Ограничения

- Карта снята с версии A пакета 2.4.0 и руками поддерживается при изменении инструкций; автоматической сверки якорей с файлами репозитория скрипт не делает. При осознанном добавлении требования A его ID вносят и в `rules_a.json`, и в `rules_a_baseline.json`.
- Якоря — подстроки исходных файлов на момент снятия карты: если текст правила переписан, якорь остаётся историческим указателем места в A.
- Покрытие считается только по списку ID, который передали сценарии; сам скрипт не проверяет, что сценарий действительно ловит нарушение.
- Сравнение поведения по этапам C и D хранится планом; подтверждённые результаты относятся к версии из файла `--outcomes`.
