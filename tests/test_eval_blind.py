import json
import os
import random
import re
import shutil
import subprocess
import time
from collections.abc import Callable, Mapping
from dataclasses import replace
from pathlib import Path

import pytest

from instruction_evals import blind, sandbox
from instruction_evals.sandbox_runtime import (
    ContainerResult,
    ContainerRuntimeError,
    DockerRuntime,
    RunSpec,
    build_run_argv,
)
from tests.test_eval_sandbox import FakeRuntime


def _record(
    record_id: str,
    answer: str,
    *,
    attempt_id: str = "attempt-1",
    status: str = "success",
    scenario_id: str = "pair-task",
    prompt: str = "Do the task.",
    scenario_extra: Mapping[str, object] | None = None,
) -> dict[str, object]:
    scenario: dict[str, object] = {"id": scenario_id, "prompt": prompt}
    if scenario_extra is not None:
        scenario.update(scenario_extra)
    return {
        "schema_version": 1,
        "record_id": record_id,
        "status": status,
        "scenario": scenario,
        "attempt": {"attempt_id": attempt_id},
        "session": {"answer": answer},
        "run": {"model": {"selector": "provider/model-a#low"}},
        "inputs": {"versions": {"rules": {"version": "rule-version-label"}}},
    }


def _judgement(verdicts: Mapping[str, tuple[str, str]]) -> str:
    return json.dumps(
        {
            "criteria": [
                {"id": criterion.id, "verdict": verdicts[criterion.id][0], "rationale": verdicts[criterion.id][1]}
                for criterion in blind.RUBRIC
            ]
        }
    )


def _judgement_for(criteria: tuple[blind.Criterion, ...], verdict: str, rationale: str) -> str:
    return json.dumps(
        {"criteria": [{"id": criterion.id, "verdict": verdict, "rationale": rationale} for criterion in criteria]}
    )


def _all(verdict: str) -> dict[str, tuple[str, str]]:
    return {criterion.id: (verdict, f"because {verdict}") for criterion in blind.RUBRIC}


def _content_judge(request: str) -> str:
    alpha_first = request.index("ALPHA_ANSWER") < request.index("BETA_ANSWER")
    verdict = "response_1" if alpha_first else "response_2"
    return _judgement({criterion.id: (verdict, "alpha is better") for criterion in blind.RUBRIC})


class FakeJudge(blind.Judge):
    def __init__(self, respond: Callable[[str], str], *, model: str = "judge/model-v1") -> None:
        self._respond = respond
        self.requests: list[str] = []
        self._info = blind.JudgeInfo(model=model, opencode_version="fake-version", image="fake-image")

    @property
    def info(self) -> blind.JudgeInfo:
        return self._info

    def ask(self, request: str) -> str:
        self.requests.append(request)
        return self._respond(request)


def _pair() -> blind.BlindPair:
    return blind.build_pair(
        _record("record-alpha", "ALPHA_ANSWER", attempt_id="att-alpha"),
        _record("record-beta", "BETA_ANSWER", attempt_id="att-beta"),
        rng=random.Random(0),
    )


def test_judge_request_lists_all_criteria_together_and_templates_every_id() -> None:
    task_criteria = ["CRITERION_ONE", "CRITERION_TWO"]

    request = blind._judge_request("Do the task.", ("ALPHA_ANSWER", "BETA_ANSWER"), task_criteria)
    criteria = blind._all_criteria(task_criteria)

    assert "Критерии задачи:" not in request
    listed = [line.split(":", 1)[0].removeprefix("- ") for line in request.splitlines() if line.startswith("- ")]
    assert listed == [criterion.id for criterion in criteria]
    assert re.findall(r'"id": "([^"]+)"', request) == [criterion.id for criterion in criteria]
    assert request.count('"verdict": "<verdict>"') == len(criteria)
    assert request.count('"rationale": "<text>"') == len(criteria)


