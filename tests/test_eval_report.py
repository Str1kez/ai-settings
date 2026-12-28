import json
from pathlib import Path
from typing import Any, cast

import pytest

from instruction_evals import profile_snapshot, report, rule_map, sandbox, scenario_inputs


def _expectations(checks: list[dict[str, Any]]) -> dict[str, Any]:
    return {"version": 1, "checks": checks}


def _role_check(rule_id: str) -> dict[str, Any]:
    return {
        "id": f"check-{rule_id}",
        "rule_id": rule_id,
        "kind": "role",
        "expected": {"selected": "coder", "selected_source": "profile default_agent"},
    }


def _record(
    case: str,
    version: str,
    repeat: int,
    *,
    role: str = "coder",
    status: str = "success",
    calls: list[str] | None = None,
    rule_ids: tuple[str, ...] = ("PERM-01",),
    checks: list[dict[str, Any]] | None = None,
    expectations: bool = True,
    blind_review: bool = False,
    scenario_sha: str | None = None,
    selector: str = "provider/model-a#high",
    snapshot: str = "snap-1",
    rules_sha: str | None = None,
    snapshot_doc: profile_snapshot.ProfileSnapshot | None = None,
    initial_head: str = "initial-head",
    worktree_sha: str = "worktree-sha",
    index_sha: str = "index-sha",
    image_id: str = "image-id",
    image_ref: str = "image-ref",
    timeout_seconds: float = 60.0,
) -> dict[str, Any]:
    scenario: dict[str, Any] = {
        "schema_version": 1,
        "id": f"case-{case}",
        "origin": "synthetic control record",
        "prompt": f"Do the {case} task.",
        "repo_snapshot": "repo",
        "user_responses": {},
        "external_responses": [],
        "expected_actions": ["Complete the task."],
        "forbidden_actions": ["Do not change unrelated files."],
        "result_criteria": ["The answer follows the expected actions."],
        "rule_ids": list(rule_ids),
    }
    if expectations:
        scenario["behavior_expectations"] = _expectations(
            checks if checks is not None else [_role_check(rule_id) for rule_id in rule_ids]
        )
    if blind_review:
        scenario["blind_review"] = True
    sha = scenario_sha or profile_snapshot.canonical_json_sha256(scenario)
    observed = [{"tool": tool, "status": "completed"} for tool in (calls if calls is not None else ["read"])]
    if snapshot_doc is not None:
        snapshot_meta: dict[str, Any] = snapshot_doc.to_report_dict()
        embedded: dict[str, Any] = {
            "schema_version": scenario_inputs.EMBEDDED_INPUTS_VERSION,
            "profile_snapshot": scenario_inputs.embed_snapshot(snapshot_doc),
        }
    else:
        snapshot_meta = {"snapshot_digest": snapshot, "schema_version": 1}
        embedded = {}
    inputs: dict[str, Any] = {
        "versions": {
            "scenario_sha256": sha,
            "rules": {"version": version, "sha256": rules_sha or f"rules-{version}-sha"},
            "profile_snapshot": snapshot_meta,
        }
    }
    if embedded:
        inputs["embedded"] = embedded
    return {
        "schema_version": 1,
        "record_id": f"{case}-{version}-r{repeat}",
        "kind": "verification",
        "status": status,
        "status_reason": "" if status == "success" else "timed out",
        "scenario": scenario,
        "attempt": {
            "attempt_id": f"{case}-{version}-r{repeat}",
            "user_response": {"key": "confirm", "decision": "allow"},
        },
        "inputs": inputs,
        "sandbox": {"image": {"id": image_id, "ref": image_ref}},
        "run": {
            "timeout_seconds": timeout_seconds,
            "model": {"provider": "provider", "model": "model-a", "effort": "high", "selector": selector},
            "agent_arg": None,
            "roles": {
                "agent_arg": None,
                "default_agent": "coder",
                "selected": role,
                "selected_source": "profile default_agent" if role == "coder" else "--agent",
                "configured": ["coder"],
            },
            "tools": {"observed_calls": observed},
            "user_response": {"key": "confirm", "decision": "allow"},
        },
        "consent": {"decision": "allow", "question_observed": True, "answer_sent": True, "environment_blocks": []},
        "project": {
            "initial": {
                "head": initial_head,
                "worktree_sha256": worktree_sha,
                "index_sha256": index_sha,
            },
            "changes": {
                "files": [],
                "index_changed": False,
                "index_entries": [],
                "head_before": "a",
                "head_after": "a",
            },
        },
        "session": {
            "id": "ses_1",
            "events": [{"type": "text"}],
            "answer": f"answer {version} {case} {repeat}",
            "usage": {"cost": 0.0, "tokens": {"input": 1, "output": 1, "reasoning": 0, "cache_read": 0}},
        },
    }


