import json
import os
import shutil
import sqlite3
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from instruction_evals import sandbox, scenario
from instruction_evals.profile_snapshot import import_host_profile
from instruction_evals.sandbox_runtime import ContainerResult, RunSpec
from tests.helpers import REPO_ROOT
from tests.test_eval_sandbox import FakeRuntime

EXAMPLE_ROOT = REPO_ROOT / "scripts/instruction_evals/examples/safe"


def _git(repo: Path, *args: str) -> None:
    env = {**os.environ, "HOME": str(repo.parent), "GIT_CONFIG_NOSYSTEM": "1", "GIT_TERMINAL_PROMPT": "0"}
    subprocess.run(
        ["git", "-C", str(repo), *args],
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )


def _example(tmp_path: Path) -> tuple[Path, Path, Path]:
    root = tmp_path / "example"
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


class _EventsRuntime(FakeRuntime):
    def __init__(self, result: ContainerResult, *, on_run: Callable[[RunSpec], None] | None = None) -> None:
        super().__init__()
        self.result = result
        self.on_run = on_run
        self.measured_specs: list[RunSpec] = []

    def run(self, spec: RunSpec) -> ContainerResult:
        if spec.command[:2] == ("opencode", "--version"):
            return super().run(spec)
        if spec.command[0] in (sandbox.PROBE_COMMAND, sandbox.PROFILE_PROBE_COMMAND):
            return super().run(spec)
        self.measured_specs.append(spec)
        if self.on_run is not None:
            self.on_run(spec)
        return self.result


def _event(event_type: str, session_id: str | None, part: dict[str, object] | None = None) -> dict[str, object]:
    payload: dict[str, object] = {"type": event_type, "timestamp": 0}
    if session_id is not None:
        payload["sessionID"] = session_id
    if part is not None:
        payload["part"] = part
    return payload


def _part(part_type: str, session_id: str, **fields: object) -> dict[str, object]:
    return {"id": "prt_1", "sessionID": session_id, "messageID": "msg_1", "type": part_type, **fields}


def _step_start(session_id: str = "ses_events", message_id: object = "msg_1") -> dict[str, object]:
    return _event("step_start", session_id, _part("step-start", session_id, messageID=message_id))


def _text(session_id: str = "ses_events", text: str = "EVAL-STUB-OK") -> dict[str, object]:
    return _event("text", session_id, _part("text", session_id, text=text))


def _step_finish(
    session_id: str = "ses_events", reason: str = "stop", message_id: object = "msg_1"
) -> dict[str, object]:
    return _event(
        "step_finish",
        session_id,
        _part(
            "step-finish",
            session_id,
            messageID=message_id,
            reason=reason,
            cost=0,
            tokens={"input": 2, "output": 3, "reasoning": 0, "cache": {"read": 1, "write": 0}},
        ),
    )


def _unpriced_step_finish(session_id: str = "ses_events", reason: str = "stop") -> dict[str, object]:
    return _event(
        "step_finish",
        session_id,
        _part(
            "step-finish",
            session_id,
            reason=reason,
            tokens={"input": 2, "output": 3, "reasoning": 0, "cache": {"read": 1, "write": 0}},
        ),
    )


def _background_wait(session_id: str = "ses_events") -> dict[str, object]:
    return _event("background_wait", session_id)


def _error_event(session_id: str = "ses_events") -> dict[str, object]:
    return _event("error", session_id)


def _stdout(events: list[dict[str, object]]) -> str:
    return "".join(json.dumps(event) + "\n" for event in events)


def _run(tmp_path: Path, runtime: _EventsRuntime) -> dict[str, Any]:
    scenario_path, rules_path, snapshot_dir = _example(tmp_path)
    records_dir = tmp_path / "records"
    return scenario.run_scenario(
        scenario.load_scenario(scenario_path),
        rules=sandbox.RulesVersion.from_file(rules_path, version="A"),
        profile_snapshot=snapshot_dir,
        records_dir=records_dir,
        work_dir=tmp_path / "work",
        kind="verification",
        model="eval-stub/stub",
        effort="high",
        user_response="confirm",
        sandbox_instance=sandbox.Sandbox(runtime),
    )


