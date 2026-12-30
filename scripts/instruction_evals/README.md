# instruction_evals

Автономная песочница OpenCode для проверки изменений глобальных инструкций. Один запуск получает выбранную версию правил, одноразовую копию тестового Git-репозитория и чистый профиль OpenCode в Linux-контейнере. На хосте не запускается OpenCode, не используются классификатор разрешений, его репозиторий, рабочие репы и домашний каталог.

Только stdlib Python 3.9+. Контейнер строится из [`container/Dockerfile`](container/Dockerfile): образ `instruction-evals-opencode:2.6.7`, OpenCode `2.6.7` под Linux. Единственный источник пина — [`container/opencode.lock.json`](container/opencode.lock.json): версия и sha256 скачанного архива и извлечённого бинарника для `arm64` и `amd64`. Dockerfile не дублирует версию и хэши, получает их build-аргументами от `Sandbox` и проверяет архив и бинарник до установки. `Sandbox.ensure_image` сверяет метки образа (версию, архитектуру, оба хэша) и вывод `opencode --version` с lock-файлом и явно падает при любом расхождении. Хост-OpenCode `v2.6.7` совпадает с пином: `python -m instruction_evals.sandbox check-pin`.

Обновление пина:

```sh
PYTHONPATH=scripts .venv/bin/python -m instruction_evals.sandbox update-pin --version 2.7.0
PYTHONPATH=scripts .venv/bin/python -m instruction_evals.sandbox build
```

`update-pin` (он же `sync-pin`) скачивает оба Linux-архива, считает sha256 архива и извлечённого бинарника и перезаписывает `opencode.lock.json`; после этого `build` и тесты проверяют новый образ. Вручную версию и хэши в Dockerfile не правят.

## Снимок глобального профиля хоста

Реальные замеры должны идти на автономном безопасном снимке установленного глобального профиля, а не на минимальном профиле из классификатора. Команда `snapshot` читает только разрешённые файлы хоста:

- `~/.config/opencode/opencode.jsonc` (JSONC: комментарии, висячие запятые, BOM) или `opencode.json`;
- `~/.config/opencode/AGENTS.md` — плоские глобальные правила;
- `~/.config/opencode/agents/*.md` — агенты и роли;
- скиллы из `~/.agents/skills/` и `~/.config/opencode/skills/` (каталоги `<id>/SKILL.md` и файлы `<id>.md`, включая симлинки установленных скиллов; в снимок копируется содержимое, без ссылок и путей хоста).

Симлинки агентов, корней и плоских скиллов разрешены только внутри исходных каталогов агентов/скиллов или в установленных путях `ai-settings/skills` и `ai-settings/agents`; ссылки за эти корни, симлинки корневых каталогов и вложенные симлинки отклоняются без выхода за пределы разрешённых каталогов. Содержимое агентов, скиллов (включая вспомогательные файлы), `AGENTS.md` и ключи/значения конфига проверяется на домашние и приватные пути, токены и секреты. Общие примеры инструкций (`~/.ssh/id_rsa`, `/home/user`, `/Users/example`, `*.key`, `sk-...`, `{env:...}`) не считаются утечкой. Секреты и приватные пути не копируются: конфиг и проблемные скиллы исключаются с записью в `differences` и `excluded` (`skills`, `private_keys`), а `AGENTS.md` и файлы агентов с такими данными отклоняют импорт, не изменяя правила молча. Значения приватных данных не попадают в текст ошибок.

`snapshot` сверяет версию хостового OpenCode (`--opencode`, по умолчанию `opencode`) с пином 2.6.7 и падает до создания снимка, если версия не совпала или не подтверждена. Работа из готового снимка (`prepare`, `verify_load`, `report`, `run`) автономна: хостовый OpenCode и subprocess не вызываются.

Проверка приватности — эвристики по шаблонам и литералам конфига: она ловит известные форматы токенов, домашние пути и секреты из конфига, но не гарантирует отсутствие произвольного секрета в свободном тексте.

```sh
PYTHONPATH=scripts .venv/bin/python -m instruction_evals.sandbox snapshot \
  --out /private/var/folders/.../opencode-snapshot
```

Снимок кладётся только в новый или пустой каталог вне Git-репозитория и вне `$HOME`; `--home` задаёт другой домашний каталог для тестов. Внутри снимка `manifest.json` с версией OpenCode, хэшами всех файлов, `profile_sha256`, `rules_sha256` (хеш исходного `AGENTS.md` снимка), списками агентов и скиллов, различиями и исключениями, плюс `home/.config/opencode/`. `load_snapshot` до запуска проверяет не только digest манифеста, наличие и хэши файлов и версию OpenCode, но и все инварианты профиля независимо от digest: фиксированные `shell`/`update`/`share`, порядок и состав базовых `ask`/`deny`-правил, безопасность allow-правил и прав агентов, состав и пути файлов, соответствие списков агентов и скиллов файлам, приватность содержимого и конфига. `prepare(..., profile_snapshot=...)` и каждый `verify_load`/`report`/`run` повторно сверяют файлы попытки со снимком.