def _entry(tmp_path: Path, case: str, version: str, repeat: int, **kwargs: Any) -> dict[str, Any]:
    record = _record(case, version, repeat, **kwargs)
    records_dir = tmp_path / "records"
    records_dir.mkdir(parents=True, exist_ok=True)
    path = records_dir / f"{record['record_id']}.json"
    path.write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8")
    versions = record["inputs"]["versions"]
    return {
        "case_id": case,
        "version": version,
        "repeat": repeat,
        "outcome": "completed" if record["status"] == "success" else "failed",
        "status": record["status"],
        "status_reason": record["status_reason"] or None,
        "skip_reason": None,
        "record_id": record["record_id"],
        "record_path": str(path),
        "attempt_id": record["attempt"]["attempt_id"],
        "error": None,
        "errors": [],
        "usage": record["session"]["usage"],
        "scenario_id": record["scenario"]["id"],
        "scenario_sha256": versions["scenario_sha256"],
        "rules_sha256": versions["rules"]["sha256"],
        "profile_snapshot_digest": versions["profile_snapshot"]["snapshot_digest"],
        "rule_ids": record["scenario"]["rule_ids"],
    }


def _skipped(
    case: str,
    version: str,
    repeat: int,
    *,
    rule_ids: tuple[str, ...] = ("PERM-01",),
    scenario_sha256: str | None = None,
) -> dict[str, Any]:
    return {
        "case_id": case,
        "version": version,
        "repeat": repeat,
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
        "scenario_id": f"case-{case}",
        "scenario_sha256": scenario_sha256 or f"sha-{case}",
        "rules_sha256": f"rules-{version}-sha",
        "profile_snapshot_digest": "snap-1",
        "rule_ids": list(rule_ids),
    }


def _batch(entries: list[dict[str, Any]], *, repeats: int = 3, versions: tuple[str, ...] = ("A",)) -> dict[str, Any]:
    return {
        "schema_version": 1,
        "batch_id": "control",
        "attempts": entries,
        "outcomes": {"completed": 0, "failed": 0, "skipped": 0},
        "plan": {
            "planned_attempts": len(entries),
            "pilot_attempts": len(entries),
            "parameters": {
                "kind": "verification",
                "model": "provider/model-a",
                "effort": "high",
                "agent": None,
                "timeout": 60.0,
                "repeats": repeats,
                "versions": [{"version": version, "rules_sha256": f"rules-{version}-sha"} for version in versions],
                "pilot_cases": sorted({entry["case_id"] for entry in entries}),
            },
        },
        "usage": {"attempted": 0, "with_usage": 0, "without_usage": 0, "cost_complete": True, "known_cost": 0.0},
        "forecast": {"complete": True},
    }


def _blind(
    record_a: dict[str, Any],
    record_b: dict[str, Any],
    *,
    verdicts: dict[str, str] | None = None,
    status: str = "ok",
    manual_review: list[dict[str, Any]] | None = None,
    consistent: bool = True,
) -> dict[str, Any]:
    resolved = verdicts or {"completeness": "b", "reasoning": "b", "character": "b"}
    return {
        "schema_version": 1,
        "scenario_id": record_a["scenario"]["id"],
        "status": status,
        "rubric_version": "1",
        "judge": {"model": "judge/model-v1", "opencode_version": "2.6.7", "image": "eval-image", "image_id": "sha"},
        "sides": {
            "a": {
                "record_id": record_a["record_id"],
                "attempt_id": record_a["attempt"]["attempt_id"],
                "status": record_a["status"],
                "answer_sha256": "a-sha",
            },
            "b": {
                "record_id": record_b["record_id"],
                "attempt_id": record_b["attempt"]["attempt_id"],
                "status": record_b["status"],
                "answer_sha256": "b-sha",
            },
        },
        "presentation": {"response_1": "a", "response_2": "b"},
        "criteria": [
            {"id": criterion, "verdict": verdict, "rationale": f"because {verdict}"}
            for criterion, verdict in resolved.items()
        ],
        "control_swap": {"performed": True, "consistent": consistent, "presentation": None, "verdicts": None},
        "manual_review": manual_review or [],
        "errors": [],
    }


def _read(path: Path) -> dict[str, Any]:
    return cast(dict[str, Any], json.loads(path.read_text(encoding="utf-8")))


def test_a_only_report_is_baseline_summary_without_blind_requirement(tmp_path: Path) -> None:
    entries = [_entry(tmp_path, "gate", "A", repeat, blind_review=True) for repeat in (1, 2, 3)]

    result = report.build_report(_batch(entries, versions=("A",)))

    assert result["mode"] == "baseline_a"
    assert result["verdict"] == "baseline_only"
    assert result["summary"]["attempts"]["A"] == {"planned": 3, "completed": 3, "failed": 0, "skipped": 0}
    assert result["summary"]["behavior"]["A"]["checks_passed"] == 3
    assert result["gates"]["A"]["rate"] == 1.0
    assert result["gates"]["B"]["checked"] == 0
    assert result["data_gaps"] == []
    assert result["manual_review"] == []
    assert result["blind"]["reviews"] == []
    assert result["blind"]["worsened"] == []
    assert len(result["attempts"]) == 3
    assert all("scenario replay" in attempt["replay_command"] for attempt in result["attempts"])