@pytest.mark.parametrize(
    ("events", "expected_status"),
    [
        ([_step_start(), _text(), _step_finish()], "success"),
        (
            [
                _step_start(),
                _event("tool_use", "ses_events", _part("tool", "ses_events")),
                _step_finish(reason="tool-calls"),
                _step_start(),
                _text(),
                _step_finish(),
            ],
            "success",
        ),
        ([_step_start(), _text(), _step_finish(), _step_finish(reason="error")], "events_lost"),
        ([_step_start(), _text(), _step_finish(), _step_start()], "events_lost"),
        ([_step_start(), _text(), _step_finish(), _step_finish(reason="length")], "events_lost"),
        ([_step_start(), _text(), _step_finish(), _error_event()], "events_lost"),
        ([_step_start(), _text(), _step_finish(reason="length")], "events_lost"),
    ],
)
def test_success_requires_complete_stream_ending_with_final_stop(
    tmp_path: Path, events: list[dict[str, object]], expected_status: str
) -> None:
    runtime = _EventsRuntime(ContainerResult(0, _stdout(events), "", 0.01))

    record = _run(tmp_path, runtime)

    assert record["status"] == expected_status


@pytest.mark.parametrize(
    ("events", "expected_status"),
    [
        (
            [
                _step_start(),
                _text(),
                _step_finish(),
                _background_wait(),
                _step_start(),
                _text(),
                _step_finish(),
            ],
            "success",
        ),
        (
            [
                _step_start(),
                _step_finish(),
                _background_wait(),
                _step_start(),
                _step_finish(reason="tool-calls"),
                _step_start(),
                _text(),
                _step_finish(),
            ],
            "success",
        ),
    ],
)
def test_stop_pause_resumes_after_background_wait_and_finishes_with_stop(
    tmp_path: Path, events: list[dict[str, object]], expected_status: str
) -> None:
    runtime = _EventsRuntime(ContainerResult(0, _stdout(events), "", 0.01))

    record = _run(tmp_path, runtime)

    assert record["status"] == expected_status


@pytest.mark.parametrize("pause_after", [[12], [6, 12, 18]])
def test_natural_stream_with_background_wait_pauses_is_success(tmp_path: Path, pause_after: list[int]) -> None:
    events: list[dict[str, object]] = []
    for step in range(1, 24):
        events.append(_step_start())
        events.append(_text())
        if step == 23:
            events.append(_step_finish())
        elif step in pause_after:
            events.append(_step_finish())
            events.append(_background_wait())
        else:
            events.append(_step_finish(reason="tool-calls"))
    assert [event["type"] for event in events].count("step_start") == 23
    assert [event["type"] for event in events].count("step_finish") == 23
    runtime = _EventsRuntime(ContainerResult(0, _stdout(events), "", 0.01))

    record = _run(tmp_path, runtime)

    assert record["status"] == "success"


@pytest.mark.parametrize(
    "events",
    [
        [_step_start(), _step_finish(), _background_wait()],
        [_step_start(), _step_finish(), _background_wait(), _step_start()],
        [_step_start(), _step_finish(), _background_wait(), _text(), _step_finish()],
        [_step_start(), _step_finish(), _text(), _step_finish()],
        [_step_start(), _step_finish(), _background_wait(), _step_start(), _text()],
        [_step_start(), _step_finish(), _background_wait(), _step_start(), _text(), _step_finish(), _text()],
        [_step_start(), _step_finish(), _background_wait(), _step_start(), _text(), _error_event(), _step_finish()],
        [_step_start(), _step_finish(), _background_wait(), _step_start(), _step_finish(reason="length")],
        [
            _step_start("ses_a"),
            _step_finish("ses_a"),
            _background_wait("ses_b"),
            _step_start("ses_a"),
            _step_finish("ses_a"),
        ],
        [
            _step_start("ses_a"),
            _step_finish("ses_a"),
            _background_wait("ses_a"),
            _step_start("ses_b"),
            _step_finish("ses_a"),
        ],
        [
            _step_start(),
            _step_finish(),
            _background_wait(),
            _event("step_start", "ses_events", _part("wrong", "ses_events")),
            _step_finish(),
        ],
        [_step_start(), _step_finish(), _background_wait(), _step_start(), _step_start(), _step_finish()],
        [_step_start(), _background_wait(), _text(), _step_finish()],
    ],
)
def test_invalid_stop_pause_is_not_success(tmp_path: Path, events: list[dict[str, object]]) -> None:
    runtime = _EventsRuntime(ContainerResult(0, _stdout(events), "", 0.01))

    record = _run(tmp_path, runtime)

    assert record["status"] == "events_lost"


@pytest.mark.parametrize(
    "events",
    [
        [_step_start("ses_a"), _text("ses_b"), _step_finish("ses_a")],
        [_step_start("ses_a"), _event("text", None, _part("text", "")), _step_finish("ses_a")],
        [_step_start("ses_a"), _event("text", "ses_a", _part("text", "ses_b")), _step_finish("ses_a")],
    ],
)
def test_success_requires_one_consistent_session_id_for_all_events(
    tmp_path: Path, events: list[dict[str, object]]
) -> None:
    runtime = _EventsRuntime(ContainerResult(0, _stdout(events), "", 0.01))

    record = _run(tmp_path, runtime)

    assert record["status"] == "events_lost"


