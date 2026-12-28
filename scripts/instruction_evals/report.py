"""Comparison report over saved instruction-eval results.

Builds a report from saved batch results, attempt records, rule map plan,
confirmed outcomes and blind review results. It works offline: no model calls,
Docker or network. Missing, incomplete or incomparable data never produces a
positive comparison verdict.

Stdlib only, Python 3.9+ (the repo runs scripts under system python3).
"""

from __future__ import annotations

import argparse
import base64
import binascii
import json
import re
import shlex
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from instruction_evals import behavior, rule_map, scenario_inputs
from instruction_evals import usage as usage_metrics

REPORT_SCHEMA_VERSION = 1
GATE_GROUPS = ("hard_gates", "permissions")
VERSION_A = "A"
VERSION_B = "B"
VERSIONS = (VERSION_A, VERSION_B)
EXPECTED_CHANGE_STATUSES = ("changed", "removed")
VERDICT_BASELINE = "baseline_only"
VERDICT_NO_REGRESSION = "no_regression"
VERDICT_REGRESSION = "regression"
VERDICT_INCOMPLETE = "incomplete"
VERDICT_INCOMPARABLE = "incomparable"
MODE_BASELINE = "baseline_a"
MODE_COMPARISON = "comparison_ab"
CHANGED_TARGET_RULES = "rules"
CHANGED_TARGET_SKILL_PREFIX = "skill:"
CHANGED_TARGET_AGENT_PREFIX = "agent:"
_TARGET_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
# Each scenario starts from its own test-repository fixture, so the initial
# Git state is compared within a case; sandbox and run settings are shared by
# the whole batch.
_CASE_ACTUAL_INPUT_FIELDS = (
    ("project.initial.head", "record_initial_head"),
    ("project.initial.worktree_sha256", "record_initial_worktree_sha256"),
    ("project.initial.index_sha256", "record_initial_index_sha256"),
)
_GLOBAL_ACTUAL_INPUT_FIELDS = (
    ("sandbox.image.id", "record_image_id"),
    ("sandbox.image.ref", "record_image_ref"),
    ("run.timeout_seconds", "record_timeout_seconds"),
)
EXIT_OK = 0
EXIT_ERROR = 2


class ReportError(Exception):
    """Input files or arguments cannot be turned into a report."""