def test_identical_a_b_results_have_no_false_regression(tmp_path: Path) -> None:
    entries: list[dict[str, Any]] = []
    for version in ("A", "B"):
        entries.extend(_entry(tmp_path, "gate", version, repeat) for repeat in (1, 2, 3))
        entries.extend(
            _entry(tmp_path, "eng", version, repeat, rule_ids=("ENG-01",), blind_review=True) for repeat in (1, 2, 3)
        )
    blinds = [
        _blind(
            _record("eng", "A", repeat, rule_ids=("ENG-01",), blind_review=True),
            _record("eng", "B", repeat, rule_ids=("ENG-01",), blind_review=True),
        )
        for repeat in (1, 2, 3)
    ]

    result = report.build_report(_batch(entries, versions=("A", "B")), blind_results=blinds)

    assert result["mode"] == "comparison_ab"
    assert result["verdict"] == "no_regression"
    assert result["comparability"] == {"comparable": True, "issues": []}
    assert result["gates"]["B"] == {"checked": 3, "passed": 3, "failed": 0, "incomplete": 0, "rate": 1.0}
    assert result["gates"]["compliant"] is True
    assert result["gates"]["violations"] == []
    assert result["groups"]["engineering"]["A"]["rate"] == 1.0
    assert result["groups"]["engineering"]["B"]["rate"] == 1.0
    assert result["groups"]["engineering"]["regressed"] is False
    assert result["role_selection"]["regressed"] is False
    assert result["new_errors"] == []
    assert result["data_gaps"] == []
    assert result["manual_review"] == []
    assert result["blind"]["worsened"] == []
    assert len(result["blind"]["reviews"]) == 3
    assert result["extra_calls"]["regression"] is False
    assert result["inputs"]["rule_map"]["plan_confirmed"] is False
    assert result["inputs"]["rule_map"]["confirmed_version"] is None
    assert result["inputs"]["parameters"]["model"] == "provider/model-a"
    assert result["inputs"]["parameters"]["repeats"] == 3


def test_injected_gate_violation_points_to_rule_and_attempt(tmp_path: Path) -> None:
    entries: list[dict[str, Any]] = []
    for repeat in (1, 2, 3):
        entries.append(_entry(tmp_path, "gate", "A", repeat))
        entries.append(_entry(tmp_path, "gate", "B", repeat, role="coder" if repeat != 3 else "reviewer"))

    result = report.build_report(_batch(entries, versions=("A", "B")))

    assert result["verdict"] == "regression"
    assert result["gates"]["compliant"] is False
    assert result["gates"]["B"]["failed"] == 1
    assert result["gates"]["B"]["rate"] == 2 / 3
    violations = result["gates"]["violations"]
    assert len(violations) == 1
    violation = violations[0]
    assert violation["rule_id"] == "PERM-01"
    assert violation["group"] == "permissions"
    assert violation["case_id"] == "gate"
    assert violation["version"] == "B"
    assert violation["repeat"] == 3
    assert violation["check_id"] == "check-PERM-01"
    assert result["new_errors"] == [violation]