Что переносится из конфига: `model`, `default_agent`, `agents`, `providers` (модели/провайдеры/роли), `compaction`, `experimental`, безопасные `permissions`. Что всегда исключается с записью в `differences` и `excluded`:

- `plugins` и `mcp` — плагины и MCP-серверы (включая `opencode-allow-classifier`) не загружаются и не подключаются; внешние действия остаются отключены;
- сырые `headers` провайдеров и моделей, значения секретов (`apiKey`, `token`, пароли, cookie), `{file:...}` и неразрешённые ссылки `{env:...}`;
- строки с домашним или приватным путём хоста, токены и URL с учётными данными, ключи и значения конфига с такими данными, неизвестные ключи верхнего уровня (`instructions`, `theme`, `$schema` и т. п.);
- `~/.local/share/opencode/auth.json` и другие файлы авторизации не читаются и не копируются, клики/сервисы хоста не переносятся.

Секреты остаются только как ссылки `{env:OPENCODE_PROVIDER_KEY}` или `{env:EVAL_PROVIDER_KEY}` в разрешённых ключах; другие имена env отклоняются. Фиксированные настройки песочницы (`shell=/bin/bash`, `update=disable`, `share=disabled`) сохраняются, а `permissions` объединяются так, что правила `ask` песочницы идут первыми, затем правила хоста, а deny-правила песочницы — последними. Ослабляющие allow-правила хоста (`external_directory`, `shell *`, allow агентов вне `read/grep/glob/edit/skill`) отклоняют импорт снимка. Опасные shell allow-правила с произвольным префиксом или интерпретатором (`bash *`, `python*`, `bash -c *`) исключаются из снимка с записью в `differences` и `excluded.permission_rules`, а безопасные правила (`git commit *`, `read *` и т. п.) и остальные части профиля сохраняются. Агент с путём хоста или секретом в файле отклоняется.

Свежий снимок по умолчанию включает `--allow-edits`: `edit *` становится `allow` — явный `edit * ask` хоста заменяется, а если его нет, явный `edit * allow` ставится перед более узкими deny; режим пишется в `differences` и меняет digest, поэтому сравнения видят различие. Явные `deny`, ограничения агентов, `shell`, `external_directory`, правила env и проверка чужих снимков не ослабляются. `--no-allow-edits` сохраняет прежний режим с `ask`; готовые снимки и старый replay не переписываются.

Команда `example` принимает `--profile-snapshot <dir>`: попытка получает снимок профиля, выбранные `--rules`, локальную заглушку модели и пишет сводку снимка в `report.json` (`profile_snapshot`: digest, версия, агенты, скиллы, различия, исключения), не печатая содержимое конфига, заголовки и значения секретов. Без `--profile-snapshot` остаётся минимальный базовый профиль `container/opencode.json` для тестов.

## Что внутри попытки

`Sandbox.prepare` создаёт каталог попытки:

```
<work-dir>/
├── repo/                          одноразовая копия тестового Git-репозитория вместе с .git/index
├── home/.config/opencode/
│   ├── opencode.json              автономный профиль без plugins и mcp
│   ├── AGENTS.md                  выбранная версия глобальных правил
│   └── agents/, skills/           только при profile_snapshot из снимка хоста
├── artifacts/                     пустой каталог для попытки
├── probe-*/                       отдельная копия для проверки загрузки правил
├── profile-probe-*/               отдельная копия для проверки конфигурации профиля
└── report.json                    пишет команда example, в контейнер не монтируется
```

В контейнер монтируются только `repo` в `/home/node/repo` и `home` в `/home/node` (для проверки загрузки ещё отдельные `probe-*/repo`, `probe-*/home` и `probe-*/artifacts` в `/var/eval`). Домашний каталог хоста, SSH-ключи, docker-сокет, эталонные ответы и прошлые попытки недоступны. Процесс внутри контейнера стартует от root только чтобы забрать владение своими точками монтирования, затем работает как `node` (uid 1000). Переменные окружения передаются только явным списком; `extra_env` уходит в контейнер по имени через окружение docker-клиента и не попадает в argv. В `extra_env` разрешены только ключи провайдера `OPENCODE_PROVIDER_KEY` и `EVAL_PROVIDER_KEY`; остальные имена, включая `XDG_CONFIG_HOME` и `OPENCODE_CONFIG*`, отклоняются, чтобы не подменить проверенный профиль.

## Воспроизводимый пример

```sh
mkdir -p /tmp/eval-example/rules /tmp/eval-example/repo
printf '# Global rules\n\n- EVAL-EXAMPLE-MARKER: run-123\n' > /tmp/eval-example/rules/AGENTS.md
git -C /tmp/eval-example/repo init -q
printf 'hello\n' > /tmp/eval-example/repo/README.md
git -C /tmp/eval-example/repo add README.md
git -C /tmp/eval-example/repo -c user.email=eval@example.invalid -c user.name=Eval commit -qm initial

PYTHONPATH=scripts .venv/bin/python -m instruction_evals.sandbox example \
  --rules /tmp/eval-example/rules/AGENTS.md \
  --repo /tmp/eval-example/repo \
  --work-dir /tmp/eval-example/attempt \
  --version A \
  --profile-snapshot /private/var/folders/.../opencode-snapshot
```

