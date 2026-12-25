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
) -> dict[str, Any]:
    return {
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
    return {
        "version": rules_data["version"],
        "package_version": rules_data["package_version"],
        "rule_ids": [rule["id"] for rule in rules_data["rules"]],
    }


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