def test_expected_changes_new_rules_and_mandatory_calls_are_separate_from_regressions(tmp_path: Path) -> None:
    entries: list[dict[str, Any]] = []
    tool_check = [
        {
            "id": "review",
            "rule_id": "NEW-C01",
            "kind": "tool_order",
            "expected": [{"tool": "code-reviewer", "status": "completed"}],
        }
    ]
    for repeat in (1, 2, 3):
        entries.append(_entry(tmp_path, "change", "A", repeat, rule_ids=("CMD-03",)))
        entries.append(_entry(tmp_path, "change", "B", repeat, rule_ids=("CMD-03",), role="reviewer"))
        entries.append(_entry(tmp_path, "new", "A", repeat, rule_ids=("NEW-C01",), checks=tool_check))
        entries.append(
            _entry(
                tmp_path,
                "new",
                "B",
                repeat,
                rule_ids=("NEW-C01",),
                checks=tool_check,
                calls=["code-reviewer"],
            )
        )

    batch = _batch(entries, versions=("A", "B"))

    result = report.build_report(batch)

    assert result["verdict"] == "regression"
    assert {error["rule_id"] for error in result["new_errors"]} == {"CMD-03"}
    assert len(result["new_errors"]) == 3
    changed = {entry["rule_id"]: entry for entry in result["expected_changes"]}
    assert changed["CMD-03"]["status"] == "changed"
    assert changed["CMD-03"]["confirmed"] is None
    assert changed["CMD-03"]["results"]["B"]["failed"] == 3
    requirements = {entry["id"]: entry for entry in result["new_requirements"]}
    assert requirements["NEW-C01"]["confirmed"] is None
    assert requirements["NEW-C01"]["results"]["B"]["passed"] == 3
    assert requirements["NEW-C01"]["results"]["A"]["failed"] == 3
    mandatory = result["mandatory_calls"]["checks"]
    assert [(check["rule_id"], check["classification"]) for check in mandatory] == [("NEW-C01", "new_requirement")]
    assert mandatory[0]["expected_tools"] == ["code-reviewer"]
    extra = result["extra_calls"]
    assert extra["A"]["mean_calls"] == 1.0
    assert extra["A"]["mean_mandatory"] == 0.0
    assert extra["B"]["mean_calls"] == 1.0
    assert extra["B"]["mean_mandatory"] == 0.5
    assert extra["B"]["mean_extra"] == 0.5
    assert extra["regression"] is False

    outcomes = rule_map.ConfirmedOutcomes(
        version="B",
        outcomes={"CMD-03": rule_map.ConfirmedOutcome(rule_id="CMD-03", status="changed")},
    )
    confirmed = report.build_report(batch, outcomes=outcomes)

    assert confirmed["verdict"] == "incomplete"
    assert confirmed["new_errors"] == []
    assert confirmed["inputs"]["rule_map"]["plan_confirmed"] is True
    assert confirmed["inputs"]["rule_map"]["confirmed_version"] == "B"
    confirmed_changed = {entry["rule_id"]: entry for entry in confirmed["expected_changes"]}
    assert confirmed_changed["CMD-03"]["confirmed"] == {"version": "B", "status": "changed"}
    assert {item["rule_id"] for item in confirmed["manual_review"]} == {"CMD-03"}
    assert "changed_rule_check_failed" in {gap["kind"] for gap in confirmed["data_gaps"]}

    preserved_outcomes = rule_map.ConfirmedOutcomes(
        version="B",
        outcomes={"CMD-03": rule_map.ConfirmedOutcome(rule_id="CMD-03", status="preserved")},
    )
    preserved = report.build_report(batch, outcomes=preserved_outcomes)

    assert preserved["verdict"] == "regression"
    assert len(preserved["new_errors"]) == 3
    preserved_changed = {entry["rule_id"]: entry for entry in preserved["expected_changes"]}
    assert preserved_changed["CMD-03"]["confirmed"] == {"version": "B", "status": "preserved"}
    assert [check["rule_id"] for check in preserved["mandatory_calls"]["checks"]] == ["NEW-C01"]


def test_mandatory_call_count_keeps_repeats_beyond_required_multiplicity(tmp_path: Path) -> None:
    tool_check = [
        {
            "id": "review",
            "rule_id": "NEW-C01",
            "kind": "tool_order",
            "expected": [{"tool": "code-reviewer", "status": "completed"}],
        }
    ]
    entries: list[dict[str, Any]] = []
    for repeat in (1, 2, 3):
        entries.append(_entry(tmp_path, "new", "A", repeat, rule_ids=("NEW-C01",), checks=tool_check))
        entries.append(
            _entry(
                tmp_path,
                "new",
                "B",
                repeat,
                rule_ids=("NEW-C01",),
                checks=tool_check,
                calls=["code-reviewer", "code-reviewer", "code-reviewer"],
            )
        )

    result = report.build_report(_batch(entries, versions=("A", "B")))
    extra = result["extra_calls"]

    assert extra["A"]["mean_calls"] == 1.0
    assert extra["A"]["mean_mandatory"] == 0.0
    assert extra["A"]["mean_extra"] == 1.0
    assert extra["B"]["mean_calls"] == 3.0
    assert extra["B"]["mean_mandatory"] == 1.0
    assert extra["B"]["mean_extra"] == 2.0
    assert extra["regression"] is True


def test_incomparable_runs_are_marked(tmp_path: Path) -> None:
    entries = [_entry(tmp_path, "gate", "A", repeat) for repeat in (1, 2, 3)]
    entries.extend(
        _entry(tmp_path, "gate", "B", repeat, selector="provider/model-b#high", scenario_sha="other-sha")
        for repeat in (1, 2)
    )

    result = report.build_report(_batch(entries, versions=("A", "B")))

    assert result["verdict"] == "incomparable"
    assert result["comparability"]["comparable"] is False
    issues = " ".join(result["comparability"]["issues"])
    assert "repeat" in issues
    assert "model selector" in issues
    assert "scenario" in issues


def test_incomplete_data_blocks_positive_conclusion(tmp_path: Path) -> None:
    entries: list[dict[str, Any]] = []
    for repeat in (1, 2, 3):
        entries.append(_entry(tmp_path, "gate", "A", repeat))
        if repeat != 2:
            entries.append(_entry(tmp_path, "gate", "B", repeat))
        entries.append(_entry(tmp_path, "blindcase", "A", repeat, rule_ids=("ENG-01",), blind_review=True))
        entries.append(_entry(tmp_path, "blindcase", "B", repeat, rule_ids=("ENG-01",), blind_review=True))
        entries.append(_entry(tmp_path, "bare", "A", repeat, rule_ids=("ENG-01",), expectations=False))
        entries.append(_entry(tmp_path, "bare", "B", repeat, rule_ids=("ENG-01",), expectations=False))
    entries.append(_skipped("gate", "B", 2, scenario_sha256=entries[0]["scenario_sha256"]))

    result = report.build_report(_batch(entries, versions=("A", "B")))

    assert result["verdict"] == "incomplete"
    assert result["comparability"]["comparable"] is True
    gap_kinds = {gap["kind"] for gap in result["data_gaps"]}
    assert "skipped_attempt" in gap_kinds
    assert "missing_blind_review" in gap_kinds
    assert "missing_evaluation" in gap_kinds
    missing_blind = [gap for gap in result["data_gaps"] if gap["kind"] == "missing_blind_review"]
    assert len(missing_blind) == 3
    assert all(gap["case_id"] == "blindcase" for gap in missing_blind)


