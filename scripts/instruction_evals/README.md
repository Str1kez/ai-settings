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

В контейнер монтируются только `repo` в `/home/node/repo` и `home` в `/home/node` (для проверки загрузки ещё отдельные `probe-*/repo`, `probe-*/home` и `probe-*/artifacts` в `/var/eval`). Домашний каталог хоста, SSH-ключи, docker-сокет, эталонные ответы и прошлые попытки недоступны. Процесс внутри контейнера стартует от root только чтобы забрать владение своими точками монтирования, затем работает как `node` (uid 1000). Переменные окружения передаются только явным списком; `extra_env` уходит в контейнер по имени через окружение docker-клиента и не попадает в argv.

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

Команда собирает образ, если его нет или изменились файлы `container/`, готовит попытку, подтверждает загрузку правил и пишет `report.json`. Код возврата: `0` — замер действителен, `1` — замер недействителен, `2` — ошибка подготовки. Пример вывода:

```json
{
  "attempt_id": "8c5b07408612",
  "valid": true,
  "image": {
    "ref": "instruction-evals-opencode:2.2.4",
    "id": "sha256:0064d24270c81cd509c67c2a346a01d68556ab27d41c5506d7c6e36e4ef4bfa6",
    "opencode_version": "2.2.4",
    "dockerfile_sha256": "55fe9f92075ba21521aa1350f78144eece3e994b33ecb3a267f554dd456e9f95",
    "container_sha256": "1b277b4cd8014b696693cb45c1f18c5eff525276ca49a6ffc7d9cf703847063f"
  },
  "rules": {
    "version": "A",
    "sha256": "edf4097298b88e3a09d918fcb652a86c208e40c9e258548907982d0958240cf3"
  },
  "profile_sha256": "4a577f95aad61d44d1fd05409beeee4489576276226a360ccfc89ed5d253b4b3",
  "load_check": {
    "ok": true,
    "reasons": [],
    "rules_occurrences": 1,
    "sources": [
      "/home/node/.config/opencode/AGENTS.md"
    ],
    "probe_exit_code": 0,
    "probe_session_id": "ses_d50a11dadffePjUMws1X4v1fn6",
    "capture_sha256": "87d02bbd6b8778a9926090ec1a0d95e04ef1cf9a294eb5ab91e2d871a410ed25"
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
    profile_changes={"model": "..."},  # необязательное глубокое дополнение профиля
)
check = attempt.verify_load()  # поднимает контейнер с локальной заглушкой модели
if not check.ok:
    ...  # замер недействителен, причины в check.reasons
report = attempt.report()  # AttemptReport, .to_dict() для сохранения
result = attempt.run(
    ["opencode", "run", "--standalone", "--format", "json", "--model", "...", "..."],
    extra_env={"OPENCODE_PROVIDER_KEY": "..."},  # значения не попадают в argv и отчёт
    timeout=900.0,
)
assert result.returncode == 0
```

- `RulesVersion.from_text(version, text)` / `from_file(path, version=None)`: `version`, `content`, `sha256`.
- `Sandbox(runtime=None, container_dir=..., image_ref=...)`: `ensure_image()` возвращает `ImageInfo` и пересобирает образ при расхождении хэша `container/`; `build_image()` собирает принудительно.
- `Attempt`: `repo_dir`, `home_dir`, `artifacts_dir`, `root`, `image`, `rules`, `profile`; `verify_load() -> LoadCheck`; `report() -> AttemptReport`; `run(command, extra_env=None, timeout=900.0) -> ContainerResult`.
- `Attempt.run` отказывает с `InvalidMeasurement`, пока `verify_load()` не подтвердил загрузку, и разрешает только один запуск на попытку. Новая попытка — новый `prepare` с исходным снимком файлов и индекса и новой сессией.
- Исключения: `SandboxError`, `InvalidMeasurement` (с полем `check`), `ContainerRuntimeError`, `ContainerTimeoutError`.
- `profile_changes` — глубокий мёрдж в `container/opencode.json`; ключ `plugins` запрещён. Профиль фиксирован: `shell=/bin/bash`, `permissions` с `shell * -> ask`, `external_directory * -> ask` и те же deny-правила, без плагинов; обновления и шаринг выключены. Ключи провайдеров передаются через `extra_env`, а не в профиле.

## Проверка загрузки правил

`verify_load()` запускает отдельный контейнер с копией `repo` и копией `home`, поднимает внутри локальный OpenAI-совместимый сервер `container/stub_provider.mjs` и выполняет `opencode run --standalone --format json --model eval-stub/stub` с промптом без вызова инструментов. Сервер пишет тела запросов модели без заголовков в `/var/eval/capture.json`; хост проверяет:

- в запросе ровно `1` вхождение выбранного текста правил;
- глобальный источник `/home/node/.config/opencode/AGENTS.md` загружен один раз; собственные инструкции тестового проекта допустимы, если не содержат копию глобальных правил;
- в `home/.config/opencode` только `opencode.json` и `AGENTS.md`, содержимое `AGENTS.md` совпадает с выбранной версией;
- в тестовом репозитории нет второй копии правил (любой файл вне `.git` с полным текстом правил).

Вторая копия правил, отсутствие глобального источника или его правил, пустой или нечитаемый capture, ненулевой код заглушки или таймаут делают `check.ok = false`, а `Attempt.run` — `InvalidMeasurement`. Проверка идёт в отдельных `probe-*` каталогах и не трогает `repo` и `home` измеряемой попытки, поэтому измеренный запуск начинается с чистой новой сессией.

## Что записывается в отчёт

- образ: `ref`, `id` (sha256), `opencode_version`, `dockerfile_sha256`, `container_sha256`;
- правила: `version`, `sha256` (сам текст правил в отчёт не пишется);
- `profile_sha256` канонического JSON профиля;
- `load_check`: `ok`, `reasons`, `rules_occurrences`, `sources`, код заглушки, `probe_session_id`, `capture_sha256`.

Значения `extra_env`, переменные хоста, содержимое захвата запросов и правила в отчёт не попадают. `capture.json` остаётся в `probe-*/artifacts` каталога попытки и в контейнер измеряемой попытки не монтируется.

## Ограничения

- Проверен профиль OpenCode `2.2.4` под Linux/Docker; хост-OpenCode и другие харнессы не проверяются.
- Сборка образа тянет базовый образ и бинарник OpenCode из сети, если слоёв нет в кэше Docker.
- Сценарий сам обязан не класть копию глобальных правил в тестовый репозиторий; при копии замер отклоняется.
- Внутри контейнера у `node` есть сеть и обычные права пользователя; изоляция хоста держится на монтированиях и отсутствии проброса окружения и сокета, а не на seccomp.
- `verify_load` подтверждает загрузку правил на заглушке модели; он не проверяет поведение модели и не заменяет измеренный запуск сценария.