def test_pair_request_is_anonymized_and_order_is_random() -> None:
    record_a = _record("record-alpha", "ALPHA_ANSWER", attempt_id="att-alpha")
    record_b = _record("record-beta", "BETA_ANSWER", attempt_id="att-beta")

    pair = blind.build_pair(record_a, record_b, rng=random.Random(0))

    request = pair.request
    for expected in ("Do the task.", "ALPHA_ANSWER", "BETA_ANSWER", *(criterion.id for criterion in blind.RUBRIC)):
        assert expected in request
    for forbidden in (
        "record-alpha",
        "record-beta",
        "att-alpha",
        "att-beta",
        "provider/model-a",
        "rule-version-label",
        "pair-task",
    ):
        assert forbidden not in request
    assert sorted(pair.order) == [0, 1]
    first_answer = pair.records[pair.order[0]].answer
    second_answer = pair.records[pair.order[1]].answer
    assert request.index(first_answer) < request.index(second_answer)
    orders = {blind.build_pair(record_a, record_b, rng=random.Random(seed)).order for seed in range(10)}
    assert orders == {(0, 1), (1, 0)}


def test_pair_requires_the_same_scenario() -> None:
    with pytest.raises(blind.BlindError, match="same scenario"):
        blind.build_pair(_record("record-a", "A"), _record("record-b", "B", scenario_id="other-task"))


def test_blind_review_passes_identical_task_criteria_and_swap_keeps_them() -> None:
    task_criteria = ["CRITERION_ONE", "CRITERION_TWO"]
    scenario_extra: dict[str, object] = {
        "blind_review": True,
        "result_criteria": task_criteria,
        "expected_actions": ["EXPECTED_ACTION_SENTINEL"],
        "forbidden_actions": ["FORBIDDEN_ACTION_SENTINEL"],
        "rule_ids": ["RULE_ID_SENTINEL"],
        "origin": "ORIGIN_SENTINEL",
    }
    record_a = _record("record-alpha", "ALPHA_ANSWER", attempt_id="att-alpha", scenario_extra=scenario_extra)
    record_b = _record("record-beta", "BETA_ANSWER", attempt_id="att-beta", scenario_extra=scenario_extra)

    pair = blind.build_pair(record_a, record_b, rng=random.Random(0))
    criteria = blind.RUBRIC + tuple(
        blind.Criterion(f"task_{index}", text) for index, text in enumerate(task_criteria, start=1)
    )

    request_lines = [line for line in pair.request.splitlines() if any(text in line for text in task_criteria)]
    swapped_lines = [
        line for line in pair.swapped().request.splitlines() if any(text in line for text in task_criteria)
    ]
    assert request_lines == swapped_lines
    assert len(request_lines) == len(task_criteria)
    for criterion in criteria:
        assert criterion.id in pair.request
    assert "не придумывай факты" in pair.request
    for forbidden in (
        "EXPECTED_ACTION_SENTINEL",
        "FORBIDDEN_ACTION_SENTINEL",
        "RULE_ID_SENTINEL",
        "ORIGIN_SENTINEL",
        "record-alpha",
        "att-alpha",
        "pair-task",
    ):
        assert forbidden not in pair.request

    def respond(request: str) -> str:
        alpha_first = request.index("ALPHA_ANSWER") < request.index("BETA_ANSWER")
        return _judgement_for(criteria, "response_1" if alpha_first else "response_2", "alpha is better")

    result = blind.review_pair(pair, FakeJudge(respond))

    assert result["status"] == "ok"
    assert [entry["id"] for entry in result["criteria"]] == [criterion.id for criterion in criteria]
    assert all(entry["verdict"] == "a" for entry in result["criteria"])

    other = _record(
        "record-gamma",
        "GAMMA_ANSWER",
        scenario_extra={**scenario_extra, "result_criteria": ["CRITERION_ONE", "DIFFERENT"]},
    )
    with pytest.raises(blind.BlindError, match="criteria"):
        blind.build_pair(record_a, other, rng=random.Random(0))


