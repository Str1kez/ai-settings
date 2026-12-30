import json
from pathlib import Path
from typing import Any

from instruction_evals import rule_map
from tests.helpers import REPO_ROOT, run, run_unchecked


def make_rule(
    rule_id: str,
    group: str,
    check: dict[str, str],
    *,
    version: str = "A",
    scope: str | None = None,
) -> dict[str, Any]:
    rule: dict[str, Any] = {
        "id": rule_id,
        "source": {
            "version": version,
            "file": "docs/ai/test-rules.md",
            "section": "Test section",
            "anchor": f"anchor for {rule_id}",
        },
        "group": group,
        "behavior": f"Наблюдаемое поведение {rule_id}",
        "check": check,
    }
    if scope is not None:
        rule["scope"] = scope
    return rule


def make_plan(
    rule_id: str,
    status: str = "preserved",
    *,
    destination: str | None = "docs/ai/test-rules.md",
    reason: str | None = None,
    expected_difference: str | None = None,
    later: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    return {
        "rule_id": rule_id,
        "status": status,
        "destination": destination,
        "reason": reason,
        "expected_difference": expected_difference,
        "later": later or [],
    }


def control_rules() -> dict[str, Any]:
    return {
        "version": "A",
        "package_version": "2.4.0",
        "groups": {
            "hard_gates": "Жёсткие запреты",
            "engineering": "Инженерные правила",
        },
        "rules": [
            make_rule(
                "HG-01",
                "hard_gates",
                {"type": "scenario", "description": "Сценарий с падающим тестом"},
            ),
            make_rule(
                "ENG-01",
                "engineering",
                {"type": "manual", "procedure": "Проверить вручную по чек-листу"},
            ),
        ],
    }


def control_plan() -> dict[str, Any]:
    return {
        "base_version": "A",
        "target_version": "B",
        "entries": [
            make_plan("HG-01"),
            make_plan("ENG-01"),
        ],
        "new_requirements": [],
    }


def make_baseline(rules_data: dict[str, Any]) -> dict[str, Any]:
    installed = [
        rule["id"]
        for rule in rules_data["rules"]
        if rule.get("scope", rule_map.SCOPE_INSTALLED) == rule_map.SCOPE_INSTALLED
    ]
    optional = [rule["id"] for rule in rules_data["rules"] if rule.get("scope") == rule_map.SCOPE_OPTIONAL]
    baseline: dict[str, Any] = {
        "version": rules_data["version"],
        "package_version": rules_data["package_version"],
        "rule_ids": installed,
    }
    if optional:
        baseline["optional_rule_ids"] = optional
    return baseline


def control_rules_with_optional() -> dict[str, Any]:
    rules_data = control_rules()
    rules_data["groups"]["ml"] = "ML-правила"
    rules_data["rules"].append(
        make_rule(
            "ML-02",
            "ml",
            {"type": "scenario", "description": "Сценарий ML-задачи"},
            scope="optional",
        )
    )
    return rules_data


def control_plan_with_optional() -> dict[str, Any]:
    plan = control_plan()
    plan["entries"].append(make_plan("ML-02"))
    return plan


def write_map(
    target: Path,
    rules_data: dict[str, Any],
    plan_data: dict[str, Any],
    baseline_data: dict[str, Any] | None = None,
) -> Path:
    target.mkdir(parents=True, exist_ok=True)
    baseline = baseline_data if baseline_data is not None else make_baseline(rules_data)
    (target / "rules_a.json").write_text(json.dumps(rules_data, ensure_ascii=False), encoding="utf-8")
    (target / "plan_b.json").write_text(json.dumps(plan_data, ensure_ascii=False), encoding="utf-8")
    (target / "rules_a_baseline.json").write_text(json.dumps(baseline, ensure_ascii=False), encoding="utf-8")
    return target


def test_real_rule_map_is_valid() -> None:
    rule_map_data = rule_map.load_rule_map()

    errors = rule_map.validate_rule_map(rule_map_data)

    assert errors == []
    assert rule_map_data.version == "A"
    rule_ids = {rule.id for rule in rule_map_data.rules}
    assert {"HG-01", "PERM-01", "ENG-03", "DELEG-01", "ML-01"} <= rule_ids
    assert {entry.rule_id for entry in rule_map_data.plan} == rule_ids
    assert rule_map_data.new_requirements


def test_real_rule_map_separates_installed_and_optional_rules() -> None:
    rule_map_data = rule_map.load_rule_map()
    installed = {rule.id for rule in rule_map_data.rules if rule.scope == rule_map.SCOPE_INSTALLED}
    optional = {rule.id for rule in rule_map_data.rules if rule.scope == rule_map.SCOPE_OPTIONAL}

    assert len(installed) == 197
    assert optional == {f"ML-{number:02d}" for number in range(2, 15)}
    assert "ML-01" in installed
    assert set(rule_map_data.baseline.rule_ids) == installed
    assert set(rule_map_data.baseline.optional_rule_ids) == optional
    assert {entry.rule_id for entry in rule_map_data.plan} == installed | optional


def test_control_map_is_valid(tmp_path: Path) -> None:
    data = rule_map.load_rule_map(write_map(tmp_path, control_rules(), control_plan()))

    assert rule_map.validate_rule_map(data) == []


def test_duplicate_rule_id_is_detected(tmp_path: Path) -> None:
    rules_data = control_rules()
    rules_data["rules"].append(rules_data["rules"][0])
    data = rule_map.load_rule_map(write_map(tmp_path, rules_data, control_plan()))

    errors = rule_map.validate_rule_map(data)

    assert any("duplicate" in error and "HG-01" in error for error in errors)


def test_requirement_missing_from_plan_is_detected(tmp_path: Path) -> None:
    plan = control_plan()
    plan["entries"] = [entry for entry in plan["entries"] if entry["rule_id"] != "ENG-01"]
    data = rule_map.load_rule_map(write_map(tmp_path, control_rules(), plan))

    errors = rule_map.validate_rule_map(data)

    assert any("missing" in error and "ENG-01" in error for error in errors)


def test_rule_deleted_from_map_and_plan_is_detected_by_baseline(tmp_path: Path) -> None:
    rules_data = control_rules()
    rules_data["rules"] = [rule for rule in rules_data["rules"] if rule["id"] != "ENG-01"]
    plan = control_plan()
    plan["entries"] = [entry for entry in plan["entries"] if entry["rule_id"] != "ENG-01"]
    baseline = {"version": "A", "package_version": "2.4.0", "rule_ids": ["HG-01", "ENG-01"]}
    data = rule_map.load_rule_map(write_map(tmp_path, rules_data, plan, baseline))

    errors = rule_map.validate_rule_map(data)

    assert any("missing original rule" in error and "ENG-01" in error for error in errors)


def test_plan_base_version_mismatch_is_detected(tmp_path: Path) -> None:
    plan = control_plan()
    plan["base_version"] = "Z"
    data = rule_map.load_rule_map(write_map(tmp_path, control_rules(), plan))

    errors = rule_map.validate_rule_map(data)

    assert any("base version" in error and "Z" in error for error in errors)


def test_baseline_version_and_package_version_mismatch_is_detected(tmp_path: Path) -> None:
    baseline = {"version": "Z", "package_version": "1.0.0", "rule_ids": ["HG-01", "ENG-01"]}
    data = rule_map.load_rule_map(write_map(tmp_path, control_rules(), control_plan(), baseline))

    errors = rule_map.validate_rule_map(data)

    assert any("baseline version" in error and "Z" in error for error in errors)
    assert any("baseline package version" in error and "1.0.0" in error for error in errors)


def test_rule_absent_from_baseline_is_detected(tmp_path: Path) -> None:
    baseline = {"version": "A", "package_version": "2.4.0", "rule_ids": ["HG-01"]}
    data = rule_map.load_rule_map(write_map(tmp_path, control_rules(), control_plan(), baseline))

    errors = rule_map.validate_rule_map(data)

    assert any("not in baseline" in error and "ENG-01" in error for error in errors)


def test_optional_rule_missing_from_optional_baseline_is_detected(tmp_path: Path) -> None:
    baseline = {
        "version": "A",
        "package_version": "2.4.0",
        "rule_ids": ["HG-01", "ENG-01"],
    }
    data = rule_map.load_rule_map(
        write_map(tmp_path, control_rules_with_optional(), control_plan_with_optional(), baseline)
    )

    errors = rule_map.validate_rule_map(data)

    assert any("not in baseline" in error and "ML-02" in error for error in errors)


def test_scope_mismatch_between_rule_and_baseline_is_detected(tmp_path: Path) -> None:
    baseline = {
        "version": "A",
        "package_version": "2.4.0",
        "rule_ids": ["HG-01", "ENG-01", "ML-02"],
    }
    data = rule_map.load_rule_map(
        write_map(tmp_path, control_rules_with_optional(), control_plan_with_optional(), baseline)
    )

    errors = rule_map.validate_rule_map(data)

    assert any("scope mismatch" in error and "ML-02" in error for error in errors)


def test_optional_rule_removed_from_map_is_detected_by_optional_baseline(tmp_path: Path) -> None:
    rules_data = control_rules_with_optional()
    rules_data["rules"] = [rule for rule in rules_data["rules"] if rule["id"] != "ML-02"]
    plan = control_plan_with_optional()
    plan["entries"] = [entry for entry in plan["entries"] if entry["rule_id"] != "ML-02"]
    baseline = make_baseline(control_rules_with_optional())
    data = rule_map.load_rule_map(write_map(tmp_path, rules_data, plan, baseline))

    errors = rule_map.validate_rule_map(data)

    assert any("missing optional rule" in error and "ML-02" in error for error in errors)


def test_unknown_scope_is_detected(tmp_path: Path) -> None:
    rules_data = control_rules_with_optional()
    rules_data["rules"][-1]["scope"] = "sometimes"
    data = rule_map.load_rule_map(write_map(tmp_path, rules_data, control_plan_with_optional()))

    errors = rule_map.validate_rule_map(data)

    assert any("unknown scope" in error and "ML-02" in error for error in errors)


def test_removal_without_reason_and_expected_difference_is_rejected(tmp_path: Path) -> None:
    plan = control_plan()
    plan["entries"][0] = make_plan("HG-01", "removed", destination=None)
    data = rule_map.load_rule_map(write_map(tmp_path, control_rules(), plan))

    errors = rule_map.validate_rule_map(data)

    assert any("removed" in error and "HG-01" in error and "reason" in error for error in errors)
    assert any("removed" in error and "HG-01" in error and "expected difference" in error for error in errors)


def test_justified_removal_is_valid(tmp_path: Path) -> None:
    plan = control_plan()
    plan["entries"][0] = make_plan(
        "HG-01",
        "removed",
        destination=None,
        reason="Спек: правило перенесено в Hard Gates",
        expected_difference="Удаление из постоянного контекста, поведение остаётся",
    )
    data = rule_map.load_rule_map(write_map(tmp_path, control_rules(), plan))

    assert rule_map.validate_rule_map(data) == []


def test_new_requirement_is_validated_separately(tmp_path: Path) -> None:
    plan = control_plan()
    plan["new_requirements"] = [
        {
            "id": "NEW-C01",
            "stage": "C",
            "group": "engineering",
            "behavior": "Новое поведение",
            "location": "docs/ai/test-rules.md, новый раздел",
            "reason": "Спек: новое требование",
            "expected_difference": "Агент делает новое действие",
            "check": {"type": "scenario", "description": "Сценарий нового поведения"},
        }
    ]
    data = rule_map.load_rule_map(write_map(tmp_path, control_rules(), plan))
    assert rule_map.validate_rule_map(data) == []

    plan["new_requirements"][0]["reason"] = ""
    data = rule_map.load_rule_map(write_map(tmp_path, control_rules(), plan))
    errors = rule_map.validate_rule_map(data)
    assert any("NEW-C01" in error and "reason" in error for error in errors)


def test_plan_is_reported_separately_from_confirmed_outcome(tmp_path: Path) -> None:
    data_dir = write_map(tmp_path / "map", control_rules(), control_plan())
    data = rule_map.load_rule_map(data_dir)

    planned = rule_map.build_report(data)
    assert planned["confirmed_version"] is None
    assert planned["rules"][0]["planned"]["status"] == "preserved"
    assert planned["rules"][0]["confirmed"] is None

    outcomes_path = tmp_path / "outcomes_b.json"
    outcomes_path.write_text(
        json.dumps(
            {
                "version": "B",
                "entries": [{"rule_id": "HG-01", "status": "preserved"}],
            }
        ),
        encoding="utf-8",
    )
    outcomes = rule_map.load_outcomes(outcomes_path)
    confirmed = rule_map.build_report(data, outcomes)

    assert confirmed["confirmed_version"] == "B"
    assert confirmed["rules"][0]["confirmed"] == {"version": "B", "status": "preserved"}
    assert confirmed["rules"][1]["confirmed"] is None
    assert rule_map.validate_rule_map(data, outcomes) == []


def test_duplicate_confirmed_outcome_is_detected(tmp_path: Path) -> None:
    data = rule_map.load_rule_map(write_map(tmp_path / "map", control_rules(), control_plan()))
    outcomes_path = tmp_path / "outcomes_b.json"
    outcomes_path.write_text(
        json.dumps(
            {
                "version": "B",
                "entries": [
                    {"rule_id": "HG-01", "status": "preserved"},
                    {"rule_id": "HG-01", "status": "changed"},
                ],
            }
        ),
        encoding="utf-8",
    )

    outcomes = rule_map.load_outcomes(outcomes_path)
    errors = rule_map.validate_rule_map(data, outcomes)

    assert any("duplicate" in error and "HG-01" in error for error in errors)


def test_coverage_gaps_distinguish_manual_and_unlinked_scenarios(tmp_path: Path) -> None:
    data = rule_map.load_rule_map(write_map(tmp_path, control_rules(), control_plan()))

    all_gaps = rule_map.coverage_gaps(data)
    by_id = {gap.rule_id: gap for gap in all_gaps}
    assert by_id["HG-01"].reason == "scenario_not_linked"
    assert by_id["ENG-01"].reason == "manual_only"

    covered = rule_map.coverage_gaps(data, {"HG-01"})
    assert [gap.rule_id for gap in covered] == ["ENG-01"]


def test_cli_validates_control_map_and_reports_gaps(tmp_path: Path) -> None:
    data_dir = write_map(tmp_path / "map", control_rules(), control_plan())
    script = REPO_ROOT / "scripts/instruction_evals/rule_map.py"

    ok = run(["python3", script, "--data", data_dir, "validate"], tmp_path)
    assert '"ok": true' in ok.stdout

    gaps = run(["python3", script, "--data", data_dir, "gaps", "--covered-id", "HG-01"], tmp_path)
    payload = json.loads(gaps.stdout)
    assert [gap["rule_id"] for gap in payload] == ["ENG-01"]

    broken = control_rules()
    broken["rules"].append(broken["rules"][0])
    write_map(data_dir, broken, control_plan())
    result = run_unchecked(["python3", script, "--data", data_dir, "validate"], tmp_path)
    assert result.returncode == 1
    assert "duplicate" in result.stderr


def test_cli_show_rule_from_real_map(tmp_path: Path) -> None:
    script = REPO_ROOT / "scripts/instruction_evals/rule_map.py"

    result = run(["python3", script, "show", "HG-01"], tmp_path)

    payload = json.loads(result.stdout)
    assert payload["id"] == "HG-01"
    assert payload["group"] == "hard_gates"
    assert payload["planned"]["status"] in rule_map.STATUSES


def test_coverage_gaps_are_split_by_scope(tmp_path: Path) -> None:
    data_dir = write_map(tmp_path, control_rules_with_optional(), control_plan_with_optional())
    data = rule_map.load_rule_map(data_dir)

    installed_gaps = rule_map.coverage_gaps(data)
    assert {gap.rule_id for gap in installed_gaps} == {"HG-01", "ENG-01"}
    assert all(gap.scope == rule_map.SCOPE_INSTALLED for gap in installed_gaps)

    optional_gaps = rule_map.coverage_gaps(data, scope=rule_map.SCOPE_OPTIONAL)
    assert [gap.rule_id for gap in optional_gaps] == ["ML-02"]
    assert optional_gaps[0].scope == rule_map.SCOPE_OPTIONAL

    all_gaps = rule_map.coverage_gaps(data, scope=rule_map.SCOPE_ALL, covered_rule_ids={"HG-01"})
    assert {gap.rule_id for gap in all_gaps} == {"ENG-01", "ML-02"}

    assert rule_map.coverage_gaps(data, {"ML-02"}, scope=rule_map.SCOPE_OPTIONAL) == []


def test_report_and_summary_mark_rule_scope(tmp_path: Path) -> None:
    data_dir = write_map(tmp_path, control_rules_with_optional(), control_plan_with_optional())
    data = rule_map.load_rule_map(data_dir)

    report = rule_map.build_report(data)
    scopes = {rule["id"]: rule["scope"] for rule in report["rules"]}
    assert scopes["HG-01"] == rule_map.SCOPE_INSTALLED
    assert scopes["ML-02"] == rule_map.SCOPE_OPTIONAL
    assert report["rules_by_scope"] == {rule_map.SCOPE_INSTALLED: 2, rule_map.SCOPE_OPTIONAL: 1}

    summary = rule_map.build_summary(data)
    assert summary["rules"] == 3
    assert summary["rules_by_scope"] == {rule_map.SCOPE_INSTALLED: 2, rule_map.SCOPE_OPTIONAL: 1}
    assert summary["coverage_gaps_by_scope"] == {rule_map.SCOPE_INSTALLED: 2, rule_map.SCOPE_OPTIONAL: 1}


def test_verify_installed_anchors_checks_explicit_flat_text(tmp_path: Path) -> None:
    data_dir = write_map(tmp_path, control_rules_with_optional(), control_plan_with_optional())
    data = rule_map.load_rule_map(data_dir)
    flat_text = "anchor for HG-01\nanchor for ENG-01\n"

    assert rule_map.verify_installed_anchors(data, flat_text) == []

    missing = rule_map.verify_installed_anchors(data, "anchor for HG-01\n")
    assert missing == ["ENG-01"]

    with_optional = flat_text + "anchor for ML-02\n"
    assert rule_map.verify_installed_anchors(data, with_optional) == []


def test_cli_verify_installed_requires_explicit_file_and_reports_result(tmp_path: Path) -> None:
    data_dir = write_map(tmp_path, control_rules_with_optional(), control_plan_with_optional())
    script = REPO_ROOT / "scripts/instruction_evals/rule_map.py"
    flat_file = tmp_path / "AGENTS.md"
    flat_file.write_text("anchor for HG-01\nanchor for ENG-01\n", encoding="utf-8")

    ok = run(
        ["python3", script, "--data", data_dir, "verify-installed", "--agents-file", str(flat_file)],
        tmp_path,
    )
    payload = json.loads(ok.stdout)
    assert payload == {
        "ok": True,
        "scope": "installed",
        "checked": 2,
        "found": 2,
        "missing": [],
    }

    no_file = run_unchecked(["python3", script, "--data", data_dir, "verify-installed"], tmp_path)
    assert no_file.returncode != 0

    flat_file.write_text("anchor for HG-01\n", encoding="utf-8")
    missing = run_unchecked(
        ["python3", script, "--data", data_dir, "verify-installed", "--agents-file", str(flat_file)],
        tmp_path,
    )
    assert missing.returncode == 1
    assert json.loads(missing.stdout)["missing"] == ["ENG-01"]


def test_cli_gaps_scope_option(tmp_path: Path) -> None:
    data_dir = write_map(tmp_path, control_rules_with_optional(), control_plan_with_optional())
    script = REPO_ROOT / "scripts/instruction_evals/rule_map.py"

    installed = json.loads(run(["python3", script, "--data", data_dir, "gaps"], tmp_path).stdout)
    assert {gap["rule_id"] for gap in installed} == {"HG-01", "ENG-01"}
    assert all(gap["scope"] == "installed" for gap in installed)

    optional = json.loads(run(["python3", script, "--data", data_dir, "gaps", "--scope", "optional"], tmp_path).stdout)
    assert [gap["rule_id"] for gap in optional] == ["ML-02"]
    assert optional[0]["scope"] == "optional"

    every = json.loads(run(["python3", script, "--data", data_dir, "gaps", "--scope", "all"], tmp_path).stdout)
    assert {gap["rule_id"] for gap in every} == {"HG-01", "ENG-01", "ML-02"}
