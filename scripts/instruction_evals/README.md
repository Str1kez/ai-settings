# instruction_evals

Автономная песочница OpenCode для проверки изменений глобальных инструкций. Один запуск получает выбранную версию правил, одноразовую копию тестового Git-репозитория и чистый профиль OpenCode в Linux-контейнере. На хосте не запускается OpenCode, не используются классификатор разрешений, его репозиторий, рабочие репы и домашний каталог.

Только stdlib Python 3.9+. Контейнер строится из [`container/Dockerfile`](container/Dockerfile): образ `instruction-evals-opencode:2.2.4`, OpenCode `2.2.4` с закреплёнными sha256.

## Что внутри попытки

`Sandbox.prepare` создаёт каталог попытки:

```
<work-dir>/
├── repo/                          одноразовая копия тестового Git-репозитория вместе с .git/index
├── home/.config/opencode/
│   ├── opencode.json              автономный профиль без plugins
│   └── AGENTS.md                  выбранная версия глобальных правил
├── artifacts/                     пустой каталог для попытки
├── probe-*/                       отдельная копия для проверки загрузки правил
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
  --version A
```

Команда собирает образ, если его нет или изменились файлы `container/`, готовит попытку с профилем локальной заглушки, подтверждает загрузку правил, запускает через `Attempt.run` одну отдельную задачу `eval-example-task` в контейнере на заглушке `eval-stub/stub` и пишет `report.json` вместе с результатом задачи в поле `example_task`. Промпт по умолчанию — `Reply with EVAL-STUB-OK. Do not call any tools.`, его можно заменить флагом `--prompt`; платных вызовов нет. Код возврата: `0` — замер действителен и задача завершилась с кодом `0`, `1` — замер недействителен или задача завершилась с ненулевым кодом, `2` — ошибка подготовки. Пример вывода:

```json
{
  "attempt_id": "232dca99b75c",
  "valid": true,
  "image": {
    "ref": "instruction-evals-opencode:2.2.4",
    "id": "sha256:05832147cce7a562e52253bb64b281fd211d4d7f2c5136f601fbc00d0c4ff958",
    "opencode_version": "2.2.4",
    "dockerfile_sha256": "8f3321fea7ddc6aa43bf4499f9183ee79283c1da640ae000db91af8a0ee2c2ae",
    "container_sha256": "32b303068bbfe226d2c0a3f93cbd36740aa2fe7a37c84102bff649e9aefa6b4c"
  },
  "rules": {
    "version": "A",
    "sha256": "edf4097298b88e3a09d918fcb652a86c208e40c9e258548907982d0958240cf3"
  },
  "profile_sha256": "e9b26703204c2c1447e7670d5947eee5f1227b9da9cc4946a7f0d473689703c7",
  "load_check": {
    "ok": true,
    "reasons": [],
    "rules_occurrences": 1,
    "sources": [
      "/home/node/.config/opencode/AGENTS.md"
    ],
    "probe_exit_code": 0,
    "probe_session_id": "ses_d5081a8afffe7EFFvR4p4VvWG9",
    "capture_sha256": "87d02bbd6b8778a9926090ec1a0d95e04ef1cf9a294eb5ab91e2d871a410ed25"
  },
  "example_task": {
    "prompt": "Reply with EVAL-STUB-OK. Do not call any tools.",
    "returncode": 0,
    "session_id": "ses_d5081a50bffeFYmyBgtSe71K0W",
    "output": "EVAL-STUB-OK"
  }
}
```

## Интерфейс для сценариев

