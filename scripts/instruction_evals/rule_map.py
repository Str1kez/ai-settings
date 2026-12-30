"""Rule map of the global rules version A and the planned fate of each rule.

The map is plain data:
- ``data/rule_map/rules_a.json`` lists every requirement of the global rules
  version A: stable ID, source version and place, group, scope, observable
  behaviour, and a scenario or a manual check. Rules without ``scope`` are
  installed; ``"scope": "optional"`` marks rules from files loaded on demand
  (``docs/ai/ml.md``), which are not part of the flat AGENTS.md context.
- ``data/rule_map/rules_a_baseline.json`` is the independent list of A rule
  IDs per scope and the A version they belong to. It catches a requirement
  removed from both rules_a.json and plan_b.json at once.
- ``data/rule_map/plan_b.json`` records the planned destination and status of
  each A rule in the new version plus requirements that A never had. A plan is
  not a result: confirmed outcomes are loaded from a separate file.

Run ``rule_map.py --help`` for the CLI. Stdlib only: the script runs under the
system python3 (3.9 on a clean Mac).
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

DEFAULT_DATA_DIR = Path(__file__).resolve().parent / "data" / "rule_map"
RULES_FILE = "rules_a.json"
BASELINE_FILE = "rules_a_baseline.json"
PLAN_FILE = "plan_b.json"
STATUSES = ("preserved", "merged", "moved", "removed", "changed")
STAGES = ("B", "C", "D")
CHECK_TYPES = ("scenario", "manual")
SCOPE_INSTALLED = "installed"
SCOPE_OPTIONAL = "optional"
SCOPES = (SCOPE_INSTALLED, SCOPE_OPTIONAL)
SCOPE_ALL = "all"
GAP_SCENARIO_NOT_LINKED = "scenario_not_linked"
GAP_MANUAL_ONLY = "manual_only"


@dataclass(frozen=True)
class RuleSource:
    version: str
    file: str
    section: str
    anchor: str


@dataclass(frozen=True)
class RuleCheck:
    type: str
    description: str = ""
    procedure: str = ""


@dataclass(frozen=True)
class Rule:
    id: str
    group: str
    scope: str
    behavior: str
    source: RuleSource
    check: RuleCheck


@dataclass(frozen=True)
class PlanChange:
    stage: str
    status: str
    destination: str | None
    reason: str | None
    expected_difference: str | None


@dataclass(frozen=True)
class PlanEntry:
    rule_id: str
    status: str
    destination: str | None
    reason: str | None
    expected_difference: str | None
    later: tuple[PlanChange, ...] = ()


@dataclass(frozen=True)
class NewRequirement:
    id: str
    stage: str
    group: str
    behavior: str
    location: str
    reason: str
    expected_difference: str
    check: RuleCheck


@dataclass(frozen=True)
class RuleBaseline:
    version: str
    package_version: str
    rule_ids: tuple[str, ...]
    optional_rule_ids: tuple[str, ...] = ()


@dataclass(frozen=True)
class RuleMap:
    version: str
    package_version: str
    base_version: str
    target_version: str
    baseline: RuleBaseline
    groups: dict[str, str]
    rules: tuple[Rule, ...]
    plan: tuple[PlanEntry, ...]
    new_requirements: tuple[NewRequirement, ...]


@dataclass(frozen=True)
class ConfirmedOutcome:
    rule_id: str
    status: str


@dataclass(frozen=True)
class ConfirmedOutcomes:
    version: str
    outcomes: dict[str, ConfirmedOutcome]
    duplicate_ids: tuple[str, ...] = ()


@dataclass(frozen=True)
class CoverageGap:
    rule_id: str
    scope: str
    group: str
    reason: str
    check_type: str
    detail: str


def _text(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def _opt_text(value: Any) -> str | None:
    text = _text(value)
    return text or None


def _check_from_dict(raw: Any) -> RuleCheck:
    if not isinstance(raw, dict):
        return RuleCheck(type="")
    return RuleCheck(
        type=_text(raw.get("type")),
        description=_text(raw.get("description")),
        procedure=_text(raw.get("procedure")),
    )


def _rule_from_dict(raw: dict[str, Any]) -> Rule:
    source_raw = raw.get("source")
    source_dict = source_raw if isinstance(source_raw, dict) else {}
    return Rule(
        id=_text(raw.get("id")),
        group=_text(raw.get("group")),
        scope=_text(raw.get("scope")) or SCOPE_INSTALLED,
        behavior=_text(raw.get("behavior")),
        source=RuleSource(
            version=_text(source_dict.get("version")),
            file=_text(source_dict.get("file")),
            section=_text(source_dict.get("section")),
            anchor=_text(source_dict.get("anchor")),
        ),
        check=_check_from_dict(raw.get("check")),
    )


def _change_from_dict(raw: dict[str, Any], *, stage: str) -> PlanChange:
    return PlanChange(
        stage=_text(raw.get("stage")) or stage,
        status=_text(raw.get("status")),
        destination=_opt_text(raw.get("destination")),
        reason=_opt_text(raw.get("reason")),
        expected_difference=_opt_text(raw.get("expected_difference")),
    )


def _plan_entry_from_dict(raw: dict[str, Any]) -> PlanEntry:
    later_raw = raw.get("later")
    later: list[PlanChange] = []
    if isinstance(later_raw, list):
        for item in later_raw:
            if isinstance(item, dict):
                later.append(_change_from_dict(item, stage=""))
    return PlanEntry(
        rule_id=_text(raw.get("rule_id")),
        status=_text(raw.get("status")),
        destination=_opt_text(raw.get("destination")),
        reason=_opt_text(raw.get("reason")),
        expected_difference=_opt_text(raw.get("expected_difference")),
        later=tuple(later),
    )


def _new_requirement_from_dict(raw: dict[str, Any]) -> NewRequirement:
    return NewRequirement(
        id=_text(raw.get("id")),
        stage=_text(raw.get("stage")),
        group=_text(raw.get("group")),
        behavior=_text(raw.get("behavior")),
        location=_text(raw.get("location")),
        reason=_text(raw.get("reason")),
        expected_difference=_text(raw.get("expected_difference")),
        check=_check_from_dict(raw.get("check")),
    )


def _read_json(path: Path) -> dict[str, Any]:
    data: Any = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"{path}: expected a JSON object")
    return data


def _dict_list(document: dict[str, Any], key: str) -> list[dict[str, Any]]:
    raw = document.get(key)
    if not isinstance(raw, list):
        return []
    return [item for item in raw if isinstance(item, dict)]


def _load_baseline(data_dir: Path) -> RuleBaseline:
    path = data_dir / BASELINE_FILE
    if not path.exists():
        return RuleBaseline(version="", package_version="", rule_ids=(), optional_rule_ids=())
    document = _read_json(path)
    raw_ids = document.get("rule_ids")
    rule_ids = tuple(_text(item) for item in raw_ids) if isinstance(raw_ids, list) else ()
    raw_optional = document.get("optional_rule_ids")
    optional_rule_ids = tuple(_text(item) for item in raw_optional) if isinstance(raw_optional, list) else ()
    return RuleBaseline(
        version=_text(document.get("version")),
        package_version=_text(document.get("package_version")),
        rule_ids=rule_ids,
        optional_rule_ids=optional_rule_ids,
    )


def load_rule_map(directory: Path | str = DEFAULT_DATA_DIR) -> RuleMap:
    data_dir = Path(directory)
    rules_doc = _read_json(data_dir / RULES_FILE)
    plan_doc = _read_json(data_dir / PLAN_FILE)

    groups_raw = rules_doc.get("groups")
    groups: dict[str, str] = {}
    if isinstance(groups_raw, dict):
        for key, value in groups_raw.items():
            groups[str(key)] = _text(value)

    return RuleMap(
        version=_text(rules_doc.get("version")),
        package_version=_text(rules_doc.get("package_version")),
        base_version=_text(plan_doc.get("base_version")),
        target_version=_text(plan_doc.get("target_version")),
        baseline=_load_baseline(data_dir),
        groups=groups,
        rules=tuple(_rule_from_dict(item) for item in _dict_list(rules_doc, "rules")),
        plan=tuple(_plan_entry_from_dict(item) for item in _dict_list(plan_doc, "entries")),
        new_requirements=tuple(_new_requirement_from_dict(item) for item in _dict_list(plan_doc, "new_requirements")),
    )


def load_outcomes(path: Path | str) -> ConfirmedOutcomes:
    document = _read_json(Path(path))
    outcomes: dict[str, ConfirmedOutcome] = {}
    duplicates: list[str] = []
    for raw in _dict_list(document, "entries"):
        rule_id = _text(raw.get("rule_id"))
        if rule_id in outcomes:
            duplicates.append(rule_id)
        outcomes[rule_id] = ConfirmedOutcome(rule_id=rule_id, status=_text(raw.get("status")))
    return ConfirmedOutcomes(
        version=_text(document.get("version")),
        outcomes=outcomes,
        duplicate_ids=tuple(duplicates),
    )


def _validate_check(check: RuleCheck, context: str, errors: list[str]) -> None:
    if check.type not in CHECK_TYPES:
        errors.append(f"{context}: unknown check type {check.type!r}")
        return
    if check.type == "scenario" and not check.description:
        errors.append(f"{context}: scenario check has no description")
    if check.type == "manual" and not check.procedure:
        errors.append(f"{context}: manual check has no procedure")


def _validate_rules(rule_map_data: RuleMap) -> list[str]:
    errors: list[str] = []
    if not rule_map_data.version:
        errors.append("map has no source version")
    if not rule_map_data.package_version:
        errors.append("map has no package version")
    if not rule_map_data.rules:
        errors.append("map has no rules")

    seen: set[str] = set()
    for rule in rule_map_data.rules:
        if not rule.id:
            errors.append("rule with empty id")
            continue
        if rule.id in seen:
            errors.append(f"duplicate id: {rule.id}")
        seen.add(rule.id)
        context = f"rule {rule.id}"
        if rule.scope not in SCOPES:
            errors.append(f"{context}: unknown scope {rule.scope!r}")
        if rule.group not in rule_map_data.groups:
            errors.append(f"{context}: unknown group {rule.group!r}")
        if rule.source.version != rule_map_data.version:
            errors.append(f"{context}: source version {rule.source.version!r} != map version {rule_map_data.version!r}")
        for field_name, value in (
            ("source file", rule.source.file),
            ("source section", rule.source.section),
            ("source anchor", rule.source.anchor),
            ("behavior", rule.behavior),
        ):
            if not value:
                errors.append(f"{context}: empty {field_name}")
        _validate_check(rule.check, context, errors)
    return errors


def _validate_change(
    context: str,
    status: str,
    destination: str | None,
    reason: str | None,
    expected_difference: str | None,
    errors: list[str],
) -> None:
    if status not in STATUSES:
        errors.append(f"{context}: unknown status {status!r}")
        return
    if status == "removed":
        if not reason:
            errors.append(f"{context}: removed without reason")
        if not expected_difference:
            errors.append(f"{context}: removed without expected difference")
        return
    if not destination:
        errors.append(f"{context}: {status} without destination")
    if status in ("merged", "moved", "changed") and not reason:
        errors.append(f"{context}: {status} without reason")
    if status == "changed":
        if not expected_difference:
            errors.append(f"{context}: changed without expected difference")


def _validate_baseline(rule_map_data: RuleMap) -> list[str]:
    errors: list[str] = []
    baseline = rule_map_data.baseline
    if not baseline.version:
        errors.append("baseline has no version")
    elif baseline.version != rule_map_data.version:
        errors.append(f"baseline version {baseline.version!r} != map version {rule_map_data.version!r}")
    if not baseline.package_version:
        errors.append("baseline has no package version")
    elif baseline.package_version != rule_map_data.package_version:
        errors.append(
            f"baseline package version {baseline.package_version!r}"
            f" != map package version {rule_map_data.package_version!r}"
        )
    if not baseline.rule_ids and not baseline.optional_rule_ids:
        errors.append("baseline has no rule ids")

    baseline_installed: set[str] = set()
    baseline_optional: set[str] = set()
    for scope, rule_ids, target in (
        (SCOPE_INSTALLED, baseline.rule_ids, baseline_installed),
        (SCOPE_OPTIONAL, baseline.optional_rule_ids, baseline_optional),
    ):
        for rule_id in rule_ids:
            if not rule_id:
                errors.append(f"baseline has empty {scope} rule id")
                continue
            if rule_id in baseline_installed or rule_id in baseline_optional:
                errors.append(f"duplicate baseline id: {rule_id}")
            target.add(rule_id)

    map_installed = {rule.id for rule in rule_map_data.rules if rule.id and rule.scope == SCOPE_INSTALLED}
    map_optional = {rule.id for rule in rule_map_data.rules if rule.id and rule.scope == SCOPE_OPTIONAL}
    baseline_ids = baseline_installed | baseline_optional
    map_ids = map_installed | map_optional

    for rule_id in sorted(baseline_installed & map_optional):
        errors.append(f"scope mismatch: {rule_id} is installed in baseline but optional in the map")
    for rule_id in sorted(baseline_optional & map_installed):
        errors.append(f"scope mismatch: {rule_id} is optional in baseline but installed in the map")
    for rule_id in sorted(baseline_ids - map_ids):
        kind = "original" if rule_id in baseline_installed else "optional"
        errors.append(f"missing {kind} rule: {rule_id} is absent from the map")
    for rule_id in sorted(map_ids - baseline_ids):
        suffix = " (optional)" if rule_id in map_optional else ""
        errors.append(f"rule not in baseline: {rule_id}{suffix}")
    return errors


def _validate_plan(rule_map_data: RuleMap) -> list[str]:
    errors: list[str] = []
    if not rule_map_data.base_version:
        errors.append("plan has no base version")
    elif rule_map_data.base_version != rule_map_data.version:
        errors.append(f"plan base version {rule_map_data.base_version!r} != map version {rule_map_data.version!r}")
    if not rule_map_data.target_version:
        errors.append("plan has no target version")
    known_ids = {rule.id for rule in rule_map_data.rules}
    planned_ids: set[str] = set()

    for entry in rule_map_data.plan:
        if not entry.rule_id:
            errors.append("plan entry with empty rule_id")
            continue
        if entry.rule_id in planned_ids:
            errors.append(f"duplicate plan entry: {entry.rule_id}")
        planned_ids.add(entry.rule_id)
        if entry.rule_id not in known_ids:
            errors.append(f"unknown rule in plan: {entry.rule_id}")
            continue
        context = f"rule {entry.rule_id} (stage B)"
        _validate_change(
            context,
            entry.status,
            entry.destination,
            entry.reason,
            entry.expected_difference,
            errors,
        )
        for change in entry.later:
            later_context = f"rule {entry.rule_id} (stage {change.stage or '?'})"
            if change.stage not in STAGES or change.stage == "B":
                errors.append(f"{later_context}: later stage must be one of {', '.join(STAGES[1:])}")
            _validate_change(
                later_context,
                change.status,
                change.destination,
                change.reason,
                change.expected_difference,
                errors,
            )

    for rule_id in sorted(known_ids - planned_ids):
        errors.append(f"missing requirement: {rule_id} has no plan entry")
    return errors


def _validate_new_requirements(rule_map_data: RuleMap) -> list[str]:
    errors: list[str] = []
    seen = {rule.id for rule in rule_map_data.rules}
    for requirement in rule_map_data.new_requirements:
        if not requirement.id:
            errors.append("new requirement with empty id")
            continue
        if requirement.id in seen:
            errors.append(f"duplicate id: {requirement.id}")
        seen.add(requirement.id)
        context = f"new requirement {requirement.id}"
        if requirement.stage not in STAGES:
            errors.append(f"{context}: unknown stage {requirement.stage!r}")
        if requirement.group not in rule_map_data.groups:
            errors.append(f"{context}: unknown group {requirement.group!r}")
        for field_name, value in (
            ("behavior", requirement.behavior),
            ("location", requirement.location),
            ("reason", requirement.reason),
            ("expected difference", requirement.expected_difference),
        ):
            if not value:
                errors.append(f"{context}: empty {field_name}")
        _validate_check(requirement.check, context, errors)
    return errors


def _validate_outcomes(rule_map_data: RuleMap, outcomes: ConfirmedOutcomes) -> list[str]:
    errors: list[str] = []
    if not outcomes.version:
        errors.append("outcomes file has no version")
    for rule_id in outcomes.duplicate_ids:
        errors.append(f"duplicate outcome: {rule_id}")
    known_ids = {rule.id for rule in rule_map_data.rules}
    for rule_id, outcome in outcomes.outcomes.items():
        if not rule_id:
            errors.append("outcome with empty rule_id")
            continue
        if rule_id not in known_ids:
            errors.append(f"unknown rule in outcomes: {rule_id}")
        if outcome.status not in STATUSES:
            errors.append(f"outcome {rule_id}: unknown status {outcome.status!r}")
    return errors


def validate_rule_map(rule_map_data: RuleMap, outcomes: ConfirmedOutcomes | None = None) -> list[str]:
    """Return every problem of the map; an empty list means the map is valid."""
    errors = _validate_rules(rule_map_data)
    errors.extend(_validate_baseline(rule_map_data))
    errors.extend(_validate_plan(rule_map_data))
    errors.extend(_validate_new_requirements(rule_map_data))
    if outcomes is not None:
        errors.extend(_validate_outcomes(rule_map_data, outcomes))
    return errors


def _rules_in_scope(rule_map_data: RuleMap, scope: str) -> tuple[Rule, ...]:
    if scope == SCOPE_ALL:
        return rule_map_data.rules
    if scope not in SCOPES:
        raise ValueError(f"unknown scope: {scope!r}")
    return tuple(rule for rule in rule_map_data.rules if rule.scope == scope)


def coverage_gaps(
    rule_map_data: RuleMap,
    covered_rule_ids: set[str] | None = None,
    *,
    scope: str = SCOPE_INSTALLED,
) -> list[CoverageGap]:
    """Rules of A in the requested scope that no scenario covers yet.

    Installed rules are the default; optional rules are reported only when
    asked for, and ``scope="all"`` combines both. Manual-only rules stay gaps.
    """
    covered = covered_rule_ids or set()
    gaps: list[CoverageGap] = []
    for rule in _rules_in_scope(rule_map_data, scope):
        if rule.id in covered:
            continue
        if rule.check.type == "manual":
            reason = GAP_MANUAL_ONLY
            detail = rule.check.procedure
        else:
            reason = GAP_SCENARIO_NOT_LINKED
            detail = rule.check.description
        gaps.append(
            CoverageGap(
                rule_id=rule.id,
                scope=rule.scope,
                group=rule.group,
                reason=reason,
                check_type=rule.check.type,
                detail=detail,
            )
        )
    return gaps


def verify_installed_anchors(rule_map_data: RuleMap, agents_text: str) -> list[str]:
    """Installed rule IDs whose anchor is absent from the passed flat AGENTS.md text.

    The text is always passed explicitly: the function never reads the host
    file itself. Optional rules are not expected in the flat file and are
    skipped.
    """
    return [
        rule.id
        for rule in rule_map_data.rules
        if rule.scope == SCOPE_INSTALLED and rule.source.anchor not in agents_text
    ]


def _check_to_dict(check: RuleCheck) -> dict[str, str]:
    payload = {"type": check.type}
    if check.type == "scenario":
        payload["description"] = check.description
    else:
        payload["procedure"] = check.procedure
    return payload


def _change_to_dict(change: PlanChange) -> dict[str, Any]:
    return {
        "stage": change.stage,
        "status": change.status,
        "destination": change.destination,
        "reason": change.reason,
        "expected_difference": change.expected_difference,
    }


def _plan_to_dict(entry: PlanEntry | None) -> dict[str, Any] | None:
    if entry is None:
        return None
    return {
        "status": entry.status,
        "destination": entry.destination,
        "reason": entry.reason,
        "expected_difference": entry.expected_difference,
        "later": [_change_to_dict(change) for change in entry.later],
    }


def _rules_by_scope(rule_map_data: RuleMap) -> dict[str, int]:
    counts = {scope: 0 for scope in SCOPES}
    for rule in rule_map_data.rules:
        if rule.scope in counts:
            counts[rule.scope] += 1
    return counts


def build_report(rule_map_data: RuleMap, outcomes: ConfirmedOutcomes | None = None) -> dict[str, Any]:
    """Plan and confirmed outcomes side by side; they never replace each other."""
    plan_by_id = {entry.rule_id: entry for entry in rule_map_data.plan}
    rules_report: list[dict[str, Any]] = []
    for rule in rule_map_data.rules:
        confirmed: dict[str, str] | None = None
        if outcomes is not None and rule.id in outcomes.outcomes:
            confirmed = {"version": outcomes.version, "status": outcomes.outcomes[rule.id].status}
        rules_report.append(
            {
                "id": rule.id,
                "scope": rule.scope,
                "group": rule.group,
                "behavior": rule.behavior,
                "source": {
                    "version": rule.source.version,
                    "file": rule.source.file,
                    "section": rule.source.section,
                    "anchor": rule.source.anchor,
                },
                "check": _check_to_dict(rule.check),
                "planned": _plan_to_dict(plan_by_id.get(rule.id)),
                "confirmed": confirmed,
            }
        )
    return {
        "version": rule_map_data.version,
        "target_version": rule_map_data.target_version,
        "confirmed_version": outcomes.version if outcomes is not None else None,
        "rules_by_scope": _rules_by_scope(rule_map_data),
        "rules": rules_report,
        "new_requirements": [
            {
                "id": requirement.id,
                "stage": requirement.stage,
                "group": requirement.group,
                "behavior": requirement.behavior,
                "location": requirement.location,
                "reason": requirement.reason,
                "expected_difference": requirement.expected_difference,
                "check": _check_to_dict(requirement.check),
            }
            for requirement in rule_map_data.new_requirements
        ],
    }


def build_summary(rule_map_data: RuleMap, outcomes: ConfirmedOutcomes | None = None) -> dict[str, Any]:
    by_group: dict[str, int] = {}
    for rule in rule_map_data.rules:
        by_group[rule.group] = by_group.get(rule.group, 0) + 1
    by_status: dict[str, int] = {}
    for entry in rule_map_data.plan:
        by_status[entry.status] = by_status.get(entry.status, 0) + 1
    later_stages: dict[str, int] = {}
    for entry in rule_map_data.plan:
        for change in entry.later:
            later_stages[change.stage] = later_stages.get(change.stage, 0) + 1
    covered = set(outcomes.outcomes) if outcomes else set()
    gaps = coverage_gaps(rule_map_data, covered, scope=SCOPE_ALL)
    gaps_by_scope = {scope: 0 for scope in SCOPES}
    for gap in gaps:
        if gap.scope in gaps_by_scope:
            gaps_by_scope[gap.scope] += 1
    return {
        "version": rule_map_data.version,
        "target_version": rule_map_data.target_version,
        "confirmed_version": outcomes.version if outcomes is not None else None,
        "rules": len(rule_map_data.rules),
        "rules_by_scope": _rules_by_scope(rule_map_data),
        "by_group": dict(sorted(by_group.items())),
        "plan_by_status": dict(sorted(by_status.items())),
        "later_changes_by_stage": dict(sorted(later_stages.items())),
        "new_requirements": len(rule_map_data.new_requirements),
        "coverage_gaps": len(gaps),
        "coverage_gaps_by_scope": gaps_by_scope,
    }


def _covered_ids(args: argparse.Namespace) -> set[str]:
    covered: set[str] = set()
    if args.covered_file:
        raw: Any = json.loads(Path(args.covered_file).read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            raw = raw.get("rule_ids")
        if not isinstance(raw, list):
            raise ValueError("covered file must hold a JSON list of rule IDs")
        covered.update(str(item) for item in raw)
    if args.covered_id:
        covered.update(args.covered_id)
    return covered


def _print_errors(errors: Sequence[str]) -> None:
    for error in errors:
        print(error, file=sys.stderr)


def _cmd_validate(args: argparse.Namespace) -> int:
    rule_map_data = load_rule_map(args.data)
    outcomes = load_outcomes(args.outcomes) if args.outcomes else None
    errors = validate_rule_map(rule_map_data, outcomes)
    if errors:
        _print_errors(errors)
        return 1
    by_scope = _rules_by_scope(rule_map_data)
    print(
        json.dumps(
            {
                "ok": True,
                "rules": len(rule_map_data.rules),
                "installed": by_scope[SCOPE_INSTALLED],
                "optional": by_scope[SCOPE_OPTIONAL],
                "plan": len(rule_map_data.plan),
                "new_requirements": len(rule_map_data.new_requirements),
            },
            ensure_ascii=False,
        )
    )
    return 0


def _cmd_gaps(args: argparse.Namespace) -> int:
    rule_map_data = load_rule_map(args.data)
    gaps = coverage_gaps(rule_map_data, _covered_ids(args), scope=args.scope)
    payload = [
        {
            "rule_id": gap.rule_id,
            "scope": gap.scope,
            "group": gap.group,
            "reason": gap.reason,
            "check_type": gap.check_type,
            "detail": gap.detail,
        }
        for gap in gaps
    ]
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0


def _cmd_verify_installed(args: argparse.Namespace) -> int:
    rule_map_data = load_rule_map(args.data)
    agents_text = Path(args.agents_file).read_text(encoding="utf-8")
    installed = _rules_in_scope(rule_map_data, SCOPE_INSTALLED)
    missing = verify_installed_anchors(rule_map_data, agents_text)
    print(
        json.dumps(
            {
                "ok": not missing,
                "scope": SCOPE_INSTALLED,
                "checked": len(installed),
                "found": len(installed) - len(missing),
                "missing": missing,
            },
            ensure_ascii=False,
        )
    )
    return 1 if missing else 0


def _cmd_show(args: argparse.Namespace) -> int:
    rule_map_data = load_rule_map(args.data)
    outcomes = load_outcomes(args.outcomes) if args.outcomes else None
    report = build_report(rule_map_data, outcomes)
    for rule in report["rules"]:
        if rule["id"] == args.rule_id:
            print(json.dumps(rule, ensure_ascii=False, indent=2))
            return 0
    print(f"unknown rule: {args.rule_id}", file=sys.stderr)
    return 1


def _cmd_summary(args: argparse.Namespace) -> int:
    rule_map_data = load_rule_map(args.data)
    outcomes = load_outcomes(args.outcomes) if args.outcomes else None
    print(json.dumps(build_summary(rule_map_data, outcomes), ensure_ascii=False, indent=2))
    return 0


def _cmd_report(args: argparse.Namespace) -> int:
    rule_map_data = load_rule_map(args.data)
    outcomes = load_outcomes(args.outcomes) if args.outcomes else None
    print(json.dumps(build_report(rule_map_data, outcomes), ensure_ascii=False, indent=2))
    return 0


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data", default=str(DEFAULT_DATA_DIR), help="rule map data directory")
    sub = parser.add_subparsers(dest="command", required=True)

    validate = sub.add_parser("validate", help="check the map and print a summary")
    validate.add_argument("--outcomes", help="confirmed outcomes JSON file")
    validate.set_defaults(func=_cmd_validate)

    gaps = sub.add_parser("gaps", help="list A rules that no scenario covers")
    gaps.add_argument("--covered-file", help="JSON list of rule IDs covered by scenarios")
    gaps.add_argument("--covered-id", action="append", help="a covered rule ID; repeatable")
    gaps.add_argument("--scope", choices=(*SCOPES, SCOPE_ALL), default=SCOPE_INSTALLED, help="rule scope")
    gaps.set_defaults(func=_cmd_gaps)

    verify_installed = sub.add_parser(
        "verify-installed", help="check installed anchors against an explicitly passed flat AGENTS.md"
    )
    verify_installed.add_argument("--agents-file", required=True, help="path to the flat installed AGENTS.md")
    verify_installed.set_defaults(func=_cmd_verify_installed)

    show = sub.add_parser("show", help="show one rule with plan and confirmed outcome")
    show.add_argument("rule_id")
    show.add_argument("--outcomes", help="confirmed outcomes JSON file")
    show.set_defaults(func=_cmd_show)

    summary = sub.add_parser("summary", help="counts by group, status and stage")
    summary.add_argument("--outcomes", help="confirmed outcomes JSON file")
    summary.set_defaults(func=_cmd_summary)

    report = sub.add_parser("report", help="print the full rule map report as JSON")
    report.add_argument("--outcomes", help="confirmed outcomes JSON file")
    report.set_defaults(func=_cmd_report)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    result: int = args.func(args)
    return result


if __name__ == "__main__":
    sys.exit(main())
