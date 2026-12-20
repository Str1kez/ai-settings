# OpenCode

Что ставит `install.sh`:

| Что | Куда |
|---|---|
| Правила | плоский `~/.config/opencode/AGENTS.md` |
| Скиллы | ссылка `~/.agents/skills/<name>` на каждый скилл репы |
| Агенты | markdown-агент `~/.config/opencode/agents/<name>.md` |

Агенты живут в markdown-файлах, а `opencode.jsonc` установщик почти не трогает: провайдеры, модели, MCP и плагины в нём твои. Единственное исключение — ключ `shell`, см. [Шелл агентов](agent-shell.md). Проверено на OpenCode 1.18.34.

## Правила

OpenCode не разворачивает `@imports`, поэтому `sync.py rules` пишет плоский `AGENTS.md`, в котором все модули уже внутри. Править его руками бесполезно: следующий прогон перезапишет.

## Скиллы

OpenCode читает скиллы и из `~/.agents/skills`, и из `~/.claude/skills`. Скилл репы лежит в обоих под одним именем. OpenCode оставляет копию из `~/.agents/skills` и на каждый дубль пишет в лог `WARN duplicate skill name`. Обе ссылки ведут в один каталог репы, так что разницы нет.

`description` скилла OpenCode режет на 1024 символах, это проверяет skill-lint.

## Агенты

Каждый `agents/<name>/AGENT.md` становится `~/.config/opencode/agents/<name>.md`:

- `description` из `AGENT.md` и `mode: subagent`;
- `permissions` из `tools`: список правил `{action, resource, effect}` — перечисленные тулзы дают allow (`Read→read`, `Grep→grep`, `Glob→glob`, `Edit/Write→edit`, `Task→subagent`, `Skill→skill`, `WebFetch/WebSearch→webfetch/websearch`), кроме `Bash→shell`: для shell allow-правила не рендерится никогда, глобальные ask/deny правила остаются последним словом; без Edit и Write — правило `edit: deny`, без Bash — `shell: deny`;
- тело `AGENT.md` становится промптом.

Модель глобальному агенту установщик не задаёт: субагент работает на модели агента, который его вызвал. Поле `effort` из шаблона в OpenCode не попадает, оно зависит от провайдера. Агента с конкретной моделью для проекта делает `init-project.sh`, см. [гайд нового проекта](new-project.md#проектные-агенты).

Первая строка frontmatter — комментарий `# managed-by: ai-settings`. Такой файл принадлежит установщику: следующий прогон его перезапишет, а рендер агента, удалённого из репы, удалит. Правки в нём пропадут. Файл без метки установщик не трогает, а если его имя совпало с агентом репы, уносит в `backups/<ts>/`.

### Модель агента

У глобальных агентов в markdown модели нет: они работают на модели вызвавшего. Прибить глобального агента к модели можно в `~/.config/opencode/opencode.jsonc`:

```jsonc
{
  "$schema": "https://opencode.ai/config.json",
  "agents": {
    "code-reviewer": { "model": "<provider>/<model>" }
  }
}
```

В OpenCode V2 ключ называется `agents`, а не `agent`. Список моделей — `opencode models`.

Проектным агентам модель пишет `init-project.sh` прямо во frontmatter `.opencode/agents/<name>.md`: уровни `frontier`, `standard` и `fast` из `agents/*/AGENT.md` превращаются в конкретные модели. Дублировать её в JSON не нужно: markdown-агент ложится поверх JSON, и его `model` побеждает. В проекте JSON-конфиг нужен только встроенному субагенту `explore`, у которого своего markdown нет: `agents.explore.model` в `.opencode/opencode.jsonc`, см. [гайд нового проекта](new-project.md#проектные-агенты).

То, что задаёт рендер, из JSON не переопределить: `description`, `mode`, правила `permissions`, `model` проектного агента и промпт. OpenCode читает JSON-конфиги раньше markdown-агентов, и markdown ложится сверху. Так устроено в исходниках OpenCode, документация порядок не описывает.

## Проверка

```bash
ls ~/.config/opencode/agents
opencode debug config   # агенты, их модели и права
opencode debug skill    # скиллы
```

## Проект

Проектный `AGENTS.md` OpenCode читает сам, его создаёт [`init-project.sh`](new-project.md). Он же кладёт проектных агентов с моделями в `.opencode/agents/` и пишет `.opencode/opencode.jsonc` с моделью уровня `fast` для встроенного `explore`, см. [гайд нового проекта](new-project.md#проектные-агенты). Сгенерированный конфиг помечен `// managed-by: ai-settings` и уходит в `.git/info/exclude`. Свой `agents.explore.model` в `opencode.json(c)` проекта скрипт не перекрывает: если он задан там, побеждает он.

## Обновление

```bash
cd ~/.ai-settings && git pull && ./scripts/install.sh
```

После обновления перезапусти OpenCode полностью: конфиг и список скиллов он читает на старте. Только правила: `~/.ai-settings/scripts/sync.py rules`.