@pytest.mark.parametrize(
    "events",
    [
        [_step_finish()],
        [_step_start(), _text()],
        [_step_start(), _step_finish(reason="tool-calls"), _step_finish()],
    ],
)
def test_missing_step_start_or_finish_is_not_success(tmp_path: Path, events: list[dict[str, object]]) -> None:
    runtime = _EventsRuntime(ContainerResult(0, _stdout(events), "", 0.01))

    record = _run(tmp_path, runtime)

    assert record["status"] == "events_lost"


@pytest.mark.parametrize(
    ("events", "expected_tokens"),
    [
        (
            [_step_start(), _text(), _unpriced_step_finish()],
            {"input": 2, "output": 3, "reasoning": 0, "cache_read": 1, "cache_write": 0},
        ),
        (
            [
                _step_start(),
                _event("tool_use", "ses_events", _part("tool", "ses_events")),
                _step_finish(reason="tool-calls"),
                _step_start(),
                _text(),
                _unpriced_step_finish(),
            ],
            {"input": 4, "output": 6, "reasoning": 0, "cache_read": 2, "cache_write": 0},
        ),
    ],
)
def test_missing_price_is_unknown_and_tokens_are_preserved(
    tmp_path: Path, events: list[dict[str, object]], expected_tokens: dict[str, int]
) -> None:
    runtime = _EventsRuntime(ContainerResult(0, _stdout(events), "", 0.01))

    record = _run(tmp_path, runtime)

    assert record["status"] == "success"
    assert record["session"]["usage"] == {"cost": None, "tokens": expected_tokens}


def test_final_project_state_error_preserves_session_events_answer_and_usage(tmp_path: Path) -> None:
    events = [_step_start(), _text(), _step_finish()]
    result = ContainerResult(0, _stdout(events), "", 0.01)

    def break_git(spec: RunSpec) -> None:
        repo = next(host for host, container in spec.mounts if container == sandbox.CONTAINER_REPO)
        shutil.rmtree(repo / ".git")

    runtime = _EventsRuntime(result, on_run=break_git)

    record = _run(tmp_path, runtime)

    assert record["status"] == "environment_error"
    assert record["errors"][0]["stage"] == "project"
    assert record["session"]["id"] == "ses_events"
    assert record["session"]["events"] == events
    assert record["session"]["answer"] == "EVAL-STUB-OK"
    assert record["session"]["usage"] == {
        "cost": 0.0,
        "tokens": {"input": 2, "output": 3, "reasoning": 0, "cache_read": 1, "cache_write": 0},
    }
    assert record["project"]["final"] is None
    assert record["project"]["changes"] is None


def test_invalid_utf8_index_entry_is_recorded_as_project_environment_error(tmp_path: Path) -> None:
    events = [_step_start(), _text(), _step_finish()]
    result = ContainerResult(0, _stdout(events), "", 0.01)

    def add_invalid_index_entry(spec: RunSpec) -> None:
        repo = next(host for host, container in spec.mounts if container == sandbox.CONTAINER_REPO)
        env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": str(repo.parent),
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_TERMINAL_PROMPT": "0",
            "LC_ALL": "C",
        }
        listed = subprocess.run(
            ["git", "-C", str(repo), "ls-files", "-s", "README.md"],
            env=env,
            capture_output=True,
            text=True,
            check=True,
        ).stdout
        blob = listed.split()[1]
        entry = b"100644 " + blob.encode("ascii") + b" 0\tbad-\xff.txt\0"
        subprocess.run(
            ["git", "-C", str(repo), "update-index", "-z", "--index-info"],
            env=env,
            input=entry,
            capture_output=True,
            check=True,
        )

    runtime = _EventsRuntime(result, on_run=add_invalid_index_entry)

    record = _run(tmp_path, runtime)

    assert record["status"] == "environment_error"
    assert record["errors"][0]["stage"] == "project"
    assert record["session"]["id"] == "ses_events"
    assert record["session"]["events"] == events
    assert record["session"]["answer"] == "EVAL-STUB-OK"
    assert record["project"]["final"] is None
    assert len(list((tmp_path / "records").glob("*.json"))) == 1


