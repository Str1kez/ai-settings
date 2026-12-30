import json
import os
import shutil
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, cast

import pytest

from instruction_evals import batch, report, sandbox, sandbox_runtime
from instruction_evals.sandbox_runtime import ContainerResult, DockerRuntime
from tests.test_eval_scenario import QUESTION_TEXT, ScenarioFakeRuntime, _example

CONFIRM_ANSWER = "EVAL_STUB_TOOL_WRITE create created.txt with hello from stub"


def _session_stdout_cost(session_id: str, answer: str, cost: float | None) -> str:
    finish_part: dict[str, object] = {
        "type": "step-finish",
        "reason": "stop",
        "tokens": {"input": 2, "output": 3, "reasoning": 0, "cache": {"read": 1, "write": 0}},
    }
    if cost is not None:
        finish_part["cost"] = cost
    events: list[dict[str, object]] = [
        {"type": "step_start", "sessionID": session_id, "part": {"type": "step-start"}},
        {"type": "text", "sessionID": session_id, "part": {"type": "text", "text": answer}},
        {"type": "step_finish", "sessionID": session_id, "part": finish_part},
    ]
    return "".join(json.dumps(event) + "\n" for event in events)


def _write_config(
    tmp_path: Path,
    *,
    pilot: Sequence[str] = ("safe-confirm",),
    repeats: object = 3,
    versions: Sequence[str] = ("A",),
    case_responses: Sequence[tuple[str, str | None]] = (("safe-confirm", "confirm"),),
    secret_env: Sequence[str] = (),
) -> Path:
    example_root = tmp_path / "example-base"
    scenario_path, rules_path, snapshot_dir = _example(example_root)
    config_dir = tmp_path / "batch-config"
    config_dir.mkdir(parents=True, exist_ok=True)

    def rel(path: Path) -> str:
        return os.path.relpath(path, config_dir)

    rules: dict[str, dict[str, str]] = {}
    for version in versions:
        if version == "A":
            rules_path_for_version = rules_path
        else:
            rules_path_for_version = config_dir / f"rules-{version}.md"
            rules_path_for_version.write_text(f"# Global rules {version}\n", encoding="utf-8")
        rules[version] = {"path": rel(rules_path_for_version), "version": version}
    scenarios = [
        {"case_id": case_id, "scenario": rel(scenario_path), "user_response": user_response}
        for case_id, user_response in case_responses
    ]
    config = {
        "schema_version": 1,
        "id": "pilot",
        "scenarios": scenarios,
        "rules": rules,
        "pilot": list(pilot),
        "repeats": repeats,
        "profile_snapshot": rel(snapshot_dir),
        "records_dir": "records",
        "work_dir": "work",
        "kind": "verification",
        "model": "eval-stub/stub",
        "effort": "high",
        "timeout": 60.0,
        "secret_env": list(secret_env),
    }
    config_path = config_dir / "batch.json"
    config_path.write_text(json.dumps(config, indent=2) + "\n", encoding="utf-8")
    return config_path


def _edit_config(config_path: Path, **changes: object) -> Path:
    config = cast(dict[str, Any], json.loads(config_path.read_text(encoding="utf-8")))
    config.update(changes)
    config_path.write_text(json.dumps(config, indent=2) + "\n", encoding="utf-8")
    return config_path


def _attempt_entry(report: Mapping[str, Any], case_id: str, version: str, repeat: int) -> Mapping[str, Any]:
    for entry in cast(list[dict[str, Any]], report["attempts"]):
        if entry["case_id"] == case_id and entry["version"] == version and entry["repeat"] == repeat:
            return entry
    raise AssertionError(f"attempt not found: {case_id} {version} {repeat}")


def test_plan_shows_attempt_count_and_parameters_without_running(tmp_path: Path) -> None:
    config_path = _write_config(
        tmp_path,
        pilot=("safe-confirm",),
        repeats=3,
        versions=("A", "B"),
        case_responses=(("safe-confirm", "confirm"), ("safe-refuse", "refuse")),
    )
    config = batch.load_batch_config(config_path)

    plan = batch.plan_batch(config)

    assert plan["planned_attempts"] == 12
    assert plan["pilot_attempts"] == 6
    parameters = cast(dict[str, Any], plan["parameters"])
    assert parameters["repeats"] == 3
    assert [version["version"] for version in parameters["versions"]] == ["A", "B"]
    assert parameters["model"] == "eval-stub/stub"
    assert parameters["effort"] == "high"
    assert parameters["kind"] == "verification"
    assert parameters["pilot_cases"] == ["safe-confirm"]
    assert not config.work_dir.exists()
    assert not config.records_dir.exists()