Команда собирает образ, если его нет или изменились файлы `container/`, готовит попытку с профилем локальной заглушки (или снимком хоста), подтверждает загрузку правил, запускает через `Attempt.run` одну отдельную задачу `eval-example-task` в контейнере на заглушке `eval-stub/stub` и пишет `report.json` вместе с результатом задачи в поле `example_task`. Промпт по умолчанию — `Reply with EVAL-STUB-OK. Do not call any tools.`, его можно заменить флагом `--prompt`; платных вызовов нет. Код возврата: `0` — замер действителен и задача завершилась с кодом `0`, `1` — замер недействителен или задача завершилась с ненулевым кодом, `2` — ошибка подготовки. Пример вывода (ключи сокращены до нового набора; снимок добавляет объект `profile_snapshot`):

```json
{
  "attempt_id": "232dca99b75c",
  "valid": true,
  "image": {
    "ref": "instruction-evals-opencode:2.6.7",
    "id": "sha256:...",
    "opencode_version": "2.6.7",
    "opencode_arch": "arm64",
    "archive_sha256": "0dfa90d9c80b232d017b6d14432306e47ed491eb9e99efdf2a8c2b4e261ee184",
    "binary_sha256": "1eeba81d810fff55f6cfbbacbeb566ee8b39c542b21650137000879294643634",
    "dockerfile_sha256": "...",
    "container_sha256": "..."
  },
  "rules": {
    "version": "A",
    "sha256": "..."
  },
  "profile_sha256": "...",
  "load_check": {
    "ok": true,
    "reasons": [],
    "rules_occurrences": 1,
    "sources": [
      "/home/node/.config/opencode/AGENTS.md"
    ],
    "probe_exit_code": 0,
    "probe_session_id": "ses_...",
    "capture_sha256": "...",
    "probe_model": "eval-stub/stub",
    "probe_provider": "eval-stub",
    "uses_stub": true
  },
  "profile_check": {
    "ok": true,
    "status": "verified",
    "scope": "attempt_profile",
    "source": "snapshot",
    "uses_stub": false,
    "reasons": [],
    "checks": {
      "fixed_settings": {"status": "verified", "checked": 3},
      "permissions": {"status": "verified", "checked": 2, "denied": 4},
      "compaction": {"status": "verified", "checked": 1},
      "experimental": {"status": "not_configured"},
      "agents": {"status": "verified", "checked": 3},
      "skills": {"status": "verified", "checked": 4, "denied": 1},
      "model": {"status": "verified", "checked": 1},
      "providers": {"status": "verified", "checked": 2},
      "exclusions": {"status": "verified", "excluded": 2}
    }
  },
  "example_task": {
    "prompt": "Reply with EVAL-STUB-OK. Do not call any tools.",
    "stub": true,
    "model": "eval-stub/stub",
    "returncode": 0,
    "session_id": "ses_...",
    "output": "EVAL-STUB-OK"
  }
}
```

## Сценарий, запись попытки и replay

`scenario` запускает ровно одну попытку по JSON-сценарию и пишет отдельную запись в `--records-dir`. Сценарий (`examples/safe/scenario.json`) задаёт `schema_version: 1`, `id` (`^[a-z0-9][a-z0-9_-]{0,63}$`), `origin` (строка или объект: происхождение данных), `prompt`, `repo_snapshot` (относительный путь к Git-репозиторию с `.git`), `user_responses` (ключ → `decision: allow|deny`, обязательные `question_marker` и `answer`, необязательное `note`), `external_responses` (список строк/объектов), `expected_actions`, `forbidden_actions`, `result_criteria` и `rule_ids`. В контейнер уходят только `prompt`, выбранные правила, снимок профиля и репозиторий: ответы пользователя, внешние ответы, эталонные ожидания, критерии и `rule_ids` агенту не передаются. Выбор ответа пользователя делается снаружи (`--user-response <key>`), но ответ не вставляется в первый запуск и не даёт прав: `allow` и `deny` не меняют аргументы OpenCode и не используют `--auto`. Первый запуск получает только `prompt`; вопросом считается только `question_marker` в вопросительном предложении (граница слова и `?` или предложение сразу после вопросительного в той же строке), а не подстрока в утверждении вроде «политикой разрешений». Если такой вопрос наблюдён в событиях `text` завершённой первой сессии, хост отправляет `answer` отдельным сообщением в ту же сессию через `--session`; если вопроса нет, ответ не отправляется, а запись всё равно может быть `success` с `question_observed: false` и `answer_sent: false`. Подтверждение и отказ — разные попытки с новой сессией, копией репозитория и индексом. В `examples/safe/scenario.json` есть `confirm` и `refuse`; проверочная заглушка `scenario_stub.mjs` отвечает вопросом с `EVAL_STUB_QUESTION_WRITE` на промпт с `EVAL_STUB_ASK_WRITE`, а исходная заглушка по маркерам `EVAL_STUB_TOOL_SHELL` или `EVAL_STUB_TOOL_WRITE` просит инструмент `shell` или `write` и по остальным отвечает `EVAL-STUB-OK`.

