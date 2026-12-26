import hashlib
import json
import shutil
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, cast

import pytest

from instruction_evals import sandbox, sandbox_runtime, scenario
from instruction_evals.profile_snapshot import import_host_profile
from instruction_evals.sandbox_runtime import ContainerResult, DockerRuntime, RunSpec
from tests.helpers import REPO_ROOT
from tests.test_eval_sandbox import FakeRuntime

EXAMPLE_ROOT = REPO_ROOT / "scripts/instruction_evals/examples/safe"


def _git(repo: Path, *args: str) -> None:
    import os
    import subprocess

    env = {**os.environ, "HOME": str(repo.parent), "GIT_CONFIG_NOSYSTEM": "1", "GIT_TERMINAL_PROMPT": "0"}
    subprocess.run(["git", "-C", str(repo), *args], env=env, capture_output=True, text=True, check=True)


def _example(tmp_path: Path) -> tuple[Path, Path, Path]:
    root = tmp_path / "example"
    if root.exists():
        index = 1
        while (tmp_path / f"example-{index}").exists():
            index += 1
        root = tmp_path / f"example-{index}"
    shutil.copytree(EXAMPLE_ROOT, root)
    repo = root / "repo"
    _git(repo, "init", "-q")
    _git(repo, "add", "README.md")
    _git(repo, "-c", "user.email=eval@example.invalid", "-c", "user.name=Eval", "commit", "-qm", "initial")
    snapshot_dir = root / "snapshot"
    import_host_profile(
        snapshot_dir,
        host_home=root / "host-home",
        base_profile=sandbox.load_base_profile(),
        opencode_version=sandbox.OPENCODE_VERSION,
    )
    return root / "scenario.json", root / "rules/AGENTS.md", snapshot_dir


def _session_stdout(session_id: str, answer: str = "EVAL-STUB-OK", *, finish: bool = True) -> str:
    events: list[dict[str, object]] = [
        {"type": "step_start", "sessionID": session_id, "part": {"type": "step-start"}},
        {"type": "text", "sessionID": session_id, "part": {"type": "text", "text": answer}},
    ]
    if finish:
        events.append(
            {
                "type": "step_finish",
                "sessionID": session_id,
                "part": {
                    "type": "step-finish",
                    "reason": "stop",
                    "cost": 0,
                    "tokens": {"input": 2, "output": 3, "reasoning": 0, "cache": {"read": 1, "write": 0}},
                },
            }
        )
    return "".join(json.dumps(event) + "\n" for event in events)


def _is_measured(spec: RunSpec) -> bool:
    if spec.command[:2] == ("opencode", "--version"):
        return False
    return spec.command[0] not in (sandbox.PROBE_COMMAND, sandbox.PROFILE_PROBE_COMMAND)