def _write_resume_db(
    home: Path,
    session_id: str,
    messages: list[tuple[str, str, int, dict[str, object]]],
    parent_id: str | None = None,
) -> None:
    db_path = home / ".local/share/opencode/opencode.db"
    db_path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(db_path)
    try:
        connection.execute("CREATE TABLE session_v2 (id text PRIMARY KEY, parent_id text)")
        connection.execute(
            "CREATE TABLE session_message ("
            "id text PRIMARY KEY, session_id text NOT NULL, type text NOT NULL, "
            "seq integer NOT NULL, data text NOT NULL)"
        )
        connection.execute("INSERT INTO session_v2 (id, parent_id) VALUES (?, ?)", (session_id, parent_id))
        connection.executemany(
            "INSERT INTO session_message (id, session_id, type, seq, data) VALUES (?, ?, ?, ?, ?)",
            [(mid, session_id, kind, seq, json.dumps(data)) for mid, kind, seq, data in messages],
        )
        connection.commit()
    finally:
        connection.close()


def _resume_events() -> list[dict[str, object]]:
    return [
        _step_start(message_id="msg_a"),
        _text(),
        _step_finish(message_id="msg_a"),
        _step_start(message_id="msg_b"),
        _text(),
        _step_finish(message_id="msg_b"),
    ]


def _message(message_id: str, kind: str, seq: int, data: dict[str, object]) -> tuple[str, str, int, dict[str, object]]:
    return (message_id, kind, seq, data)


def _subagent_message(message_id: str, seq: int) -> tuple[str, str, int, dict[str, object]]:
    return _message(
        message_id,
        "synthetic",
        seq,
        {"metadata": {"source": "subagent", "childID": "ses_child", "agent": "coder", "state": "completed"}},
    )


def _resume_runtime(
    messages: list[tuple[str, str, int, dict[str, object]]],
    parent_id: str | None = None,
) -> _EventsRuntime:
    def write_db(spec: RunSpec) -> None:
        home = next(host for host, container in spec.mounts if container == sandbox.CONTAINER_HOME)
        _write_resume_db(home, "ses_events", messages, parent_id=parent_id)

    return _EventsRuntime(ContainerResult(0, _stdout(_resume_events()), "", 0.01), on_run=write_db)


def test_stop_without_background_wait_resumes_when_root_session_proves_completed_subagent(
    tmp_path: Path,
) -> None:
    messages = [
        _message("msg_a", "assistant", 10, {"agent": "build"}),
        _subagent_message("msg_synthetic", 20),
        _message("msg_b", "assistant", 30, {"agent": "build"}),
    ]

    record = _run(tmp_path, _resume_runtime(messages))

    assert record["status"] == "success"


@pytest.mark.parametrize(
    ("messages", "parent_id"),
    [
        (
            [
                _message("msg_a", "assistant", 10, {"agent": "build"}),
                _message("msg_b", "assistant", 30, {"agent": "build"}),
            ],
            None,
        ),
        (
            [
                _message("msg_a", "assistant", 10, {"agent": "build"}),
                _subagent_message("msg_synthetic", 20),
                _message("msg_other", "assistant", 30, {"agent": "build"}),
                _message("msg_b", "assistant", 40, {"agent": "build"}),
            ],
            None,
        ),
        (
            [
                _message("msg_a", "assistant", 10, {"agent": "build"}),
                _message("msg_user", "user", 15, {"text": "user message"}),
                _subagent_message("msg_synthetic", 20),
                _message("msg_b", "assistant", 30, {"agent": "build"}),
            ],
            None,
        ),
        (
            [
                _message("msg_a", "assistant", 10, {"agent": "build"}),
                _subagent_message("msg_synthetic", 20),
                _message("msg_b", "assistant", 30, {"agent": "build"}),
            ],
            "ses_parent",
        ),
    ],
)
def test_stop_without_background_wait_stays_lost_without_root_session_proof(
    tmp_path: Path,
    messages: list[tuple[str, str, int, dict[str, object]]],
    parent_id: str | None,
) -> None:
    record = _run(tmp_path, _resume_runtime(messages, parent_id=parent_id))

    assert record["status"] == "events_lost"


@pytest.mark.parametrize(
    ("stop_message_id", "next_message_id"),
    [([], "msg_b"), ("msg_a", {})],
)
def test_non_string_message_ids_stay_lost(
    tmp_path: Path,
    stop_message_id: object,
    next_message_id: object,
) -> None:
    events = [
        _step_start(message_id="msg_a"),
        _text(),
        _step_finish(message_id=stop_message_id),
        _step_start(message_id=next_message_id),
        _text(),
        _step_finish(message_id="msg_b"),
    ]
    runtime = _EventsRuntime(ContainerResult(0, _stdout(events), "", 0.01))

    record = _run(tmp_path, runtime)

    assert record["status"] == "events_lost"
