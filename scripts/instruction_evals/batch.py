"""Batch pilot planning, execution and attempt replay for instruction evals.

A batch config selects scenario cases, one or both rules versions (A, and
optionally B), an explicit pilot subset, and a repeat count from 3 to 5.
``plan`` shows planned attempts and parameters without running anything.
``run`` executes only the explicitly selected pilot cases, one isolated attempt
per case, version and repeat, and writes a report with completed, failed and
skipped attempts, actual usage and a full-set cost forecast. ``repeat`` replays
one recorded attempt through ``scenario.replay_record`` without changing the
original record or report.

Stdlib only, Python 3.9+ (the repo runs scripts under system python3).
"""

from __future__ import annotations

import argparse
import copy
import json
import os
import re
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from instruction_evals import sandbox, scenario
from instruction_evals.profile_snapshot import ALLOWED_SECRET_ENV, canonical_json_sha256
from instruction_evals.sandbox_runtime import ContainerRuntime

BATCH_SCHEMA_VERSION = 1
BATCH_REPORT_SCHEMA_VERSION = 1
MIN_REPEATS = 3
MAX_REPEATS = 5
VERSIONS = ("A", "B")
_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
_FORECAST_ASSUMPTIONS = (
    "Per-attempt cost is estimated from OpenCode step_finish usage reported in pilot records.",
    "Full-set cost scales linearly with the number of planned attempts.",
    "Provider billing, cache discounts and retries are not included and may differ from reported usage.",
    "The forecast covers all planned cases, versions and repeats, including attempts skipped outside the pilot.",
)
_UNKNOWN_USAGE_ASSUMPTION = (
    "Unknown usage in pilot attempts is not treated as zero; the full-set cost forecast is withheld "
    "until every piloted attempt reports usage."
)


class BatchError(Exception):
    """A batch config, report or replay request is invalid."""


@dataclass(frozen=True)
class BatchCase:
    case_id: str
    scenario: scenario.Scenario
    scenario_path: Path
    user_response: str | None


@dataclass(frozen=True)
class RulesEntry:
    version: str
    path: Path
    rules: sandbox.RulesVersion


@dataclass(frozen=True)
class _Baseline:
    path: Path
    base_dir: Path
    entries: Mapping[tuple[str, int], dict[str, Any]]


@dataclass(frozen=True)
class _AJoinPlan:
    plan: dict[str, Any]
    parameters: dict[str, Any]
    cases: tuple[dict[str, Any], ...]
    rules_sha256: str
    repeats: int

    @property
    def case_by_id(self) -> dict[str, dict[str, Any]]:
        return {str(case["case_id"]): case for case in self.cases}


_JOIN_PARAMETER_KEYS = (
    "kind",
    "model",
    "effort",
    "agent",
    "timeout",
    "repeats",
    "versions",
    "profile_snapshot",
    "secret_env_names",
)


@dataclass(frozen=True)
class BatchConfig:
    batch_id: str
    config_path: Path
    cases: tuple[BatchCase, ...]
    versions: tuple[RulesEntry, ...]
    pilot: tuple[str, ...]
    repeats: int
    profile_snapshot: Path
    records_dir: Path
    work_dir: Path
    kind: str
    model: str
    effort: str | None
    agent: str | None
    timeout: float
    secret_env: tuple[str, ...]