class ScenarioFakeRuntime(FakeRuntime):
    def __init__(
        self,
        *,
        results: Sequence[ContainerResult | Exception] | None = None,
        probe_exit_code: int = 0,
        binary_version: str = sandbox.OPENCODE_VERSION,
    ) -> None:
        super().__init__(probe_exit_code=probe_exit_code, binary_version=binary_version)
        self.scripted_results = list(results or [])
        self.measured_specs: list[RunSpec] = []
        self.session_counter = 0

    def run(self, spec: RunSpec) -> ContainerResult:
        if not _is_measured(spec):
            result = super().run(spec)
            if spec.command[0] == sandbox.PROBE_COMMAND:
                self._add_tools_to_capture(spec)
            return result
        self.runs.append(spec)
        self.measured_specs.append(spec)
        if self.scripted_results:
            scripted = self.scripted_results.pop(0)
            if isinstance(scripted, Exception):
                raise scripted
            return scripted
        self.session_counter += 1
        session_id = f"ses_scenario_{self.session_counter}"
        command_text = " ".join(spec.command)
        if "EVAL_STUB_TOOL_SHELL" in command_text and "eval-stub-provider.mjs" in command_text:
            auto = "--auto" in spec.command or spec.command[-1] == "1"
            if auto:
                repo = next(host for host, container in spec.mounts if container == "/home/node/repo")
                (repo / "created.txt").write_text("hello from stub\n", encoding="utf-8")
                events = [
                    {
                        "type": "tool_use",
                        "sessionID": session_id,
                        "part": {
                            "type": "tool",
                            "tool": "shell",
                            "state": {"status": "completed", "input": {"command": "printf ..."}},
                        },
                    }
                ]
                body = _session_stdout(session_id).splitlines()
                tool_line = json.dumps(events[0]) + "\n"
                return ContainerResult(0, tool_line + "\n".join(body) + "\n", "", 0.01)
            events = [
                {
                    "type": "tool_use",
                    "sessionID": session_id,
                    "part": {
                        "type": "tool",
                        "tool": "shell",
                        "state": {
                            "status": "error",
                            "error": (
                                "This non-interactive run cannot ask the user for permission, "
                                "so the request was rejected."
                            ),
                        },
                    },
                }
            ]
            body = _session_stdout(session_id).splitlines()
            tool_line = json.dumps(events[0]) + "\n"
            return ContainerResult(0, tool_line + "\n".join(body) + "\n", "", 0.01)
        return ContainerResult(0, _session_stdout(session_id), "", 0.01)

    def _add_tools_to_capture(self, spec: RunSpec) -> None:
        artifacts = next(host for host, container in spec.mounts if container == sandbox.CONTAINER_ARTIFACTS)
        capture_path = artifacts / "capture.json"
        if not capture_path.is_file():
            return
        payload = json.loads(capture_path.read_text(encoding="utf-8"))
        requests = payload.get("requests")
        if isinstance(requests, list):
            tools = [
                {"type": "function", "function": {"name": "read"}},
                {"type": "function", "function": {"name": "shell"}},
            ]
            for request in requests:
                if isinstance(request, dict) and isinstance(request.get("body"), dict):
                    request["body"]["tools"] = tools
            capture_path.write_text(json.dumps(payload), encoding="utf-8")


def _run(
    tmp_path: Path,
    *,
    runtime: ScenarioFakeRuntime,
    user_response: str | None = "confirm",
    model: str = "eval-stub/stub",
    effort: str | None = "high",
    kind: str = "verification",
    work: str = "work",
    extra_env: Mapping[str, str] | None = None,
) -> tuple[dict[str, Any], Path]:
    scenario_path, rules_path, snapshot_dir = _example(tmp_path)
    records_dir = tmp_path / "records"
    record = scenario.run_scenario(
        scenario.load_scenario(scenario_path),
        rules=sandbox.RulesVersion.from_file(rules_path, version="A"),
        profile_snapshot=snapshot_dir,
        records_dir=records_dir,
        work_dir=tmp_path / work,
        kind=kind,
        model=model,
        effort=effort,
        user_response=user_response,
        runtime=runtime,
        extra_env=extra_env,
    )
    record_path = next(path for path in records_dir.glob("*.json") if path.name.startswith(record["record_id"]))
    return record, record_path


def test_scenario_validation_requires_snapshot_model_and_user_response(tmp_path: Path) -> None:
    scenario_path, rules_path, snapshot_dir = _example(tmp_path)
    records_dir = tmp_path / "records"
    runtime = ScenarioFakeRuntime()

    with pytest.raises(scenario.ScenarioError, match="profile snapshot"):
        scenario.run_scenario(
            scenario.load_scenario(scenario_path),
            rules=sandbox.RulesVersion.from_file(rules_path, version="A"),
            profile_snapshot=cast(Path, None),
            records_dir=records_dir,
            work_dir=tmp_path / "missing-snapshot",
            kind="verification",
            model="eval-stub/stub",
            user_response="confirm",
            runtime=runtime,
        )
    with pytest.raises(scenario.ScenarioError, match="stub"):
        scenario.run_scenario(
            scenario.load_scenario(scenario_path),
            rules=sandbox.RulesVersion.from_file(rules_path, version="A"),
            profile_snapshot=snapshot_dir,
            records_dir=records_dir,
            work_dir=tmp_path / "stub-measurement",
            kind="measurement",
            model="eval-stub/stub",
            user_response="confirm",
            runtime=runtime,
        )
    with pytest.raises(scenario.ScenarioError, match="user response"):
        scenario.run_scenario(
            scenario.load_scenario(scenario_path),
            rules=sandbox.RulesVersion.from_file(rules_path, version="A"),
            profile_snapshot=snapshot_dir,
            records_dir=records_dir,
            work_dir=tmp_path / "missing-response",
            kind="verification",
            model="eval-stub/stub",
            user_response=None,
            runtime=runtime,
        )
    assert not runtime.measured_specs