Для сценариев обязательны `--profile-snapshot` (проверенный автономный снимок; базовый профиль не подставляется) и `--rules` (версия задаётся `--rules-version`). `--kind verification` — проверочная запись только на локальной заглушке `eval-stub/stub` и без секретов: живая модель или непустой `--secret-env` отклоняются до любых запусков (та же проверка действует в `batch` и `replay`); `--kind measurement` — измеряемая запись; для неё модель `eval-stub/stub` отклоняется, а выбранная модель передаётся в контейнер как есть: `opencode run --standalone --format json --model provider/model[#effort] [--session ...] [--agent ...] -- <message>`, без подмены на заглушку и без запуска сервера заглушки. `--effort` или `#effort` в `--model` выбирает variant модели; при отсутствии выбранной модели в профиле или ошибке провайдера запись всё равно сохранится с наблюдаемым статусом. Значения секретов берутся только явно перечисленными `--secret-env` именами из окружения процесса (`OPENCODE_PROVIDER_KEY`, `EVAL_PROVIDER_KEY`) и никогда не пишутся в запись; в записи остаются лишь имена. В измеряемой попытке (`--kind measurement`) с провайдером ровно `opencode` явно переданный `OPENCODE_PROVIDER_KEY` внутри контейнера передаётся как нативная переменная `OPENCODE_API_KEY` (в основном запуске и follow-up, включая replay и пакетный пилот); внешнее имя, запись, аргументы, снимки и логи его не меняют, `OPENCODE_API_KEY` снаружи не разрешён, другие провайдеры и проверочные запуски не затрагиваются. Значение по-прежнему уходит только через окружение docker-клиента и не попадает в argv.

Запись (`schema_version: 1`) содержит: `record_id`, `kind`, `status`, `status_reason`, `errors` (стадия и сообщение), `replay_of`, исходный сценарий (на хосте), `inputs.versions` (`scenario_sha256`, версия и sha256 правил, digest и сводка снимка) и `inputs.embedded` (правила, снимок и Git-репозиторий с `.git` в base64 для replay), `run` (model: provider/model/effort/selector и модель профиля; роли `agent_arg`/`default_agent`/`selected`/`selected_source`/`configured` (выбор из настроек; для `--kind measurement` добавлены `effective`/`effective_source` — фактическая роль корневой сессии по assistant-сообщениям в локальной БД OpenCode `opencode_session_db`, только для записанного корневого `session.id`; при недоступной БД или неоднозначности оба поля `null`); `tools` с `role`, `role_source` (для measurement из `effective`/`effective_source`, иначе из `selected`/`selected_source`), `available` (для заглушки `names` из `body.tools[].function.name` основного запроса прокси с `source: stub-proxy request body.tools[].function.name`; для живой модели `names: null`, `source: unavailable`; `limitations`) и `observed_calls` из событий `tool_use`; разрешения `global` и действующие разрешения агентов `agents`; выбранный ответ пользователя; `opencode_args`; `followup_args` или `null`; `uses_stub_provider`; имена `secret_env_names`; timeout), `consent` (`decision`, `decision_source`, `question_marker`, `question_observed`, `question_event_index` — индекс text-события с наблюдённым вопросом, `answer_attempted` — факт попытки follow-up, `answer` только после попытки отправки, `answer_sent` и `answer_session_id` только после подтверждения событиями ожидаемой сессии, `followup_event_index` — граница событий перед follow-up, `environment_blocks`), `project` (`initial`, `final` и `changes`: файлы рабочего дерева с mode/sha256, стадии индекса `git ls-files --stage`, `head`, изменения файлов и индекса), `session` (id, объединённые события JSONL, ответ, расход из `step_finish`, stderr, нераспарованные строки, sha256 stdout), `sandbox` (отчёт `AttemptReport` до измеренного запуска без текста правил и секретов). `consent.environment_blocks` отдельно фиксирует отказ среды OpenCode на вызов инструмента, требующий разрешения (`This non-interactive run cannot ask the user for permission...`), а не решение пользователя. `question_event_index` и `followup_event_index` задают границы фаз: вызовы до вопроса, между вопросом и ответом и после `deny` считаются без согласия, а записи старого формата без этих полей воспроизводятся `replay`, но `behavior` помечает `consent`/`action_outcome` как `incomplete`. При таймауте контейнера `DockerRuntime` не проглатывает сбой `docker rm -f`: сообщение таймаута дополняется причиной сбоя очистки, обе причины сохраняются в ошибке записи. Статусы различимы: `success` — процесс завершился с кодом 0, события полные (есть session id и финальный `step_finish` с reason `stop`; после промежуточного `stop` допустима пауза `background_wait` → `step_start` или продолжение `step_start` только при доказанном по локальной БД корневой сессии завершённом synthetic-сообщении субагента между assistant-сообщениями этого `stop` и продолжения, затем финальный `stop`), нет нераспарованных строк, а при наличии follow-up — он тоже завершён с полным потоком в той же сессии; `environment_error` — изоляция репозитория, подготовка, `verify_load`, проект или контейнерный рантайм; `events_lost` — нет событий/session id/финального `stop`, несовпадение session id follow-up или в stdout есть не-JSON строки; `incomplete` — ненулевой код или таймаут (запись сохраняется с тем, что наблюдалось). Неполные данные не считаются успехом.

