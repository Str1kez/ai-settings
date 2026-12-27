"""Select affected eval scenarios for a change in instructions, skills or agents.

Uses the rule map A for instruction files and the explicit target map for
``skills/<name>/`` and ``agents/<name>/AGENT.md``. A missing rule scenario,
missing target or unmapped instruction change is reported as uncovered and
exits 1: the check has to be added before the change is compared.

Stdlib only, Python 3.9+ (the repo runs scripts under system python3).
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
SCRIPTS_DIR = SCRIPT_DIR.parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from instruction_evals import dataset, rule_map  # noqa: E402

DEFAULT_SCENARIO_DIR = SCRIPT_DIR / "data" / "scenarios"
TARGETS_FILE = "targets.json"
INSTRUCTION_WRAPPERS = frozenset({"CLAUDE.md", "GEMINI.md"})
_HUNK_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")
_HEADING_RE = re.compile(r"^(#{1,6})\s+")
_LIST_MARKER_RE = re.compile(r"^(?:[-*+]|\d+\.)\s+")


class AffectedError(Exception):
    """Bad arguments or unreadable repository data."""


def _normalize(path: str) -> str:
    text = path.strip().replace("\\", "/")
    while text.startswith("./"):
        text = text[2:]
    return text


def _git(repo_root: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(repo_root), *args],
        capture_output=True,
        text=True,
        check=False,
    )


def _changed_from_git(repo_root: Path, base: str) -> list[str]:
    result = _git(repo_root, "diff", "--name-only", base, "--")
    if result.returncode != 0:
        raise AffectedError(f"git diff {base} failed: {result.stderr.strip()}")
    return [_normalize(line) for line in result.stdout.splitlines() if line.strip()]


def _line_range(start: int, count: int) -> set[int]:
    if count <= 0:
        return set()
    return set(range(start, start + count))


def _diff_hunks(repo_root: Path, base: str, path: str) -> tuple[set[int], set[int], bool]:
    result = _git(repo_root, "diff", "--unified=0", "--no-color", "--no-ext-diff", base, "--", path)
    if result.returncode != 0:
        raise AffectedError(f"git diff {base} -- {path} failed: {result.stderr.strip()}")
    old_lines: set[int] = set()
    new_lines: set[int] = set()
    has_text_change = False
    for line in result.stdout.splitlines():
        match = _HUNK_RE.match(line)
        if match:
            old_start = int(match.group(1))
            old_count = int(match.group(2)) if match.group(2) is not None else 1
            new_start = int(match.group(3))
            new_count = int(match.group(4)) if match.group(4) is not None else 1
            old_lines.update(_line_range(old_start, old_count))
            new_lines.update(_line_range(new_start, new_count))
            continue
        if line.startswith("+++") or line.startswith("---"):
            continue
        if line.startswith(("+", "-")) and line[1:].strip():
            has_text_change = True
    return old_lines, new_lines, has_text_change


def _base_text(repo_root: Path, base: str, path: str) -> str:
    result = _git(repo_root, "show", f"{base}:{path}")
    if result.returncode != 0:
        return ""
    return result.stdout


def _working_text(repo_root: Path, path: str) -> str:
    target = repo_root / path
    if not target.is_file():
        return ""
    return target.read_text(encoding="utf-8")


def _anchor_lines(text: str, anchor: str) -> set[int]:
    needle = anchor.strip()
    if not text or not needle:
        return set()
    return {index for index, line in enumerate(text.splitlines(), start=1) if needle in line}


def _rule_area(text: str, anchor: str) -> set[int]:
    """Line numbers of the block governed by a rule anchor."""
    needle = anchor.strip()
    if not text or not needle:
        return set()
    lines = text.splitlines()
    areas: set[int] = set()
    for index, line in enumerate(lines):
        if needle not in line:
            continue
        stripped = line.strip()
        heading = _HEADING_RE.match(stripped)
        if heading is not None:
            level = len(heading.group(1))
            end = index
            for position in range(index + 1, len(lines)):
                next_heading = _HEADING_RE.match(lines[position].strip())
                if next_heading is not None and len(next_heading.group(1)) <= level:
                    break
                end = position
            areas.update(range(index + 1, end + 2))
            continue
        if _LIST_MARKER_RE.match(stripped):
            end = index
            for position in range(index + 1, len(lines)):
                continuation = lines[position]
                if not continuation.strip() or not continuation.startswith((" ", "\t")):
                    break
                end = position
            areas.update(range(index + 1, end + 2))
            continue
        if stripped.startswith("|"):
            areas.add(index + 1)
            continue
        start = index
        while start > 0:
            previous = lines[start - 1]
            previous_stripped = previous.strip()
            if (
                not previous_stripped
                or _HEADING_RE.match(previous_stripped)
                or _LIST_MARKER_RE.match(previous_stripped)
                or previous_stripped.startswith("|")
            ):
                break
            start -= 1
        end = index
        while end + 1 < len(lines):
            following = lines[end + 1]
            following_stripped = following.strip()
            if (
                not following_stripped
                or _HEADING_RE.match(following_stripped)
                or _LIST_MARKER_RE.match(following_stripped)
                or following_stripped.startswith("|")
            ):
                break
            end += 1
        areas.update(range(start + 1, end + 2))
    return areas


def _scenario_index(loaded: dataset.Dataset) -> dict[str, set[str]]:
    index: dict[str, set[str]] = {}
    for case in loaded.cases:
        for rule_id in case.rule_ids:
            index.setdefault(rule_id, set()).add(case.id)
    return index


def _load_targets(data_dir: Path) -> dict[str, list[str]]:
    path = data_dir / TARGETS_FILE
    try:
        payload: object = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise AffectedError(f"cannot read target map {path}: {exc}") from exc
    if not isinstance(payload, Mapping) or not isinstance(payload.get("targets"), Mapping):
        raise AffectedError(f"{path}: targets must be an object")
    targets: dict[str, list[str]] = {}
    for key, value in payload["targets"].items():
        if not isinstance(key, str) or not isinstance(value, list) or not all(isinstance(item, str) for item in value):
            raise AffectedError(f"{path}: target {key!r} must be a list of scenario ids")
        targets[key] = list(value)
    return targets


def _is_instruction_file(path: str, rule_files: set[str]) -> bool:
    return path in rule_files or path in INSTRUCTION_WRAPPERS or path.startswith("docs/ai/")


def _skill_or_agent_target(path: str) -> str | None:
    parts = path.split("/")
    if len(parts) >= 3 and parts[0] == "skills":
        return f"skill:{parts[1]}"
    if len(parts) >= 3 and parts[0] == "agents":
        return f"agent:{parts[1]}"
    return None


def analyze(
    repo_root: Path,
    *,
    base: str | None,
    changed: Sequence[str] | None = None,
    data_dir: Path = DEFAULT_SCENARIO_DIR,
) -> dict[str, Any]:
    rules_map = rule_map.load_rule_map()
    loaded = dataset.load_dataset(data_dir)
    scenario_by_rule = _scenario_index(loaded)
    targets = _load_targets(data_dir)
    explicit = {_normalize(path) for path in (changed or ())}

    hunks: dict[str, tuple[set[int], set[int], bool]] = {}
    whole_file: set[str] = set()
    if base:
        git_changed = set(_changed_from_git(repo_root, base))
        changed_paths = sorted(git_changed | explicit)
        for path in changed_paths:
            hunks[path] = _diff_hunks(repo_root, base, path)
        for path in explicit:
            if not hunks.get(path, (set(), set(), False))[2] and path not in git_changed:
                whole_file.add(path)
    else:
        changed_paths = sorted(explicit)
        whole_file.update(explicit)

    rule_files = {rule.source.file for rule in rules_map.rules}
    affected_rules: list[rule_map.Rule] = []
    uncovered_rules: list[str] = []
    unmapped_files: list[str] = []
    skill_targets: dict[str, list[str]] = {}
    agent_targets: dict[str, list[str]] = {}
    uncovered_targets: list[str] = []

    for path in changed_paths:
        if _is_instruction_file(path, rule_files):
            file_rules = [rule for rule in rules_map.rules if rule.source.file == path]
            if path in whole_file:
                affected_here = list(file_rules)
                has_text = True
                uncovered = False
            else:
                old_lines, new_lines, has_text = hunks.get(path, (set(), set(), False))
                old_text = _base_text(repo_root, base or "", path) if base else ""
                new_text = _working_text(repo_root, path)
                affected_here = []
                old_covered: set[int] = set()
                new_covered: set[int] = set()
                for rule in file_rules:
                    old_anchor = _anchor_lines(old_text, rule.source.anchor)
                    new_anchor = _anchor_lines(new_text, rule.source.anchor)
                    old_area = _rule_area(old_text, rule.source.anchor)
                    new_area = _rule_area(new_text, rule.source.anchor)
                    if (
                        old_anchor & old_lines
                        or new_anchor & new_lines
                        or old_area & old_lines
                        or new_area & new_lines
                        or (old_anchor and not new_anchor)
                        or (new_anchor and not old_anchor)
                    ):
                        affected_here.append(rule)
                        old_covered.update(old_anchor, old_area)
                        new_covered.update(new_anchor, new_area)
                uncovered = bool(old_lines - old_covered or new_lines - new_covered)
            if has_text and (not affected_here or uncovered):
                unmapped_files.append(path)
            for rule in affected_here:
                if rule not in affected_rules:
                    affected_rules.append(rule)
            continue

        target = _skill_or_agent_target(path)
        if target is None:
            continue
        scenarios = targets.get(target)
        if not scenarios:
            if target not in uncovered_targets:
                uncovered_targets.append(target)
            scenarios = []
        if target.startswith("skill:"):
            skill_targets[target.split(":", 1)[1]] = list(scenarios)
        else:
            agent_targets[target.split(":", 1)[1]] = list(scenarios)

    selected: set[str] = set()
    rules_payload: list[dict[str, str]] = []
    for rule in affected_rules:
        scenarios = sorted(scenario_by_rule.get(rule.id, set()))
        if not scenarios:
            uncovered_rules.append(rule.id)
        selected.update(scenarios)
        rules_payload.append(
            {
                "id": rule.id,
                "file": rule.source.file,
                "section": rule.source.section,
                "behavior": rule.behavior,
            }
        )
    for scenarios in [*skill_targets.values(), *agent_targets.values()]:
        selected.update(scenarios)

    return {
        "changed_files": changed_paths,
        "base": base,
        "rules": rules_payload,
        "skills": skill_targets,
        "agents": agent_targets,
        "scenarios": sorted(selected),
        "uncovered_rules": sorted(set(uncovered_rules)),
        "uncovered_targets": sorted(set(uncovered_targets)),
        "unmapped_files": sorted(set(unmapped_files)),
        "ok": not (uncovered_rules or uncovered_targets or unmapped_files),
    }


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", type=Path, default=Path.cwd(), help="Git repository root")
    parser.add_argument("--base", help="base Git revision to diff the working tree against")
    parser.add_argument(
        "--changed",
        action="append",
        dest="changed",
        help="changed path relative to the repo root; repeatable",
    )
    parser.add_argument(
        "--data",
        type=Path,
        default=DEFAULT_SCENARIO_DIR,
        help="scenario data directory with dataset.json and targets.json",
    )
    parser.add_argument(
        "--materialize",
        type=Path,
        metavar="DIR",
        help="materialize only the selected scenarios into a new or empty directory",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    if not args.base and not args.changed:
        print("error: pass --base or at least one --changed path", file=sys.stderr)
        return 2
    try:
        payload = analyze(
            args.repo.resolve(),
            base=args.base,
            changed=args.changed,
            data_dir=args.data,
        )
        if args.materialize is not None:
            if not payload["ok"]:
                print(
                    "error: coverage is missing; add a scenario/check before comparing",
                    file=sys.stderr,
                )
            else:
                paths = dataset.materialize_dataset(
                    dataset.load_dataset(args.data),
                    args.materialize,
                    case_ids=payload["scenarios"],
                )
                payload["materialized"] = {
                    "out": str(args.materialize),
                    "scenarios": len(paths),
                    "batch_scenarios": str(args.materialize / "batch-scenarios.json"),
                }
    except (AffectedError, dataset.DatasetError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0 if payload["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