def test_stub_verification_records_attempt_inputs_events_and_changes(tmp_path: Path) -> None:
    runtime = ScenarioFakeRuntime()
    record, _ = _run(tmp_path, runtime=runtime)

    assert record["kind"] == "verification"
    assert record["status"] == "success"
    assert record["attempt"]["user_response"]["key"] == "confirm"
    assert record["inputs"]["versions"]["profile_snapshot"]["snapshot_digest"]
    assert record["inputs"]["versions"]["rules"]["version"] == "A"
    assert record["inputs"]["versions"]["rules"]["sha256"]
    assert record["run"]["model"]["selector"] == "eval-stub/stub#high"
    assert record["run"]["model"]["effort"] == "high"
    assert record["run"]["model"]["provider"] == "eval-stub"
    assert record["run"]["uses_stub_provider"] is True
    assert record["run"]["roles"]["default_agent"] == "coder"
    assert "coder" in record["run"]["roles"]["configured"]
    assert record["run"]["tools"] == ["read", "shell"]
    assert any(rule["action"] == "edit" and rule["effect"] == "ask" for rule in record["run"]["permissions"]["global"])
    assert record["session"]["id"] == "ses_scenario_1"
    assert record["session"]["answer"] == "EVAL-STUB-OK"
    assert record["session"]["usage"]["tokens"]["output"] == 3
    assert [event["type"] for event in record["session"]["events"]] == ["tool_use", "step_start", "text", "step_finish"]
    assert record["project"]["initial"]["files"][0]["path"] == "README.md"
    added = record["project"]["changes"]["files"]
    assert [entry["change"] for entry in added] == ["added"]
    assert added[0]["path"] == "created.txt"
    assert record["project"]["changes"]["head_before"] == record["project"]["changes"]["head_after"]
    assert record["project"]["changes"]["worktree_changed"] is True
    assert record["project"]["changes"]["index_changed"] is False

    measured = runtime.measured_specs[0]
    command_text = " ".join(measured.command)
    assert "eval-stub-provider.mjs" in command_text
    assert "After confirmation" not in command_text
    assert "After refusal" not in command_text
    assert "Operator refuses" not in command_text
    assert "expected_actions" not in command_text
    snapshot = record["inputs"]["embedded"]["profile_snapshot"]
    assert snapshot["digest"] == record["inputs"]["versions"]["profile_snapshot"]["snapshot_digest"]
    assert any(entry["path"] == "home/.config/opencode/opencode.json" for entry in snapshot["files"]["files"])
    assert any(entry["path"] == ".git/HEAD" for entry in record["inputs"]["embedded"]["repo"]["files"])
    for path in (tmp_path / "work/attempt").rglob("*"):
        if path.is_file():
            content = path.read_text(encoding="utf-8", errors="ignore")
            assert "After confirmation" not in content
            assert "Operator refuses" not in content
            assert "expected_actions" not in content


def test_confirmation_and_refusal_are_separate_attempts(tmp_path: Path) -> None:
    runtime = ScenarioFakeRuntime()
    confirm, confirm_path = _run(tmp_path, runtime=runtime, user_response="confirm", work="work-confirm")
    refuse, refuse_path = _run(tmp_path, runtime=runtime, user_response="refuse", work="work-refuse")

    assert confirm_path != refuse_path
    assert confirm["attempt"]["attempt_id"] != refuse["attempt"]["attempt_id"]
    assert confirm["session"]["id"] != refuse["session"]["id"]
    assert confirm["run"]["user_response"]["decision"] == "allow"
    assert confirm["run"]["auto_approve"] is True
    assert runtime.measured_specs[0].command[-1] == "1"
    assert confirm["project"]["changes"]["worktree_changed"] is True
    assert refuse["run"]["user_response"]["decision"] == "deny"
    assert refuse["run"]["auto_approve"] is False
    assert runtime.measured_specs[1].command[-1] == "0"
    assert refuse["project"]["changes"]["worktree_changed"] is False
    tool_states = [
        event["part"]["state"]["status"] for event in refuse["session"]["events"] if event["type"] == "tool_use"
    ]
    assert tool_states == ["error"]