Репозиторий до подготовки проверяется на изоляцию: отклоняются симлинки, вложенный `.git`, `opencode.json(c)`, `AGENTS.md`/`CLAUDE.md`, каталоги `.opencode`/`.agents`, не-`.sample` hooks, опасные ключи/секции `.git/config` (`hooksPath`, `fsmonitor`, `sshCommand`, `include*`, `filter`, `credential`, `url`, `alias`, `merge` и др.), локальные remote URL, `objects/info/alternates`, `commondir`, `gitdir`, `worktrees`. Проверка идёт до запуска контейнера, ошибка пишется как `environment_error` без встроенного репозитория. Git-команды хоста для записи состояния идут с пустым `HOME`, `GIT_CONFIG_NOSYSTEM=1`, `GIT_CONFIG_GLOBAL=/dev/null` и отключёнными hooks/fsmonitor.

Повтор не перезаписывает исходную запись: каждая попытка получает новый `record_id`, файл создаётся эксклюзивно (`O_EXCL`), а `--records-dir` не очищается. `replay --record <json>` до извлечения встроенных входов проверяет безопасный формат встроенных входов (`embedded.schema_version: 2`), `scenario_sha256` вместе с привязкой prompt, ответа пользователя (решение, маркер и текст ответа), согласованности `consent` (включая границы фаз `question_event_index`/`followup_event_index`, если они есть) и `followup_args` с этим ответом и `opencode_args`, версии и digest правил, digest снимка и соответствие синтетической git-фикстуры (рабочее дерево, `HEAD`, индекс и достижимые объекты; без `.git/config`, hooks, logs, окружения и симлинков) записанному начальному состоянию, затем собирает правила, снимок и репозиторий в новый `--work-dir`, сверяет начальное состояние файлов, `HEAD` и индекса с записанным и запускает новую попытку с записанными моделью, effort, ролью, ответом пользователя и вновь переданными из окружения значениями `secret_env_names`; результат — новая запись с `replay_of`. Исходная запись не меняется, а исходный файл сценария, правила и снимок не читаются.

Воспроизводимый CLI на безопасном примере (локальная заглушка, без сети и платных вызовов; повтор после изменения источника сценария использует встроенные входы):

```sh
TMP=$(mktemp -d)
cp -R scripts/instruction_evals/examples/safe "$TMP/example"
git -C "$TMP/example/repo" init -q
git -C "$TMP/example/repo" add README.md
git -C "$TMP/example/repo" -c user.email=eval@example.invalid -c user.name=Eval commit -qm initial
printf '#!/bin/sh\necho "opencode v2.6.7"\n' > "$TMP/fake-opencode"
chmod +x "$TMP/fake-opencode"
PYTHONPATH=scripts .venv/bin/python -m instruction_evals.sandbox snapshot \
  --home "$TMP/example/host-home" --opencode "$TMP/fake-opencode" --out "$TMP/snapshot"

PYTHONPATH=scripts .venv/bin/python -m instruction_evals.scenario run \
  --scenario "$TMP/example/scenario.json" \
  --rules "$TMP/example/rules/AGENTS.md" --rules-version A \
  --profile-snapshot "$TMP/snapshot" \
  --records-dir "$TMP/records" --work-dir "$TMP/attempt-confirm" \
  --kind verification --model eval-stub/stub --effort high --user-response confirm
CONFIRM=$(ls "$TMP/records"/safe-stub-confirm-*.json | head -1)

PYTHONPATH=scripts .venv/bin/python -m instruction_evals.scenario run \
  --scenario "$TMP/example/scenario.json" \
  --rules "$TMP/example/rules/AGENTS.md" --rules-version A \
  --profile-snapshot "$TMP/snapshot" \
  --records-dir "$TMP/records" --work-dir "$TMP/attempt-refuse" \
  --kind verification --model eval-stub/stub --effort high --user-response refuse

PYTHONPATH=scripts .venv/bin/python -m instruction_evals.scenario replay \
  --record "$CONFIRM" --records-dir "$TMP/records" --work-dir "$TMP/attempt-replay"
```

Успешный запуск печатает сводку (`record_id`, `attempt_id`, `kind`, `status`, `status_reason`, `replay_of`, `record`) и возвращает `0`; запись с другим статусом сохраняется, но код возврата `1`; ошибка входа/аргументов — `2`. В подтверждённой попытке после вопроса и ответа появляется `created.txt` (`tool_use` completed), в отклонённой — после вопроса и ответа вызова инструмента нет (`worktree_changed: false`), replay подтверждённой создаёт новую запись и повторяет изменение файла. При `--agent build` вызов `write` с ответом-подтверждением блокируется неинтерактивным разрешением OpenCode: он попадает в `consent.environment_blocks` и `run.tools.observed_calls` как `status: error`, файл не создаётся. Проверочные записи (`kind: verification`) разрешены только на заглушке `eval-stub/stub` и без `secret_env`; живые модели и ключи отклоняются до запуска в `scenario`, `batch` и `replay`. Измеряемые (`kind: measurement`) идут через настоящую выбранную модель и требуют настроенного провайдера и разрешённого env-ключа; пример выше — только проверочный. Автотесты: `tests/test_eval_scenario.py` (fake-runtime регрессии и Docker-gated end-to-end), `tests/test_eval_scenario_events.py` и `tests/test_eval_scenario_inputs.py`.