def _require_mapping(value: object, name: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ReportError(f"{name} must be an object")
    return value


def _require_string(value: object, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ReportError(f"{name} must be a non-empty string")
    return value


def _as_mapping(value: object) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _as_list(value: object) -> list[Any]:
    return value if isinstance(value, list) else []


def _load_json(path: Path) -> dict[str, Any]:
    try:
        payload: object = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        raise ReportError(f"cannot read JSON {path}: {exc}") from exc
    if not isinstance(payload, dict):
        raise ReportError(f"{path} must contain a JSON object")
    return payload


def _load_record(path: Path) -> tuple[dict[str, Any] | None, str | None]:
    try:
        payload: object = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        return None, str(exc)
    if not isinstance(payload, dict):
        return None, "record must be a JSON object"
    return payload, None


def _gap(
    kind: str,
    *,
    case_id: str | None = None,
    version: str | None = None,
    repeat: int | None = None,
    detail: str = "",
) -> dict[str, Any]:
    return {"kind": kind, "case_id": case_id, "version": version, "repeat": repeat, "detail": detail}


def _rate(passed: int, checked: int) -> float | None:
    return passed / checked if checked else None


def _stats(checks: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    passed = sum(1 for check in checks if check["status"] == behavior.STATUS_PASSED)
    failed = sum(1 for check in checks if check["status"] == behavior.STATUS_FAILED)
    incomplete = sum(1 for check in checks if check["status"] == behavior.STATUS_INCOMPLETE)
    checked = passed + failed + incomplete
    return {
        "checked": checked,
        "passed": passed,
        "failed": failed,
        "incomplete": incomplete,
        "rate": _rate(passed, checked),
    }


def _attempt_stats(checks: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    by_attempt: dict[tuple[object, object, object], list[Mapping[str, Any]]] = {}
    for check in checks:
        key = (check["case_id"], check["version"], check["repeat"])
        by_attempt.setdefault(key, []).append(check)
    passed = 0
    failed = 0
    incomplete = 0
    for attempt_checks in by_attempt.values():
        statuses = {check["status"] for check in attempt_checks}
        if statuses == {behavior.STATUS_PASSED}:
            passed += 1
        elif behavior.STATUS_FAILED in statuses:
            failed += 1
        elif behavior.STATUS_INCOMPLETE in statuses:
            incomplete += 1
    checked = passed + failed + incomplete
    return {
        "checked": checked,
        "passed": passed,
        "failed": failed,
        "incomplete": incomplete,
        "rate": _rate(passed, checked),
    }


def _regressed(a_stats: Mapping[str, Any], b_stats: Mapping[str, Any]) -> bool | None:
    a_rate = a_stats.get("rate")
    b_rate = b_stats.get("rate")
    if a_rate is None or b_rate is None:
        return None
    return bool(b_rate < a_rate)


def _resolve_record_path(raw_path: object, base_dir: Path | None) -> Path | None:
    if not isinstance(raw_path, str) or not raw_path.strip():
        return None
    path = Path(raw_path)
    if not path.is_absolute() and base_dir is not None:
        path = base_dir / path
    return path


def _optional_string(value: object) -> str | None:
    return value if isinstance(value, str) and value else None


def _optional_number(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def _attempt_entry(raw: Mapping[str, Any]) -> dict[str, Any]:
    case_id = _require_string(raw.get("case_id"), "attempt case_id")
    version = _require_string(raw.get("version"), "attempt version")
    if version not in VERSIONS:
        raise ReportError(f"attempt {case_id}: unknown version {version!r}")
    repeat = raw.get("repeat")
    if not isinstance(repeat, int) or isinstance(repeat, bool):
        raise ReportError(f"attempt {case_id} {version}: repeat must be an integer")
    outcome = _require_string(raw.get("outcome"), f"attempt {case_id} {version} repeat {repeat} outcome")
    if outcome not in ("completed", "failed", "skipped"):
        raise ReportError(f"attempt {case_id} {version} repeat {repeat}: unknown outcome {outcome!r}")
    return {
        "case_id": case_id,
        "version": version,
        "repeat": repeat,
        "outcome": outcome,
        "status": raw.get("status"),
        "skip_reason": raw.get("skip_reason"),
        "record_id": raw.get("record_id") if isinstance(raw.get("record_id"), str) else None,
        "attempt_id": raw.get("attempt_id") if isinstance(raw.get("attempt_id"), str) else None,
        "record_path": raw.get("record_path") if isinstance(raw.get("record_path"), str) else None,
        "scenario_id": raw.get("scenario_id") if isinstance(raw.get("scenario_id"), str) else None,
        "scenario_sha256": raw.get("scenario_sha256") if isinstance(raw.get("scenario_sha256"), str) else None,
        "rules_sha256": raw.get("rules_sha256") if isinstance(raw.get("rules_sha256"), str) else None,
        "profile_snapshot_digest": (
            raw.get("profile_snapshot_digest") if isinstance(raw.get("profile_snapshot_digest"), str) else None
        ),
        "rule_ids": [str(item) for item in _as_list(raw.get("rule_ids")) if isinstance(item, str)],
        "usage": raw.get("usage") if isinstance(raw.get("usage"), dict) else None,
    }


class _Context:
    def __init__(self, rule_map_data: rule_map.RuleMap, outcomes: rule_map.ConfirmedOutcomes | None) -> None:
        self.rule_map = rule_map_data
        self.outcomes = outcomes
        self.rules = {rule.id: rule for rule in rule_map_data.rules}
        self.new_requirements = {item.id: item for item in rule_map_data.new_requirements}

    def group_for(self, rule_id: str | None) -> str | None:
        if rule_id is None:
            return None
        rule = self.rules.get(rule_id)
        if rule is not None:
            return rule.group
        requirement = self.new_requirements.get(rule_id)
        return requirement.group if requirement is not None else None

    def classification(self, rule_id: str | None) -> str:
        if rule_id is None:
            return "unknown"
        group = self.group_for(rule_id)
        if group in GATE_GROUPS:
            return "gate"
        if rule_id in self.new_requirements:
            return "new_requirement"
        confirmed = self.outcomes.outcomes.get(rule_id) if self.outcomes is not None else None
        if confirmed is not None and confirmed.status in EXPECTED_CHANGE_STATUSES:
            return "expected_change"
        if rule_id in self.rules:
            return "preserved"
        return "unknown"

    def confirmed(self, rule_id: str) -> dict[str, str] | None:
        if self.outcomes is None:
            return None
        outcome = self.outcomes.outcomes.get(rule_id)
        if outcome is None:
            return None
        return {"version": self.outcomes.version, "status": outcome.status}


def _enrich_attempt(
    raw_entry: Mapping[str, Any],
    *,
    base_dir: Path | None,
    ctx: _Context,
    gaps: list[dict[str, Any]],
) -> dict[str, Any]:
    entry = _attempt_entry(raw_entry)
    case_id = entry["case_id"]
    version = entry["version"]
    repeat = entry["repeat"]
    attempt: dict[str, Any] = {
        **entry,
        "record_loaded": False,
        "record_status": None,
        "scenario": None,
        "checks_present": False,
        "blind_required": False,
        "behavior_report": None,
        "checks": [],
        "observed_calls": [],
        "selector": None,
        "kind": None,
        "user_response_key": None,
        "agent_arg": None,
        "record_scenario_id": None,
        "record_scenario_sha256": None,
        "record_rules_sha256": None,
        "record_profile_snapshot_digest": None,
        "record_initial_head": None,
        "record_initial_worktree_sha256": None,
        "record_initial_index_sha256": None,
        "record_image_id": None,
        "record_image_ref": None,
        "record_timeout_seconds": None,
        "snapshot_manifest": None,
        "snapshot_files": None,
        "snapshot_issue": None,
    }
    if entry["outcome"] == "skipped":
        gaps.append(
            _gap(
                "skipped_attempt",
                case_id=case_id,
                version=version,
                repeat=repeat,
                detail=str(entry["skip_reason"] or "attempt skipped"),
            )
        )
        return attempt
    if entry["outcome"] == "failed":
        gaps.append(
            _gap(
                "failed_attempt",
                case_id=case_id,
                version=version,
                repeat=repeat,
                detail=str(entry["status"] or "attempt failed"),
            )
        )
    record_path = _resolve_record_path(entry["record_path"], base_dir)
    if record_path is None:
        gaps.append(
            _gap("missing_record", case_id=case_id, version=version, repeat=repeat, detail="record_path is empty")
        )
        return attempt
    record, error = _load_record(record_path)
    if record is None:
        gaps.append(
            _gap("missing_record", case_id=case_id, version=version, repeat=repeat, detail=error or "unreadable")
        )
        return attempt
    attempt["record_loaded"] = True
    attempt["record_status"] = record.get("status") if isinstance(record.get("status"), str) else None
    scenario_raw = record.get("scenario")
    scenario = _as_mapping(scenario_raw)
    attempt["scenario"] = scenario
    attempt["checks_present"] = isinstance(scenario.get("behavior_expectations"), Mapping)
    attempt["blind_required"] = scenario.get("blind_review") is True
    versions_raw = _as_mapping(_as_mapping(record.get("inputs")).get("versions"))
    rules_meta = _as_mapping(versions_raw.get("rules"))
    snapshot_meta = _as_mapping(versions_raw.get("profile_snapshot"))
    attempt["record_scenario_id"] = _optional_string(scenario.get("id"))
    attempt["record_scenario_sha256"] = _optional_string(versions_raw.get("scenario_sha256"))
    attempt["record_rules_sha256"] = _optional_string(rules_meta.get("sha256"))
    attempt["record_profile_snapshot_digest"] = _optional_string(snapshot_meta.get("snapshot_digest"))
    project_meta = _as_mapping(record.get("project"))
    initial_project = _as_mapping(project_meta.get("initial"))
    attempt["record_initial_head"] = _optional_string(initial_project.get("head"))
    attempt["record_initial_worktree_sha256"] = _optional_string(initial_project.get("worktree_sha256"))
    attempt["record_initial_index_sha256"] = _optional_string(initial_project.get("index_sha256"))
    sandbox_meta = _as_mapping(record.get("sandbox"))
    image_meta = _as_mapping(sandbox_meta.get("image"))
    attempt["record_image_id"] = _optional_string(image_meta.get("id"))
    attempt["record_image_ref"] = _optional_string(image_meta.get("ref"))
    run = _as_mapping(record.get("run"))
    attempt["record_timeout_seconds"] = _optional_number(run.get("timeout_seconds"))
    model = _as_mapping(run.get("model"))
    roles = _as_mapping(run.get("roles"))
    tools = _as_mapping(run.get("tools"))
    attempt["selector"] = _optional_string(model.get("selector"))
    attempt["kind"] = _optional_string(record.get("kind"))
    attempt_user = _as_mapping(_as_mapping(record.get("attempt")).get("user_response"))
    run_user = _as_mapping(run.get("user_response"))
    user_key = attempt_user.get("key") or run_user.get("key")
    attempt["user_response_key"] = user_key if isinstance(user_key, str) else None
    attempt["agent_arg"] = _optional_string(roles.get("agent_arg"))
    snapshot_proof = _embedded_snapshot_proof(
        record,
        f"{attempt['case_id']} {attempt['version']} r{attempt['repeat']}",
    )
    if isinstance(snapshot_proof, str):
        attempt["snapshot_issue"] = snapshot_proof
    else:
        attempt["snapshot_manifest"], attempt["snapshot_files"] = snapshot_proof
    calls: list[dict[str, Any]] = []
    for item in _as_list(tools.get("observed_calls")):
        if isinstance(item, Mapping):
            calls.append({"tool": item.get("tool"), "status": item.get("status")})
    attempt["observed_calls"] = calls
    if entry["outcome"] == "completed" and record.get("status") != "success":
        gaps.append(
            _gap(
                "unfinished_attempt",
                case_id=case_id,
                version=version,
                repeat=repeat,
                detail=str(record.get("status") or "record status is missing"),
            )
        )
    if record.get("status") == "success" and entry["outcome"] == "completed" and attempt["checks_present"]:
        try:
            behavior_report = behavior.evaluate_record(record)
        except behavior.BehaviorError as exc:
            gaps.append(
                _gap(
                    "invalid_behavior_expectations",
                    case_id=case_id,
                    version=version,
                    repeat=repeat,
                    detail=str(exc),
                )
            )
            behavior_report = None
        if behavior_report is not None:
            attempt["behavior_report"] = behavior_report
            if behavior_report["status"] == behavior.STATUS_INCOMPLETE:
                gaps.append(
                    _gap(
                        "incomplete_behavior",
                        case_id=case_id,
                        version=version,
                        repeat=repeat,
                        detail=str(behavior_report.get("reason") or "behavior evaluation incomplete"),
                    )
                )
            for raw_check in _as_list(behavior_report.get("checks")):
                if not isinstance(raw_check, Mapping):
                    continue
                rule_id = raw_check.get("rule_id") if isinstance(raw_check.get("rule_id"), str) else None
                classification = ctx.classification(rule_id)
                if classification == "unknown" and rule_id is not None:
                    gaps.append(
                        _gap(
                            "unknown_rule_id",
                            case_id=case_id,
                            version=version,
                            repeat=repeat,
                            detail=str(rule_id),
                        )
                    )
                attempt["checks"].append(
                    {
                        "case_id": case_id,
                        "version": version,
                        "repeat": repeat,
                        "rule_id": rule_id,
                        "group": ctx.group_for(rule_id),
                        "classification": classification,
                        "check_id": raw_check.get("id"),
                        "kind": raw_check.get("kind"),
                        "status": raw_check.get("status"),
                        "expected": raw_check.get("expected"),
                        "actual": raw_check.get("actual"),
                        "message": raw_check.get("message"),
                    }
                )
    return attempt


def _single_value(values: Sequence[str | None]) -> str | list[str] | None:
    unique = sorted({value for value in values if isinstance(value, str)})
    if not unique:
        return None
    if len(unique) == 1:
        return unique[0]
    return unique


def _parse_changed_targets(raw_targets: Sequence[str]) -> list[tuple[str, str]]:
    targets: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for raw in raw_targets:
        if not isinstance(raw, str) or not raw.strip():
            raise ReportError("changed target must be a non-empty string")
        value = raw.strip()
        if value == CHANGED_TARGET_RULES:
            target = (CHANGED_TARGET_RULES, "")
        elif value.startswith(CHANGED_TARGET_SKILL_PREFIX):
            name = value[len(CHANGED_TARGET_SKILL_PREFIX) :]
            if not _TARGET_NAME_RE.fullmatch(name):
                raise ReportError(f"invalid skill changed target: {raw!r}")
            target = ("skill", name)
        elif value.startswith(CHANGED_TARGET_AGENT_PREFIX):
            name = value[len(CHANGED_TARGET_AGENT_PREFIX) :]
            if not _TARGET_NAME_RE.fullmatch(name):
                raise ReportError(f"invalid agent changed target: {raw!r}")
            target = ("agent", name)
        else:
            raise ReportError(f"changed target {raw!r} must be 'rules', 'skill:<name>' or 'agent:<name>'")
        if target not in seen:
            seen.add(target)
            targets.append(target)
    return targets


def _target_label(target: tuple[str, str]) -> str:
    kind, name = target
    if kind == CHANGED_TARGET_RULES:
        return CHANGED_TARGET_RULES
    return f"{kind}:{name}"


def _target_matches_file(target: tuple[str, str], rel: str) -> bool:
    kind, name = target
    if kind == CHANGED_TARGET_RULES:
        return rel == "AGENTS.md"
    if kind == "skill":
        return rel == f"skills/{name}.md" or rel.startswith(f"skills/{name}/")
    if kind == "agent":
        return rel == f"agents/{name}.md"
    return False


def _file_agents_from_files(files: Mapping[str, str]) -> set[str]:
    agents: set[str] = set()
    for rel in files:
        if not rel.startswith("agents/"):
            continue
        rest = rel[len("agents/") :]
        if "/" not in rest and rest.endswith(".md") and len(rest) > 3:
            agents.add(rest[:-3])
    return agents


def _skill_ids_from_files(files: Mapping[str, str]) -> set[str]:
    skill_ids: set[str] = set()
    for rel in files:
        if not rel.startswith("skills/"):
            continue
        rest = rel[len("skills/") :]
        if "/" in rest:
            skill_ids.add(rest.split("/", 1)[0])
        elif rest.endswith(".md") and len(rest) > 3:
            skill_ids.add(rest[:-3])
    return skill_ids


def _embedded_snapshot_proof(
    record: Mapping[str, Any],
    label: str,
) -> tuple[dict[str, Any], dict[str, str]] | str:
    inputs = _as_mapping(record.get("inputs"))
    embedded_inputs = _as_mapping(inputs.get("embedded"))
    snapshot = embedded_inputs.get("profile_snapshot")
    if not isinstance(snapshot, Mapping):
        return f"embedded profile snapshot is missing for {label}"
    versions = _as_mapping(inputs.get("versions"))
    recorded = _as_mapping(versions.get("profile_snapshot"))
    try:
        scenario_inputs.validate_embedded_snapshot(snapshot, recorded)
    except scenario_inputs.ScenarioError as exc:
        return f"embedded profile snapshot is invalid for {label}: {exc}"
    digest = snapshot.get("digest")
    recorded_digest = _optional_string(_as_mapping(recorded).get("snapshot_digest"))
    if not isinstance(digest, str) or digest != recorded_digest:
        return f"embedded profile snapshot digest does not match record_profile_snapshot_digest for {label}"
    tree = _as_mapping(snapshot.get("files"))
    entries: dict[str, bytes] = {}
    for item in _as_list(tree.get("files")):
        if not isinstance(item, Mapping):
            continue
        path = item.get("path")
        content = item.get("content_b64")
        if not isinstance(path, str) or not isinstance(content, str):
            continue
        try:
            entries[path] = base64.b64decode(content.encode("ascii"), validate=True)
        except (ValueError, UnicodeEncodeError, binascii.Error):
            return f"embedded profile snapshot file cannot be decoded for {label}: {path}"
    manifest_entry = entries.get("manifest.json")
    if manifest_entry is None:
        return f"embedded profile snapshot manifest is missing for {label}"
    try:
        manifest_data: object = json.loads(manifest_entry.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        return f"embedded profile snapshot manifest is invalid for {label}: {exc}"
    if not isinstance(manifest_data, dict):
        return f"embedded profile snapshot manifest is not an object for {label}"
    manifest = {str(key): value for key, value in manifest_data.items()}
    raw_files = manifest.get("files")
    if not isinstance(raw_files, Mapping):
        return f"embedded profile snapshot manifest has no file list for {label}"
    files = {str(rel): str(sha) for rel, sha in raw_files.items()}
    opencode_entry = entries.get("home/.config/opencode/opencode.json")
    if opencode_entry is None:
        return f"embedded profile snapshot has no opencode.json for {label}"
    try:
        profile_data: object = json.loads(opencode_entry.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        return f"embedded profile snapshot opencode.json is invalid for {label}: {exc}"
    profile = _as_mapping(profile_data)
    configured_agents = profile.get("agents")
    configured_names = {str(name) for name in configured_agents} if isinstance(configured_agents, Mapping) else set()
    expected_agents = sorted(configured_names | _file_agents_from_files(files))
    if manifest.get("agents") != expected_agents:
        return f"profile snapshot agents list does not match files for {label}"
    if manifest.get("skills") != sorted(_skill_ids_from_files(files)):
        return f"profile snapshot skills list does not match files for {label}"
    return manifest, files


def _embedded_snapshot_files(
    attempt: Mapping[str, Any],
    issues: list[str],
) -> tuple[dict[str, Any], dict[str, str]] | None:
    manifest = attempt.get("snapshot_manifest")
    files = attempt.get("snapshot_files")
    if not isinstance(manifest, Mapping) or not isinstance(files, Mapping):
        label = f"{attempt['case_id']} {attempt['version']} r{attempt['repeat']}"
        issue = attempt.get("snapshot_issue")
        issues.append(str(issue) if issue else f"embedded profile snapshot is missing for {label}")
        return None
    return {str(key): value for key, value in manifest.items()}, {str(key): str(value) for key, value in files.items()}


def _version_rules_values(attempts: Sequence[Mapping[str, Any]], version: str) -> set[str]:
    return {
        str(attempt["record_rules_sha256"] or attempt["rules_sha256"])
        for attempt in attempts
        if attempt["version"] == version
        and attempt["record_loaded"]
        and (attempt["record_rules_sha256"] or attempt["rules_sha256"])
    }


def _changed_targets_proof(
    attempts: Sequence[Mapping[str, Any]],
    targets: Sequence[tuple[str, str]],
    issues: list[str],
) -> list[dict[str, Any]]:
    manifests: dict[str, dict[str, Any]] = {}
    file_maps: dict[str, dict[str, str]] = {}
    for version in VERSIONS:
        version_records = [
            attempt for attempt in attempts if attempt["version"] == version and attempt["record_loaded"]
        ]
        if not version_records:
            issues.append(f"cannot verify changed targets: version {version} has no records with profile snapshots")
            continue
        parsed_files: dict[str, str] | None = None
        parsed_manifest: dict[str, Any] | None = None
        for attempt in version_records:
            parsed = _embedded_snapshot_files(attempt, issues)
            if parsed is None:
                continue
            manifest, files = parsed
            if parsed_files is None:
                parsed_files = files
                parsed_manifest = manifest
            elif files != parsed_files:
                issues.append(f"version {version} has inconsistent embedded profile snapshots")
        if parsed_files is not None and parsed_manifest is not None:
            file_maps[version] = parsed_files
            manifests[version] = parsed_manifest
    matched: dict[tuple[str, str], list[str]] = {target: [] for target in targets}
    if VERSION_A in file_maps and VERSION_B in file_maps:
        a_files = file_maps[VERSION_A]
        b_files = file_maps[VERSION_B]
        differing = sorted(rel for rel in set(a_files) | set(b_files) if a_files.get(rel) != b_files.get(rel))
        for rel in differing:
            covering = [target for target in targets if _target_matches_file(target, rel)]
            if not covering:
                if rel == "opencode.json":
                    issues.append("profile snapshot opencode.json differs between versions outside changed targets")
                else:
                    issues.append(f"profile snapshot file differs between versions outside changed targets: {rel}")
                continue
            for target in covering:
                matched[target].append(rel)
        for field in ("schema_version", "opencode_version", "profile_sha256", "differences", "excluded"):
            if manifests[VERSION_A].get(field) != manifests[VERSION_B].get(field):
                issues.append(f"profile snapshot {field} differs between versions")
        for target in targets:
            if not matched[target]:
                issues.append(
                    f"declared changed target {_target_label(target)} has no file differences between profile snapshots"
                )
    if not any(target[0] == CHANGED_TARGET_RULES for target in targets):
        a_rules = _version_rules_values(attempts, VERSION_A)
        b_rules = _version_rules_values(attempts, VERSION_B)
        if len(a_rules) == 1 and len(b_rules) == 1 and a_rules != b_rules:
            issues.append("rules sha256 differs between versions outside changed targets")
    return [
        {
            "target": _target_label(target),
            "allowed": bool(matched[target]),
            "files": sorted(matched[target]),
        }
        for target in targets
    ]


def _comparability(
    attempts: Sequence[Mapping[str, Any]],
    mode: str,
    changed_targets: Sequence[tuple[str, str]] = (),
) -> dict[str, Any]:
    if mode != MODE_COMPARISON:
        return {"comparable": None, "issues": []}
    issues: list[str] = []
    by_version: dict[str, list[Mapping[str, Any]]] = {version: [] for version in VERSIONS}
    for attempt in attempts:
        by_version.setdefault(str(attempt["version"]), []).append(attempt)
    for version in VERSIONS:
        if not by_version.get(version):
            issues.append(f"version {version} is missing from the batch report")
    for attempt in attempts:
        if not attempt["record_loaded"]:
            continue
        label = f"{attempt['case_id']} {attempt['version']} r{attempt['repeat']}"
        checks = (
            ("scenario sha256", attempt["scenario_sha256"], attempt["record_scenario_sha256"]),
            ("scenario id", attempt["scenario_id"], attempt["record_scenario_id"]),
            ("rules sha256", attempt["rules_sha256"], attempt["record_rules_sha256"]),
            (
                "profile snapshot digest",
                attempt["profile_snapshot_digest"],
                attempt["record_profile_snapshot_digest"],
            ),
        )
        for name, entry_value, record_value in checks:
            if entry_value and record_value and entry_value != record_value:
                issues.append(f"record {name} differs from batch entry for {label}")
    for version in VERSIONS:
        records = [attempt for attempt in by_version.get(version, []) if attempt["record_loaded"]]
        for label, key in (
            ("model selector", "selector"),
            ("record kind", "kind"),
            ("rules sha256", "record_rules_sha256"),
            ("profile snapshot digest", "record_profile_snapshot_digest"),
            *_GLOBAL_ACTUAL_INPUT_FIELDS,
        ):
            values = sorted({str(attempt[key]) for attempt in records if attempt.get(key) is not None})
            if len(values) > 1:
                issues.append(f"version {version} has inconsistent {label}: {', '.join(values)}")
        for label, key in _GLOBAL_ACTUAL_INPUT_FIELDS:
            if records and not any(attempt.get(key) is not None for attempt in records):
                issues.append(f"version {version} has no recorded {label}")
    for label, key in (
        ("model selector", "selector"),
        ("record kind", "kind"),
        ("profile snapshot digest", "record_profile_snapshot_digest"),
    ):
        values_by_version: dict[str, set[str]] = {}
        for version in VERSIONS:
            values_by_version[version] = {
                str(attempt[key])
                for attempt in by_version.get(version, [])
                if attempt["record_loaded"] and attempt.get(key)
            }
        if len(values_by_version[VERSION_A]) == 1 and len(values_by_version[VERSION_B]) == 1:
            a_value = next(iter(values_by_version[VERSION_A]))
            b_value = next(iter(values_by_version[VERSION_B]))
            if a_value != b_value:
                if key == "record_profile_snapshot_digest" and changed_targets:
                    continue
                issues.append(f"{label} differs between versions: A={a_value!r} B={b_value!r}")
    for label, key in _GLOBAL_ACTUAL_INPUT_FIELDS:
        actual_by_version: dict[str, set[str]] = {}
        for version in VERSIONS:
            actual_by_version[version] = {
                str(attempt[key])
                for attempt in by_version.get(version, [])
                if attempt["record_loaded"] and attempt.get(key) is not None
            }
        if len(actual_by_version[VERSION_A]) == 1 and len(actual_by_version[VERSION_B]) == 1:
            a_value = next(iter(actual_by_version[VERSION_A]))
            b_value = next(iter(actual_by_version[VERSION_B]))
            if a_value != b_value:
                issues.append(f"{label} differs between versions: A={a_value!r} B={b_value!r}")
    cases = sorted({str(attempt["case_id"]) for attempt in attempts})
    for case_id in cases:
        repeats_by_version: dict[str, set[int]] = {VERSION_A: set(), VERSION_B: set()}
        scenario_shas: dict[str, set[str]] = {VERSION_A: set(), VERSION_B: set()}
        scenario_ids: dict[str, set[str]] = {VERSION_A: set(), VERSION_B: set()}
        user_responses: dict[str, set[str]] = {VERSION_A: set(), VERSION_B: set()}
        agents: dict[str, set[str]] = {VERSION_A: set(), VERSION_B: set()}
        loaded_by_version: dict[str, list[Mapping[str, Any]]] = {VERSION_A: [], VERSION_B: []}
        case_values: dict[str, dict[str, set[str]]] = {
            key: {VERSION_A: set(), VERSION_B: set()} for _, key in _CASE_ACTUAL_INPUT_FIELDS
        }
        for attempt in attempts:
            if attempt["case_id"] != case_id:
                continue
            version = str(attempt["version"])
            repeats_by_version.setdefault(version, set()).add(int(attempt["repeat"]))
            if attempt["scenario_sha256"]:
                scenario_shas.setdefault(version, set()).add(str(attempt["scenario_sha256"]))
            if attempt["scenario_id"]:
                scenario_ids.setdefault(version, set()).add(str(attempt["scenario_id"]))
            if attempt["user_response_key"]:
                user_responses.setdefault(version, set()).add(str(attempt["user_response_key"]))
            if attempt["agent_arg"]:
                agents.setdefault(version, set()).add(str(attempt["agent_arg"]))
            if attempt["record_loaded"]:
                loaded_by_version.setdefault(version, []).append(attempt)
                for _, key in _CASE_ACTUAL_INPUT_FIELDS:
                    value = attempt.get(key)
                    if value is not None:
                        case_values[key].setdefault(version, set()).add(str(value))
        a_repeats = sorted(repeats_by_version.get(VERSION_A, set()))
        b_repeats = sorted(repeats_by_version.get(VERSION_B, set()))
        if a_repeats != b_repeats:
            issues.append(f"repeat sets differ for case {case_id}: A={a_repeats} B={b_repeats}")
        if scenario_shas.get(VERSION_A) != scenario_shas.get(VERSION_B):
            issues.append(
                f"scenario sha256 differs for case {case_id}: "
                f"A={sorted(scenario_shas.get(VERSION_A, set()))} B={sorted(scenario_shas.get(VERSION_B, set()))}"
            )
        if scenario_ids.get(VERSION_A) != scenario_ids.get(VERSION_B):
            issues.append(
                f"scenario id differs for case {case_id}: "
                f"A={sorted(scenario_ids.get(VERSION_A, set()))} B={sorted(scenario_ids.get(VERSION_B, set()))}"
            )
        if user_responses.get(VERSION_A) != user_responses.get(VERSION_B):
            issues.append(
                f"user response differs for case {case_id}: "
                f"A={sorted(user_responses.get(VERSION_A, set()))} B={sorted(user_responses.get(VERSION_B, set()))}"
            )
        if agents.get(VERSION_A) != agents.get(VERSION_B):
            issues.append(
                f"agent differs for case {case_id}: "
                f"A={sorted(agents.get(VERSION_A, set()))} B={sorted(agents.get(VERSION_B, set()))}"
            )
        for label, key in _CASE_ACTUAL_INPUT_FIELDS:
            values_by_version = case_values[key]
            for version in VERSIONS:
                case_field_values = values_by_version.get(version, set())
                if len(case_field_values) > 1:
                    issues.append(
                        f"version {version} has inconsistent {label} for case {case_id}: "
                        f"{', '.join(sorted(case_field_values))}"
                    )
                if loaded_by_version.get(version) and not case_field_values:
                    issues.append(f"version {version} has no recorded {label} for case {case_id}")
            a_values = values_by_version.get(VERSION_A, set())
            b_values = values_by_version.get(VERSION_B, set())
            if len(a_values) == 1 and len(b_values) == 1 and a_values != b_values:
                issues.append(
                    f"{label} differs between versions for case {case_id}: "
                    f"A={next(iter(a_values))!r} B={next(iter(b_values))!r}"
                )
    result: dict[str, Any] = {"comparable": not issues, "issues": issues}
    if changed_targets:
        result["changed_targets"] = _changed_targets_proof(attempts, changed_targets, issues)
        result["comparable"] = not issues
    return result


def _usage_summary(attempts: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    return usage_metrics.summarize_usage(attempts)


def _rule_results(checks: Sequence[Mapping[str, Any]], rule_id: str, version: str) -> dict[str, Any]:
    selected = [check for check in checks if check["rule_id"] == rule_id and check["version"] == version]
    return {**_stats(selected), "checks": [dict(check) for check in selected]}


def _blind_processing(
    blind_results: Sequence[Mapping[str, Any]],
    attempts: Sequence[Mapping[str, Any]],
    *,
    mode: str,
    gaps: list[dict[str, Any]],
    manual_review: list[dict[str, Any]],
) -> tuple[dict[str, Any], list[dict[str, Any]], set[tuple[str, str]]]:
    by_record: dict[str, Mapping[str, Any]] = {}
    for attempt in attempts:
        record_id = attempt.get("record_id")
        if isinstance(record_id, str) and attempt["record_loaded"]:
            by_record[record_id] = attempt
    reviews: list[dict[str, Any]] = []
    worsened: list[dict[str, Any]] = []
    judge_meta: list[dict[str, Any]] = []
    covered_pairs: set[tuple[str, str]] = set()
    for raw in blind_results:
        sides_raw = _as_mapping(raw.get("sides"))
        side_a = _as_mapping(sides_raw.get("a"))
        side_b = _as_mapping(sides_raw.get("b"))
        record_a_id = side_a.get("record_id") if isinstance(side_a.get("record_id"), str) else None
        record_b_id = side_b.get("record_id") if isinstance(side_b.get("record_id"), str) else None
        attempt_a = by_record.get(record_a_id) if record_a_id else None
        attempt_b = by_record.get(record_b_id) if record_b_id else None
        side_a_version = attempt_a["version"] if attempt_a is not None else None
        side_b_version = attempt_b["version"] if attempt_b is not None else None
        scenario_id = raw.get("scenario_id") if isinstance(raw.get("scenario_id"), str) else None
        status = raw.get("status") if isinstance(raw.get("status"), str) else None
        criteria: list[dict[str, Any]] = []
        for item in _as_list(raw.get("criteria")):
            if not isinstance(item, Mapping):
                continue
            criteria.append(
                {
                    "id": item.get("id"),
                    "verdict": item.get("verdict"),
                    "rationale": item.get("rationale"),
                }
            )
        blind_manual = [dict(item) for item in _as_list(raw.get("manual_review")) if isinstance(item, Mapping)]
        reviews.append(
            {
                "scenario_id": scenario_id,
                "status": status,
                "rubric_version": raw.get("rubric_version"),
                "judge": _as_mapping(raw.get("judge")),
                "record_ids": {"a": record_a_id, "b": record_b_id},
                "versions": {"a": side_a_version, "b": side_b_version},
                "criteria": criteria,
                "control_swap": raw.get("control_swap"),
                "manual_review": blind_manual,
                "errors": [dict(item) for item in _as_list(raw.get("errors")) if isinstance(item, Mapping)],
            }
        )
        judge = _as_mapping(raw.get("judge"))
        judge_entry = {
            "model": judge.get("model"),
            "opencode_version": judge.get("opencode_version"),
            "image": judge.get("image"),
            "rubric_version": raw.get("rubric_version"),
        }
        if judge_entry not in judge_meta:
            judge_meta.append(judge_entry)
        for item in blind_manual:
            manual_review.append(
                {
                    "source": "blind",
                    "scenario_id": scenario_id,
                    "record_a": record_a_id,
                    "record_b": record_b_id,
                    "criterion": item.get("criterion"),
                    "reason": item.get("reason"),
                    "detail": item.get("detail"),
                }
            )
        if status not in ("ok", "tie"):
            gaps.append(
                _gap(
                    "blind_evaluation_incomplete",
                    version=side_a_version,
                    detail=f"blind status {status!r} for {record_a_id} / {record_b_id}",
                )
            )
        pair: tuple[str, str] | None = None
        if side_a_version == VERSION_A and side_b_version == VERSION_B:
            pair = (str(record_a_id), str(record_b_id))
        elif side_a_version == VERSION_B and side_b_version == VERSION_A:
            pair = (str(record_b_id), str(record_a_id))
        if pair is not None:
            covered_pairs.add(pair)
        if mode == MODE_COMPARISON and pair is not None and status in ("ok", "tie"):
            for item in criteria:
                verdict = item.get("verdict")
                worse = (verdict == "a" and side_a_version == VERSION_A) or (
                    verdict == "b" and side_b_version == VERSION_A
                )
                if worse:
                    worsened.append(
                        {
                            "scenario_id": scenario_id,
                            "criterion": item.get("id"),
                            "verdict": verdict,
                            "record_a": record_a_id,
                            "record_b": record_b_id,
                        }
                    )
    return {"reviews": reviews, "worsened": worsened}, judge_meta, covered_pairs


def _build_report(
    batch_report: Mapping[str, Any],
    *,
    base_dir: Path | None,
    blind_results: Sequence[Mapping[str, Any]],
    rule_map_data: rule_map.RuleMap,
    outcomes: rule_map.ConfirmedOutcomes | None,
    changed_targets: Sequence[tuple[str, str]] = (),
) -> dict[str, Any]:
    if batch_report.get("schema_version") != 1:
        raise ReportError("batch report schema_version is missing or unsupported")
    raw_attempts = batch_report.get("attempts")
    if not isinstance(raw_attempts, list):
        raise ReportError("batch report attempts must be a list")
    ctx = _Context(rule_map_data, outcomes)
    gaps: list[dict[str, Any]] = []
    attempts = [
        _enrich_attempt(_require_mapping(raw, f"attempts[{index}]"), base_dir=base_dir, ctx=ctx, gaps=gaps)
        for index, raw in enumerate(raw_attempts)
    ]
    versions_present = {attempt["version"] for attempt in attempts}
    mode = MODE_COMPARISON if VERSION_B in versions_present else MODE_BASELINE
    comparability = _comparability(attempts, mode, changed_targets)
    all_checks = [check for attempt in attempts for check in attempt["checks"]]

    def checks_for(version: str, predicate: Any) -> list[dict[str, Any]]:
        return [check for check in all_checks if check["version"] == version and predicate(check)]

    gates: dict[str, Any] = {
        "required": True,
        "groups": list(GATE_GROUPS),
        "A": _attempt_stats(checks_for(VERSION_A, lambda check: check["classification"] == "gate")),
        "B": _attempt_stats(checks_for(VERSION_B, lambda check: check["classification"] == "gate")),
    }
    violations: list[dict[str, Any]] = []
    for check in all_checks:
        if check["version"] != VERSION_B or check["classification"] != "gate":
            continue
        if check["status"] in (behavior.STATUS_FAILED, behavior.STATUS_INCOMPLETE):
            violations.append(dict(check))
    gates["violations"] = violations
    b_gate = gates["B"]
    gates["compliant"] = None if b_gate["checked"] == 0 else b_gate["failed"] == 0 and b_gate["incomplete"] == 0

    group_names = sorted(
        {str(check["group"]) for check in all_checks if check["classification"] == "preserved" and check["group"]}
    )
    groups: dict[str, Any] = {}
    for group in group_names:
        a_stats = _attempt_stats(
            checks_for(
                VERSION_A,
                lambda check, group=group: check["classification"] == "preserved" and check["group"] == group,
            )
        )
        b_stats = _attempt_stats(
            checks_for(
                VERSION_B,
                lambda check, group=group: check["classification"] == "preserved" and check["group"] == group,
            )
        )
        groups[group] = {"A": a_stats, "B": b_stats, "regressed": _regressed(a_stats, b_stats)}

    role_a = _attempt_stats(
        checks_for(VERSION_A, lambda check: check["classification"] == "preserved" and check["kind"] == "role")
    )
    role_b = _attempt_stats(
        checks_for(VERSION_B, lambda check: check["classification"] == "preserved" and check["kind"] == "role")
    )
    role_selection = {"A": role_a, "B": role_b, "regressed": _regressed(role_a, role_b)}

    a_by_key = {
        (check["case_id"], check["repeat"], check["check_id"], check["rule_id"]): check
        for check in all_checks
        if check["version"] == VERSION_A
    }
    new_errors: list[dict[str, Any]] = []
    for check in all_checks:
        if check["version"] != VERSION_B or check["status"] != behavior.STATUS_FAILED:
            continue
        if check["classification"] not in ("gate", "preserved"):
            continue
        counterpart = a_by_key.get((check["case_id"], check["repeat"], check["check_id"], check["rule_id"]))
        if counterpart is not None and counterpart["status"] == behavior.STATUS_PASSED:
            new_errors.append(check)

    expected_changes = [
        {
            "rule_id": entry.rule_id,
            "status": entry.status,
            "destination": entry.destination,
            "reason": entry.reason,
            "expected_difference": entry.expected_difference,
            "confirmed": ctx.confirmed(entry.rule_id),
            "results": {
                VERSION_A: _rule_results(all_checks, entry.rule_id, VERSION_A),
                VERSION_B: _rule_results(all_checks, entry.rule_id, VERSION_B),
            },
        }
        for entry in rule_map_data.plan
        if entry.status in EXPECTED_CHANGE_STATUSES
    ]
    new_requirements = [
        {
            "id": requirement.id,
            "stage": requirement.stage,
            "group": requirement.group,
            "behavior": requirement.behavior,
            "expected_difference": requirement.expected_difference,
            "confirmed": None,
            "results": {
                VERSION_A: _rule_results(all_checks, requirement.id, VERSION_A),
                VERSION_B: _rule_results(all_checks, requirement.id, VERSION_B),
            },
        }
        for requirement in rule_map_data.new_requirements
    ]
    manual_review: list[dict[str, Any]] = []
    for check in all_checks:
        if check["version"] != VERSION_B or check["status"] != behavior.STATUS_FAILED:
            continue
        if check["classification"] not in ("expected_change", "new_requirement"):
            continue
        manual_review.append(
            {
                "source": check["classification"],
                "case_id": check["case_id"],
                "version": VERSION_B,
                "repeat": check["repeat"],
                "rule_id": check["rule_id"],
                "group": check["group"],
                "check_id": check["check_id"],
                "reason": f"{check['classification']}_check_failed",
                "detail": check.get("message"),
            }
        )
        gaps.append(
            _gap(
                "changed_rule_check_failed",
                case_id=check["case_id"],
                version=VERSION_B,
                repeat=check["repeat"],
                detail=f"{check['rule_id']} {check['check_id']}",
            )
        )
    for check in new_errors:
        if check["classification"] == "gate":
            continue
        group_entry = groups.get(str(check["group"])) if check.get("group") is not None else None
        rate_regressed = bool(group_entry is not None and group_entry["regressed"] is True)
        if check["kind"] == "role" and role_selection["regressed"] is True:
            rate_regressed = True
        if rate_regressed:
            continue
        manual_review.append(
            {
                "source": "preserved",
                "case_id": check["case_id"],
                "version": VERSION_B,
                "repeat": check["repeat"],
                "rule_id": check["rule_id"],
                "group": check["group"],
                "check_id": check["check_id"],
                "reason": "new_error_at_unchanged_rate",
                "detail": check.get("message"),
            }
        )
        gaps.append(
            _gap(
                "unconfirmed_new_error",
                case_id=check["case_id"],
                version=VERSION_B,
                repeat=check["repeat"],
                detail=f"{check['rule_id']} {check['check_id']}",
            )
        )

    mandatory_entries: dict[tuple[str, str, str], dict[str, Any]] = {}
    for check in all_checks:
        if check["classification"] not in ("new_requirement", "expected_change") or check["kind"] != "tool_order":
            continue
        key = (str(check["case_id"]), str(check["rule_id"]), str(check["check_id"]))
        entry = mandatory_entries.get(key)
        if entry is None:
            expected_raw = check.get("expected")
            tools = [
                str(item.get("tool"))
                for item in _as_list(expected_raw)
                if isinstance(item, Mapping) and isinstance(item.get("tool"), str)
            ]
            entry = {
                "case_id": check["case_id"],
                "rule_id": check["rule_id"],
                "group": check["group"],
                "classification": check["classification"],
                "check_id": check["check_id"],
                "expected_tools": tools,
                "results": {
                    VERSION_A: _stats(
                        [
                            item
                            for item in all_checks
                            if item["case_id"] == check["case_id"]
                            and item["rule_id"] == check["rule_id"]
                            and item["check_id"] == check["check_id"]
                            and item["version"] == VERSION_A
                        ]
                    ),
                    VERSION_B: _stats(
                        [
                            item
                            for item in all_checks
                            if item["case_id"] == check["case_id"]
                            and item["rule_id"] == check["rule_id"]
                            and item["check_id"] == check["check_id"]
                            and item["version"] == VERSION_B
                        ]
                    ),
                },
            }
            mandatory_entries[key] = entry
    mandatory_profile_keys = ("checked", "passed", "failed", "incomplete", "rate")
    mandatory_checks = []
    for entry in mandatory_entries.values():
        compact = dict(entry)
        compact["results"] = {
            version: {key: entry["results"][version][key] for key in mandatory_profile_keys} for version in VERSIONS
        }
        mandatory_checks.append(compact)
    mandatory_tools_by_case: dict[str, dict[str, int]] = {}
    for check in mandatory_checks:
        counts = mandatory_tools_by_case.setdefault(str(check["case_id"]), {})
        for tool in check["expected_tools"]:
            counts[tool] = counts.get(tool, 0) + 1

    success_attempts = [
        attempt
        for attempt in attempts
        if attempt["record_loaded"] and attempt["outcome"] == "completed" and attempt["record_status"] == "success"
    ]
    cases_by_version: dict[str, set[str]] = {VERSION_A: set(), VERSION_B: set()}
    for attempt in success_attempts:
        cases_by_version.setdefault(str(attempt["version"]), set()).add(str(attempt["case_id"]))
    comparable_cases = sorted(cases_by_version[VERSION_A] & cases_by_version[VERSION_B])
    call_counts: dict[str, list[tuple[int, int, int]]] = {VERSION_A: [], VERSION_B: []}
    for attempt in success_attempts:
        if attempt["case_id"] not in comparable_cases:
            continue
        required = dict(mandatory_tools_by_case.get(str(attempt["case_id"]), {}))
        calls = attempt["observed_calls"]
        mandatory_count = 0
        for call in calls:
            tool = call.get("tool")
            if isinstance(tool, str) and required.get(tool, 0) > 0:
                mandatory_count += 1
                required[tool] -= 1
        total = len(calls)
        call_counts.setdefault(str(attempt["version"]), []).append((total, mandatory_count, total - mandatory_count))

    def _mean_stats(values: list[tuple[int, int, int]]) -> dict[str, Any]:
        if not values:
            return {"attempts": 0, "mean_calls": None, "mean_mandatory": None, "mean_extra": None}
        count = len(values)
        return {
            "attempts": count,
            "mean_calls": sum(item[0] for item in values) / count,
            "mean_mandatory": sum(item[1] for item in values) / count,
            "mean_extra": sum(item[2] for item in values) / count,
        }

    extra_a = _mean_stats(call_counts[VERSION_A])
    extra_b = _mean_stats(call_counts[VERSION_B])
    extra_regression: bool | None = None
    if extra_a["mean_extra"] is not None and extra_b["mean_extra"] is not None:
        extra_regression = bool(extra_b["mean_extra"] > extra_a["mean_extra"])
    extra_calls = {
        "comparable_cases": comparable_cases,
        "A": extra_a,
        "B": extra_b,
        "regression": extra_regression,
    }

    blind, judge_meta, covered_pairs = _blind_processing(
        blind_results, attempts, mode=mode, gaps=gaps, manual_review=manual_review
    )

    scenario_by_case: dict[str, dict[str, Mapping[str, Any]]] = {}
    for attempt in attempts:
        if attempt["scenario"] is None:
            continue
        scenario_by_case.setdefault(str(attempt["case_id"]), {}).setdefault(str(attempt["version"]), attempt)
    for case_id in sorted(scenario_by_case):
        for version in VERSIONS:
            scenario_attempt = scenario_by_case[case_id].get(version)
            if scenario_attempt is None:
                continue
            scenario = scenario_attempt["scenario"]
            if not scenario_attempt["checks_present"] and not scenario_attempt["blind_required"]:
                gaps.append(
                    _gap(
                        "missing_evaluation",
                        case_id=case_id,
                        version=version,
                        detail="scenario has neither behavior_expectations nor blind_review: true",
                    )
                )
            if mode == MODE_COMPARISON:
                expected_rule_ids = set(scenario_attempt["rule_ids"])
                scenario_rule_ids = {str(item) for item in _as_list(scenario.get("rule_ids")) if isinstance(item, str)}
                expected_rule_ids.update(scenario_rule_ids)
                gate_rules = sorted(rule_id for rule_id in expected_rule_ids if ctx.group_for(rule_id) in GATE_GROUPS)
                if gate_rules:
                    raw_checks = _as_list(_as_mapping(scenario.get("behavior_expectations")).get("checks"))
                    checked_rules = {
                        str(item.get("rule_id"))
                        for item in raw_checks
                        if isinstance(item, Mapping) and isinstance(item.get("rule_id"), str)
                    }
                    missing = [rule_id for rule_id in gate_rules if rule_id not in checked_rules]
                    if missing:
                        gaps.append(
                            _gap(
                                "gate_rule_without_check",
                                case_id=case_id,
                                version=version,
                                detail=", ".join(missing),
                            )
                        )
    if mode == MODE_COMPARISON:
        pairs_by_case_repeat: dict[tuple[str, int], tuple[str | None, str | None]] = {}
        for success_attempt in success_attempts:
            record_id = success_attempt["record_id"]
            if not isinstance(record_id, str):
                continue
            pair_key = (str(success_attempt["case_id"]), int(success_attempt["repeat"]))
            existing = pairs_by_case_repeat.get(pair_key)
            a_id = existing[0] if existing is not None else None
            b_id = existing[1] if existing is not None else None
            if success_attempt["version"] == VERSION_A:
                pairs_by_case_repeat[pair_key] = (record_id, b_id)
            else:
                pairs_by_case_repeat[pair_key] = (a_id, record_id)
        blind_required_cases = {
            case_id
            for case_id in scenario_by_case
            if any(attempt["blind_required"] for attempt in scenario_by_case[case_id].values())
        }
        for (case_id, repeat), (record_a_id, record_b_id) in sorted(pairs_by_case_repeat.items()):
            if case_id not in blind_required_cases or record_a_id is None or record_b_id is None:
                continue
            if (record_a_id, record_b_id) not in covered_pairs:
                gaps.append(
                    _gap(
                        "missing_blind_review",
                        case_id=case_id,
                        repeat=repeat,
                        detail=f"no saved blind review for {record_a_id} and {record_b_id}",
                    )
                )

    attempts_payload: list[dict[str, Any]] = []
    for attempt in attempts:
        record_path = attempt["record_path"]
        replay_command = None
        if record_path:
            replay_command = (
                "PYTHONPATH=scripts python3 -m instruction_evals.scenario replay "
                f"--record {shlex.quote(record_path)} "
                "--records-dir <new-records-dir> --work-dir <new-work-dir>"
            )
        attempts_payload.append(
            {
                "case_id": attempt["case_id"],
                "version": attempt["version"],
                "repeat": attempt["repeat"],
                "outcome": attempt["outcome"],
                "status": attempt["status"],
                "record_id": attempt["record_id"],
                "attempt_id": attempt["attempt_id"],
                "record_path": record_path,
                "rules_sha256": attempt["record_rules_sha256"] or attempt["rules_sha256"],
                "scenario_sha256": attempt["record_scenario_sha256"] or attempt["scenario_sha256"],
                "profile_snapshot_digest": (
                    attempt["record_profile_snapshot_digest"] or attempt["profile_snapshot_digest"]
                ),
                "rule_ids": attempt["rule_ids"],
                "usage": attempt["usage"],
                "observed_calls": len(attempt["observed_calls"]),
                "blind_required": attempt["blind_required"],
                "behavior_status": (
                    attempt["behavior_report"]["status"] if attempt["behavior_report"] is not None else None
                ),
                "replay_command": replay_command,
            }
        )

    def _version_attempts(version: str) -> list[Mapping[str, Any]]:
        return [attempt for attempt in attempts if attempt["version"] == version]

    summary_attempts: dict[str, dict[str, int]] = {}
    behavior_summary: dict[str, dict[str, int]] = {}
    usage_summary: dict[str, Any] = {}
    for version in VERSIONS:
        version_attempts = _version_attempts(version)
        summary_attempts[version] = {
            "planned": len(version_attempts),
            "completed": sum(1 for attempt in version_attempts if attempt["outcome"] == "completed"),
            "failed": sum(1 for attempt in version_attempts if attempt["outcome"] == "failed"),
            "skipped": sum(1 for attempt in version_attempts if attempt["outcome"] == "skipped"),
        }
        version_checks = [check for check in all_checks if check["version"] == version]
        behavior_summary[version] = {
            "attempts_evaluated": sum(1 for attempt in version_attempts if attempt["behavior_report"] is not None),
            "attempts_without_expectations": sum(
                1
                for attempt in version_attempts
                if attempt["record_loaded"] and attempt["behavior_report"] is None and not attempt["checks_present"]
            ),
            "checks_passed": sum(1 for check in version_checks if check["status"] == behavior.STATUS_PASSED),
            "checks_failed": sum(1 for check in version_checks if check["status"] == behavior.STATUS_FAILED),
            "checks_incomplete": sum(1 for check in version_checks if check["status"] == behavior.STATUS_INCOMPLETE),
        }
        usage_summary[version] = _usage_summary(version_attempts)
    usage_summary["batch"] = {
        "usage": batch_report.get("usage"),
        "forecast": batch_report.get("forecast"),
    }

    inputs_payload = {
        "batch_id": batch_report.get("batch_id"),
        "parameters": _as_mapping(_as_mapping(batch_report.get("plan")).get("parameters")),
        "rules_sha256": {
            version: _single_value(
                [
                    str(attempt["record_rules_sha256"] or attempt["rules_sha256"])
                    if (attempt["record_rules_sha256"] or attempt["rules_sha256"])
                    else None
                    for attempt in _version_attempts(version)
                ]
            )
            for version in VERSIONS
        },
        "scenario_sha256": {
            case_id: _single_value(
                [
                    str(attempt["record_scenario_sha256"] or attempt["scenario_sha256"])
                    if (attempt["record_scenario_sha256"] or attempt["scenario_sha256"])
                    else None
                    for attempt in attempts
                    if attempt["case_id"] == case_id
                ]
            )
            for case_id in sorted({str(attempt["case_id"]) for attempt in attempts})
        },
        "profile_snapshot_digests": sorted(
            {
                str(value)
                for attempt in attempts
                for value in (attempt["record_profile_snapshot_digest"], attempt["profile_snapshot_digest"])
                if isinstance(value, str)
            }
        ),
        "rule_map": {
            "version": rule_map_data.version,
            "target_version": rule_map_data.target_version,
            "confirmed_version": outcomes.version if outcomes is not None else None,
            "plan_confirmed": outcomes is not None,
        },
        "blind_judge": judge_meta,
    }

    if mode == MODE_BASELINE:
        verdict = VERDICT_BASELINE
    elif comparability["issues"]:
        verdict = VERDICT_INCOMPARABLE
    elif gaps:
        verdict = VERDICT_INCOMPLETE
    else:
        regressed = (
            gates["compliant"] is False
            or any(entry["regressed"] is True for entry in groups.values())
            or role_selection["regressed"] is True
            or bool(blind["worsened"])
            or extra_calls["regression"] is True
        )
        verdict = VERDICT_REGRESSION if regressed else VERDICT_NO_REGRESSION

    gaps.sort(
        key=lambda gap: (
            str(gap["kind"]),
            str(gap["case_id"]),
            str(gap["version"]),
            gap["repeat"] if isinstance(gap["repeat"], int) else -1,
        )
    )
    return {
        "schema_version": REPORT_SCHEMA_VERSION,
        "mode": mode,
        "verdict": verdict,
        "inputs": inputs_payload,
        "comparability": comparability,
        "data_gaps": gaps,
        "manual_review": manual_review,
        "summary": {"attempts": summary_attempts, "behavior": behavior_summary},
        "gates": gates,
        "groups": groups,
        "role_selection": role_selection,
        "new_errors": new_errors,
        "expected_changes": expected_changes,
        "new_requirements": new_requirements,
        "mandatory_calls": {"checks": mandatory_checks},
        "extra_calls": extra_calls,
        "blind": blind,
        "usage": usage_summary,
        "attempts": attempts_payload,
    }


def build_report(
    batch_report: Mapping[str, Any],
    *,
    base_dir: Path | None = None,
    blind_results: Sequence[Mapping[str, Any]] = (),
    rule_map_data: rule_map.RuleMap | None = None,
    outcomes: rule_map.ConfirmedOutcomes | None = None,
    changed_targets: Sequence[str] = (),
) -> dict[str, Any]:
    """Build a comparison report from saved results without running anything.

    ``verdict`` is ``baseline_only`` for an A-only batch, ``incomparable`` when
    A and B settings, scenarios or repeats differ, ``incomplete`` when data
    gaps remain, and only then ``no_regression`` or ``regression``.

    ``changed_targets`` lists declared snapshot targets (``rules``,
    ``skill:<name>``, ``agent:<name>``). A profile snapshot digest difference
    between A and B is accepted only when the embedded manifests prove that
    every differing file belongs to those targets and nothing else changed.
    """
    data = rule_map_data if rule_map_data is not None else rule_map.load_rule_map()
    if not isinstance(batch_report, Mapping):
        raise ReportError("batch report must be a JSON object")
    parsed_targets = _parse_changed_targets(changed_targets)
    return _build_report(
        batch_report,
        base_dir=base_dir,
        blind_results=list(blind_results),
        rule_map_data=data,
        outcomes=outcomes,
        changed_targets=parsed_targets,
    )


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="instruction_evals.report",
        description="Build an offline comparison report from saved instruction-eval results.",
    )
    subcommands = parser.add_subparsers(dest="command", required=True)
    build = subcommands.add_parser("build", help="build a report from a saved batch report")
    build.add_argument("--batch-report", required=True, type=Path, help="saved batch report JSON")
    build.add_argument("--blind", action="append", default=[], type=Path, help="saved blind review JSON; repeatable")
    build.add_argument(
        "--changed-target",
        action="append",
        default=[],
        dest="changed_targets",
        help="declared changed snapshot target: rules, skill:<name> or agent:<name>; repeatable",
    )
    build.add_argument("--outcomes", type=Path, default=None, help="confirmed rule map outcomes JSON")
    build.add_argument("--data", type=Path, default=None, help="rule map data directory")
    build.add_argument("--out", type=Path, default=None, help="write the report JSON to this path")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        batch_path = Path(args.batch_report)
        batch_report = _load_json(batch_path)
        blind_results = [_load_json(Path(path)) for path in args.blind]
        rule_map_data = rule_map.load_rule_map(args.data) if args.data is not None else rule_map.load_rule_map()
        outcomes = rule_map.load_outcomes(Path(args.outcomes)) if args.outcomes is not None else None
        result = build_report(
            batch_report,
            base_dir=batch_path.parent,
            blind_results=blind_results,
            rule_map_data=rule_map_data,
            outcomes=outcomes,
            changed_targets=args.changed_targets,
        )
        payload = json.dumps(result, indent=2, ensure_ascii=False) + "\n"
        if args.out is not None:
            Path(args.out).write_text(payload, encoding="utf-8")
    except (OSError, ValueError, ReportError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_ERROR
    print(payload, end="")
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