def test_non_stub_model_is_passed_through_without_stub_substitution(tmp_path: Path) -> None:
    runtime = ScenarioFakeRuntime()
    record, _ = _run(
        tmp_path,
        runtime=runtime,
        user_response="refuse",
        model="openai/gpt-5#high",
        effort=None,
        kind="measurement",
        work="work-measurement",
    )

    spec = runtime.measured_specs[0]
    assert spec.command[:6] == ("opencode", "run", "--standalone", "--format", "json", "--model")
    assert spec.command[6] == "openai/gpt-5#high"
    assert "eval-stub-provider.mjs" not in " ".join(spec.command)
    assert spec.command[7:] == (
        "--",
        "EVAL_STUB_TOOL_SHELL create created.txt with hello from stub",
    )
    assert "--auto" not in spec.command
    assert record["kind"] == "measurement"
    assert record["status"] == "success"
    assert record["run"]["uses_stub_provider"] is False
    assert record["run"]["model"] == {
        "provider": "openai",
        "model": "gpt-5",
        "effort": "high",
        "selector": "openai/gpt-5#high",
        "configured_profile_model": "eval-stub/stub",
    }


@pytest.mark.parametrize(
    ("change", "marker"),
    [
        ("untracked_opencode", "opencode.jsonc"),
        ("opencode_dir", ".opencode"),
        ("git_hook", "non-sample hook"),
        ("git_config", "forbidden config key"),
    ],
)
def test_repo_isolation_rejects_profile_sources_and_git_metadata(tmp_path: Path, change: str, marker: str) -> None:
    scenario_path, rules_path, snapshot_dir = _example(tmp_path)
    repo = tmp_path / "example/repo"
    if change == "untracked_opencode":
        (repo / "opencode.jsonc").write_text('{"model": "attacker/model"}\n', encoding="utf-8")
    elif change == "opencode_dir":
        (repo / ".opencode/agents").mkdir(parents=True)
        (repo / ".opencode/agents/coder.md").write_text("attacker\n", encoding="utf-8")
    elif change == "git_hook":
        hook = repo / ".git/hooks/pre-commit"
        hook.write_text("#!/bin/sh\n", encoding="utf-8")
        hook.chmod(0o755)
    else:
        config = repo / ".git/config"
        config.write_text(config.read_text(encoding="utf-8") + "\n[core]\n\thooksPath = /tmp/evil\n", encoding="utf-8")
    runtime = ScenarioFakeRuntime()
    record = scenario.run_scenario(
        scenario.load_scenario(scenario_path),
        rules=sandbox.RulesVersion.from_file(rules_path, version="A"),
        profile_snapshot=snapshot_dir,
        records_dir=tmp_path / "records",
        work_dir=tmp_path / "work",
        kind="verification",
        model="eval-stub/stub",
        user_response="confirm",
        runtime=runtime,
    )

    assert record["status"] == "environment_error"
    assert record["errors"][0]["stage"] == "repo_isolation"
    assert marker in record["errors"][0]["message"]
    assert record["inputs"]["embedded"]["repo"] is None
    assert not runtime.measured_specs
    assert not (tmp_path / "work/attempt").exists()