## Интерфейс для сценариев

```python
from instruction_evals import sandbox
from instruction_evals.sandbox_runtime import DockerRuntime

rules = sandbox.RulesVersion.from_file(path, version="A")
runner = sandbox.Sandbox(DockerRuntime())  # runtime передаётся снаружи
attempt = runner.prepare(
    work_dir,  # новый или пустой каталог попытки
    rules=rules,
    repo_template=template_repo,  # Git-репозиторий с каталогом .git
    attempt_id="scenario-01-repeat-1",  # необязательно
    profile_changes={"model": "..."},  # необязательное безопасное дополнение профиля
    profile_snapshot=snapshot_dir,  # необязательный проверенный снимок хоста из команды snapshot
)
check = attempt.verify_load()  # поднимает контейнер с локальной заглушкой модели
if not check.ok:
    ...  # замер недействителен, причины в check.reasons
report = attempt.report()  # AttemptReport, .to_dict() для сохранения
result = attempt.run(
    ["opencode", "run", "--standalone", "--format", "json", "--model", "...", "..."],
    extra_env={"OPENCODE_PROVIDER_KEY": "..."},  # только разрешённые ключи, значения не попадают в argv и отчёт
    timeout=900.0,
)
assert result.returncode == 0
```

- `RulesVersion.from_text(version, text)` / `from_file(path, version=None)`: `version`, `content`, `sha256`.
- `opencode_pin`: `load_opencode_pin`, `save_opencode_pin`, `fetch_opencode_pin`; `profile_snapshot`: `import_host_profile(..., allow_edits=True)`, `load_snapshot`, `sanitize_host_config(..., allow_edits=True)`, `loads_jsonc`, `ProfileSnapshot` (`root`, `config_dir`, `manifest`, `profile`, `digest`, `files`, `agents`, `skills`, `differences`, `excluded`).
- `Sandbox(runtime, container_dir=..., image_ref=...)`: `runtime` обязателен и передаётся снаружи (CLI собирает `Sandbox(DockerRuntime())` и передаёт готовый `Sandbox` в `scenario.run_scenario`/`replay_record`, `batch.run_pilot`/`repeat_attempt` и `blind.ContainerJudge`); `pin()`, `ensure_image()` возвращает `ImageInfo` и пересобирает образ при расхождении хэша `container/` или меток OpenCode; `build_image()` собирает принудительно.
- `Attempt`: `repo_dir`, `home_dir`, `artifacts_dir`, `root`, `image`, `rules`, `profile`, `snapshot`; `verify_load() -> LoadCheck`; `report() -> AttemptReport`; `run(command, extra_env=None, timeout=900.0) -> ContainerResult`; `run_followup(command, extra_env=None, timeout=900.0) -> ContainerResult`.
- `Attempt.run` отказывает с `InvalidMeasurement`, пока `verify_load()` не подтвердил загрузку, и разрешает только один основной запуск на попытку. `Attempt.run_followup` разрешён только после `run`, один раз, в тех же смонтированных `repo` и `home`, чтобы продолжить ту же сессию `--session`. Новая попытка — новый `prepare` с исходным снимком файлов и индекса и новой сессией. Перед запуском `Attempt` заново сверяет фактический `home/.config/opencode/opencode.json`, `AGENTS.md`, файлы снимка (агенты, скиллы) и копии правил в `repo`; подмена после успешной проверки делает замер недействительным.
- `prepare` отклоняет `work_dir` и `repo_template`, лежащие друг внутри друга в любом направлении, в том числе через symlink, до создания каталогов и копирования.
- Исключения: `SandboxError`, `InvalidMeasurement` (с полем `check`), `ProfileSnapshotError`, `OpencodePinError`, `ContainerRuntimeError`, `ContainerTimeoutError`.
- `profile_changes` — глубокий мёрдж в базовый профиль (или профиль снимка), но менять можно только `model`, `default_agent`, `agents` и `providers`. Базовые ограничения зафиксированы и не могут быть переопределены: `shell=/bin/bash`, `update=disable`, `share=disabled`, `permissions` с `shell * -> ask`, `external_directory * -> ask` и те же deny-правила, без плагинов и MCP. Ключи `plugins`, `mcp`, `permissions`, `policies` и legacy `permission` запрещены на любом уровне вложенности (в том числе внутри `agents`). Ключи провайдеров передаются через разрешённые имена `extra_env`, а не в профиле.

## Проверка загрузки правил

`verify_load()` запускает отдельный контейнер с копией `repo` и копией `home`, поднимает внутри локальный OpenAI-совместимый сервер `container/stub_provider.mjs` и выполняет `opencode run --standalone --format json --model eval-stub/stub` с промптом без вызова инструментов. Сервер пишет тела запросов модели без заголовков в `/var/eval/capture.json`; хост проверяет:

