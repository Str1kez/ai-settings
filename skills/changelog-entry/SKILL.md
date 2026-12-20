---
name: changelog-entry
version: 1.4.0
description: |
  Use when the user asks "обнови changelog / добавь запись в changelog", or after a
  non-trivial change is committed.
  Also trigger automatically after a `feat:` or `fix:` commit.
  SKIP: only for trivial changes — a typo, a cosmetic edit with no behavior or process
  change. Non-trivial `chore:`, `docs:`, `test:`, `refactor:`, `style:`, `ci:`,
  `build:` commits — tooling, guardrail scripts, removals included — get an entry too.
category: code
tags: [changelog, keep-a-changelog, russian]
---

# Purpose

Add an entry to the repo's root `CHANGELOG.md` following Keep a Changelog format, in Russian.

# When to skip

Only for a trivial change: a typo, a cosmetic edit with no behavior or process change.
Everything else gets an entry, including non-trivial `chore:`, `docs:`, `test:`,
`refactor:`, `style:`, `ci:` and `build:` commits — tooling, guardrail scripts and
removals included.

# Process

1. Read the root `CHANGELOG.md`.
2. Pick the language. Russian by default. If the existing entries are in another
   language, keep writing in that language.
3. Find or create the `## [Unreleased]` section.
4. Determine the sub-section from the commit type. If the file already uses its own
   headings, reuse them:

   | Change | Russian | English |
   |---|---|---|
   | `feat:` | `### Добавлено` | `### Added` |
   | `fix:` | `### Исправлено` | `### Fixed` |
   | breaking / removal | `### Удалено` | `### Removed` |
   | behavior change that isn't add/fix/remove | `### Изменено` | `### Changed` |

5. Add one entry in active voice, describing the change as the user or the repo's
   process sees it; docs, tooling and guardrail changes are entries too.
6. Preserve all other entries and sections exactly.
7. Tone follows skill `writing-voice`.

# Anti-patterns

- Mentioning implementation details (file names, function renames) that do not change behavior or process.
- Duplicating an entry that already exists.
- Writing "добавлена новая функция" without specifics.
- Mixing languages within one `CHANGELOG.md`.
- Editing entries under a released version (only `[Unreleased]` is mutable).

# Output

Updated `CHANGELOG.md` content (full file) or a unified diff.
Ask the user to confirm before writing.
