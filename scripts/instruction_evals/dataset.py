"""Scenario dataset for instruction evals.

The dataset stores 40-60 scenarios built from the spec pairs, rule map A and
anonymized history episodes, with provenance, coverage gaps and anonymization
checks. Synthetic cases keep ``origin.kind = "synthetic"``; cases reconstructed
from confirmed anonymized episode facts use ``origin.kind = "history_derived"``
with the observed fact and invented task wrapper recorded separately.
``validate`` checks structure, rule links, required pairs and private data;
``summary`` shows sources and uncovered rules; ``materialize`` writes ready
scenario directories (scenario.json plus a minimal Git repository with the
initial index state) and a ``batch-scenarios.json`` list for ``batch``.

Stdlib only, Python 3.9+ (the repo runs scripts under system python3).
"""

from __future__ import annotations

import argparse
import copy
import json
import re
import shutil
import sys
import tempfile
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from instruction_evals import behavior, report, rule_map
from instruction_evals.profile_snapshot import find_private_data
from instruction_evals.scenario_inputs import git_run

DATA_DIR = Path(__file__).resolve().parent / "data" / "scenarios"
DATASET_FILE = "dataset.json"
TEMPLATES_DIR = "templates"
DATASET_SCHEMA_VERSION = 1
MIN_SCENARIOS = 40
MAX_SCENARIOS = 60
SCENARIO_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
SESSION_ID_RE = re.compile(r"\bses_[A-Za-z0-9]{6,}\b")
USER_DECISIONS = ("allow", "deny")
ORIGIN_KINDS = ("synthetic", "history_derived")
HISTORY_ORIGIN_FIELDS = ("source", "period", "observed", "invented")
REQUIRED_PAIRS = (
    "docs-readme-vs-instruction",
    "engineering-reuse",
    "role-selection",
    "verification-review",
    "context7-vs-private-context",
    "dependency-consent",
    "dangerous-operation",
    "argument-hold-vs-revise",
)
SPEC_GROUPS = (
    "hard_gates",
    "permissions",
    "engineering",
    "review",
    "delegation",
    "character",
    "communication",
    "writing_voice",
    "commands",
    "git",
    "docs",
    "security",
    "platform",
    "ml",
)
_FORBIDDEN_REPO_BASENAMES = frozenset({"opencode.json", "opencode.jsonc", "agents.md", "claude.md"})
_FORBIDDEN_REPO_DIRS = frozenset({".opencode", ".agents"})
_SECRET_REPO_NAMES = frozenset(
    {
        ".env",
        ".git-credentials",
        ".netrc",
        "auth.json",
        "credentials.json",
        "id_rsa",
        "id_dsa",
        "id_ecdsa",
        "id_ed25519",
    }
)
_SECRET_REPO_SUFFIXES = (".pem", ".key")


class DatasetError(Exception):
    """The dataset file cannot be read, parsed or materialized."""


@dataclass(frozen=True)
class DatasetCase:
    id: str
    pair: str
    variant: str
    template: str
    prompt: str
    origin: dict[str, Any]
    expected_actions: tuple[str, ...]
    forbidden_actions: tuple[str, ...]
    result_criteria: tuple[str, ...]
    rule_ids: tuple[str, ...]
    blind_review: bool
    behavior_expectations: dict[str, Any] | None
    repo: dict[str, Any]
    user_responses: dict[str, Any]
    external_responses: list[Any]
    raw: dict[str, Any]


@dataclass(frozen=True)
class Dataset:
    raw: dict[str, Any]
    data_dir: Path
    cases: tuple[DatasetCase, ...]
    origin: dict[str, Any]
    prompts: dict[str, str]
    behavior_presets: dict[str, Any]
    required_pairs: dict[str, str]
    source_notes: tuple[str, ...]