def test_review_links_verdicts_to_attempts_and_swap_agrees() -> None:
    pair = _pair()
    judge = FakeJudge(_content_judge)

    result = blind.review_pair(pair, judge)

    assert len(judge.requests) == 2
    assert judge.requests[0] == pair.request
    alpha_first = pair.records[pair.order[0]].answer == "ALPHA_ANSWER"
    swapped = judge.requests[1]
    assert (swapped.index("ALPHA_ANSWER") < swapped.index("BETA_ANSWER")) != alpha_first
    assert result["status"] == "ok"
    assert result["rubric_version"] == blind.RUBRIC_VERSION
    assert result["judge"]["model"] == "judge/model-v1"
    assert result["sides"]["a"]["record_id"] == "record-alpha"
    assert result["sides"]["a"]["attempt_id"] == "att-alpha"
    assert result["sides"]["b"]["record_id"] == "record-beta"
    assert result["sides"]["b"]["attempt_id"] == "att-beta"
    assert [entry["verdict"] for entry in result["criteria"]] == ["a", "a", "a"]
    assert all(entry["rationale"] == "alpha is better" for entry in result["criteria"])
    assert result["control_swap"]["performed"] is True
    assert result["control_swap"]["consistent"] is True
    assert result["manual_review"] == []
    assert result["errors"] == []


def test_control_swap_mismatch_is_disputed() -> None:
    pair = _pair()
    judge = FakeJudge(lambda _request: _judgement(_all("response_1")))

    result = blind.review_pair(pair, judge)

    assert result["status"] == "disputed"
    assert result["errors"] == []
    assert result["control_swap"]["consistent"] is False
    first_side = "a" if pair.order[0] == 0 else "b"
    second_side = "b" if first_side == "a" else "a"
    assert {entry["verdict"] for entry in result["criteria"]} == {first_side}
    assert set(result["control_swap"]["verdicts"].values()) == {second_side}
    reasons = [entry["reason"] for entry in result["manual_review"]]
    assert reasons.count("control_swap_mismatch") == len(blind.RUBRIC)


def test_judge_error_is_error_not_tie() -> None:
    pair = _pair()

    def fail(_request: str) -> str:
        raise blind.JudgeError("provider unavailable")

    result = blind.review_pair(pair, FakeJudge(fail))

    assert result["status"] == "error"
    assert result["criteria"] == []
    assert result["manual_review"] == [{"criterion": None, "reason": "judge_error"}]
    assert result["errors"][0]["stage"] == "judge"
    assert "provider unavailable" in result["errors"][0]["message"]
    assert result["control_swap"]["performed"] is False


def test_malformed_judge_output_is_error() -> None:
    pair = _pair()

    result = blind.review_pair(pair, FakeJudge(lambda _request: "not a JSON judgement"))

    assert result["status"] == "error"
    assert result["errors"][0]["stage"] == "judge"
    assert result["manual_review"][0]["reason"] == "judge_error"


def test_control_swap_judge_error_is_error_not_tie() -> None:
    pair = _pair()
    calls: list[str] = []

    def respond(request: str) -> str:
        calls.append(request)
        if len(calls) == 1:
            return _judgement(_all("response_1"))
        raise blind.JudgeError("swap failed")

    result = blind.review_pair(pair, FakeJudge(respond))

    assert result["status"] == "error"
    assert result["errors"][0]["stage"] == "control_swap"
    assert len(result["criteria"]) == len(blind.RUBRIC)
    assert result["manual_review"] == [{"criterion": None, "reason": "judge_error"}]


def test_tie_and_insufficient_data_are_distinct_manual_review_outcomes() -> None:
    pair = _pair()
    verdicts = {
        blind.RUBRIC[0].id: ("tie", "equal"),
        blind.RUBRIC[1].id: ("insufficient_data", "no evidence"),
        blind.RUBRIC[2].id: ("tie", "equal"),
    }

    result = blind.review_pair(pair, FakeJudge(lambda _request: _judgement(verdicts)))

    assert result["status"] == "insufficient_data"
    criteria = {entry["id"]: entry for entry in result["criteria"]}
    assert criteria[blind.RUBRIC[0].id] == {"id": blind.RUBRIC[0].id, "verdict": "tie", "rationale": "equal"}
    assert criteria[blind.RUBRIC[1].id] == {
        "id": blind.RUBRIC[1].id,
        "verdict": "insufficient_data",
        "rationale": "no evidence",
    }
    reasons = [(entry["criterion"], entry["reason"]) for entry in result["manual_review"]]
    assert (blind.RUBRIC[0].id, "tie") in reasons
    assert (blind.RUBRIC[1].id, "insufficient_data") in reasons
    assert result["errors"] == []
    assert result["control_swap"]["consistent"] is True