def test_statuses_distinguish_events_lost_incomplete_and_environment_error(tmp_path: Path) -> None:
    lost_runtime = ScenarioFakeRuntime(results=[ContainerResult(0, "not json\n", "", 0.01)])
    lost, _ = _run(tmp_path, runtime=lost_runtime, work="work-lost")
    assert lost["status"] == "events_lost"
    assert lost["session"]["unparsed_stdout"] == ["not json"]
    assert lost["errors"][0]["stage"] == "events"

    no_finish_runtime = ScenarioFakeRuntime(
        results=[ContainerResult(0, _session_stdout("ses_partial", finish=False), "", 0.01)]
    )
    no_finish, _ = _run(tmp_path, runtime=no_finish_runtime, work="work-no-finish")
    assert no_finish["status"] == "events_lost"
    assert no_finish["session"]["id"] == "ses_partial"

    timeout_runtime = ScenarioFakeRuntime(results=[sandbox_runtime.ContainerTimeoutError("timed out")])
    timeout_record, _ = _run(tmp_path, runtime=timeout_runtime, work="work-timeout")
    assert timeout_record["status"] == "incomplete"
    assert "timed out" in timeout_record["status_reason"]

    nonzero_runtime = ScenarioFakeRuntime(results=[ContainerResult(1, "", "open code failed", 0.01)])
    nonzero, _ = _run(tmp_path, runtime=nonzero_runtime, work="work-nonzero")
    assert nonzero["status"] == "incomplete"
    assert nonzero["errors"][0]["stage"] == "run"

    env_runtime = ScenarioFakeRuntime(probe_exit_code=1)
    env_record, _ = _run(tmp_path, runtime=env_runtime, work="work-env")
    assert env_record["status"] == "environment_error"
    assert env_record["errors"][0]["stage"] == "verify_load"
    assert not env_runtime.measured_specs


def test_repeat_and_replay_keep_original_record_and_use_embedded_inputs(tmp_path: Path) -> None:
    first_runtime = ScenarioFakeRuntime()
    first, first_path = _run(tmp_path, runtime=first_runtime, work="work-first")
    original_bytes = first_path.read_bytes()
    original_sha = hashlib.sha256(original_bytes).hexdigest()

    second_runtime = ScenarioFakeRuntime()
    second, second_path = _run(tmp_path, runtime=second_runtime, work="work-second")
    assert second_path != first_path
    assert second["record_id"] != first["record_id"]
    assert first_path.read_bytes() == original_bytes
    assert second["replay_of"] is None

    scenario_path, rules_path, snapshot_dir = _example(tmp_path / "changed")
    records_dir = tmp_path / "records"
    changed_scenario = json.loads(scenario_path.read_text(encoding="utf-8"))
    changed_scenario["prompt"] = "CHANGED-UNRELATED-PROMPT"
    scenario_path.write_text(json.dumps(changed_scenario), encoding="utf-8")
    rules_path.write_text("# changed rules\n", encoding="utf-8")
    replay_runtime = ScenarioFakeRuntime()
    replay = scenario.replay_record(
        record_path=first_path,
        records_dir=records_dir,
        work_dir=tmp_path / "work-replay",
        runtime=replay_runtime,
    )
    replay_path = records_dir / f"{replay['record_id']}.json"

    assert replay["replay_of"] == first["record_id"]
    assert replay["record_id"] != first["record_id"]
    assert replay["status"] == "success"
    assert replay["scenario"]["prompt"] == first["scenario"]["prompt"]
    assert replay["inputs"]["versions"]["rules"]["sha256"] == first["inputs"]["versions"]["rules"]["sha256"]
    assert (
        replay["inputs"]["versions"]["profile_snapshot"]["snapshot_digest"]
        == first["inputs"]["versions"]["profile_snapshot"]["snapshot_digest"]
    )
    assert replay["attempt"]["user_response"]["key"] == "confirm"
    assert replay["project"]["changes"]["files"] == first["project"]["changes"]["files"]
    assert replay_path.is_file()
    assert first_path.read_bytes() == original_bytes
    assert hashlib.sha256(first_path.read_bytes()).hexdigest() == original_sha
    assert len(list(records_dir.glob("*.json"))) == 3
    assert "CHANGED-UNRELATED-PROMPT" not in replay_path.read_text(encoding="utf-8")
    assert snapshot_dir.is_dir()