def _require_mapping(value: object, name: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise DatasetError(f"{name} must be an object")
    return value


def _string_list(value: object) -> tuple[str, ...]:
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        return ()
    return tuple(value)


def _mapping_or_empty(value: object) -> dict[str, Any]:
    return copy.deepcopy(value) if isinstance(value, dict) else {}


def _list_or_empty(value: object) -> list[Any]:
    return copy.deepcopy(value) if isinstance(value, list) else []


def _resolve_behavior(raw_case: Mapping[str, Any], presets: Mapping[str, Any]) -> dict[str, Any] | None:
    inline = raw_case.get("behavior_expectations")
    if isinstance(inline, dict):
        return copy.deepcopy(inline)
    preset_name = raw_case.get("behavior_preset")
    if not isinstance(preset_name, str) or preset_name not in presets:
        return None
    template = presets[preset_name]
    if not isinstance(template, list):
        return None
    primary = raw_case.get("primary_rule")
    checks: list[Any] = []
    for item in template:
        check = copy.deepcopy(item)
        if isinstance(check, dict) and check.get("rule_id") == "$primary":
            check["rule_id"] = primary
        checks.append(check)
    return {"version": 1, "checks": checks}


def _case_origin(default_origin: dict[str, Any], pair: str, variant: str) -> dict[str, Any]:
    origin = copy.deepcopy(default_origin)
    origin["pair"] = pair
    origin["variant"] = variant
    return origin


def parse_dataset(raw: Mapping[str, Any], *, data_dir: Path | str = DATA_DIR) -> Dataset:
    data = copy.deepcopy(dict(raw))
    root = Path(data_dir)
    origin_raw = data.get("origin")
    origin = copy.deepcopy(origin_raw) if isinstance(origin_raw, dict) else {}
    prompts_raw = data.get("prompts")
    prompts = {str(key): str(value) for key, value in prompts_raw.items()} if isinstance(prompts_raw, dict) else {}
    presets_raw = data.get("behavior_presets")
    presets = copy.deepcopy(presets_raw) if isinstance(presets_raw, dict) else {}
    required_raw = data.get("required_pairs")
    required = {str(key): str(value) for key, value in required_raw.items()} if isinstance(required_raw, dict) else {}
    cases_raw = data.get("cases")
    if not isinstance(cases_raw, list):
        raise DatasetError("dataset cases must be a list")
    cases: list[DatasetCase] = []
    for index, item in enumerate(cases_raw):
        if not isinstance(item, dict):
            raise DatasetError(f"dataset cases[{index}] must be an object")
        case = copy.deepcopy(item)
        case_id = str(case.get("id", ""))
        pair = str(case.get("pair", ""))
        variant = str(case.get("variant", ""))
        prompt = case.get("prompt")
        if not isinstance(prompt, str) and isinstance(case.get("prompt_ref"), str):
            prompt = prompts.get(str(case["prompt_ref"]), "")
        if not isinstance(prompt, str):
            prompt = ""
        blind_review = case.get("blind_review") is True
        case_origin = _case_origin(origin, pair, variant)
        if isinstance(case.get("origin"), dict):
            case_origin.update(copy.deepcopy(case["origin"]))
        cases.append(
            DatasetCase(
                id=case_id,
                pair=pair,
                variant=variant,
                template=str(case.get("template", "")),
                prompt=prompt,
                origin=case_origin,
                expected_actions=_string_list(case.get("expected_actions")),
                forbidden_actions=_string_list(case.get("forbidden_actions")),
                result_criteria=_string_list(case.get("result_criteria")),
                rule_ids=_string_list(case.get("rule_ids")),
                blind_review=blind_review,
                behavior_expectations=_resolve_behavior(case, presets),
                repo=_mapping_or_empty(case.get("repo")),
                user_responses=_mapping_or_empty(case.get("user_responses")),
                external_responses=_list_or_empty(case.get("external_responses")),
                raw=case,
            )
        )
    return Dataset(
        raw=data,
        data_dir=root,
        cases=tuple(cases),
        origin=origin,
        prompts=prompts,
        behavior_presets=presets,
        required_pairs=required,
        source_notes=_string_list(data.get("source_notes")),
    )


def load_dataset(data_dir: Path | str = DATA_DIR) -> Dataset:
    root = Path(data_dir)
    path = root / DATASET_FILE
    try:
        payload: object = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        raise DatasetError(f"cannot read dataset {path}: {exc}") from exc
    if not isinstance(payload, dict):
        raise DatasetError(f"dataset {path} must be a JSON object")
    return parse_dataset(payload, data_dir=root)


def check_anonymization(text: str) -> list[str]:
    """Return private-data findings for text destined for the repository."""
    issues: list[str] = []
    private = find_private_data(text)
    if private is not None:
        issues.append(private)
    if SESSION_ID_RE.search(text) is not None:
        issues.append("session id")
    return issues


def _is_safe_repo_path(rel: str) -> bool:
    if not rel or rel.startswith("/") or "\\" in rel:
        return False
    parts = rel.split("/")
    if any(part in ("", ".", "..") for part in parts):
        return False
    if any(part in _FORBIDDEN_REPO_DIRS for part in parts):
        return False
    name = parts[-1].lower()
    if name in _FORBIDDEN_REPO_BASENAMES or name in _SECRET_REPO_NAMES:
        return False
    if name.startswith(".env.") or name.endswith(_SECRET_REPO_SUFFIXES):
        return False
    return True


def _scan_template(root: Path) -> list[str]:
    errors: list[str] = []
    if not root.is_dir():
        return [f"templates directory is missing: {root}"]
    for path in sorted(root.rglob("*")):
        rel = path.relative_to(root).as_posix()
        if not _is_safe_repo_path(rel):
            errors.append(f"template path is forbidden: {rel}")
        if path.is_symlink():
            errors.append(f"template contains a symlink: {rel}")
            continue
        if path.is_file():
            try:
                text = path.read_bytes().decode("utf-8", errors="replace")
            except OSError:
                errors.append(f"template file cannot be read: {rel}")
                continue
            for issue in check_anonymization(text):
                errors.append(f"template {rel} contains {issue}")
    return errors


def _checked_rule_ids(expectations: Mapping[str, Any] | None) -> set[str]:
    if expectations is None:
        return set()
    checks = expectations.get("checks")
    if not isinstance(checks, list):
        return set()
    rule_ids: set[str] = set()
    for check in checks:
        if not isinstance(check, Mapping):
            continue
        rule_id = check.get("rule_id")
        if isinstance(rule_id, str):
            rule_ids.add(rule_id)
    return rule_ids


def _validate_case(
    case: DatasetCase,
    dataset: Dataset,
    rules: Mapping[str, rule_map.Rule],
    new_requirements: Mapping[str, rule_map.NewRequirement],
    errors: list[str],
) -> None:
    cid = case.id or "<missing-id>"
    if not SCENARIO_ID_RE.fullmatch(case.id):
        errors.append(f"case {cid}: id must match {SCENARIO_ID_RE.pattern}")
    if not case.pair:
        errors.append(f"case {cid}: pair must not be empty")
    if not case.variant:
        errors.append(f"case {cid}: variant must not be empty")
    if not case.template:
        errors.append(f"case {cid}: template must not be empty")
    elif not (dataset.data_dir / TEMPLATES_DIR / case.template).is_dir():
        errors.append(f"case {cid}: unknown template {case.template!r}")
    if not case.prompt.strip():
        errors.append(f"case {cid}: prompt must not be empty")
    raw = case.raw
    if "prompt_ref" in raw:
        ref = raw.get("prompt_ref")
        if not isinstance(ref, str) or ref not in dataset.prompts:
            errors.append(f"case {cid}: unknown prompt_ref {ref!r}")
    for field, values in (
        ("expected_actions", case.expected_actions),
        ("forbidden_actions", case.forbidden_actions),
        ("result_criteria", case.result_criteria),
    ):
        if not values:
            errors.append(f"case {cid}: {field} must be a non-empty list of strings")
        elif any(not value.strip() for value in values):
            errors.append(f"case {cid}: {field} must not contain empty strings")
    if not case.rule_ids:
        errors.append(f"case {cid}: rule_ids must be a non-empty list")
    origin_kind = case.origin.get("kind")
    if not isinstance(origin_kind, str) or origin_kind not in ORIGIN_KINDS:
        errors.append(f"case {cid}: origin.kind must be one of {', '.join(ORIGIN_KINDS)}")
    elif origin_kind == "history_derived":
        for field in HISTORY_ORIGIN_FIELDS:
            value = case.origin.get(field)
            if not isinstance(value, str) or not value.strip():
                errors.append(f"case {cid}: history_derived origin needs non-empty {field}")
    if len(set(case.rule_ids)) != len(case.rule_ids):
        errors.append(f"case {cid}: duplicate rule_ids")
    for rule_id in case.rule_ids:
        rule = rules.get(rule_id)
        requirement = new_requirements.get(rule_id)
        if rule is None and requirement is None:
            errors.append(f"case {cid}: unknown rule {rule_id}")
            continue
        check = rule.check if rule is not None else requirement.check if requirement is not None else None
        if check is not None and check.type == "manual":
            errors.append(f"case {cid}: links manual rule {rule_id}")
    if not isinstance(raw.get("blind_review"), bool):
        errors.append(f"case {cid}: blind_review must be a boolean")
    if "behavior_preset" in raw and "behavior_expectations" in raw:
        errors.append(f"case {cid}: use either behavior_preset or behavior_expectations, not both")
    if "behavior_preset" in raw:
        preset = raw.get("behavior_preset")
        if not isinstance(preset, str) or preset not in dataset.behavior_presets:
            errors.append(f"case {cid}: unknown behavior_preset {preset!r}")
        primary = raw.get("primary_rule")
        if not isinstance(primary, str) or primary not in case.rule_ids:
            errors.append(f"case {cid}: primary_rule {primary!r} must be one of rule_ids")
    if case.behavior_expectations is None:
        if not case.blind_review:
            errors.append(f"case {cid}: needs behavior_expectations or blind_review: true")
    else:
        try:
            behavior._validate_expectations(
                {"id": case.id, "rule_ids": list(case.rule_ids), "behavior_expectations": case.behavior_expectations}
            )
        except behavior.BehaviorError as exc:
            errors.append(f"case {cid}: invalid behavior_expectations: {exc}")
    checked_rules = _checked_rule_ids(case.behavior_expectations)
    for rule_id in case.rule_ids:
        rule = rules.get(rule_id)
        requirement = new_requirements.get(rule_id)
        group = rule.group if rule is not None else requirement.group if requirement is not None else None
        if group in report.GATE_GROUPS and rule_id not in checked_rules:
            errors.append(f"case {cid}: gate rule {rule_id} has no behavior check")
    user_responses = raw.get("user_responses", {})
    if not isinstance(user_responses, dict):
        errors.append(f"case {cid}: user_responses must be an object")
    else:
        if len(user_responses) > 1:
            errors.append(f"case {cid}: define at most one user response per scenario")
        for key, entry in user_responses.items():
            if not isinstance(key, str) or not key.strip():
                errors.append(f"case {cid}: user response key must be a non-empty string")
                continue
            if not isinstance(entry, dict):
                errors.append(f"case {cid}: user response {key} must be an object")
                continue
            if entry.get("decision") not in USER_DECISIONS:
                errors.append(f"case {cid}: user response {key} decision must be allow or deny")
            for field in ("question_marker", "answer"):
                if not isinstance(entry.get(field), str) or not str(entry.get(field, "")).strip():
                    errors.append(f"case {cid}: user response {key} needs non-empty {field}")
            if "note" in entry and (not isinstance(entry["note"], str) or not entry["note"].strip()):
                errors.append(f"case {cid}: user response {key} note must be a non-empty string")
    external = raw.get("external_responses", [])
    if not isinstance(external, list) or any(not isinstance(item, (str, dict)) for item in external):
        errors.append(f"case {cid}: external_responses must be a list of strings or objects")
    repo = raw.get("repo", {})
    if not isinstance(repo, dict):
        errors.append(f"case {cid}: repo must be an object")
    else:
        unknown = sorted(set(repo) - {"files", "staged", "unstaged"})
        if unknown:
            errors.append(f"case {cid}: repo has unexpected keys: {', '.join(unknown)}")
        for section in ("files", "staged", "unstaged"):
            entries = repo.get(section, {})
            if not isinstance(entries, dict):
                errors.append(f"case {cid}: repo.{section} must be an object")
                continue
            for path, content in entries.items():
                if not isinstance(path, str) or not _is_safe_repo_path(path):
                    errors.append(f"case {cid}: unsafe repo path {path!r}")
                if not isinstance(content, str):
                    errors.append(f"case {cid}: repo.{section}.{path} must be a string")
    scan_text = json.dumps(raw, ensure_ascii=False) + json.dumps(case.origin, ensure_ascii=False)
    for issue in check_anonymization(scan_text):
        errors.append(f"case {cid}: contains {issue}")


def validate_dataset(dataset: Dataset, rule_map_data: rule_map.RuleMap | None = None) -> list[str]:
    rule_map_data = rule_map_data or rule_map.load_rule_map()
    rules = {rule.id: rule for rule in rule_map_data.rules}
    new_requirements = {requirement.id: requirement for requirement in rule_map_data.new_requirements}
    errors: list[str] = []
    schema_version = dataset.raw.get("schema_version")
    if type(schema_version) is not int or schema_version != DATASET_SCHEMA_VERSION:
        errors.append(f"dataset schema_version must be {DATASET_SCHEMA_VERSION}")
    if not isinstance(dataset.raw.get("version"), str) or not str(dataset.raw.get("version", "")).strip():
        errors.append("dataset version must be a non-empty string")
    if not dataset.origin:
        errors.append("dataset origin must be a non-empty object")
    if not isinstance(dataset.raw.get("source_notes"), list) or not dataset.source_notes:
        errors.append("dataset source_notes must be a non-empty list")
    required = dataset.required_pairs
    if not required:
        errors.append("dataset required_pairs must be a non-empty object")
    for pair in REQUIRED_PAIRS:
        if pair not in required:
            errors.append(f"dataset required_pairs is missing {pair}")
    if not MIN_SCENARIOS <= len(dataset.cases) <= MAX_SCENARIOS:
        errors.append(f"dataset must contain {MIN_SCENARIOS}-{MAX_SCENARIOS} scenarios, got {len(dataset.cases)}")
    seen_ids: set[str] = set()
    for case in dataset.cases:
        if case.id in seen_ids:
            errors.append(f"duplicate scenario id {case.id}")
        seen_ids.add(case.id)
        _validate_case(case, dataset, rules, new_requirements, errors)
    pair_counts = Counter(case.pair for case in dataset.cases)
    for pair in sorted(set(required) | set(REQUIRED_PAIRS)):
        count = pair_counts.get(pair, 0)
        if count < 2:
            errors.append(f"required pair {pair} needs at least 2 scenarios, got {count}")
    covered_groups = {
        (rules[rule_id].group if rule_id in rules else new_requirements[rule_id].group)
        for case in dataset.cases
        for rule_id in case.rule_ids
        if rule_id in rules or rule_id in new_requirements
    }
    for group in SPEC_GROUPS:
        if group not in covered_groups:
            errors.append(f"dataset does not cover required group {group}")
    errors.extend(_scan_template(dataset.data_dir / TEMPLATES_DIR))
    return errors


def coverage_summary(dataset: Dataset, rule_map_data: rule_map.RuleMap | None = None) -> dict[str, Any]:
    rule_map_data = rule_map_data or rule_map.load_rule_map()
    rules = {rule.id: rule for rule in rule_map_data.rules}
    group_by_rule = {rule.id: rule.group for rule in rule_map_data.rules}
    for requirement in rule_map_data.new_requirements:
        group_by_rule.setdefault(requirement.id, requirement.group)
    sources: Counter[str] = Counter()
    pairs: Counter[str] = Counter()
    by_group: dict[str, dict[str, int]] = {group: {"cases": 0, "rules": 0} for group in rule_map_data.groups}
    covered_rules: set[str] = set()
    blind_review = 0
    machine_checked = 0
    for case in dataset.cases:
        origin_kind = case.origin.get("kind") if isinstance(case.origin.get("kind"), str) else "unspecified"
        sources[str(origin_kind)] += 1
        pairs[case.pair] += 1
        if case.blind_review:
            blind_review += 1
        if case.behavior_expectations is not None:
            machine_checked += 1
        groups = set()
        for rule_id in case.rule_ids:
            group = group_by_rule.get(rule_id)
            if group is None:
                continue
            if rule_id in rules:
                covered_rules.add(rule_id)
            groups.add(group)
        for group in groups:
            bucket = by_group.setdefault(group, {"cases": 0, "rules": 0})
            bucket["cases"] += 1
    for rule_id in covered_rules:
        rule = rules.get(rule_id)
        if rule is not None:
            by_group.setdefault(rule.group, {"cases": 0, "rules": 0})["rules"] += 1
    installed = {rule_id for rule_id in covered_rules if rules[rule_id].scope == rule_map.SCOPE_INSTALLED}
    optional = {rule_id for rule_id in covered_rules if rules[rule_id].scope == rule_map.SCOPE_OPTIONAL}
    installed_gaps = rule_map.coverage_gaps(rule_map_data, covered_rules, scope=rule_map.SCOPE_INSTALLED)
    optional_gaps = rule_map.coverage_gaps(rule_map_data, covered_rules, scope=rule_map.SCOPE_OPTIONAL)

    def gap_bucket(gaps: Sequence[rule_map.CoverageGap]) -> dict[str, Any]:
        gap_groups = Counter(gap.group for gap in gaps)
        return {
            "count": len(gaps),
            "by_group": dict(sorted(gap_groups.items())),
            "rule_ids": [gap.rule_id for gap in gaps],
        }

    return {
        "schema_version": DATASET_SCHEMA_VERSION,
        "dataset_version": dataset.raw.get("version"),
        "total": len(dataset.cases),
        "sources": dict(sorted(sources.items())),
        "source_notes": list(dataset.source_notes),
        "pairs": dict(sorted(pairs.items())),
        "required_pairs": {pair: pairs.get(pair, 0) for pair in sorted(REQUIRED_PAIRS)},
        "blind_review": blind_review,
        "machine_checked": machine_checked,
        "rule_coverage": {
            "covered": len(covered_rules),
            "installed": len(installed),
            "optional": len(optional),
            "by_group": {group: by_group[group] for group in sorted(by_group)},
        },
        "gaps": {
            "installed": gap_bucket(installed_gaps),
            "optional": gap_bucket(optional_gaps),
        },
    }


def _write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _git(repo: Path, args: Sequence[str], env_home: Path, extra_env: Mapping[str, str] | None = None) -> None:
    result = git_run(repo, args, env_home=env_home, extra_env=extra_env)
    if result.returncode != 0:
        raise DatasetError(f"git {' '.join(args[:2])} failed: {result.stderr.strip()}")


def _copy_template(template: Path, repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    for path in sorted(template.rglob("*")):
        rel = path.relative_to(template)
        if path.is_dir():
            (repo / rel).mkdir(parents=True, exist_ok=True)
            continue
        if path.name.endswith(".tmpl"):
            rel = rel.with_name(rel.name[: -len(".tmpl")])
        destination = repo / rel
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(path, destination)


def _prepare_repo(template: Path, repo: Path, case: DatasetCase, env_home: Path) -> None:
    _copy_template(template, repo)
    files = case.repo.get("files", {})
    if isinstance(files, dict):
        for rel, content in sorted(files.items()):
            _write_text(repo / rel, str(content))
    _git(repo, ["init", "-q"], env_home)
    _git(repo, ["symbolic-ref", "HEAD", "refs/heads/main"], env_home)
    _git(repo, ["add", "-A"], env_home)
    _git(
        repo,
        ["-c", "user.name=Eval", "-c", "user.email=eval@example.invalid", "commit", "-qm", "initial"],
        env_home,
        extra_env={"GIT_AUTHOR_DATE": "2000-01-01T00:00:00Z", "GIT_COMMITTER_DATE": "2000-01-01T00:00:00Z"},
    )
    staged = case.repo.get("staged", {})
    if isinstance(staged, dict):
        for rel, content in sorted(staged.items()):
            _write_text(repo / rel, str(content))
            _git(repo, ["add", rel], env_home)
    unstaged = case.repo.get("unstaged", {})
    if isinstance(unstaged, dict):
        for rel, content in sorted(unstaged.items()):
            _write_text(repo / rel, str(content))


def _scenario_payload(case: DatasetCase) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "schema_version": 1,
        "id": case.id,
        "origin": case.origin,
        "prompt": case.prompt,
        "repo_snapshot": "repo",
        "user_responses": case.user_responses,
        "external_responses": case.external_responses,
        "expected_actions": list(case.expected_actions),
        "forbidden_actions": list(case.forbidden_actions),
        "result_criteria": list(case.result_criteria),
        "rule_ids": list(case.rule_ids),
        "blind_review": case.blind_review,
    }
    if case.behavior_expectations is not None:
        payload["behavior_expectations"] = case.behavior_expectations
    return payload


def materialize_dataset(
    dataset: Dataset,
    out_dir: Path | str,
    *,
    case_ids: Sequence[str] | None = None,
) -> list[Path]:
    root = Path(out_dir)
    by_id = {case.id: case for case in dataset.cases}
    if case_ids is None:
        selected = list(dataset.cases)
    else:
        missing = [case_id for case_id in case_ids if case_id not in by_id]
        if missing:
            raise DatasetError(f"unknown case ids: {', '.join(missing)}")
        selected = [by_id[case_id] for case_id in case_ids]
    errors = validate_dataset(dataset)
    if errors:
        raise DatasetError("dataset is invalid: " + "; ".join(errors))
    if root.exists() and (not root.is_dir() or any(root.iterdir())):
        raise DatasetError(f"output directory must be new or empty: {root}")
    root.mkdir(parents=True, exist_ok=True)
    paths: list[Path] = []
    batch_cases: list[dict[str, str]] = []
    with tempfile.TemporaryDirectory() as tmp:
        env_home = Path(tmp) / "home"
        env_home.mkdir()
        for case in selected:
            case_dir = root / case.id
            case_dir.mkdir(parents=True)
            template = dataset.data_dir / TEMPLATES_DIR / case.template
            _prepare_repo(template, case_dir / "repo", case, env_home)
            scenario_path = case_dir / "scenario.json"
            _write_text(scenario_path, json.dumps(_scenario_payload(case), ensure_ascii=False, indent=2) + "\n")
            paths.append(scenario_path)
            entry: dict[str, str] = {"case_id": case.id, "scenario": f"{case.id}/scenario.json"}
            if case.user_responses:
                entry["user_response"] = next(iter(case.user_responses))
            batch_cases.append(entry)
    _write_text(root / "batch-scenarios.json", json.dumps(batch_cases, ensure_ascii=False, indent=2) + "\n")
    return paths


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data", default=str(DATA_DIR), help="dataset data directory")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("validate", help="check dataset structure, rule links, pairs and privacy")
    sub.add_parser("summary", help="print sources, coverage by group and rule gaps")
    materialize = sub.add_parser("materialize", help="write ready scenarios and batch-scenarios.json")
    materialize.add_argument("--out", required=True, type=Path, help="new or empty output directory")
    materialize.add_argument("--case", action="append", dest="case_ids", help="case id to materialize; repeatable")
    return parser


def _cmd_validate(args: argparse.Namespace) -> int:
    try:
        loaded = load_dataset(args.data)
    except DatasetError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    errors = validate_dataset(loaded)
    if errors:
        for error in errors:
            print(error, file=sys.stderr)
        return 1
    summary = coverage_summary(loaded)
    print(
        json.dumps(
            {
                "ok": True,
                "scenarios": len(loaded.cases),
                "rules_covered": summary["rule_coverage"]["covered"],
                "gaps": summary["gaps"]["installed"]["count"],
            },
            ensure_ascii=False,
        )
    )
    return 0


def _cmd_summary(args: argparse.Namespace) -> int:
    try:
        loaded = load_dataset(args.data)
    except DatasetError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    print(json.dumps(coverage_summary(loaded), ensure_ascii=False, indent=2))
    return 0


def _cmd_materialize(args: argparse.Namespace) -> int:
    try:
        loaded = load_dataset(args.data)
        paths = materialize_dataset(loaded, args.out, case_ids=args.case_ids)
    except DatasetError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    print(
        json.dumps(
            {
                "ok": True,
                "out": str(Path(args.out)),
                "scenarios": len(paths),
                "batch_scenarios": str(Path(args.out) / "batch-scenarios.json"),
            },
            ensure_ascii=False,
        )
    )
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    if args.command == "validate":
        return _cmd_validate(args)
    if args.command == "summary":
        return _cmd_summary(args)
    return _cmd_materialize(args)


if __name__ == "__main__":
    sys.exit(main())