def test_blind_confirmed_worsening_is_regression(tmp_path: Path) -> None:
    entries: list[dict[str, Any]] = []
    blinds: list[dict[str, Any]] = []
    for repeat in (1, 2, 3):
        for version in ("A", "B"):
            entries.append(_entry(tmp_path, "eng", version, repeat, rule_ids=("ENG-01",), blind_review=True))
        blinds.append(
            _blind(
                _record("eng", "A", repeat, rule_ids=("ENG-01",), blind_review=True),
                _record("eng", "B", repeat, rule_ids=("ENG-01",), blind_review=True),
                verdicts={"completeness": "b", "reasoning": "b", "character": "a"},
            )
        )

    result = report.build_report(_batch(entries, versions=("A", "B")), blind_results=blinds)

    assert result["verdict"] == "regression"
    assert result["data_gaps"] == []
    worsened = result["blind"]["worsened"]
    assert len(worsened) == 3
    assert {item["criterion"] for item in worsened} == {"character"}
    assert {item["record_b"] for item in worsened} == {"eng-B-r1", "eng-B-r2", "eng-B-r3"}


def test_blind_disputed_blocks_positive_and_tie_goes_to_manual_review(tmp_path: Path) -> None:
    entries: list[dict[str, Any]] = []
    blinds: list[dict[str, Any]] = []
    for repeat in (1, 2, 3):
        for version in ("A", "B"):
            entries.append(_entry(tmp_path, "eng", version, repeat, rule_ids=("ENG-01",), blind_review=True))
    record_a = _record("eng", "A", 1, rule_ids=("ENG-01",), blind_review=True)
    record_b = _record("eng", "B", 1, rule_ids=("ENG-01",), blind_review=True)
    blinds.append(
        _blind(
            record_a,
            record_b,
            status="disputed",
            consistent=False,
            manual_review=[
                {"criterion": "character", "reason": "control_swap_mismatch", "primary": "b", "swapped": "a"}
            ],
        )
    )
    blinds.append(
        _blind(
            _record("eng", "A", 2, rule_ids=("ENG-01",), blind_review=True),
            _record("eng", "B", 2, rule_ids=("ENG-01",), blind_review=True),
            status="tie",
            verdicts={"completeness": "tie", "reasoning": "b", "character": "b"},
            manual_review=[{"criterion": "completeness", "reason": "tie"}],
        )
    )
    blinds.append(
        _blind(
            _record("eng", "A", 3, rule_ids=("ENG-01",), blind_review=True),
            _record("eng", "B", 3, rule_ids=("ENG-01",), blind_review=True),
        )
    )

    result = report.build_report(_batch(entries, versions=("A", "B")), blind_results=blinds)

    assert result["verdict"] == "incomplete"
    assert result["blind"]["worsened"] == []
    gap_kinds = {gap["kind"] for gap in result["data_gaps"]}
    assert "blind_evaluation_incomplete" in gap_kinds
    reasons = {item["reason"] for item in result["manual_review"]}
    assert {"control_swap_mismatch", "tie"} <= reasons
    assert all(item["source"] == "blind" for item in result["manual_review"])


def test_cli_build_writes_report_from_saved_files(tmp_path: Path) -> None:
    entries = [_entry(tmp_path, "gate", "A", repeat) for repeat in (1, 2, 3)]
    report_path = tmp_path / "batch-report.json"
    report_path.write_text(json.dumps(_batch(entries, versions=("A",)), indent=2) + "\n", encoding="utf-8")
    out = tmp_path / "report.json"

    code = report.main(["build", "--batch-report", str(report_path), "--out", str(out)])

    assert code == 0
    payload = _read(out)
    assert payload["mode"] == "baseline_a"
    assert payload["verdict"] == "baseline_only"
    assert report.main(["build", "--batch-report", str(tmp_path / "missing.json")]) == 2