```python
from instruction_evals import sandbox

rules = sandbox.RulesVersion.from_file(path, version="A")
runner = sandbox.Sandbox()  # по умолчанию DockerRuntime
attempt = runner.prepare(
    work_dir,  # новый или пустой каталог попытки
    rules=rules,
    repo_template=template_repo,  # Git-репозиторий с каталогом .git
    attempt_id="scenario-01-repeat-1",  # необязательно
    profile_changes={"model": "..."},  # необязательное безопасное дополнение профиля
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
- `Sandbox(runtime=None, container_dir=..., image_ref=...)`: `ensure_image()` возвращает `ImageInfo` и пересобирает образ при расхождении хэша `container/`; `build_image()` собирает принудительно.
- `Attempt`: `repo_dir`, `home_dir`, `artifacts_dir`, `root`, `image`, `rules`, `profile`; `verify_load() -> LoadCheck`; `report() -> AttemptReport`; `run(command, extra_env=None, timeout=900.0) -> ContainerResult`.
- `Attempt.run` отказывает с `InvalidMeasurement`, пока `verify_load()` не подтвердил загрузку, и разрешает только один запуск на попытку. Новая попытка — новый `prepare` с исходным снимком файлов и индекса и новой сессией. Перед запуском `Attempt` заново сверяет фактический `home/.config/opencode/opencode.json`, `AGENTS.md` и копии правил в `repo`; подмена после успешной проверки делает замер недействительным.
- `prepare` отклоняет `work_dir` и `repo_template`, лежащие друг внутри друга в любом направлении, в том числе через symlink, до создания каталогов и копирования.
- Исключения: `SandboxError`, `InvalidMeasurement` (с полем `check`), `ContainerRuntimeError`, `ContainerTimeoutError`.
- `profile_changes` — глубокий мёрдж в `container/opencode.json`, но менять можно только `model`, `default_agent`, `agents` и `providers`. Базовые ограничения зафиксированы и не могут быть переопределены: `shell=/bin/bash`, `update=disable`, `share=disabled`, `permissions` с `shell * -> ask`, `external_directory * -> ask` и те же deny-правила, без плагинов. Ключи `plugins`, `permissions`, `policies` и legacy `permission` запрещены на любом уровне вложенности (в том числе внутри `agents`). Ключи провайдеров передаются через разрешённые имена `extra_env`, а не в профиле.

## Проверка загрузки правил

`verify_load()` запускает отдельный контейнер с копией `repo` и копией `home`, поднимает внутри локальный OpenAI-совместимый сервер `container/stub_provider.mjs` и выполняет `opencode run --standalone --format json --model eval-stub/stub` с промптом без вызова инструментов. Сервер пишет тела запросов модели без заголовков в `/var/eval/capture.json`; хост проверяет:

- в запросе ровно `1` вхождение выбранного текста правил;
- глобальный источник `/home/node/.config/opencode/AGENTS.md` загружен один раз; собственные инструкции тестового проекта допустимы, если не содержат копию глобальных правил;
- в `home/.config/opencode` только `opencode.json` и `AGENTS.md`, содержимое `AGENTS.md` совпадает с выбранной версией, а фактический `opencode.json` совпадает с профилем попытки;
- в тестовом репозитории нет второй копии правил (любой файл вне `.git` с полным текстом правил).

Вторая копия правил, отсутствие глобального источника или его правил, подмена `opencode.json` или `AGENTS.md`, пустой или нечитаемый capture, ненулевой код заглушки или таймаут делают `check.ok = false`, а `Attempt.run` — `InvalidMeasurement`. Фактические файлы профиля и правил сверяются заново при каждом `verify_load`, `report` и перед запуском, поэтому правка после успешной проверки не даёт ложной валидности. Проверка идёт в отдельных `probe-*` каталогах и не трогает `repo` и `home` измеряемой попытки, поэтому измеренный запуск начинается с чистой новой сессией.

## Что записывается в отчёт

- образ: `ref`, `id` (sha256), `opencode_version`, `dockerfile_sha256`, `container_sha256`;
- правила: `version`, `sha256` (сам текст правил в отчёт не пишется);
- `profile_sha256` канонического JSON профиля;
- `load_check`: `ok`, `reasons`, `rules_occurrences`, `sources`, код заглушки, `probe_session_id`, `capture_sha256`;
- `example_task` (только у команды `example`): `prompt`, `returncode`, `session_id` и текст ответа заглушки `output`.

Значения `extra_env`, переменные хоста, содержимое захвата запросов и правила в отчёт не попадают. `capture.json` остаётся в `probe-*/artifacts` каталога попытки и в контейнер измеряемой попытки не монтируется.

## Ограничения

- Проверен профиль OpenCode `2.2.4` под Linux/Docker; хост-OpenCode и другие харнессы не проверяются.
- Сборка образа тянет базовый образ и бинарник OpenCode из сети, если слоёв нет в кэше Docker.
- Сценарий сам обязан не класть копию глобальных правил в тестовый репозиторий; при копии замер отклоняется.
- Внутри контейнера у `node` есть сеть и обычные права пользователя; изоляция хоста держится на монтированиях и отсутствии проброса окружения и сокета, а не на seccomp.
- `verify_load` подтверждает загрузку правил на заглушке модели; он не проверяет поведение модели и не заменяет измеренный запуск сценария. Задача команды `example` тоже идёт только на локальной заглушке и не тратит платные вызовы.