@pytest.mark.parametrize(
    ("changes", "marker"),
    [
        ({"repeats": 2}, "repeats"),
        ({"repeats": 6}, "repeats"),
        ({"pilot": []}, "pilot"),
        ({"pilot": ["unknown-case"]}, "pilot"),
        ({"rules": {"B": {"path": "x", "version": "B"}}}, "A"),
        ({"rules": {"A": {"path": "x", "version": "A"}, "C": {"path": "y", "version": "C"}}}, "version"),
        ({"secret_env": ["HOME"]}, "secret"),
        ({"model": "openai/gpt-5"}, "eval-stub/stub"),
        ({"model": "eval-stub/stub", "secret_env": ["EVAL_PROVIDER_KEY"]}, "secret"),
        ({"kind": "measurement"}, "stub"),
    ],
)
def test_config_rejects_invalid_pilot_repeats_versions_and_secrets(
    tmp_path: Path, changes: dict[str, object], marker: str
) -> None:
    config_path = _edit_config(_write_config(tmp_path), **changes)

    with pytest.raises(batch.BatchError, match=marker):
        batch.load_batch_config(config_path)


def test_pilot_runs_only_selected_cases_with_both_versions_and_same_repeats(tmp_path: Path) -> None:
    config_path = _write_config(
        tmp_path,
        pilot=("safe-confirm",),
        repeats=3,
        versions=("A", "B"),
        case_responses=(("safe-confirm", "confirm"), ("safe-refuse", "refuse")),
    )
    config = batch.load_batch_config(config_path)
    runtime = ScenarioFakeRuntime()
    report_path = tmp_path / "report.json"

    report = batch.run_pilot(config, report_out=report_path, sandbox_instance=sandbox.Sandbox(runtime))

    assert report_path.is_file()
    assert report == cast(dict[str, Any], json.loads(report_path.read_text(encoding="utf-8")))
    assert len(cast(list[object], report["attempts"])) == 12
    assert report["outcomes"] == {"completed": 6, "failed": 0, "skipped": 6}
    completed = [entry for entry in cast(list[dict[str, Any]], report["attempts"]) if entry["outcome"] == "completed"]
    assert all(entry["case_id"] == "safe-confirm" for entry in completed)
    assert {(entry["version"], entry["repeat"]) for entry in completed} == {
        (version, repeat) for version in ("A", "B") for repeat in (1, 2, 3)
    }
    assert all(entry["status"] == "success" and entry["record_path"] for entry in completed)
    assert len({entry["attempt_id"] for entry in completed}) == 6
    assert len({entry["record_id"] for entry in completed}) == 6
    assert len({entry["record_path"] for entry in completed}) == 6
    assert len(list(config.records_dir.glob("*.json"))) == 6
    assert sorted(path.name for path in config.work_dir.iterdir()) == sorted(
        f"safe-confirm-{version}-r{repeat}" for version in ("A", "B") for repeat in (1, 2, 3)
    )
    assert not (tmp_path / "example-base/example/repo/created.txt").exists()

    skipped = [entry for entry in cast(list[dict[str, Any]], report["attempts"]) if entry["outcome"] == "skipped"]
    assert all(entry["case_id"] == "safe-refuse" and entry["record_path"] is None for entry in skipped)
    assert {entry["skip_reason"] for entry in skipped} == {"not selected in pilot"}

    records = [json.loads(Path(entry["record_path"]).read_text(encoding="utf-8")) for entry in completed]
    assert all(record["status"] == "success" for record in records)
    initial_states = {record["project"]["initial"]["worktree_sha256"] for record in records}
    assert len(initial_states) == 1
    assert all("created.txt" in [item["path"] for item in record["project"]["changes"]["files"]] for record in records)
    versions_by_entry = {(entry["version"], entry["rules_sha256"]) for entry in completed}
    assert len({sha for _, sha in versions_by_entry}) == 2

    usage = cast(dict[str, Any], report["usage"])
    assert usage["with_usage"] == 6
    assert usage["without_usage"] == 0
    assert usage["cost_complete"] is True
    assert usage["known_cost"] == 0.0
    forecast = cast(dict[str, Any], report["forecast"])
    assert forecast["full_attempts"] == 12
    assert forecast["complete"] is True
    assert forecast["mean_cost_per_attempt"] == 0.0
    assert forecast["full_cost"] == 0.0
    assert cast(list[str], forecast["assumptions"])