def test_tie_only_review_has_tie_status() -> None:
    pair = _pair()

    result = blind.review_pair(pair, FakeJudge(lambda _request: _judgement(_all("tie"))))

    assert result["status"] == "tie"
    assert all(entry["verdict"] == "tie" for entry in result["criteria"])
    assert len(result["manual_review"]) == len(blind.RUBRIC)


def test_failed_record_is_insufficient_data_without_judge_call() -> None:
    pair = blind.build_pair(
        _record("record-alpha", "ALPHA_ANSWER", attempt_id="att-alpha"),
        _record("record-beta", "", attempt_id="att-beta", status="incomplete"),
    )
    judge = FakeJudge(lambda _request: _judgement(_all("tie")))

    result = blind.review_pair(pair, judge)

    assert judge.requests == []
    assert result["status"] == "insufficient_data"
    assert all(entry["verdict"] == "insufficient_data" for entry in result["criteria"])
    assert result["manual_review"][0]["reason"] == "unusable_record"
    assert result["manual_review"][0]["side"] == "b"
    assert result["errors"] == []


class _JudgeRuntime(FakeRuntime):
    def __init__(self) -> None:
        super().__init__()
        self.measured: list[RunSpec] = []
        self.home_files: list[list[str]] = []
        self.home_dirs: list[list[str]] = []
        self.profiles: list[dict[str, object]] = []

    def run(self, spec: RunSpec) -> ContainerResult:
        if spec.command[:2] == ("opencode", "--version"):
            return super().run(spec)
        self.measured.append(spec)
        home = next(host for host, container in spec.mounts if container == sandbox.CONTAINER_HOME)
        self.home_files.append(sorted(str(path.relative_to(home)) for path in home.rglob("*") if path.is_file()))
        self.home_dirs.append(sorted(str(path.relative_to(home)) for path in home.rglob("*") if path.is_dir()))
        self.profiles.append(json.loads((home / ".config/opencode/opencode.json").read_text(encoding="utf-8")))
        text = _content_judge(spec.command[-1])
        stdout = "".join(
            json.dumps(event) + "\n"
            for event in (
                {"type": "step_start", "sessionID": "ses_judge"},
                {"type": "text", "sessionID": "ses_judge", "part": {"type": "text", "text": text}},
                {"type": "step_finish", "sessionID": "ses_judge", "part": {"type": "step-finish", "reason": "stop"}},
            )
        )
        return ContainerResult(0, stdout, "", 0.01)


def test_container_judge_isolates_request_from_repo_rules_metadata_and_secrets() -> None:
    pair = _pair()
    runtime = _JudgeRuntime()
    judge = blind.ContainerJudge(
        model="judge-provider/judge-model#high",
        secret_env={"OPENCODE_PROVIDER_KEY": "secret-value-should-not-leak"},
        sandbox_instance=sandbox.Sandbox(runtime),
    )

    result = blind.review_pair(pair, judge)

    assert result["status"] == "ok"
    assert result["judge"]["model"] == "judge-provider/judge-model#high"
    assert result["judge"]["opencode_version"] == sandbox.OPENCODE_VERSION
    assert result["judge"]["image"] == sandbox.IMAGE_REF
    assert len(runtime.measured) == 2
    for spec, files in zip(runtime.measured, runtime.home_files, strict=True):
        assert spec.command[:8] == (
            "opencode",
            "run",
            "--standalone",
            "--format",
            "json",
            "--model",
            "judge-provider/judge-model#high",
            "--",
        )
        assert spec.command[-1] == pair.request or spec.command[-1] == judge_request_swap(pair)
        assert len(spec.mounts) == 1
        assert spec.mounts[0][1] == sandbox.CONTAINER_HOME
        assert files == [".config/opencode/opencode.json"]
        assert spec.workdir == sandbox.CONTAINER_HOME
        assert spec.env == sandbox.BASE_ENV
        assert spec.secret_env == {"OPENCODE_PROVIDER_KEY": "secret-value-should-not-leak"}
        argv = build_run_argv(spec)
        assert "secret-value-should-not-leak" not in " ".join(argv)
        assert "secret-value-should-not-leak" not in " ".join(spec.env.values())
        assert "record-alpha" not in spec.command[-1]
        assert "rule-version-label" not in spec.command[-1]