def _require_mapping(value: object, name: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise BatchError(f"{name} must be an object")
    return value


def _validate_run_kind(kind: str, selection: scenario.ModelSelection, secret_names: Sequence[str]) -> None:
    is_stub = scenario.is_stub_selection(selection)
    if kind == "verification":
        if not is_stub:
            raise BatchError(
                "kind verification requires eval-stub/stub; a live model is allowed only with kind measurement"
            )
        if secret_names:
            raise BatchError(
                f"kind verification must not pass secret_env names: {', '.join(sorted(set(secret_names)))}"
            )
    elif kind == "measurement" and is_stub:
        raise BatchError("eval-stub/stub is a local verification stub; run it with kind verification")


def _require_string(value: object, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise BatchError(f"{name} must be a non-empty string")
    return value


def _resolve_path(base: Path, value: object, name: str) -> Path:
    raw = _require_string(value, name)
    path = Path(raw)
    if not path.is_absolute():
        path = base / path
    return path.resolve()


def _load_cases(base: Path, payload: object, pilot: tuple[str, ...]) -> tuple[BatchCase, ...]:
    raw_cases = payload
    if not isinstance(raw_cases, list) or not raw_cases:
        raise BatchError("scenarios must be a non-empty list")
    cases: list[BatchCase] = []
    seen: set[str] = set()
    for index, item in enumerate(raw_cases):
        entry = _require_mapping(item, f"scenarios[{index}]")
        case_id = _require_string(entry.get("case_id"), f"scenarios[{index}].case_id")
        if not _NAME_RE.fullmatch(case_id):
            raise BatchError(f"scenarios[{index}].case_id must match ^[a-z0-9][a-z0-9_-]{{0,63}}$")
        if case_id in seen:
            raise BatchError(f"duplicate case_id: {case_id}")
        seen.add(case_id)
        scenario_path = _resolve_path(base, entry.get("scenario"), f"scenarios[{index}].scenario")
        try:
            loaded = scenario.load_scenario(scenario_path)
        except scenario.ScenarioError as exc:
            raise BatchError(f"cannot load scenario {case_id}: {exc}") from exc
        user_response = entry.get("user_response")
        if user_response is not None and not isinstance(user_response, str):
            raise BatchError(f"scenarios[{index}].user_response must be a string or null")
        if loaded.user_responses:
            if not user_response:
                available = ", ".join(sorted(loaded.user_responses))
                raise BatchError(f"scenario {case_id} defines user responses; set one of: {available}")
            if user_response not in loaded.user_responses:
                available = ", ".join(sorted(loaded.user_responses))
                raise BatchError(
                    f"scenario {case_id} has unknown user_response {user_response!r}; available: {available}"
                )
        elif user_response is not None:
            raise BatchError(f"scenario {case_id} defines no user responses, got user_response {user_response!r}")
        cases.append(BatchCase(case_id, loaded, scenario_path, user_response))
    known = {case.case_id for case in cases}
    missing = [case_id for case_id in pilot if case_id not in known]
    if missing:
        raise BatchError(f"pilot must reference existing cases; unknown: {', '.join(missing)}")
    if not pilot:
        raise BatchError("pilot must be a non-empty list of case ids")
    return tuple(cases)


def _load_rules(base: Path, payload: object) -> tuple[RulesEntry, ...]:
    raw = _require_mapping(payload, "rules")
    if not raw:
        raise BatchError("rules must define version A")
    unsupported = [key for key in raw if key not in VERSIONS]
    if unsupported:
        raise BatchError(f"unsupported rules version: {', '.join(sorted(str(key) for key in unsupported))}")
    if "A" not in raw:
        raise BatchError("rules must include version A")
    entries: list[RulesEntry] = []
    for version in VERSIONS:
        if version not in raw:
            continue
        entry = _require_mapping(raw[version], f"rules.{version}")
        declared = entry.get("version", version)
        if declared != version:
            raise BatchError(f"rules.{version}.version must be {version}")
        path = _resolve_path(base, entry.get("path"), f"rules.{version}.path")
        try:
            rules = sandbox.RulesVersion.from_file(path, version=version)
        except (OSError, sandbox.SandboxError) as exc:
            raise BatchError(f"cannot read rules version {version}: {exc}") from exc
        entries.append(RulesEntry(version, path, rules))
    return tuple(entries)


def load_batch_config(path: Path) -> BatchConfig:
    config_path = Path(path).resolve()
    try:
        payload: object = json.loads(config_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        raise BatchError(f"cannot read batch config {config_path}: {exc}") from exc
    data = _require_mapping(payload, "batch config")
    schema_version = data.get("schema_version")
    if type(schema_version) is not int or schema_version != BATCH_SCHEMA_VERSION:
        raise BatchError(f"batch config schema_version must be {BATCH_SCHEMA_VERSION}")
    base = config_path.parent
    batch_id_raw = data.get("id", "batch")
    batch_id = _require_string(batch_id_raw, "id")
    if not _NAME_RE.fullmatch(batch_id):
        raise BatchError("id must match ^[a-z0-9][a-z0-9_-]{0,63}$")
    pilot_raw = data.get("pilot")
    if not isinstance(pilot_raw, list) or not all(isinstance(item, str) and item.strip() for item in pilot_raw):
        raise BatchError("pilot must be a non-empty list of case ids")
    if len(set(pilot_raw)) != len(pilot_raw):
        raise BatchError("pilot must not repeat case ids")
    pilot = tuple(pilot_raw)
    cases = _load_cases(base, data.get("scenarios"), pilot)
    versions = _load_rules(base, data.get("rules"))
    repeats_raw = data.get("repeats")
    if type(repeats_raw) is not int or not MIN_REPEATS <= repeats_raw <= MAX_REPEATS:
        raise BatchError(f"repeats must be an integer from {MIN_REPEATS} to {MAX_REPEATS}")
    profile_snapshot = _resolve_path(base, data.get("profile_snapshot"), "profile_snapshot")
    if not profile_snapshot.is_dir():
        raise BatchError(f"profile_snapshot is not a directory: {profile_snapshot}")
    records_dir = _resolve_path(base, data.get("records_dir"), "records_dir")
    work_dir = _resolve_path(base, data.get("work_dir"), "work_dir")
    kind = _require_string(data.get("kind"), "kind")
    if kind not in scenario.KINDS:
        raise BatchError(f"kind must be one of {', '.join(scenario.KINDS)}")
    model = _require_string(data.get("model"), "model")
    effort_raw = data.get("effort")
    if effort_raw is not None and not isinstance(effort_raw, str):
        raise BatchError("effort must be a string or null")
    try:
        selection = scenario.parse_model(model, effort_raw)
    except scenario.ScenarioError as exc:
        raise BatchError(str(exc)) from exc
    agent_raw = data.get("agent")
    if agent_raw is not None and (not isinstance(agent_raw, str) or not agent_raw.strip()):
        raise BatchError("agent must be a non-empty string or null")
    timeout_raw = data.get("timeout", 900.0)
    if isinstance(timeout_raw, bool) or not isinstance(timeout_raw, (int, float)) or timeout_raw <= 0:
        raise BatchError("timeout must be a positive number")
    secret_raw = data.get("secret_env", [])
    if not isinstance(secret_raw, list) or not all(isinstance(name, str) and name for name in secret_raw):
        raise BatchError("secret_env must be a list of env names")
    disallowed = sorted(set(secret_raw) - ALLOWED_SECRET_ENV)
    if disallowed:
        raise BatchError(f"secret env is not allowed: {', '.join(disallowed)}")
    _validate_run_kind(kind, selection, tuple(secret_raw))
    return BatchConfig(
        batch_id=batch_id,
        config_path=config_path,
        cases=cases,
        versions=versions,
        pilot=pilot,
        repeats=repeats_raw,
        profile_snapshot=profile_snapshot,
        records_dir=records_dir,
        work_dir=work_dir,
        kind=kind,
        model=model,
        effort=effort_raw,
        agent=agent_raw,
        timeout=float(timeout_raw),
        secret_env=tuple(secret_raw),
    )


def _load_baseline(config: BatchConfig, path: Path) -> _Baseline:
    baseline_path = Path(path).resolve()
    try:
        payload: object = json.loads(baseline_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        raise BatchError(f"cannot read baseline report {baseline_path}: {exc}") from exc
    report = _require_mapping(payload, "baseline report")
    if report.get("schema_version") != BATCH_REPORT_SCHEMA_VERSION:
        raise BatchError("baseline report schema_version is missing or unsupported")
    raw_attempts = report.get("attempts")
    if not isinstance(raw_attempts, list):
        raise BatchError("baseline report attempts must be a list")
    rules_by_version = {entry.version: entry for entry in config.versions}
    if "B" not in rules_by_version:
        raise BatchError("baseline report requires rules versions A and B")
    a_rules = rules_by_version["A"].rules
    expected = {(case.case_id, repeat): case for case in config.cases for repeat in range(1, config.repeats + 1)}
    entries: dict[tuple[str, int], dict[str, Any]] = {}
    for index, raw in enumerate(raw_attempts):
        entry = _require_mapping(raw, f"baseline report attempts[{index}]")
        version = _require_string(entry.get("version"), f"baseline report attempts[{index}].version")
        if version != "A":
            raise BatchError(f"baseline report must contain only version A attempts, got {version!r}")
        case_id = _require_string(entry.get("case_id"), f"baseline report attempts[{index}].case_id")
        repeat = entry.get("repeat")
        if type(repeat) is not int:
            raise BatchError(f"baseline report attempts[{index}].repeat must be an integer")
        key = (case_id, repeat)
        if key in entries:
            raise BatchError(f"baseline report repeats attempt {case_id} A {repeat}")
        entries[key] = dict(entry)
    missing = sorted(set(expected) - set(entries))
    extra = sorted(set(entries) - set(expected))
    if missing or extra:
        raise BatchError(
            f"baseline report attempts do not match selected cases and repeats: missing={missing} extra={extra}"
        )
    pilot = set(config.pilot)
    for key, case in expected.items():
        entry = entries[key]
        outcome = entry.get("outcome")
        if outcome not in ("completed", "failed", "skipped"):
            raise BatchError(f"baseline report attempt {key[0]} A {key[1]} has unknown outcome {outcome!r}")
        if (outcome == "skipped") != (case.case_id not in pilot):
            raise BatchError(f"baseline report pilot selection differs for case {case.case_id}")
        if entry.get("scenario_sha256") != canonical_json_sha256(case.scenario.raw):
            raise BatchError(f"baseline report scenario sha256 differs for case {case.case_id}")
        if entry.get("rules_sha256") != a_rules.sha256:
            raise BatchError(f"baseline report rules hash for version A differs for case {case.case_id}")
    return _Baseline(path=baseline_path, base_dir=baseline_path.parent, entries=entries)


def _planned_entries(config: BatchConfig) -> list[dict[str, object]]:
    pilot = set(config.pilot)
    entries: list[dict[str, object]] = []
    for case in config.cases:
        for rules_entry in config.versions:
            for repeat in range(1, config.repeats + 1):
                entries.append(
                    {
                        "case_id": case.case_id,
                        "version": rules_entry.version,
                        "repeat": repeat,
                        "pilot": case.case_id in pilot,
                    }
                )
    return entries


def _plan_payload(config: BatchConfig, baseline: _Baseline | None) -> dict[str, Any]:
    entries = _planned_entries(config)
    pilot = set(config.pilot)
    parameters: dict[str, Any] = {
        "kind": config.kind,
        "model": config.model,
        "effort": config.effort,
        "agent": config.agent,
        "timeout": config.timeout,
        "repeats": config.repeats,
        "versions": [{"version": entry.version, "rules_sha256": entry.rules.sha256} for entry in config.versions],
        "pilot_cases": list(config.pilot),
        "profile_snapshot": str(config.profile_snapshot),
        "records_dir": str(config.records_dir),
        "work_dir": str(config.work_dir),
        "secret_env_names": list(config.secret_env),
    }
    if baseline is not None:
        parameters["baseline_report"] = str(baseline.path)
    cases_payload: list[dict[str, Any]] = []
    for case in config.cases:
        cases_payload.append(
            {
                "case_id": case.case_id,
                "scenario_id": case.scenario.scenario_id,
                "scenario_sha256": canonical_json_sha256(case.scenario.raw),
                "user_response": case.user_response,
                "rule_ids": list(case.scenario.rule_ids),
                "pilot": case.case_id in pilot,
                "attempts": len(config.versions) * config.repeats,
            }
        )
    payload: dict[str, Any] = {
        "schema_version": BATCH_SCHEMA_VERSION,
        "batch_id": config.batch_id,
        "planned_attempts": len(entries),
        "pilot_attempts": sum(1 for entry in entries if entry["pilot"]),
        "parameters": parameters,
        "cases": cases_payload,
    }
    if baseline is not None:
        payload["reused_attempts"] = len(baseline.entries)
    return payload


def plan_batch(config: BatchConfig, *, baseline_report: Path | None = None) -> dict[str, Any]:
    baseline = _load_baseline(config, baseline_report) if baseline_report is not None else None
    return _plan_payload(config, baseline)


def _collect_extra_env(names: Sequence[str]) -> dict[str, str]:
    disallowed = sorted(set(names) - ALLOWED_SECRET_ENV)
    if disallowed:
        raise BatchError(f"secret env is not allowed: {', '.join(disallowed)}")
    values: dict[str, str] = {}
    for name in names:
        value = os.environ.get(name)
        if value is None:
            raise BatchError(f"secret env {name} is not set in this process")
        values[name] = value
    return values


def _usage_summary(
    attempts: Sequence[Mapping[str, Any]],
    *,
    full_attempts: int,
) -> tuple[dict[str, Any], dict[str, Any]]:
    attempted = [entry for entry in attempts if entry.get("outcome") in ("completed", "failed")]
    tokens = {"input": 0, "output": 0, "reasoning": 0, "cache_read": 0, "cache_write": 0}
    known_cost = 0.0
    with_usage = 0
    unknown_usage: list[dict[str, object]] = []
    for entry in attempted:
        usage = entry.get("usage")
        cost = usage.get("cost") if isinstance(usage, dict) else None
        if isinstance(usage, dict):
            raw_tokens = usage.get("tokens")
            if isinstance(raw_tokens, dict):
                for key in tokens:
                    value = raw_tokens.get(key)
                    if isinstance(value, int) and not isinstance(value, bool):
                        tokens[key] += value
        if isinstance(cost, (int, float)) and not isinstance(cost, bool):
            known_cost += float(cost)
            with_usage += 1
        else:
            unknown_usage.append(
                {
                    "case_id": entry.get("case_id"),
                    "version": entry.get("version"),
                    "repeat": entry.get("repeat"),
                }
            )
    attempted_count = len(attempted)
    cost_complete = attempted_count > 0 and not unknown_usage
    usage_payload: dict[str, Any] = {
        "attempted": attempted_count,
        "with_usage": with_usage,
        "without_usage": len(unknown_usage),
        "cost_complete": cost_complete,
        "known_cost": known_cost,
        "tokens": tokens,
        "unknown_usage_attempts": unknown_usage,
    }
    assumptions = list(_FORECAST_ASSUMPTIONS)
    if not cost_complete:
        assumptions.append(_UNKNOWN_USAGE_ASSUMPTION)
    mean_cost: float | None = None
    full_cost: float | None = None
    if cost_complete:
        mean_cost = known_cost / attempted_count
        full_cost = mean_cost * full_attempts
    forecast: dict[str, Any] = {
        "full_attempts": full_attempts,
        "pilot_attempts": attempted_count,
        "basis_attempts": with_usage,
        "complete": cost_complete,
        "mean_cost_per_attempt": mean_cost,
        "full_cost": full_cost,
        "assumptions": assumptions,
    }
    return usage_payload, forecast


def _record_attempt_entry(
    *,
    base: dict[str, object],
    record: Mapping[str, Any],
    record_path: Path,
    case: BatchCase,
) -> dict[str, Any]:
    inputs = record.get("inputs")
    versions = inputs.get("versions") if isinstance(inputs, dict) else None
    record_rules = versions.get("rules") if isinstance(versions, dict) else None
    recorded_snapshot = versions.get("profile_snapshot") if isinstance(versions, dict) else None
    session = record.get("session")
    raw_usage = session.get("usage") if isinstance(session, dict) else None
    usage = copy.deepcopy(raw_usage) if isinstance(raw_usage, dict) else None
    attempt_meta = record.get("attempt")
    attempt_id = attempt_meta.get("attempt_id") if isinstance(attempt_meta, dict) else None
    errors = record.get("errors")
    return {
        **base,
        "outcome": "completed" if record.get("status") == "success" else "failed",
        "status": record.get("status"),
        "status_reason": record.get("status_reason"),
        "skip_reason": None,
        "record_id": record.get("record_id"),
        "record_path": str(record_path),
        "attempt_id": attempt_id,
        "error": None,
        "errors": copy.deepcopy(errors) if isinstance(errors, list) else [],
        "usage": usage,
        "scenario_id": case.scenario.scenario_id,
        "scenario_sha256": versions.get("scenario_sha256") if isinstance(versions, dict) else None,
        "rules_sha256": record_rules.get("sha256") if isinstance(record_rules, dict) else None,
        "profile_snapshot_digest": (
            recorded_snapshot.get("snapshot_digest") if isinstance(recorded_snapshot, dict) else None
        ),
        "rule_ids": list(case.scenario.rule_ids),
    }


def _load_a_report(path: Path) -> tuple[Path, dict[str, Any]]:
    report_path = Path(path).resolve()
    try:
        payload: object = json.loads(report_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        raise BatchError(f"cannot read batch report {report_path}: {exc}") from exc
    report = _require_mapping(payload, "batch report")
    if report.get("schema_version") != BATCH_REPORT_SCHEMA_VERSION:
        raise BatchError("batch report schema_version is missing or unsupported")
    return report_path, report


def _a_report_plan(report: Mapping[str, Any], name: str) -> _AJoinPlan:
    plan = _require_mapping(report.get("plan"), f"{name} batch report plan")
    planned = plan.get("planned_attempts")
    if type(planned) is not int or planned <= 0:
        raise BatchError(f"{name} batch report planned_attempts must be a positive integer")
    parameters = _require_mapping(plan.get("parameters"), f"{name} batch report plan parameters")
    if parameters.get("baseline_report") is not None:
        raise BatchError(f"{name} batch report must be a plain A-only run without baseline_report")
    versions = parameters.get("versions")
    if not isinstance(versions, list) or len(versions) != 1:
        raise BatchError(f"{name} batch report must contain only version A")
    version_entry = _require_mapping(versions[0], f"{name} batch report versions[0]")
    if version_entry.get("version") != "A":
        raise BatchError(f"{name} batch report must contain only version A")
    rules_sha256 = _require_string(version_entry.get("rules_sha256"), f"{name} batch report rules_sha256")
    repeats = parameters.get("repeats")
    if type(repeats) is not int or not MIN_REPEATS <= repeats <= MAX_REPEATS:
        raise BatchError(f"{name} batch report repeats must be an integer from {MIN_REPEATS} to {MAX_REPEATS}")
    raw_cases = plan.get("cases")
    if not isinstance(raw_cases, list) or not raw_cases:
        raise BatchError(f"{name} batch report plan cases must be a non-empty list")
    cases: list[dict[str, Any]] = []
    seen: set[str] = set()
    for index, raw in enumerate(raw_cases):
        case = _require_mapping(raw, f"{name} batch report cases[{index}]")
        case_id = _require_string(case.get("case_id"), f"{name} batch report case_id")
        if case_id in seen:
            raise BatchError(f"{name} batch report repeats case {case_id}")
        seen.add(case_id)
        _require_string(case.get("scenario_id"), f"{name} batch report scenario_id")
        _require_string(case.get("scenario_sha256"), f"{name} batch report scenario_sha256")
        user_response = case.get("user_response")
        if user_response is not None and not isinstance(user_response, str):
            raise BatchError(f"{name} batch report user_response must be a string or null")
        rule_ids = case.get("rule_ids")
        if not isinstance(rule_ids, list) or not all(isinstance(item, str) for item in rule_ids):
            raise BatchError(f"{name} batch report rule_ids must be a list of strings")
        if type(case.get("attempts")) is not int or case.get("attempts") != repeats:
            raise BatchError(f"{name} batch report attempts per case must equal repeats")
        if not isinstance(case.get("pilot"), bool):
            raise BatchError(f"{name} batch report case pilot must be a boolean")
        cases.append(copy.deepcopy(case))
    if planned != len(cases) * len(versions) * repeats:
        raise BatchError(f"{name} batch report planned_attempts does not match cases and repeats")
    return _AJoinPlan(plan=plan, parameters=parameters, cases=tuple(cases), rules_sha256=rules_sha256, repeats=repeats)


def _validate_join_plans(first: _AJoinPlan, second: _AJoinPlan) -> None:
    for key in _JOIN_PARAMETER_KEYS:
        if first.parameters.get(key) != second.parameters.get(key):
            raise BatchError(f"batch reports differ in inputs: {key}")
    first_cases = [{key: value for key, value in case.items() if key != "pilot"} for case in first.cases]
    second_cases = [{key: value for key, value in case.items() if key != "pilot"} for case in second.cases]
    if first_cases != second_cases:
        raise BatchError("batch reports differ in inputs: plan cases")


def _index_a_attempts(report: Mapping[str, Any], plan: _AJoinPlan, name: str) -> dict[tuple[str, int], dict[str, Any]]:
    raw_attempts = report.get("attempts")
    if not isinstance(raw_attempts, list):
        raise BatchError(f"{name} batch report attempts must be a list")
    case_by_id = plan.case_by_id
    entries: dict[tuple[str, int], dict[str, Any]] = {}
    for index, raw in enumerate(raw_attempts):
        entry = _require_mapping(raw, f"{name} batch report attempts[{index}]")
        version = _require_string(entry.get("version"), f"{name} batch report attempts[{index}].version")
        if version != "A":
            raise BatchError(f"{name} batch report must contain only version A attempts, got {version!r}")
        case_id = _require_string(entry.get("case_id"), f"{name} batch report attempts[{index}].case_id")
        case = case_by_id.get(case_id)
        if case is None:
            raise BatchError(f"{name} batch report attempt references unknown case {case_id}")
        repeat = entry.get("repeat")
        if type(repeat) is not int or not 1 <= repeat <= plan.repeats:
            raise BatchError(f"{name} batch report attempt {case_id} A has invalid repeat {repeat!r}")
        key = (case_id, repeat)
        if key in entries:
            raise BatchError(f"{name} batch report repeats attempt {case_id} A {repeat}")
        outcome = entry.get("outcome")
        if outcome not in ("completed", "failed", "skipped"):
            raise BatchError(f"{name} batch report attempt {case_id} A {repeat} has unknown outcome {outcome!r}")
        if (outcome == "skipped") != (not bool(case["pilot"])):
            raise BatchError(f"{name} batch report outcome disagrees with pilot selection for case {case_id}")
        if entry.get("scenario_id") != case["scenario_id"]:
            raise BatchError(f"{name} batch report scenario id differs for case {case_id}")
        if entry.get("scenario_sha256") != case["scenario_sha256"]:
            raise BatchError(f"{name} batch report scenario sha256 differs for case {case_id}")
        if entry.get("rules_sha256") != plan.rules_sha256:
            raise BatchError(f"{name} batch report rules hash differs for case {case_id}")
        if entry.get("rule_ids") != case["rule_ids"]:
            raise BatchError(f"{name} batch report rule_ids differ for case {case_id}")
        entries[key] = dict(entry)
    expected = {(case_id, repeat) for case_id in case_by_id for repeat in range(1, plan.repeats + 1)}
    missing = sorted(expected - set(entries))
    extra = sorted(set(entries) - expected)
    if missing or extra:
        raise BatchError(f"{name} batch report attempts do not match plan: missing={missing} extra={extra}")
    return entries


def join_baseline_reports(first_report: Path, second_report: Path, *, report_out: Path) -> dict[str, Any]:
    """Merge two complementary A-only batch reports into one full A baseline report.

    Each report covers one selection of the same plan; attempts are taken from the
    report where the cell was performed (``completed`` or ``failed``). The source
    reports and records stay untouched, ``record_path`` values are relative to the
    new report, and the merged report can be passed to ``--baseline-report``.
    """
    output = Path(report_out)
    if output.exists():
        raise BatchError(f"report already exists: {output}")
    first_path, first = _load_a_report(first_report)
    second_path, second = _load_a_report(second_report)
    if first.get("batch_id") != second.get("batch_id"):
        raise BatchError("batch reports differ in inputs: batch_id")
    first_plan = _a_report_plan(first, "first")
    second_plan = _a_report_plan(second, "second")
    _validate_join_plans(first_plan, second_plan)
    first_entries = _index_a_attempts(first, first_plan, "first")
    second_entries = _index_a_attempts(second, second_plan, "second")
    merged_attempts: list[dict[str, Any]] = []
    profile_digests: set[str] = set()
    for case in first_plan.cases:
        case_id = str(case["case_id"])
        for repeat in range(1, first_plan.repeats + 1):
            key = (case_id, repeat)
            first_entry = first_entries[key]
            second_entry = second_entries[key]
            first_done = first_entry.get("outcome") != "skipped"
            second_done = second_entry.get("outcome") != "skipped"
            if first_done and second_done:
                raise BatchError(f"two results in one cell: {case_id} A {repeat}")
            if not first_done and not second_done:
                raise BatchError(f"two skipped attempts in one cell: {case_id} A {repeat}")
            source_path, chosen = (first_path, first_entry) if first_done else (second_path, second_entry)
            entry = copy.deepcopy(chosen)
            raw_record_path = entry.get("record_path")
            if isinstance(raw_record_path, str) and raw_record_path:
                record_path = Path(raw_record_path)
                if not record_path.is_absolute():
                    record_path = source_path.parent / record_path
                entry["record_path"] = os.path.relpath(record_path.resolve(), output.resolve().parent)
            profile_digest = entry.get("profile_snapshot_digest")
            if isinstance(profile_digest, str) and profile_digest:
                profile_digests.add(profile_digest)
            merged_attempts.append(entry)
    if len(profile_digests) > 1:
        raise BatchError("batch reports differ in inputs: profile snapshot digest")
    planned = int(first_plan.plan["planned_attempts"])
    merged_plan = copy.deepcopy(first_plan.plan)
    merged_plan.pop("reused_attempts", None)
    merged_parameters = dict(first_plan.parameters)
    merged_parameters["pilot_cases"] = [str(case["case_id"]) for case in first_plan.cases]
    merged_plan["parameters"] = merged_parameters
    merged_plan["cases"] = [{**copy.deepcopy(case), "pilot": True} for case in first_plan.cases]
    merged_plan["pilot_attempts"] = planned
    outcomes = {
        "completed": sum(1 for entry in merged_attempts if entry["outcome"] == "completed"),
        "failed": sum(1 for entry in merged_attempts if entry["outcome"] == "failed"),
        "skipped": sum(1 for entry in merged_attempts if entry["outcome"] == "skipped"),
    }
    usage_payload, forecast = _usage_summary(merged_attempts, full_attempts=planned)
    report: dict[str, Any] = {
        "schema_version": BATCH_REPORT_SCHEMA_VERSION,
        "batch_id": first.get("batch_id"),
        "created_at": datetime.now(timezone.utc).isoformat(),
        "plan": merged_plan,
        "attempts": merged_attempts,
        "outcomes": outcomes,
        "usage": usage_payload,
        "forecast": forecast,
    }
    _write_report(output, report)
    return report


def _write_report(path: Path, report: Mapping[str, Any]) -> None:
    output = Path(path)
    try:
        output.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(report, indent=2, ensure_ascii=False) + "\n"
        with output.open("x", encoding="utf-8") as handle:
            handle.write(payload)
    except FileExistsError as exc:
        raise BatchError(f"report already exists: {output}") from exc
    except OSError as exc:
        raise BatchError(f"cannot write report {output}: {exc}") from exc


def run_pilot(
    config: BatchConfig,
    *,
    report_out: Path,
    runtime: ContainerRuntime | None = None,
    baseline_report: Path | None = None,
) -> dict[str, Any]:
    try:
        selection = scenario.parse_model(config.model, config.effort)
    except scenario.ScenarioError as exc:
        raise BatchError(str(exc)) from exc
    _validate_run_kind(config.kind, selection, config.secret_env)
    baseline = _load_baseline(config, baseline_report) if baseline_report is not None else None
    plan = _plan_payload(config, baseline)
    report_path = Path(report_out)
    if report_path.exists():
        raise BatchError(f"report already exists: {report_path}")
    extra_env = _collect_extra_env(config.secret_env)
    case_by_id = {case.case_id: case for case in config.cases}
    rules_by_version = {entry.version: entry for entry in config.versions}
    planned_entries = _planned_entries(config)
    attempts_payload: list[dict[str, Any]] = []
    for planned in planned_entries:
        case_id = str(planned["case_id"])
        version = str(planned["version"])
        repeat_raw = planned["repeat"]
        if not isinstance(repeat_raw, int) or isinstance(repeat_raw, bool):
            raise BatchError("repeat must be an integer")
        repeat = repeat_raw
        base: dict[str, object] = {"case_id": case_id, "version": version, "repeat": repeat}
        if version == "A" and baseline is not None:
            entry = copy.deepcopy(baseline.entries[(case_id, repeat)])
            entry["reused_from_baseline"] = True
            raw_record_path = entry.get("record_path")
            if isinstance(raw_record_path, str) and raw_record_path:
                record_path = Path(raw_record_path)
                if not record_path.is_absolute():
                    record_path = baseline.base_dir / record_path
                entry["record_path"] = os.path.relpath(record_path.resolve(), report_path.resolve().parent)
            attempts_payload.append(entry)
            continue
        case = case_by_id[case_id]
        rules_entry = rules_by_version[version]
        if not planned["pilot"]:
            attempts_payload.append(
                {
                    **base,
                    "outcome": "skipped",
                    "status": None,
                    "status_reason": None,
                    "skip_reason": "not selected in pilot",
                    "record_id": None,
                    "record_path": None,
                    "attempt_id": None,
                    "error": None,
                    "errors": [],
                    "usage": None,
                    "scenario_id": case.scenario.scenario_id,
                    "scenario_sha256": canonical_json_sha256(case.scenario.raw),
                    "rules_sha256": rules_entry.rules.sha256,
                    "profile_snapshot_digest": None,
                    "rule_ids": list(case.scenario.rule_ids),
                }
            )
            continue
        attempt_work = config.work_dir / f"{case_id}-{version}-r{repeat}"
        try:
            record = scenario.run_scenario(
                case.scenario,
                rules=rules_entry.rules,
                profile_snapshot=config.profile_snapshot,
                work_dir=attempt_work,
                records_dir=config.records_dir,
                kind=config.kind,
                model=config.model,
                effort=config.effort,
                agent=config.agent,
                user_response=case.user_response,
                timeout=config.timeout,
                extra_env=extra_env,
                runtime=runtime,
                rules_path=rules_entry.path,
            )
        except (OSError, ValueError, scenario.ScenarioError, sandbox.SandboxError) as exc:
            attempts_payload.append(
                {
                    **base,
                    "outcome": "failed",
                    "status": None,
                    "status_reason": str(exc),
                    "skip_reason": None,
                    "record_id": None,
                    "record_path": None,
                    "attempt_id": None,
                    "error": str(exc),
                    "errors": [],
                    "usage": None,
                    "scenario_id": case.scenario.scenario_id,
                    "scenario_sha256": canonical_json_sha256(case.scenario.raw),
                    "rules_sha256": rules_entry.rules.sha256,
                    "profile_snapshot_digest": None,
                    "rule_ids": list(case.scenario.rule_ids),
                }
            )
            continue
        record_id = str(record.get("record_id"))
        attempts_payload.append(
            _record_attempt_entry(
                base=base,
                record=record,
                record_path=(config.records_dir / f"{record_id}.json").resolve(),
                case=case,
            )
        )
    outcomes = {
        "completed": sum(1 for entry in attempts_payload if entry["outcome"] == "completed"),
        "failed": sum(1 for entry in attempts_payload if entry["outcome"] == "failed"),
        "skipped": sum(1 for entry in attempts_payload if entry["outcome"] == "skipped"),
    }
    if baseline is None:
        counted_attempts = attempts_payload
        full_attempts = int(plan["planned_attempts"])
    else:
        counted_attempts = [entry for entry in attempts_payload if not entry.get("reused_from_baseline")]
        full_attempts = sum(1 for entry in planned_entries if entry["version"] != "A")
    usage_payload, forecast = _usage_summary(counted_attempts, full_attempts=full_attempts)
    report: dict[str, Any] = {
        "schema_version": BATCH_REPORT_SCHEMA_VERSION,
        "batch_id": config.batch_id,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "plan": plan,
        "attempts": attempts_payload,
        "outcomes": outcomes,
        "usage": usage_payload,
        "forecast": forecast,
    }
    _write_report(report_path, report)
    return report


def repeat_attempt(
    report: Mapping[str, Any],
    *,
    case_id: str,
    version: str,
    repeat: int,
    work_dir: Path,
    records_dir: Path,
    timeout: float | None = None,
    runtime: ContainerRuntime | None = None,
    base_dir: Path | None = None,
) -> dict[str, Any]:
    if report.get("schema_version") != BATCH_REPORT_SCHEMA_VERSION:
        raise BatchError("batch report schema_version is missing or unsupported")
    attempts = report.get("attempts")
    if not isinstance(attempts, list):
        raise BatchError("batch report attempts must be a list")
    found: Mapping[str, Any] | None = None
    for item in attempts:
        if (
            isinstance(item, dict)
            and item.get("case_id") == case_id
            and item.get("version") == version
            and item.get("repeat") == repeat
        ):
            found = item
            break
    if found is None:
        raise BatchError(f"no record for attempt {case_id} {version} repeat {repeat} in batch report")
    record_path_raw = found.get("record_path")
    if not isinstance(record_path_raw, str) or not record_path_raw:
        raise BatchError(f"attempt {case_id} {version} repeat {repeat} has no record to replay")
    record_path = Path(record_path_raw)
    if not record_path.is_absolute() and base_dir is not None:
        record_path = base_dir / record_path
    try:
        return scenario.replay_record(
            record_path,
            work_dir=work_dir,
            records_dir=records_dir,
            timeout=timeout,
            runtime=runtime,
        )
    except (OSError, ValueError, scenario.ScenarioError, sandbox.SandboxError) as exc:
        raise BatchError(f"cannot replay record {record_path_raw}: {exc}") from exc


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="instruction_evals.batch",
        description="Plan and run an instruction-eval batch pilot and repeat selected attempts.",
    )
    subcommands = parser.add_subparsers(dest="command", required=True)
    plan = subcommands.add_parser("plan", help="print planned attempts and parameters without running")
    plan.add_argument("--config", required=True, type=Path, help="batch config JSON file")
    plan.add_argument(
        "--baseline-report", type=Path, default=None, help="saved A-only batch report to reuse version A attempts"
    )
    run = subcommands.add_parser("run", help="run only the explicitly selected pilot cases")
    run.add_argument("--config", required=True, type=Path, help="batch config JSON file")
    run.add_argument("--report-out", required=True, type=Path, help="new file for the batch report")
    run.add_argument(
        "--baseline-report", type=Path, default=None, help="saved A-only batch report to reuse version A attempts"
    )
    repeat = subcommands.add_parser("repeat", help="replay one recorded attempt from a batch report")
    repeat.add_argument("--report", required=True, type=Path, help="existing batch report JSON file")
    repeat.add_argument("--case", required=True, dest="case_id", help="case id from the batch report")
    repeat.add_argument("--version", required=True, help="rules version A or B")
    repeat.add_argument("--repeat", required=True, type=int, help="repeat number from the batch report")
    repeat.add_argument("--records-dir", required=True, type=Path, help="directory for the new attempt record")
    repeat.add_argument("--work-dir", required=True, type=Path, help="new or empty replay work directory")
    repeat.add_argument("--timeout", type=float, default=None)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        if args.command == "plan":
            config = load_batch_config(args.config)
            print(
                json.dumps(
                    plan_batch(config, baseline_report=args.baseline_report),
                    indent=2,
                    ensure_ascii=False,
                )
            )
            return 0
        if args.command == "run":
            config = load_batch_config(args.config)
            report = run_pilot(config, report_out=args.report_out, baseline_report=args.baseline_report)
            outcomes = report.get("outcomes")
            failed = outcomes.get("failed") if isinstance(outcomes, dict) else 1
            summary = {
                "batch_id": report.get("batch_id"),
                "report": str(args.report_out),
                "outcomes": outcomes,
                "usage": report.get("usage"),
                "forecast": report.get("forecast"),
            }
            print(json.dumps(summary, indent=2, ensure_ascii=False))
            return 0 if failed == 0 else 1
        try:
            payload: object = json.loads(Path(args.report).read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, ValueError) as exc:
            raise BatchError(f"cannot read batch report {args.report}: {exc}") from exc
        if not isinstance(payload, dict):
            raise BatchError("batch report must be an object")
        record = repeat_attempt(
            payload,
            case_id=args.case_id,
            version=args.version,
            repeat=args.repeat,
            work_dir=args.work_dir,
            records_dir=args.records_dir,
            timeout=args.timeout,
            base_dir=Path(args.report).resolve().parent,
        )
        record_id = str(record.get("record_id"))
        summary = scenario.record_summary(record, Path(args.records_dir) / f"{record_id}.json")
        summary["source_report"] = str(args.report)
        print(json.dumps(summary, indent=2, ensure_ascii=False))
        return 0 if record.get("status") == "success" else 1
    except (OSError, ValueError, BatchError, scenario.ScenarioError, sandbox.SandboxError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