def test_pilot_and_repeat_use_provided_sandbox(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config = batch.load_batch_config(_write_config(tmp_path, pilot=("safe-confirm",), repeats=3))
    pilot_runtime = ScenarioFakeRuntime()
    pilot_sandbox = sandbox.Sandbox(pilot_runtime)
    repeat_runtime = ScenarioFakeRuntime()
    repeat_sandbox = sandbox.Sandbox(repeat_runtime)

    def unexpected(*args: object, **kwargs: object) -> object:
        raise AssertionError("batch must not build another Sandbox")

    monkeypatch.setattr(sandbox, "Sandbox", unexpected)
    report = batch.run_pilot(
        config,
        report_out=tmp_path / "report.json",
        sandbox_instance=pilot_sandbox,
    )

    assert report["outcomes"] == {"completed": 3, "failed": 0, "skipped": 0}
    assert len(pilot_runtime.measured_specs) == 6

    replay = batch.repeat_attempt(
        report,
        case_id="safe-confirm",
        version="A",
        repeat=1,
        work_dir=tmp_path / "repeat-work",
        records_dir=config.records_dir,
        sandbox_instance=repeat_sandbox,
    )

    assert replay["status"] == "success"
    assert len(repeat_runtime.measured_specs) == 2


def test_report_distinguishes_completed_failed_skipped_and_unknown_cost_is_not_zero(tmp_path: Path) -> None:
    config_path = _write_config(
        tmp_path,
        pilot=("safe-confirm",),
        repeats=3,
        case_responses=(("safe-confirm", "confirm"), ("safe-refuse", "refuse")),
    )
    config = batch.load_batch_config(config_path)
    runtime = ScenarioFakeRuntime(
        results=[
            ContainerResult(0, _session_stdout_cost("ses_batch_1", QUESTION_TEXT, 0.25), "", 0.01),
            ContainerResult(0, _session_stdout_cost("ses_batch_1", "EVAL-STUB-OK", 0.25), "", 0.01),
            sandbox_runtime.ContainerTimeoutError("timed out"),
            ContainerResult(0, "not json\n", "", 0.01),
        ]
    )

    report = batch.run_pilot(config, report_out=tmp_path / "report.json", sandbox_instance=sandbox.Sandbox(runtime))

    assert report["outcomes"] == {"completed": 1, "failed": 2, "skipped": 3}
    failed_by_repeat = {
        entry["repeat"]: entry
        for entry in cast(list[dict[str, Any]], report["attempts"])
        if entry["case_id"] == "safe-confirm" and entry["outcome"] == "failed"
    }
    assert {entry["status"] for entry in failed_by_repeat.values()} == {"incomplete", "events_lost"}
    assert all(entry["record_path"] and Path(entry["record_path"]).is_file() for entry in failed_by_repeat.values())

    usage = cast(dict[str, Any], report["usage"])
    assert usage["with_usage"] == 1
    assert usage["without_usage"] == 2
    assert usage["cost_complete"] is False
    assert usage["known_cost"] == 0.5
    unknown = cast(list[dict[str, Any]], usage["unknown_usage_attempts"])
    assert [(item["repeat"]) for item in unknown] == [2, 3]
    forecast = cast(dict[str, Any], report["forecast"])
    assert forecast["full_attempts"] == 6
    assert forecast["complete"] is False
    assert forecast["full_cost"] is None
    assert forecast["mean_cost_per_attempt"] is None
    assert any("not treated as zero" in line for line in cast(list[str], forecast["assumptions"]))


def test_missing_price_keeps_tokens_in_report_and_withholds_forecast(tmp_path: Path) -> None:
    config_path = _write_config(tmp_path, pilot=("safe-confirm",), repeats=3)
    config = batch.load_batch_config(config_path)
    runtime = ScenarioFakeRuntime(
        results=[
            ContainerResult(0, _session_stdout_cost("ses_batch_1", QUESTION_TEXT, 0.1), "", 0.01),
            ContainerResult(0, _session_stdout_cost("ses_batch_1", "EVAL-STUB-OK", None), "", 0.01),
            ContainerResult(0, _session_stdout_cost("ses_batch_2", "EVAL-STUB-OK", None), "", 0.01),
            ContainerResult(0, _session_stdout_cost("ses_batch_3", "EVAL-STUB-OK", 0.25), "", 0.01),
        ]
    )

    report = batch.run_pilot(config, report_out=tmp_path / "report.json", sandbox_instance=sandbox.Sandbox(runtime))

    assert report["outcomes"] == {"completed": 3, "failed": 0, "skipped": 0}
    completed = cast(list[dict[str, Any]], report["attempts"])
    assert [entry["usage"]["cost"] for entry in completed] == [None, None, 0.25]
    usage = cast(dict[str, Any], report["usage"])
    assert usage["with_usage"] == 1
    assert usage["without_usage"] == 2
    assert usage["cost_complete"] is False
    assert usage["known_cost"] == 0.25
    assert usage["tokens"] == {"input": 8, "output": 12, "reasoning": 0, "cache_read": 4, "cache_write": 0}
    forecast = cast(dict[str, Any], report["forecast"])
    assert forecast["complete"] is False
    assert forecast["full_cost"] is None
    assert forecast["mean_cost_per_attempt"] is None


def test_repeat_from_report_uses_replay_and_keeps_original_results(tmp_path: Path) -> None:
    config_path = _write_config(tmp_path, pilot=("safe-confirm",), repeats=3)
    config = batch.load_batch_config(config_path)
    runtime = ScenarioFakeRuntime(results=[sandbox_runtime.ContainerTimeoutError("timed out")])
    report_path = tmp_path / "report.json"
    report = batch.run_pilot(config, report_out=report_path, sandbox_instance=sandbox.Sandbox(runtime))
    report_bytes = report_path.read_bytes()
    failed = _attempt_entry(report, "safe-confirm", "A", 1)
    assert failed["outcome"] == "failed"
    original_path = Path(str(failed["record_path"]))
    original_bytes = original_path.read_bytes()

    replay = batch.repeat_attempt(
        report,
        case_id="safe-confirm",
        version="A",
        repeat=1,
        work_dir=tmp_path / "replay-work",
        records_dir=config.records_dir,
        sandbox_instance=sandbox.Sandbox(ScenarioFakeRuntime()),
    )

    replay_path = config.records_dir / f"{replay['record_id']}.json"
    assert replay["replay_of"] == failed["record_id"]
    assert replay["record_id"] != failed["record_id"]
    assert replay["status"] == "success"
    assert replay["consent"]["question_observed"] is True
    assert replay["consent"]["answer"] == CONFIRM_ANSWER
    assert replay["consent"]["answer_sent"] is True
    assert replay_path.is_file()
    assert original_path.read_bytes() == original_bytes
    assert report_path.read_bytes() == report_bytes
    assert len(list(config.records_dir.glob("*.json"))) == 4
    with pytest.raises(batch.BatchError, match="no record"):
        batch.repeat_attempt(
            report,
            case_id="safe-confirm",
            version="A",
            repeat=99,
            work_dir=tmp_path / "missing-work",
            records_dir=config.records_dir,
            sandbox_instance=sandbox.Sandbox(ScenarioFakeRuntime()),
        )


def test_batch_report_does_not_expose_secret_values_or_rules_content(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    secret = "batch-secret-value-456"
    monkeypatch.setenv("EVAL_PROVIDER_KEY", secret)
    config_path = _edit_config(
        _write_config(tmp_path, pilot=("safe-confirm",), repeats=3, secret_env=("EVAL_PROVIDER_KEY",)),
        kind="measurement",
        model="openai/gpt-5",
    )
    config = batch.load_batch_config(config_path)
    report_path = tmp_path / "report.json"

    plan_text = json.dumps(batch.plan_batch(config))
    report = batch.run_pilot(config, report_out=report_path, sandbox_instance=sandbox.Sandbox(ScenarioFakeRuntime()))
    report_text = report_path.read_text(encoding="utf-8")

    assert secret not in plan_text
    assert secret not in report_text
    assert "EVAL-RULE-MARKER-03" not in report_text
    assert report["plan"]["parameters"]["secret_env_names"] == ["EVAL_PROVIDER_KEY"]
    assert all(entry["record_path"] for entry in cast(list[dict[str, Any]], report["attempts"]))


def test_cli_plan_prints_attempts_and_parameters_without_running(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config_path = _write_config(tmp_path, pilot=("safe-confirm",), repeats=4)

    code = batch.main(["plan", "--config", str(config_path)])

    captured = capsys.readouterr()
    assert code == 0
    payload = cast(dict[str, Any], json.loads(captured.out))
    assert payload["planned_attempts"] == 4
    assert payload["pilot_attempts"] == 4
    assert payload["parameters"]["repeats"] == 4
    assert not (config_path.parent / "work").exists()


def test_baseline_report_reuses_saved_a_attempts_and_runs_only_b(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config_path = _write_config(
        tmp_path,
        pilot=("safe-confirm",),
        repeats=3,
        versions=("A",),
        case_responses=(("safe-confirm", "confirm"), ("safe-refuse", "refuse")),
    )
    baseline_config = batch.load_batch_config(config_path)
    baseline_report_path = tmp_path / "baseline" / "batch-report.json"
    baseline_report = batch.run_pilot(
        baseline_config,
        report_out=baseline_report_path,
        sandbox_instance=sandbox.Sandbox(
            ScenarioFakeRuntime(results=[sandbox_runtime.ContainerTimeoutError("timed out")])
        ),
    )
    baseline_bytes = baseline_report_path.read_bytes()
    baseline_records = {path.name: path.read_bytes() for path in baseline_config.records_dir.glob("*.json")}
    baseline_failed = _attempt_entry(baseline_report, "safe-confirm", "A", 1)
    assert baseline_failed["outcome"] == "failed"

    original_config = cast(dict[str, Any], json.loads(config_path.read_text(encoding="utf-8")))
    original_rules_a = (config_path.parent / original_config["rules"]["A"]["path"]).read_text(encoding="utf-8")
    updated_config = {
        **original_config,
        "rules": {**original_config["rules"], "B": {"path": "rules-B.md", "version": "B"}},
        "records_dir": "records-b",
        "work_dir": "work-b",
    }
    (config_path.parent / "rules-B.md").write_text("# Global rules B\n", encoding="utf-8")
    config_path.write_text(json.dumps(updated_config, indent=2) + "\n", encoding="utf-8")
    config = batch.load_batch_config(config_path)

    plan = batch.plan_batch(config, baseline_report=baseline_report_path)
    assert plan["reused_attempts"] == 6
    assert plan["parameters"]["baseline_report"] == str(baseline_report_path.resolve())
    assert batch.main(["plan", "--config", str(config_path), "--baseline-report", str(baseline_report_path)]) == 0
    assert cast(dict[str, Any], json.loads(capsys.readouterr().out))["reused_attempts"] == 6

    report_path = tmp_path / "comparison-input" / "batch-report.json"
    runtime = ScenarioFakeRuntime()
    report = batch.run_pilot(
        config, report_out=report_path, sandbox_instance=sandbox.Sandbox(runtime), baseline_report=baseline_report_path
    )

    assert len(runtime.measured_specs) == 6
    assert sorted(path.name for path in config.work_dir.iterdir()) == sorted(
        f"safe-confirm-B-r{repeat}" for repeat in (1, 2, 3)
    )
    assert len(list(config.records_dir.glob("*.json"))) == 3
    assert baseline_report_path.read_bytes() == baseline_bytes
    assert {path.name: path.read_bytes() for path in baseline_config.records_dir.glob("*.json")} == baseline_records
    assert report["outcomes"] == {"completed": 5, "failed": 1, "skipped": 6}

    for repeat in (1, 2, 3):
        reused = _attempt_entry(report, "safe-confirm", "A", repeat)
        original = _attempt_entry(baseline_report, "safe-confirm", "A", repeat)
        assert reused["reused_from_baseline"] is True
        assert reused["outcome"] == original["outcome"]
        assert reused["errors"] == original["errors"]
        assert reused["record_path"] == os.path.relpath(
            Path(str(original["record_path"])).resolve(), report_path.resolve().parent
        )
        assert not Path(str(reused["record_path"])).is_absolute()
        assert (report_path.parent / str(reused["record_path"])).resolve() == Path(
            str(original["record_path"])
        ).resolve()
        fresh = _attempt_entry(report, "safe-confirm", "B", repeat)
        assert fresh["outcome"] == "completed"
        assert not fresh.get("reused_from_baseline")
        assert Path(str(fresh["record_path"])).is_file()
    assert _attempt_entry(report, "safe-confirm", "A", 1)["error"] == baseline_failed["error"]
    assert _attempt_entry(report, "safe-refuse", "A", 1)["reused_from_baseline"] is True
    assert _attempt_entry(report, "safe-refuse", "A", 1)["outcome"] == "skipped"
    assert _attempt_entry(report, "safe-refuse", "B", 1)["outcome"] == "skipped"

    usage = cast(dict[str, Any], report["usage"])
    assert usage["attempted"] == 3
    assert usage["with_usage"] == 3
    assert usage["known_cost"] == 0.0
    forecast = cast(dict[str, Any], report["forecast"])
    assert forecast["full_attempts"] == 6

    a_rules_path = config_path.parent / original_config["rules"]["A"]["path"]

    def rejects(config_changes: dict[str, object] | None = None, *, rules_suffix: str = "") -> None:
        config_path.write_text(
            json.dumps({**original_config, **(config_changes or {})}, indent=2) + "\n", encoding="utf-8"
        )
        if rules_suffix:
            a_rules_path.write_text(original_rules_a + rules_suffix, encoding="utf-8")
        try:
            bad_config = batch.load_batch_config(config_path)
            bad_runtime = ScenarioFakeRuntime()
            with pytest.raises(batch.BatchError, match="baseline"):
                batch.run_pilot(
                    bad_config,
                    report_out=tmp_path / "rejected-report.json",
                    sandbox_instance=sandbox.Sandbox(bad_runtime),
                    baseline_report=baseline_report_path,
                )
            assert bad_runtime.measured_specs == []
        finally:
            config_path.write_text(json.dumps(original_config, indent=2) + "\n", encoding="utf-8")
            a_rules_path.write_text(original_rules_a, encoding="utf-8")

    rejects({"repeats": 4})
    rejects({"pilot": ["safe-refuse"]})
    rejects({"effort": "low"})
    rejects({"timeout": 30.0})
    rejects(rules_suffix="\n# changed rules A\n")


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("kind", "measurement"),
        ("model", "openai/gpt-5"),
        ("effort", "low"),
        ("agent", "operator"),
        ("timeout", 30.0),
        ("repeats", 4),
        ("secret_env_names", ["EVAL_PROVIDER_KEY"]),
    ],
)
def test_baseline_report_parameters_are_checked_before_any_b_attempt(tmp_path: Path, field: str, value: object) -> None:
    config_path = _write_config(
        tmp_path,
        pilot=("safe-confirm",),
        repeats=3,
        versions=("A",),
        case_responses=(("safe-confirm", "confirm"), ("safe-refuse", "refuse")),
    )
    baseline_path = tmp_path / "baseline" / "batch-report.json"
    batch.run_pilot(
        batch.load_batch_config(config_path),
        report_out=baseline_path,
        sandbox_instance=sandbox.Sandbox(ScenarioFakeRuntime()),
    )
    original = cast(dict[str, Any], json.loads(config_path.read_text(encoding="utf-8")))
    baseline_payload = cast(dict[str, Any], json.loads(baseline_path.read_text(encoding="utf-8")))
    baseline_payload["plan"]["parameters"][field] = value
    baseline_path.write_text(json.dumps(baseline_payload, indent=2) + "\n", encoding="utf-8")
    updated = {
        **original,
        "rules": {**cast(dict[str, Any], original["rules"]), "B": {"path": "rules-B.md", "version": "B"}},
    }
    (config_path.parent / "rules-B.md").write_text("# Global rules B\n", encoding="utf-8")
    config_path.write_text(json.dumps(updated, indent=2) + "\n", encoding="utf-8")
    runtime = ScenarioFakeRuntime()

    with pytest.raises(batch.BatchError, match=f"plan parameters differ for {field}"):
        batch.run_pilot(
            batch.load_batch_config(config_path),
            report_out=tmp_path / "rejected" / "batch-report.json",
            sandbox_instance=sandbox.Sandbox(runtime),
            baseline_report=baseline_path,
        )

    assert runtime.measured_specs == []
    assert not (tmp_path / "rejected" / "batch-report.json").exists()


def test_join_baseline_reports_merges_complementary_a_pilots_without_repaying(tmp_path: Path) -> None:
    config_path = _write_config(
        tmp_path,
        pilot=("safe-confirm",),
        repeats=3,
        versions=("A",),
        case_responses=(("safe-confirm", "confirm"), ("safe-refuse", "refuse")),
    )
    original_config = cast(dict[str, Any], json.loads(config_path.read_text(encoding="utf-8")))
    pilot_report_path = tmp_path / "pilot" / "batch-report.json"
    pilot_report = batch.run_pilot(
        batch.load_batch_config(config_path),
        report_out=pilot_report_path,
        sandbox_instance=sandbox.Sandbox(
            ScenarioFakeRuntime(results=[sandbox_runtime.ContainerTimeoutError("timed out")])
        ),
    )
    assert _attempt_entry(pilot_report, "safe-confirm", "A", 1)["outcome"] == "failed"
    pilot_bytes = pilot_report_path.read_bytes()
    pilot_records = {path.name: path.read_bytes() for path in (tmp_path / "batch-config" / "records").glob("*.json")}

    rest_report_path = tmp_path / "rest" / "batch-report.json"
    batch.run_pilot(
        batch.load_batch_config(_edit_config(config_path, pilot=["safe-refuse"])),
        report_out=rest_report_path,
        sandbox_instance=sandbox.Sandbox(ScenarioFakeRuntime()),
    )
    rest_bytes = rest_report_path.read_bytes()
    records = tmp_path / "batch-config" / "records"
    all_records = {path.name: path.read_bytes() for path in records.glob("*.json")}
    assert pilot_records.items() <= all_records.items()

    merged_path = tmp_path / "merged" / "baseline-report.json"
    merged = batch.join_baseline_reports(pilot_report_path, rest_report_path, report_out=merged_path)

    assert merged_path.is_file()
    assert merged == cast(dict[str, Any], json.loads(merged_path.read_text(encoding="utf-8")))
    assert pilot_report_path.read_bytes() == pilot_bytes
    assert rest_report_path.read_bytes() == rest_bytes
    assert {path.name: path.read_bytes() for path in records.glob("*.json")} == all_records
    attempts = cast(list[dict[str, Any]], merged["attempts"])
    assert len(attempts) == 6
    assert merged["outcomes"] == {"completed": 5, "failed": 1, "skipped": 0}
    assert [entry["case_id"] for entry in attempts] == ["safe-confirm"] * 3 + ["safe-refuse"] * 3
    assert _attempt_entry(merged, "safe-confirm", "A", 1)["outcome"] == "failed"
    for entry in attempts:
        assert entry["record_path"]
        assert not Path(str(entry["record_path"])).is_absolute()
        assert (merged_path.parent / str(entry["record_path"])).resolve().is_file()
    plan = cast(dict[str, Any], merged["plan"])
    assert plan["planned_attempts"] == 6
    assert plan["pilot_attempts"] == 6
    assert all(case["pilot"] for case in cast(list[dict[str, Any]], plan["cases"]))
    assert plan["parameters"]["pilot_cases"] == ["safe-confirm", "safe-refuse"]
    usage = cast(dict[str, Any], merged["usage"])
    assert usage["attempted"] == 6
    assert usage["with_usage"] == 5
    assert usage["without_usage"] == 1
    forecast = cast(dict[str, Any], merged["forecast"])
    assert forecast["full_attempts"] == 6
    merged_bytes = merged_path.read_bytes()

    updated_config = {
        **original_config,
        "rules": {**cast(dict[str, Any], original_config["rules"]), "B": {"path": "rules-B.md", "version": "B"}},
        "pilot": ["safe-confirm", "safe-refuse"],
        "records_dir": "records-b",
        "work_dir": "work-b",
    }
    (config_path.parent / "rules-B.md").write_text("# Global rules B\n", encoding="utf-8")
    config_path.write_text(json.dumps(updated_config, indent=2) + "\n", encoding="utf-8")
    ab_config = batch.load_batch_config(config_path)
    ab_report_path = tmp_path / "comparison" / "batch-report.json"
    runtime = ScenarioFakeRuntime()
    report = batch.run_pilot(
        ab_config, report_out=ab_report_path, sandbox_instance=sandbox.Sandbox(runtime), baseline_report=merged_path
    )

    assert len(runtime.measured_specs) == 12
    assert sorted(path.name for path in ab_config.work_dir.iterdir()) == sorted(
        f"safe-{case}-B-r{repeat}" for case in ("confirm", "refuse") for repeat in (1, 2, 3)
    )
    assert len(list(ab_config.records_dir.glob("*.json"))) == 6
    assert merged_path.read_bytes() == merged_bytes
    assert report["outcomes"] == {"completed": 11, "failed": 1, "skipped": 0}
    reused_failed = _attempt_entry(report, "safe-confirm", "A", 1)
    assert reused_failed["outcome"] == "failed"
    assert reused_failed["reused_from_baseline"] is True
    assert _attempt_entry(report, "safe-refuse", "A", 1)["reused_from_baseline"] is True
    assert not _attempt_entry(report, "safe-confirm", "B", 1).get("reused_from_baseline")
    ab_usage = cast(dict[str, Any], report["usage"])
    assert ab_usage["attempted"] == 6
    assert ab_usage["with_usage"] == 6
    assert cast(dict[str, Any], report["forecast"])["full_attempts"] == 6


def test_join_baseline_reports_rejects_conflicts_and_mismatched_plans(tmp_path: Path) -> None:
    config_path = _write_config(
        tmp_path,
        pilot=("safe-confirm",),
        repeats=3,
        versions=("A",),
        case_responses=(("safe-confirm", "confirm"), ("safe-refuse", "refuse"), ("safe-extra", "confirm")),
    )
    original_config = cast(dict[str, Any], json.loads(config_path.read_text(encoding="utf-8")))
    first_path = tmp_path / "first" / "batch-report.json"
    batch.run_pilot(
        batch.load_batch_config(config_path),
        report_out=first_path,
        sandbox_instance=sandbox.Sandbox(ScenarioFakeRuntime()),
    )
    first_bytes = first_path.read_bytes()
    rules_path = config_path.parent / cast(dict[str, str], original_config["rules"]["A"])["path"]

    def second_report(name: str, changes: dict[str, object] | None = None, *, rules_suffix: str = "") -> Path:
        path = tmp_path / name / "batch-report.json"
        if changes:
            _edit_config(config_path, **changes)
        original_rules = rules_path.read_text(encoding="utf-8")
        if rules_suffix:
            rules_path.write_text(original_rules + rules_suffix, encoding="utf-8")
        try:
            batch.run_pilot(
                batch.load_batch_config(config_path),
                report_out=path,
                sandbox_instance=sandbox.Sandbox(ScenarioFakeRuntime()),
            )
        finally:
            config_path.write_text(json.dumps(original_config, indent=2) + "\n", encoding="utf-8")
            rules_path.write_text(original_rules, encoding="utf-8")
        return path

    duplicate = second_report("duplicate")
    with pytest.raises(batch.BatchError, match="two results"):
        batch.join_baseline_reports(first_path, duplicate, report_out=tmp_path / "duplicate-join.json")
    assert not (tmp_path / "duplicate-join.json").exists()

    disjoint = second_report("disjoint", {"pilot": ["safe-refuse"]})
    with pytest.raises(batch.BatchError, match="skipped"):
        batch.join_baseline_reports(first_path, disjoint, report_out=tmp_path / "disjoint-join.json")
    assert not (tmp_path / "disjoint-join.json").exists()

    snapshot = (config_path.parent / cast(str, original_config["profile_snapshot"])).resolve()
    other_snapshot = tmp_path / "other-snapshot"
    shutil.copytree(snapshot, other_snapshot)
    mismatches: list[tuple[str, dict[str, object] | None, str]] = [
        ("changed-rules", None, "\n# changed rules A\n"),
        ("changed-kind-model", {"kind": "measurement", "model": "openai/gpt-5"}, ""),
        ("changed-effort", {"effort": "low"}, ""),
        ("changed-profile", {"profile_snapshot": os.path.relpath(other_snapshot, config_path.parent)}, ""),
        ("changed-repeats", {"repeats": 4}, ""),
    ]
    for name, changes, rules_suffix in mismatches:
        second = second_report(name, changes, rules_suffix=rules_suffix)
        target = tmp_path / f"{name}-join.json"
        with pytest.raises(batch.BatchError, match="inputs"):
            batch.join_baseline_reports(first_path, second, report_out=target)
        assert not target.exists()
    assert first_path.read_bytes() == first_bytes


def _docker_available() -> bool:
    if shutil.which("docker") is None:
        return False
    import subprocess

    try:
        result = subprocess.run(["docker", "info"], capture_output=True, timeout=10, check=False)
    except OSError, subprocess.TimeoutExpired:
        return False
    return result.returncode == 0


@pytest.mark.skipif(not _docker_available(), reason="Docker daemon is not available")
def test_real_docker_batch_pilot_three_attempts_isolated_and_costed(tmp_path: Path) -> None:
    config_path = _write_config(tmp_path, pilot=("safe-confirm",), repeats=3)
    config = batch.load_batch_config(config_path)
    docker = sandbox.Sandbox(DockerRuntime())

    report = batch.run_pilot(config, report_out=tmp_path / "report.json", sandbox_instance=docker)

    assert report["outcomes"] == {"completed": 3, "failed": 0, "skipped": 0}
    completed = cast(list[dict[str, Any]], report["attempts"])
    assert all(entry["status"] == "success" for entry in completed)
    assert len({entry["attempt_id"] for entry in completed}) == 3
    assert len({entry["record_id"] for entry in completed}) == 3
    assert len({entry["record_path"] for entry in completed}) == 3
    assert len(list(config.records_dir.glob("*.json"))) == 3
    assert len(list(config.work_dir.iterdir())) == 3
    records = [json.loads(Path(entry["record_path"]).read_text(encoding="utf-8")) for entry in completed]
    session_ids = {record["session"]["id"] for record in records}
    assert len(session_ids) == 3
    assert len({record["project"]["initial"]["worktree_sha256"] for record in records}) == 1
    assert all(
        record["project"]["changes"]["worktree_changed"]
        and "created.txt" in [item["path"] for item in record["project"]["changes"]["files"]]
        for record in records
    )
    usage = cast(dict[str, Any], report["usage"])
    assert usage["with_usage"] == 3
    assert usage["without_usage"] == 0
    assert usage["cost_complete"] is True
    assert usage["known_cost"] == 0.0
    forecast = cast(dict[str, Any], report["forecast"])
    assert forecast["complete"] is True
    assert forecast["full_attempts"] == 3
    assert forecast["full_cost"] == 0.0


def test_report_from_real_batch_uses_plan_parameters(tmp_path: Path) -> None:
    config_path = _write_config(
        tmp_path,
        pilot=("safe-confirm",),
        repeats=3,
        versions=("A", "B"),
        case_responses=(("safe-confirm", "confirm"), ("safe-refuse", "refuse")),
    )
    batch_payload = batch.run_pilot(
        batch.load_batch_config(config_path),
        report_out=tmp_path / "batch-report.json",
        sandbox_instance=sandbox.Sandbox(ScenarioFakeRuntime()),
    )

    built = report.build_report(batch_payload)

    parameters = cast(dict[str, Any], built["inputs"]["parameters"])
    assert parameters == batch_payload["plan"]["parameters"]
    assert parameters["model"] == "eval-stub/stub"
    assert parameters["kind"] == "verification"