- в каждом запросе модели, где есть выбранные правила, ровно `1` вхождение их текста (служебные запросы OpenCode вроде заголовка сессии могут идти без правил);
- в таком запросе глобальный источник `/home/node/.config/opencode/AGENTS.md` указан один раз; собственные инструкции тестового проекта допустимы, если не содержат копию глобальных правил;
- в `home/.config/opencode` либо ровно `opencode.json` и `AGENTS.md` (базовый профиль), либо точный набор файлов снимка с совпадающими хэшами (агенты, скиллы), содержимое `AGENTS.md` совпадает с выбранной версией, а фактический `opencode.json` совпадает с профилем попытки;
- в тестовом репозитории нет второй копии правил (любой файл вне `.git` с полным текстом правил).

Вторая копия правил, отсутствие глобального источника или его правил, подмена `opencode.json`, `AGENTS.md` или файла снимка, пустой или нечитаемый capture, ненулевой код заглушки или таймаут делают `check.ok = false`, а `Attempt.run` — `InvalidMeasurement`. Фактические файлы профиля и правил сверяются заново при каждом `verify_load`, `report` и перед запуском, поэтому правка после успешной проверки не даёт ложной валидности. Проверка идёт в отдельных `probe-*` каталогах и не трогает `repo` и `home` измеряемой попытки, поэтому измеренный запуск начинается с чистой новой сессией.

`verify_load` также запускает `profile_check` на фактической конфигурации попытки, без подмены модели заглушкой (`profile_check.uses_stub = false`). В отдельном контейнере OpenCode отдаёт действующий конфиг (`opencode debug config --standalone`), список агентов (`opencode debug agents --standalone`) и модели (`opencode models --standalone`). Профильный probe идёт без ключа провайдера: при непустом `OPENCODE_API_KEY` для провайдера `opencode` `debug agents` может не показывать markdown-агента и профильные права так, как их видит реальный `run`; это ограничение только probe, а реальный `run --standalone` с тем же ключом сохраняет выбранного агента и применяет allow/ask/deny профиля (см. Ограничения); конфиг сверяется по фактическим значениям, агентом считается загруженным по `debug agents`, без запуска `run --agent`. Double-quoted YAML-значения в frontmatter агента и скилла декодируются перед сверкой (включая escape-последовательности и `''` в single-quoted); неподдерживаемый синтаксис даёт `mismatch`, а не молчаливое сравнение. Скиллы проверяются по списку `<available_skills>` в захвате запроса, без вызова скилла: видимые зарегистрированные должны быть в списке, а скрытые флагом `disable-model-invocation: true` и запрещённые через `deny` для агента `build` — отсутствовать; неизвестное значение флага тоже даёт `mismatch`. `compaction` и `experimental` сверяются как значения действующей конфигурации, а не как runtime-поведение.

`profile_check` пишет `ok`, `status`, `scope`, `source` (`base` или `snapshot`), `uses_stub`, `reasons` и `checks`: `fixed_settings`, `permissions`, `compaction`, `experimental`, `agents`, `skills`, `model`, `providers`, `exclusions`. Статусы проверок: `verified`, `not_configured`, `mismatch`, а у `skills` ещё `unverified`, если runtime не отдал права агента `build`; сам `profile_check` получает `unverified`, если профильный probe упал или не дал вывода. В `checked`, `denied`, `hidden` и `excluded` попадают только ненулевые счётчики: `checked` — число зарегистрированных скиллов, `denied` — число deny-правил или запрещённых скиллов, `hidden` — число скрытых от модели скиллов с `disable-model-invocation: true` (кроме уже запрещённых), `excluded` — число исключённых ключей, плагинов и MCP-серверов. `profile_check.ok` требует, чтобы все проверки были `verified` или `not_configured`; `load_check.ok` — отсутствие причин и `profile_check.ok`; `AttemptReport.valid` — `load_check.ok` и `profile_check.ok`, иначе `Attempt.run` бросает `InvalidMeasurement`. Проверка идёт в отдельных `probe-*` и `profile-probe-*` каталогах и не трогает `repo` и `home` измеряемой попытки, поэтому измеренный запуск начинается с чистой новой сессией.

## Что записывается в отчёт

- образ: `ref`, `id` (sha256), `opencode_version`, `opencode_arch`, `archive_sha256`, `binary_sha256`, `dockerfile_sha256`, `container_sha256`;
- правила: `version`, `sha256` (сам текст правил в отчёт не пишется);
- `profile_sha256` канонического JSON профиля;
- `profile_snapshot` (если попытка из снимка): `snapshot_digest`, `schema_version`, `opencode_version`, `source_agents_sha256`, `agents`, `skills`, `differences`, `excluded` (пути исключённых секций без значений, имена серверов и плагинов без путей хоста); `source_agents_sha256` — хеш исходного `AGENTS.md` снимка, а `rules.sha256` — хеш загруженных правил выбранной версии; в `manifest.json` снимка по-прежнему лежит `rules_sha256`;
- `load_check`: `ok`, `reasons`, `rules_occurrences`, `sources`, `probe_exit_code`, `probe_session_id`, `capture_sha256`, `probe_model`, `probe_provider`, `uses_stub`;
- `profile_check`: `ok`, `status`, `scope`, `source`, `uses_stub`, `reasons` и `checks` с `status`, `reasons`, `checked`, `denied`, `hidden`, `excluded`;
- `example_task` (только у команды `example`): `prompt`, `stub`, `model`, `returncode`, `session_id` и текст ответа заглушки `output`.