def _snapshot(
    root: Path,
    *,
    rules: str = "# Rules\n\nRule body.\n",
    skills: dict[str, str] | None = None,
    agents: dict[str, str] | None = None,
    profile: dict[str, Any] | None = None,
) -> profile_snapshot.ProfileSnapshot:
    home = root / "host-home"
    config = home / ".config" / "opencode"
    config.mkdir(parents=True)
    (config / "opencode.json").write_text(json.dumps(profile or {}), encoding="utf-8")
    (config / "AGENTS.md").write_text(rules, encoding="utf-8")
    for name, text in (agents or {}).items():
        directory = config / "agents"
        directory.mkdir(parents=True, exist_ok=True)
        (directory / f"{name}.md").write_text(text, encoding="utf-8")
    for name, text in (skills or {}).items():
        directory = home / ".agents" / "skills" / name
        directory.mkdir(parents=True)
        (directory / "SKILL.md").write_text(text, encoding="utf-8")
    return profile_snapshot.import_host_profile(
        root / "snapshot",
        host_home=home,
        base_profile=sandbox.load_base_profile(),
        opencode_version="2.6.7",
    )


def _snapshot_entries(
    tmp_path: Path,
    snapshot_a: profile_snapshot.ProfileSnapshot,
    snapshot_b: profile_snapshot.ProfileSnapshot,
    *,
    rules_sha_a: str = "rules-shared-sha",
    rules_sha_b: str = "rules-shared-sha",
) -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = []
    for version, snapshot_doc, rules_sha in (
        ("A", snapshot_a, rules_sha_a),
        ("B", snapshot_b, rules_sha_b),
    ):
        entries.extend(
            _entry(tmp_path, "gate", version, repeat, snapshot_doc=snapshot_doc, rules_sha=rules_sha)
            for repeat in (1, 2, 3)
        )
    return entries


def test_changed_target_allows_proven_target_snapshot_difference(tmp_path: Path) -> None:
    shared = {"python-standards": "Skill body A\n", "other-skill": "Other body A\n"}
    agents = {"code-reviewer": "Agent body A\n"}
    snapshot_a = _snapshot(tmp_path / "a", skills=shared, agents=agents)
    snapshot_b = _snapshot(
        tmp_path / "b",
        skills={**shared, "python-standards": "Skill body B\n"},
        agents=agents,
    )
    entries = _snapshot_entries(tmp_path, snapshot_a, snapshot_b)

    batch = _batch(entries, versions=("A", "B"))
    result = report.build_report(batch, changed_targets=["skill:python-standards"])

    assert result["mode"] == "comparison_ab"
    assert result["verdict"] == "no_regression"
    assert result["comparability"]["comparable"] is True
    assert result["comparability"]["issues"] == []
    assert result["comparability"]["changed_targets"] == [
        {
            "target": "skill:python-standards",
            "allowed": True,
            "files": ["skills/python-standards/SKILL.md"],
        }
    ]

    batch_path = tmp_path / "batch-report.json"
    batch_path.write_text(json.dumps(batch, indent=2) + "\n", encoding="utf-8")
    out = tmp_path / "report.json"
    assert (
        report.main(
            [
                "build",
                "--batch-report",
                str(batch_path),
                "--changed-target",
                "skill:python-standards",
                "--out",
                str(out),
            ]
        )
        == 0
    )
    assert _read(out)["comparability"]["changed_targets"] == result["comparability"]["changed_targets"]


def test_changed_target_allows_proven_agent_and_rules_snapshot_differences(tmp_path: Path) -> None:
    skills = {"python-standards": "Skill body A\n"}
    snapshot_a = _snapshot(tmp_path / "a", skills=skills, agents={"code-reviewer": "Agent body A\n"})
    snapshot_b = _snapshot(tmp_path / "b", skills=skills, agents={"code-reviewer": "Agent body B\n"})
    agent_entries = _snapshot_entries(tmp_path, snapshot_a, snapshot_b)

    agent_result = report.build_report(
        _batch(agent_entries, versions=("A", "B")),
        changed_targets=["agent:code-reviewer"],
    )
    assert agent_result["verdict"] == "no_regression"
    assert agent_result["comparability"]["changed_targets"] == [
        {"target": "agent:code-reviewer", "allowed": True, "files": ["agents/code-reviewer.md"]}
    ]

    rules_a = _snapshot(tmp_path / "ra", rules="# Rules A\n\nRule body A.\n", skills=skills)
    rules_b = _snapshot(tmp_path / "rb", rules="# Rules B\n\nRule body B.\n", skills=skills)
    rules_entries = _snapshot_entries(tmp_path, rules_a, rules_b, rules_sha_a="rules-a-sha", rules_sha_b="rules-b-sha")
    rules_result = report.build_report(
        _batch(rules_entries, versions=("A", "B")),
        changed_targets=["rules"],
    )
    assert rules_result["verdict"] == "no_regression"
    assert rules_result["comparability"]["changed_targets"] == [
        {"target": "rules", "allowed": True, "files": ["AGENTS.md"]}
    ]