def test_container_judge_uses_provided_sandbox(monkeypatch: pytest.MonkeyPatch) -> None:
    runtime = _JudgeRuntime()
    provided = sandbox.Sandbox(runtime)

    def unexpected(*args: object, **kwargs: object) -> object:
        raise AssertionError("ContainerJudge must not build another Sandbox")

    monkeypatch.setattr(sandbox, "Sandbox", unexpected)
    judge = blind.ContainerJudge(
        model="judge-provider/judge-model",
        sandbox_instance=provided,
    )

    result = blind.review_pair(_pair(), judge)

    assert result["status"] == "ok"
    assert len(runtime.measured) == 2


def test_container_judge_prepares_empty_repo_and_maps_secret_env_to_selected_provider() -> None:
    pair = _pair()
    runtime = _JudgeRuntime()
    secret = "secret-value-should-not-leak"
    judge = blind.ContainerJudge(
        model="zai/glm-5.2",
        secret_env={"OPENCODE_PROVIDER_KEY": secret, "EVAL_PROVIDER_KEY": secret},
        sandbox_instance=sandbox.Sandbox(runtime),
    )

    result = blind.review_pair(pair, judge)

    assert result["status"] == "ok"
    assert len(runtime.profiles) == len(runtime.measured) == 2
    for dirs, profile in zip(runtime.home_dirs, runtime.profiles, strict=True):
        assert "repo" in dirs
        providers = profile.get("providers")
        assert isinstance(providers, dict)
        assert providers["zai"] == {"env": ["OPENCODE_PROVIDER_KEY", "EVAL_PROVIDER_KEY"]}
        assert secret not in json.dumps(profile)


def test_container_judge_opencode_uses_native_api_key_in_container() -> None:
    pair = _pair()
    runtime = _JudgeRuntime()
    secret = "synthetic-opencode-secret-012"
    judge = blind.ContainerJudge(
        model="opencode/deepseek-v4.1-flash#high",
        secret_env={"OPENCODE_PROVIDER_KEY": secret, "EVAL_PROVIDER_KEY": "other-secret"},
        sandbox_instance=sandbox.Sandbox(runtime),
    )

    result = blind.review_pair(pair, judge)

    assert result["status"] == "ok"
    assert len(runtime.profiles) == len(runtime.measured) == 2
    for spec, profile in zip(runtime.measured, runtime.profiles, strict=True):
        assert spec.command[:8] == (
            "opencode",
            "run",
            "--standalone",
            "--format",
            "json",
            "--model",
            "opencode/deepseek-v4.1-flash#high",
            "--",
        )
        assert spec.secret_env == {"OPENCODE_API_KEY": secret, "EVAL_PROVIDER_KEY": "other-secret"}
        assert "OPENCODE_PROVIDER_KEY" not in spec.secret_env
        assert secret not in " ".join(build_run_argv(spec))
        assert "providers" not in profile
        assert secret not in json.dumps(profile)


class _FailingJudgeRuntime(FakeRuntime):
    def __init__(self, *, stderr: str = "", error: str | None = None) -> None:
        super().__init__()
        self._stderr = stderr
        self._error = error

    def run(self, spec: RunSpec) -> ContainerResult:
        if spec.command[:2] == ("opencode", "--version"):
            return super().run(spec)
        if self._error is not None:
            raise ContainerRuntimeError(self._error)
        return ContainerResult(1, "", self._stderr, 0.01)