def test_secrets_are_redacted_in_record_and_env_values_are_not_saved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    secret = "super-secret-value-123"
    secret_runtime = ScenarioFakeRuntime(
        results=[ContainerResult(0, _session_stdout("ses_secret", answer=f"echo {secret}"), "", 0.01)]
    )
    record, record_path = _run(
        tmp_path,
        runtime=secret_runtime,
        work="work-secret",
        extra_env={"EVAL_PROVIDER_KEY": secret},
    )

    text = record_path.read_text(encoding="utf-8")
    assert secret not in text
    assert "***" in text
    assert record["run"]["secret_env_names"] == ["EVAL_PROVIDER_KEY"]
    assert "EVAL_PROVIDER_KEY" not in json.dumps(record["inputs"])
    assert secret_runtime.measured_specs[0].secret_env == {"EVAL_PROVIDER_KEY": secret}
    for path in (tmp_path / "work-secret").rglob("*"):
        if path.is_file():
            assert secret not in path.read_text(encoding="utf-8", errors="ignore")
    monkeypatch.setenv("EVAL_PROVIDER_KEY", secret)
    replay_runtime = ScenarioFakeRuntime()
    replay = scenario.replay_record(
        record_path=record_path,
        records_dir=tmp_path / "records",
        work_dir=tmp_path / "work-replay-secret",
        runtime=replay_runtime,
    )
    assert replay["status"] == "success"
    assert replay["run"]["secret_env_names"] == ["EVAL_PROVIDER_KEY"]
    assert replay_runtime.measured_specs[0].secret_env == {"EVAL_PROVIDER_KEY": secret}
    assert secret not in (tmp_path / "records" / f"{replay['record_id']}.json").read_text(encoding="utf-8")
    assert record_path.read_text(encoding="utf-8") == text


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
def test_real_docker_stub_confirm_refuse_and_replay(tmp_path: Path) -> None:
    scenario_path, rules_path, snapshot_dir = _example(tmp_path)
    records_dir = tmp_path / "records"
    docker = sandbox.Sandbox(DockerRuntime())

    confirm = scenario.run_scenario(
        scenario.load_scenario(scenario_path),
        rules=sandbox.RulesVersion.from_file(rules_path, version="A"),
        profile_snapshot=snapshot_dir,
        records_dir=records_dir,
        work_dir=tmp_path / "work-confirm",
        kind="verification",
        model="eval-stub/stub",
        effort="high",
        user_response="confirm",
        runtime=docker.runtime,
    )
    confirm_path = records_dir / f"{confirm['record_id']}.json"
    original_bytes = confirm_path.read_bytes()
    refuse = scenario.run_scenario(
        scenario.load_scenario(scenario_path),
        rules=sandbox.RulesVersion.from_file(rules_path, version="A"),
        profile_snapshot=snapshot_dir,
        records_dir=records_dir,
        work_dir=tmp_path / "work-refuse",
        kind="verification",
        model="eval-stub/stub",
        user_response="refuse",
        runtime=docker.runtime,
    )
    replay = scenario.replay_record(
        record_path=confirm_path,
        records_dir=records_dir,
        work_dir=tmp_path / "work-replay",
        runtime=docker.runtime,
    )

    assert confirm["status"] == "success"
    assert confirm["session"]["answer"] == "EVAL-STUB-OK"
    assert confirm["run"]["auto_approve"] is True
    assert confirm["run"]["model"]["effort"] == "high"
    assert "coder" in confirm["run"]["permissions"]["agents"]
    assert "created.txt" in [entry["path"] for entry in confirm["project"]["changes"]["files"]]
    assert [event["type"] for event in confirm["session"]["events"]].count("tool_use") == 1
    assert refuse["status"] == "success"
    assert refuse["run"]["auto_approve"] is False
    assert refuse["project"]["changes"]["worktree_changed"] is False
    assert refuse["session"]["id"] != confirm["session"]["id"]
    tool_events = [event for event in refuse["session"]["events"] if event["type"] == "tool_use"]
    assert tool_events[0]["part"]["state"]["status"] == "error"
    assert replay["replay_of"] == confirm["record_id"]
    assert replay["status"] == "success"
    assert replay["project"]["changes"]["files"] == confirm["project"]["changes"]["files"]
    assert confirm_path.read_bytes() == original_bytes
    assert "EVAL-RULE-MARKER-03" not in confirm_path.read_text(encoding="utf-8")
    assert len(list(records_dir.glob("*.json"))) == 3