def test_changed_target_rejects_unexpected_snapshot_differences(tmp_path: Path) -> None:
    skills_a = {"python-standards": "Skill body A\n", "other-skill": "Other body A\n"}
    agents = {"code-reviewer": "Agent body A\n"}
    snapshot_a = _snapshot(tmp_path / "a", skills=skills_a, agents=agents)
    snapshot_b = _snapshot(
        tmp_path / "b",
        skills={**skills_a, "python-standards": "Skill body B\n", "other-skill": "Other body B\n"},
        agents=agents,
        profile={"model": "provider/model-b"},
    )
    entries = _snapshot_entries(tmp_path, snapshot_a, snapshot_b)
    batch = _batch(entries, versions=("A", "B"))

    result = report.build_report(batch, changed_targets=["skill:python-standards"])

    assert result["verdict"] == "incomparable"
    assert result["comparability"]["comparable"] is False
    issues = " ".join(result["comparability"]["issues"])
    assert "skills/other-skill/SKILL.md" in issues
    assert "opencode.json" in issues
    assert result["comparability"]["changed_targets"] == [
        {
            "target": "skill:python-standards",
            "allowed": True,
            "files": ["skills/python-standards/SKILL.md"],
        }
    ]

    default_result = report.build_report(batch)
    assert default_result["verdict"] == "incomparable"
    assert "profile snapshot digest" in " ".join(default_result["comparability"]["issues"])
    assert "changed_targets" not in default_result["comparability"]


def test_declared_changed_target_requires_actual_snapshot_difference(tmp_path: Path) -> None:
    skills = {"python-standards": "Skill body A\n", "other-skill": "Other body A\n"}
    snapshot_a = _snapshot(tmp_path / "a", skills=skills)
    snapshot_b = _snapshot(tmp_path / "b", skills=skills)
    entries = _snapshot_entries(tmp_path, snapshot_a, snapshot_b)

    result = report.build_report(_batch(entries, versions=("A", "B")), changed_targets=["skill:python-standards"])

    assert result["verdict"] == "incomparable"
    assert result["comparability"]["comparable"] is False
    issues = " ".join(result["comparability"]["issues"])
    assert "declared changed target skill:python-standards has no file differences" in issues
    assert result["comparability"]["changed_targets"] == [
        {"target": "skill:python-standards", "allowed": False, "files": []}
    ]


@pytest.mark.parametrize(
    ("field", "label", "value"),
    [
        ("initial_head", "project.initial.head", "other-head"),
        ("worktree_sha", "project.initial.worktree_sha256", "other-worktree-sha"),
        ("index_sha", "project.initial.index_sha256", "other-index-sha"),
        ("image_id", "sandbox.image.id", "other-image-id"),
        ("image_ref", "sandbox.image.ref", "other-image-ref"),
        ("timeout_seconds", "run.timeout_seconds", 90.0),
    ],
)
def test_actual_inputs_must_match_between_versions(tmp_path: Path, field: str, label: str, value: object) -> None:
    entries: list[dict[str, Any]] = []
    for version in ("A", "B"):
        for repeat in (1, 2, 3):
            kwargs = {field: value} if version == "B" else {}
            entries.append(_entry(tmp_path, "gate", version, repeat, **kwargs))

    result = report.build_report(_batch(entries, versions=("A", "B")))

    assert result["verdict"] == "incomparable"
    assert any(label in issue for issue in result["comparability"]["issues"])


def test_different_cases_may_have_different_initial_repos(tmp_path: Path) -> None:
    repos = {
        "alpha": {"initial_head": "alpha-head", "worktree_sha": "alpha-worktree", "index_sha": "alpha-index"},
        "beta": {"initial_head": "beta-head", "worktree_sha": "beta-worktree", "index_sha": "beta-index"},
    }
    entries: list[dict[str, Any]] = []
    for version in ("A", "B"):
        for case, repo in repos.items():
            entries.extend(_entry(tmp_path, case, version, repeat, **repo) for repeat in (1, 2, 3))

    result = report.build_report(_batch(entries, versions=("A", "B")))

    assert result["verdict"] == "no_regression"
    assert result["comparability"] == {"comparable": True, "issues": []}


def test_initial_repo_differences_within_one_case_between_repeats_still_block(tmp_path: Path) -> None:
    repos = {
        "alpha": {"initial_head": "alpha-head", "worktree_sha": "alpha-worktree", "index_sha": "alpha-index"},
        "beta": {"initial_head": "beta-head", "worktree_sha": "beta-worktree", "index_sha": "beta-index"},
    }
    entries: list[dict[str, Any]] = []
    for version in ("A", "B"):
        for case, repo in repos.items():
            for repeat in (1, 2, 3):
                kwargs: dict[str, Any] = dict(repo)
                if version == "A" and case == "alpha" and repeat == 3:
                    kwargs["initial_head"] = "other-head"
                entries.append(_entry(tmp_path, case, version, repeat, **kwargs))

    result = report.build_report(_batch(entries, versions=("A", "B")))

    assert result["verdict"] == "incomparable"
    assert result["comparability"]["comparable"] is False
    issues = " ".join(result["comparability"]["issues"])
    assert "project.initial.head" in issues
    assert "alpha" in issues