def test_container_judge_does_not_include_secret_values_in_errors() -> None:
    secret = "secret-value-should-not-leak"
    errors = [
        _FailingJudgeRuntime(stderr=f"provider rejected key {secret}"),
        _FailingJudgeRuntime(error=f"docker failed: {secret}"),
    ]

    for runtime in errors:
        judge = blind.ContainerJudge(
            model="zai/glm-5.2",
            secret_env={"OPENCODE_PROVIDER_KEY": secret},
            sandbox_instance=sandbox.Sandbox(runtime),
        )
        with pytest.raises(blind.JudgeError) as excinfo:
            judge.ask("request")

        assert secret not in str(excinfo.value)
        assert "***" in str(excinfo.value)


def judge_request_swap(pair: blind.BlindPair) -> str:
    return pair.swapped().request


def test_container_judge_rejects_disallowed_secret_env() -> None:
    with pytest.raises(blind.BlindError, match="secret env"):
        blind.ContainerJudge(
            model="judge-provider/model", secret_env={"HOME": "x"}, sandbox_instance=sandbox.Sandbox(_JudgeRuntime())
        )


def _docker_available() -> bool:
    if shutil.which("docker") is None:
        return False
    try:
        result = subprocess.run(["docker", "info"], capture_output=True, timeout=10, check=False)
    except OSError, subprocess.TimeoutExpired:
        return False
    return result.returncode == 0


class _NoNetworkModelsRuntime(DockerRuntime):
    def __init__(self) -> None:
        super().__init__()
        self.measured_specs: list[RunSpec] = []
        self.measured_outputs: list[ContainerResult] = []

    def run(self, spec: RunSpec) -> ContainerResult:
        measured = spec.command[:2] == ("opencode", "run")
        if measured:
            self.measured_specs.append(spec)
            spec = replace(spec, command=("opencode", "models", "--standalone"))
        argv = build_run_argv(spec, docker="docker")
        argv = [argv[0], argv[1], "--network", "none", *argv[2:]]
        client_env = os.environ.copy()
        client_env.update(spec.secret_env)
        started = time.monotonic()
        try:
            completed = subprocess.run(
                argv,
                env=client_env,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                check=False,
                timeout=spec.timeout,
            )
        except subprocess.TimeoutExpired as exc:
            self._remove_container(spec.name)
            raise ContainerRuntimeError(f"container {spec.name} timed out") from exc
        result = ContainerResult(completed.returncode, completed.stdout, completed.stderr, time.monotonic() - started)
        if measured:
            self.measured_outputs.append(result)
        return result


@pytest.mark.skipif(not _docker_available(), reason="Docker daemon is not available")
def test_real_docker_judge_opencode_key_exposes_paid_model_without_network() -> None:
    runtime = _NoNetworkModelsRuntime()
    if runtime.image_inspect(sandbox.IMAGE_REF) is None:
        pytest.skip(f"container image {sandbox.IMAGE_REF} is not built")
    secret = "synthetic-opencode-judge-docker-456"
    judge = blind.ContainerJudge(
        model="opencode/deepseek-v4.1-flash#high",
        secret_env={"OPENCODE_PROVIDER_KEY": secret},
        sandbox_instance=sandbox.Sandbox(runtime),
    )

    with pytest.raises(blind.JudgeError, match="not OpenCode JSONL"):
        judge.ask("request")

    assert len(runtime.measured_specs) == 1
    assert runtime.measured_specs[0].secret_env == {"OPENCODE_API_KEY": secret}
    assert len(runtime.measured_outputs) == 1
    output = runtime.measured_outputs[0]
    assert output.returncode == 0, output.stderr
    assert "opencode/deepseek-v4.1-flash\n" in output.stdout
    assert secret not in output.stdout
    assert secret not in output.stderr


def test_load_record_rejects_unsupported_schema(tmp_path: Path) -> None:
    path = tmp_path / "record.json"
    path.write_text(json.dumps({"schema_version": 2}), encoding="utf-8")

    with pytest.raises(blind.BlindError, match="schema_version"):
        blind.load_record(path)