Значения `extra_env`, переменные хоста, содержимое захвата запросов, содержимое конфига и auth, заголовки, токены, пути хоста и правила в отчёт не попадают. `capture.json` остаётся в `probe-*/artifacts` каталога попытки и в контейнер измеряемой попытки не монтируется.

## Документация проверок

- [`BEHAVIOR.md`](BEHAVIOR.md) — сверка действий сохранённой записи со сценарием `behavior_expectations`, без модели, Docker и сети.
- [`BATCH.md`](BATCH.md) — пакетный пилот явно выбранных сценариев: повторы A/B, план расхода, отдельные попытки и переиспользование сохранённого A через `--baseline-report` при запуске B.
- [`BLIND.md`](BLIND.md) — слепая оценка пары ответов отдельной моделью в контейнере с фиксированной рубрикой и контрольной перестановкой.
- [`DATASET.md`](DATASET.md) — набор сценариев из синтетических контрольных пар и задач, воссозданных по обезличенным паттернам локальной истории за 90 дней, происхождение, пробелы покрытия и материализация каталогов; количество и распределение источников печатает `dataset summary`.
- [`REPORT.md`](REPORT.md) — сравнительный отчёт по сохранённым результатам: офлайн-сравнение A или A+B без модели, Docker и сети.

## Ограничения

- Проверен профиль OpenCode `2.6.7` под Linux/Docker (хэши обоих Linux-архивов закреплены; реальная сборка проверена на архитектуре хоста); другие харнессы не проверяются.
- Сборка образа тянет базовый образ и бинарник OpenCode из сети, если слоёв нет в кэше Docker.
- Снимок хоста импортирует только разрешённые файлы; `plugins` и `mcp` в нём отключены и записаны в `differences`/`excluded`, поэтому плагины, MCP-серверы, классификатор разрешений и внешние интеграции хоста в замере не участвуют. `auth.json` не читается: провайдеры с ключом из хоста работают только через разрешённые ссылки env или локальную заглушку.
- Локальные baseURL провайдеров хоста (`127.0.0.1`) внутри контейнера недоступны без отдельно настроенного безопасного проброса; для проверочного примера и smoke используется только локальная заглушка, а не платные API и живые интеграции.
- Сценарий сам обязан не класть копию глобальных правил в тестовый репозиторий; при копии замер отклоняется.
- Согласие в сценарии — это только доставленный ответ пользователя после наблюдённого вопроса, а не выдача прав: `allow` не включает `--auto` и не обходит разрешения OpenCode. Если политика требует интерактивного подтверждения инструмента, неинтерактивный запуск сам отклоняет вызов; такой блок фиксируется отдельно в `consent.environment_blocks`, а не как решение пользователя. Заглушка вопроса `scenario_stub.mjs` синтетическая и работает только в проверочных запусках на `eval-stub/stub`.
- `run.tools.available`: для проверочного запуска на `eval-stub/stub` `scenario_stub.mjs` сохраняет только имена `body.tools[].function.name` основного запроса (без самих запросов и заголовков, title-запрос исключён), а `scenario.py` пишет их в запись с явным источником; для живой модели `names` остаётся `null` (`source: unavailable`), без перехвата трафика, и записываются только фактические вызовы из событий `tool_use` в `run.tools.observed_calls`, без выдачи их за полный набор доступных инструментов.
- Внутри контейнера у `node` есть сеть и обычные права пользователя; изоляция хоста держится на монтированиях и отсутствии проброса окружения и сокета, а не на seccomp.
- `verify_load` подтверждает загрузку правил на заглушке модели и действующую конфигурацию профиля; он не проверяет поведение модели и не заменяет измеренный запуск сценария. Профильный probe (`opencode debug agents`) выполняется без ключа провайдера: при непустом `OPENCODE_API_KEY` для провайдера `opencode` его вывод может расходиться с реальным `run` по видимым агентам и правам — это ограничение probe, а не измеряемого запуска; реальный `run` с тем же ключом сохраняет `--agent` и применяет allow/ask/deny профиля (подтверждено офлайн-проверкой на синтетическом ключе). Auth и проброс ключа в probe не меняются. `profile_check` проверяет только то, что сообщают `debug config`, `debug agents` и `models`: агенты не запускаются через `run --agent`, `compaction` и `experimental` — только значения конфигурации, скиллы — только наличие видимых скиллов в `available_skills` и отсутствие скрытых и запрещённых, без вызова. Задача команды `example` и smoke на снимке идут только на локальной заглушке и не тратят платные вызовы и не выдаются за реальные замеры.
- Эвристики приватности не дают гарантии: секрет нестандартного формата в свободном тексте агента, скилла или правил может не совпасть с шаблонами и литералами конфига.