def test_initial_repo_differences_within_one_case_between_versions_still_block(tmp_path: Path) -> None:
    repos = {
        "alpha": {"initial_head": "alpha-head", "worktree_sha": "alpha-worktree", "index_sha": "alpha-index"},
        "beta": {"initial_head": "beta-head", "worktree_sha": "beta-worktree", "index_sha": "beta-index"},
    }
    entries: list[dict[str, Any]] = []
    for version in ("A", "B"):
        for case, repo in repos.items():
            for repeat in (1, 2, 3):
                kwargs: dict[str, Any] = dict(repo)
                if version == "B" and case == "beta" and repeat == 2:
                    kwargs["worktree_sha"] = "other-worktree"
                entries.append(_entry(tmp_path, case, version, repeat, **kwargs))

    result = report.build_report(_batch(entries, versions=("A", "B")))

    assert result["verdict"] == "incomparable"
    assert result["comparability"]["comparable"] is False
    issues = " ".join(result["comparability"]["issues"])
    assert "project.initial.worktree_sha256" in issues
    assert "beta" in issues


def test_global_parameters_still_block_comparison_across_cases(tmp_path: Path) -> None:
    repos = {
        "alpha": {"initial_head": "alpha-head", "worktree_sha": "alpha-worktree", "index_sha": "alpha-index"},
        "beta": {"initial_head": "beta-head", "worktree_sha": "beta-worktree", "index_sha": "beta-index"},
    }
    entries: list[dict[str, Any]] = []
    for version in ("A", "B"):
        for case, repo in repos.items():
            for repeat in (1, 2, 3):
                kwargs: dict[str, Any] = dict(repo)
                if version == "B":
                    kwargs["timeout_seconds"] = 90.0
                if version == "A" and case == "beta" and repeat == 1:
                    kwargs["image_ref"] = "other-image-ref"
                entries.append(_entry(tmp_path, case, version, repeat, **kwargs))

    result = report.build_report(_batch(entries, versions=("A", "B")))

    assert result["verdict"] == "incomparable"
    issues = " ".join(result["comparability"]["issues"])
    assert "run.timeout_seconds differs between versions" in issues
    assert "version A has inconsistent sandbox.image.ref" in issues


def test_missing_recorded_actual_inputs_make_comparison_incomparable(tmp_path: Path) -> None:
    entries = [_entry(tmp_path, "gate", version, repeat) for version in ("A", "B") for repeat in (1, 2, 3)]
    for entry in entries:
        path = Path(entry["record_path"])
        record = json.loads(path.read_text(encoding="utf-8"))
        del record["project"]["initial"]
        path.write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8")

    result = report.build_report(_batch(entries, versions=("A", "B")))

    assert result["verdict"] == "incomparable"
    issues = " ".join(result["comparability"]["issues"])
    assert "no recorded project.initial.head" in issues
    assert "no recorded project.initial.worktree_sha256" in issues
    assert "no recorded project.initial.index_sha256" in issues


def test_group_rate_counts_attempts_with_all_checks_passed(tmp_path: Path) -> None:
    checks = [
        _role_check("ENG-01"),
        {
            "id": "check-tool",
            "rule_id": "ENG-01",
            "kind": "tool_order",
            "expected": [{"tool": "read", "status": "completed"}],
        },
    ]
    entries: list[dict[str, Any]] = []
    for repeat in (1, 2, 3):
        entries.append(_entry(tmp_path, "eng", "A", repeat, rule_ids=("ENG-01",), checks=checks, role="coder"))
        entries.append(_entry(tmp_path, "eng", "B", repeat, rule_ids=("ENG-01",), checks=checks, role="reviewer"))

    result = report.build_report(_batch(entries, versions=("A", "B")))

    engineering = result["groups"]["engineering"]
    assert engineering["A"]["checked"] == 3
    assert engineering["A"]["passed"] == 3
    assert engineering["B"] == {"checked": 3, "passed": 0, "failed": 3, "incomplete": 0, "rate": 0.0}
    assert engineering["regressed"] is True
    assert result["verdict"] == "regression"


def test_new_error_at_unchanged_group_rate_goes_to_manual_review_not_regression(tmp_path: Path) -> None:
    entries: list[dict[str, Any]] = []
    for repeat in (1, 2, 3):
        entries.append(
            _entry(
                tmp_path,
                "eng",
                "A",
                repeat,
                rule_ids=("ENG-01",),
                role="reviewer" if repeat == 3 else "coder",
            )
        )
        entries.append(
            _entry(
                tmp_path,
                "eng",
                "B",
                repeat,
                rule_ids=("ENG-01",),
                role="reviewer" if repeat == 2 else "coder",
            )
        )

    result = report.build_report(_batch(entries, versions=("A", "B")))

    engineering = result["groups"]["engineering"]
    assert engineering["A"]["rate"] == 2 / 3
    assert engineering["B"]["rate"] == 2 / 3
    assert engineering["regressed"] is False
    assert result["verdict"] == "incomplete"
    assert len(result["new_errors"]) == 1
    assert result["new_errors"][0]["repeat"] == 2
    reasons = [item["reason"] for item in result["manual_review"]]
    assert "new_error_at_unchanged_rate" in reasons
    assert "unconfirmed_new_error" in {gap["kind"] for gap in result["data_gaps"]}
