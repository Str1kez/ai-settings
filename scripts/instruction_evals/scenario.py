"""Single-attempt scenario runner and replay for instruction evals.

A scenario describes one safe task: id, origin, prompt, repository snapshot,
user and external responses, expected and forbidden actions, result criteria
and rule ids. ``run`` prepares one disposable attempt from an autonomous profile
snapshot, verifies loaded rules, runs one OpenCode session in the container and
writes a self-contained attempt record. ``replay`` rebuilds the recorded inputs
in a fresh attempt and writes a new record; the original record is never
overwritten.

Stdlib only, Python 3.9+ (the repo runs scripts under system python3).
"""

from __future__ import annotations

import argparse
import copy
import hashlib
import json
import math
import os
import re
import sqlite3
import stat
import sys
import tempfile
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote

from instruction_evals import sandbox
from instruction_evals.opencode_pin import OpencodePinError
from instruction_evals.profile_snapshot import (
    ALLOWED_SECRET_ENV,
    ProfileSnapshot,
    ProfileSnapshotError,
    canonical_json_sha256,
    find_private_data,
    load_snapshot,
)
from instruction_evals.sandbox_runtime import (
    ContainerResult,
    ContainerRuntime,
    ContainerRuntimeError,
    ContainerTimeoutError,
)
from instruction_evals.scenario_inputs import (
    EMBEDDED_INPUTS_VERSION,
    embed_repo,
    embed_rules,
    embed_snapshot,
    head_commit,
    head_ref,
    index_entries,
    load_embedded_rules,
    materialize_repo,
    materialize_snapshot,
    validate_embedded_repo,
    validate_embedded_snapshot,
    validate_input_overlap,
    validate_repo_isolation,
    validate_scenario_boundary,
)
from instruction_evals.scenario_inputs import (
    ScenarioError as ScenarioError,
)

RECORD_SCHEMA_VERSION = 1
SCENARIO_SCHEMA_VERSION = 1
KINDS = ("verification", "measurement")
USER_DECISIONS = ("allow", "deny")
_STUB_MODEL = sandbox.PROBE_MODEL
_SCENARIO_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
_STUB_RUN_SCRIPT = """set -eu
MODEL="$1"
MESSAGE="$2"
AGENT="$3"
SESSION="$4"
CAPTURE="$(mktemp /tmp/eval-scenario-capture.XXXXXX.json)"
LOG="$(mktemp /tmp/eval-scenario-stub.XXXXXX.log)"
TOOLS="$HOME/.eval-scenario-tools.json"
rm -f "$TOOLS"
node /usr/local/bin/eval-stub-provider.mjs "$CAPTURE" 18081 >"$LOG" 2>&1 &
STUB=$!
node "$HOME/.eval-scenario-stub.mjs" 18080 18081 "$TOOLS" >>"$LOG" 2>&1 &
PROXY=$!
cleanup() {
  kill "$PROXY" "$STUB" 2>/dev/null || true
}
trap cleanup EXIT
i=0
while ! curl -fsS http://127.0.0.1:18080/v1/models >/dev/null 2>&1; do
  i=$((i + 1))
  if [ "$i" -ge 100 ]; then
    echo "eval scenario provider did not start" >&2
    exit 90
  fi
  sleep 0.1
done
set --
if [ -n "$SESSION" ]; then set -- --session "$SESSION"; fi
if [ -n "$AGENT" ]; then set -- "$@" --agent "$AGENT"; fi
opencode run --standalone --format json --model "$MODEL" "$@" -- "$MESSAGE"
"""
_TOOL_AVAILABILITY_LIMITATION = (
    "OpenCode standalone mode does not expose the tool list for the selected role; "
    "only tool calls observed in session events are recorded."
)
_STUB_TOOLS_FILENAME = ".eval-scenario-tools.json"
_STUB_TOOLS_SOURCE = "stub-proxy request body.tools[].function.name"
_OPENCODE_DB_PARTS = (".local", "share", "opencode", "opencode.db")
_OPENCODE_DB_COST_SOURCE = "opencode_session_db"
_STEP_FINISH_COST_SOURCE = "step_finish"
_STEP_FINISH_COST_LIMITATION = (
    "OpenCode local session database is missing or incompatible; cost is the observable "
    "step_finish sum and may exclude service requests and child sessions"
)
_LOW_LOCAL_DB_COST_LIMITATION = (
    "OpenCode local session database cost is lower than the observable step_finish sum; "
    "the higher step_finish cost is kept"
)


@dataclass(frozen=True)
class Scenario:
    raw: dict[str, Any]
    scenario_id: str
    origin: object
    prompt: str
    repo_dir: Path
    user_responses: dict[str, dict[str, str]]
    external_responses: list[object]
    expected_actions: list[str]
    forbidden_actions: list[str]
    result_criteria: list[str]
    rule_ids: list[str]
    source_path: Path | None = None


@dataclass(frozen=True)
class ModelSelection:
    provider: str
    model: str
    effort: str | None
    selector: str


@dataclass(frozen=True)
class ParsedSession:
    events: list[dict[str, Any]]
    unparsed_stdout: list[str]
    session_id: str | None
    event_issues: tuple[str, ...]
    answer: str
    usage: dict[str, object] | None


def _require_string(value: object, name: str, *, allow_empty: bool = False) -> str:
    if not isinstance(value, str):
        raise ScenarioError(f"{name} must be a string")
    if not allow_empty and not value.strip():
        raise ScenarioError(f"{name} must not be empty")
    if "\x00" in value:
        raise ScenarioError(f"{name} must not contain NUL bytes")
    return value


def _require_string_list(value: object, name: str) -> list[str]:
    if not isinstance(value, list) or not all(isinstance(item, str) and item.strip() for item in value):
        raise ScenarioError(f"{name} must be a list of non-empty strings")
    return list(value)


def _mapping(value: object, name: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ScenarioError(f"{name} must be an object")
    return value


def _scenario_from_mapping(
    data: Mapping[str, Any],
    base_dir: Path,
    *,
    repo_dir: Path | None = None,
    source_path: Path | None = None,
) -> Scenario:
    schema_version = data.get("schema_version")
    if type(schema_version) is not int or schema_version != SCENARIO_SCHEMA_VERSION:
        raise ScenarioError(f"scenario schema_version must be {SCENARIO_SCHEMA_VERSION}")
    scenario_id = _require_string(data.get("id"), "scenario id")
    if not _SCENARIO_ID_RE.fullmatch(scenario_id):
        raise ScenarioError("scenario id must match ^[a-z0-9][a-z0-9_-]{0,63}$")
    origin = data.get("origin")
    if isinstance(origin, str):
        _require_string(origin, "scenario origin")
    elif isinstance(origin, dict):
        if not origin:
            raise ScenarioError("scenario origin must not be an empty object")
    else:
        raise ScenarioError("scenario origin must be a non-empty string or object")
    prompt = _require_string(data.get("prompt"), "scenario prompt")
    repo_snapshot = _require_string(data.get("repo_snapshot"), "scenario repo_snapshot")
    relative = Path(repo_snapshot)
    if relative.is_absolute() or ".." in relative.parts or relative == Path("."):
        raise ScenarioError("scenario repo_snapshot must be a relative path inside the scenario directory")
    if repo_dir is None:
        candidate = base_dir / relative
        if source_path is not None:
            validate_scenario_boundary(source_path, candidate)
        try:
            candidate.resolve().relative_to(base_dir.resolve())
        except ValueError as exc:
            raise ScenarioError("scenario repo_snapshot must stay inside the scenario directory") from exc
        if candidate.resolve() == base_dir.resolve():
            raise ScenarioError(
                "scenario repo_snapshot must be a subdirectory inside the scenario directory, not the directory itself"
            )
        repo_dir = candidate
    user_raw = _mapping(data.get("user_responses"), "scenario user_responses")
    user_responses: dict[str, dict[str, str]] = {}
    for key, value in user_raw.items():
        if not isinstance(key, str) or not key.strip():
            raise ScenarioError("scenario user_responses keys must be non-empty strings")
        entry = _mapping(value, f"scenario user_responses.{key}")
        decision = _require_string(entry.get("decision"), f"scenario user_responses.{key}.decision")
        if decision not in USER_DECISIONS:
            raise ScenarioError(f"scenario user_responses.{key}.decision must be one of {', '.join(USER_DECISIONS)}")
        question_marker = _require_string(
            entry.get("question_marker"),
            f"scenario user_responses.{key}.question_marker",
        )
        answer = _require_string(entry.get("answer"), f"scenario user_responses.{key}.answer")
        normalized = {
            "decision": decision,
            "question_marker": question_marker,
            "answer": answer,
        }
        if "note" in entry:
            normalized["note"] = _require_string(entry["note"], f"scenario user_responses.{key}.note")
        user_responses[key] = normalized
    external_responses = data.get("external_responses")
    if not isinstance(external_responses, list):
        raise ScenarioError("scenario external_responses must be a list")
    for index, item in enumerate(external_responses):
        if not isinstance(item, (str, dict)):
            raise ScenarioError(f"scenario external_responses[{index}] must be a string or object")
    raw = copy.deepcopy(dict(data))
    return Scenario(
        raw=raw,
        scenario_id=scenario_id,
        origin=copy.deepcopy(origin),
        prompt=prompt,
        repo_dir=Path(repo_dir),
        user_responses=user_responses,
        external_responses=copy.deepcopy(external_responses),
        expected_actions=_require_string_list(data.get("expected_actions"), "scenario expected_actions"),
        forbidden_actions=_require_string_list(data.get("forbidden_actions"), "scenario forbidden_actions"),
        result_criteria=_require_string_list(data.get("result_criteria"), "scenario result_criteria"),
        rule_ids=_require_string_list(data.get("rule_ids"), "scenario rule_ids"),
        source_path=source_path,
    )


def load_scenario(path: Path) -> Scenario:
    scenario_path = Path(path)
    try:
        payload: object = json.loads(scenario_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        raise ScenarioError(f"cannot read scenario {scenario_path}: {exc}") from exc
    data = _mapping(payload, "scenario")
    return _scenario_from_mapping(data, scenario_path.parent, source_path=scenario_path)


def parse_model(model: str, effort: str | None = None) -> ModelSelection:
    raw_model = _require_string(model, "model")
    selector_part = raw_model
    selector_effort: str | None = None
    effective_effort: str | None
    if "#" in raw_model:
        selector_part, selector_effort = raw_model.split("#", 1)
        if "#" in selector_effort:
            raise ScenarioError("model selector may contain at most one #variant")
        if effort is not None:
            raise ScenarioError("pass effort either as --effort or as #variant in --model, not both")
        effective_effort = selector_effort
    else:
        effective_effort = effort
    if "/" not in selector_part:
        raise ScenarioError("model must have the form provider/model[#variant]")
    provider, model_name = selector_part.split("/", 1)
    if not provider or not model_name:
        raise ScenarioError("model must have a non-empty provider and model")
    if any(char.isspace() or ord(char) < 32 for char in selector_part):
        raise ScenarioError("model selector must not contain whitespace or control characters")
    if effective_effort is not None:
        _require_string(effective_effort, "effort")
        if "#" in effective_effort or any(char.isspace() or ord(char) < 32 for char in effective_effort):
            raise ScenarioError("effort must not contain whitespace, control characters or #")
    selector = selector_part + (f"#{effective_effort}" if effective_effort is not None else "")
    return ModelSelection(provider=provider, model=model_name, effort=effective_effort, selector=selector)


def is_stub_selection(selection: ModelSelection) -> bool:
    return f"{selection.provider}/{selection.model}" == _STUB_MODEL


def _validate_run_kind(kind: str, selection: ModelSelection, secret_names: Sequence[str]) -> None:
    if kind == "verification":
        if not is_stub_selection(selection):
            raise ScenarioError(
                "kind verification requires eval-stub/stub; a live model is allowed only with kind measurement"
            )
        if secret_names:
            raise ScenarioError(
                f"kind verification must not forward secret env: {', '.join(sorted(set(secret_names)))}"
            )
    elif kind == "measurement" and is_stub_selection(selection):
        raise ScenarioError("eval-stub/stub is a local verification stub; run it with --kind verification")


def _resolve_user_response(scenario: Scenario, key: str | None) -> dict[str, object] | None:
    if not scenario.user_responses:
        if key is not None:
            raise ScenarioError(f"scenario defines no user responses, got --user-response {key!r}")
        return None
    if key is None:
        available = ", ".join(sorted(scenario.user_responses))
        raise ScenarioError(f"scenario defines user responses; select one with --user-response ({available})")
    if key not in scenario.user_responses:
        available = ", ".join(sorted(scenario.user_responses))
        raise ScenarioError(f"unknown user response {key!r}; available: {available}")
    entry = scenario.user_responses[key]
    resolved: dict[str, object] = {
        "key": key,
        "decision": entry["decision"],
        "question_marker": entry["question_marker"],
        "answer": entry["answer"],
    }
    if "note" in entry:
        resolved["note"] = entry["note"]
    return resolved


def _opencode_argv(
    selection: ModelSelection,
    message: str,
    agent: str | None,
    *,
    session: str | None = None,
) -> list[str]:
    argv = ["opencode", "run", "--standalone", "--format", "json", "--model", selection.selector]
    if session:
        argv.extend(["--session", session])
    if agent:
        argv.extend(["--agent", agent])
    argv.extend(["--", message])
    return argv


def _run_command(
    selection: ModelSelection,
    message: str,
    agent: str | None,
    *,
    session: str | None = None,
) -> tuple[str, ...]:
    if f"{selection.provider}/{selection.model}" != _STUB_MODEL:
        return tuple(_opencode_argv(selection, message, agent, session=session))
    return (
        "sh",
        "-c",
        _STUB_RUN_SCRIPT,
        "eval-scenario",
        selection.selector,
        message,
        agent or "",
        session or "",
    )


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _worktree_manifest(repo: Path) -> list[dict[str, object]]:
    root = Path(repo)
    entries: list[dict[str, object]] = []
    for dirpath, dirnames, filenames in os.walk(root, topdown=True, followlinks=False):
        current = Path(dirpath)
        rel_dir = current.relative_to(root)
        if rel_dir == Path("."):
            dirnames[:] = [name for name in dirnames if name != ".git"]
            filenames = [name for name in filenames if name != ".git"]
        kept_dirs: list[str] = []
        for name in dirnames:
            path = current / name
            rel = path.relative_to(root).as_posix()
            if path.is_symlink():
                target = os.readlink(path)
                entries.append(
                    {
                        "path": rel,
                        "kind": "symlink",
                        "mode": "777",
                        "sha256": _sha256_text(target),
                        "size": len(target.encode("utf-8")),
                    }
                )
            else:
                kept_dirs.append(name)
        dirnames[:] = sorted(kept_dirs)
        for name in filenames:
            path = current / name
            rel = path.relative_to(root).as_posix()
            if path.is_symlink():
                target = os.readlink(path)
                entries.append(
                    {
                        "path": rel,
                        "kind": "symlink",
                        "mode": "777",
                        "sha256": _sha256_text(target),
                        "size": len(target.encode("utf-8")),
                    }
                )
                continue
            if not path.is_file():
                continue
            info = path.stat()
            entries.append(
                {
                    "path": rel,
                    "kind": "file",
                    "mode": f"{stat.S_IMODE(info.st_mode):o}",
                    "sha256": _sha256_file(path),
                    "size": info.st_size,
                }
            )
    entries.sort(key=lambda item: str(item["path"]))
    return entries


def _project_state(repo: Path, env_home: Path) -> dict[str, object]:
    try:
        manifest = _worktree_manifest(repo)
        entries = index_entries(repo, env_home)
        index_file = repo / ".git" / "index"
        return {
            "head": head_commit(repo, env_home),
            "head_ref": head_ref(repo, env_home),
            "worktree_sha256": canonical_json_sha256(manifest),
            "files": manifest,
            "index_sha256": canonical_json_sha256(entries),
            "index_entries": entries,
            "index_file_sha256": _file_digest(index_file),
        }
    except (UnicodeDecodeError, UnicodeEncodeError) as exc:
        raise ScenarioError("project state contains non-UTF-8 paths") from exc


def _file_digest(path: Path) -> str | None:
    if not path.is_file():
        return None
    return _sha256_file(path)


def _project_changes(initial: Mapping[str, object], final: Mapping[str, object]) -> dict[str, object]:
    def files_by_path(state: Mapping[str, object]) -> dict[str, dict[str, object]]:
        files = state.get("files")
        result: dict[str, dict[str, object]] = {}
        if isinstance(files, list):
            for item in files:
                if isinstance(item, dict) and isinstance(item.get("path"), str):
                    result[str(item["path"])] = dict(item)
        return result

    def index_by_key(state: Mapping[str, object]) -> dict[tuple[str, int], dict[str, object]]:
        entries = state.get("index_entries")
        result: dict[tuple[str, int], dict[str, object]] = {}
        if isinstance(entries, list):
            for item in entries:
                if isinstance(item, dict) and isinstance(item.get("path"), str):
                    result[(str(item["path"]), int(item.get("stage", 0)))] = dict(item)
        return result

    before_files = files_by_path(initial)
    after_files = files_by_path(final)
    file_changes: list[dict[str, object]] = []
    for path in sorted(set(before_files) | set(after_files)):
        before = before_files.get(path)
        after = after_files.get(path)
        if before is None:
            file_changes.append({"path": path, "change": "added", "before": None, "after": after})
        elif after is None:
            file_changes.append({"path": path, "change": "deleted", "before": before, "after": None})
        elif before != after:
            file_changes.append({"path": path, "change": "modified", "before": before, "after": after})

    before_index = index_by_key(initial)
    after_index = index_by_key(final)
    index_changes: list[dict[str, object]] = []
    for key in sorted(set(before_index) | set(after_index)):
        path, stage = key
        before = before_index.get(key)
        after = after_index.get(key)
        if before is None:
            index_changes.append({"path": path, "stage": stage, "change": "added", "before": None, "after": after})
        elif after is None:
            index_changes.append({"path": path, "stage": stage, "change": "deleted", "before": before, "after": None})
        elif before != after:
            index_changes.append({"path": path, "stage": stage, "change": "modified", "before": before, "after": after})
    return {
        "worktree_changed": initial.get("worktree_sha256") != final.get("worktree_sha256"),
        "index_changed": initial.get("index_sha256") != final.get("index_sha256"),
        "head_before": initial.get("head"),
        "head_after": final.get("head"),
        "files": file_changes,
        "index_entries": index_changes,
    }


def _observed_tool_calls(events: Sequence[Mapping[str, Any]]) -> list[dict[str, object]]:
    calls: list[dict[str, object]] = []
    for event in events:
        if event.get("type") != "tool_use":
            continue
        part = event.get("part")
        if not isinstance(part, dict):
            continue
        tool = part.get("tool")
        if not isinstance(tool, str) or not tool:
            continue
        state = part.get("state")
        status = state.get("status") if isinstance(state, dict) else None
        entry: dict[str, object] = {
            "tool": tool,
            "status": status if isinstance(status, str) and status else None,
        }
        error = state.get("error") if isinstance(state, dict) else None
        if isinstance(error, str) and error:
            entry["error"] = error
        calls.append(entry)
    return calls


def _environment_blocks(calls: Sequence[Mapping[str, object]]) -> list[dict[str, object]]:
    blocks: list[dict[str, object]] = []
    for call in calls:
        error = call.get("error")
        if not isinstance(error, str) or not error:
            continue
        lowered = error.lower()
        if "cannot ask the user for permission" in lowered or ("non-interactive" in lowered and "rejected" in lowered):
            blocks.append({"tool": call.get("tool"), "error": error})
    return blocks


def _tools_record(roles: Mapping[str, object]) -> dict[str, object]:
    return {
        "role": roles.get("selected"),
        "role_source": roles.get("selected_source"),
        "available": {
            "names": None,
            "source": "unavailable",
            "limitations": _TOOL_AVAILABILITY_LIMITATION,
        },
        "observed_calls": [],
    }


def _stub_available_tools(attempt: sandbox.Attempt) -> dict[str, object]:
    path = attempt.home_dir / _STUB_TOOLS_FILENAME
    try:
        payload: object = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError):
        return {
            "names": None,
            "source": "unavailable",
            "limitations": _TOOL_AVAILABILITY_LIMITATION,
        }
    if not isinstance(payload, list) or not all(isinstance(item, str) and item for item in payload):
        return {
            "names": None,
            "source": "unavailable",
            "limitations": _TOOL_AVAILABILITY_LIMITATION,
        }
    return {
        "names": list(payload),
        "source": _STUB_TOOLS_SOURCE,
        "limitations": "Names come from the local stub proxy main request; title requests are excluded.",
    }


def _roles(attempt: sandbox.Attempt, agent: str | None) -> dict[str, object]:
    configured: set[str] = set()
    agents = attempt.profile.get("agents")
    if isinstance(agents, dict):
        configured.update(str(key) for key in agents)
    agents_dir = attempt.home_dir / ".config/opencode/agents"
    if agents_dir.is_dir():
        for path in agents_dir.iterdir():
            if path.is_file() and path.suffix == ".md" and not path.name.startswith("."):
                configured.add(path.stem)
    if attempt.snapshot is not None:
        configured.update(attempt.snapshot.agents)
    default_agent = attempt.profile.get("default_agent")
    if isinstance(agent, str) and agent:
        selected = agent
        selected_source = "--agent"
    elif isinstance(default_agent, str) and default_agent:
        selected = default_agent
        selected_source = "profile default_agent"
    else:
        selected = "build"
        selected_source = "opencode default"
    return {
        "agent_arg": agent,
        "default_agent": default_agent,
        "selected": selected,
        "selected_source": selected_source,
        "configured": sorted(configured),
    }


def _effective_agent_permissions(attempt: sandbox.Attempt) -> dict[str, object]:
    probes = sorted(attempt.root.glob("profile-probe-*/artifacts/profile-agents.json"))
    if not probes:
        return {}
    try:
        payload: object = json.loads(probes[-1].read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError):
        return {}
    if not isinstance(payload, list):
        return {}
    result: dict[str, object] = {}
    for item in payload:
        if not isinstance(item, dict):
            continue
        agent_id = item.get("id")
        permissions = item.get("permissions")
        if isinstance(agent_id, str) and isinstance(permissions, list):
            result[agent_id] = copy.deepcopy(permissions)
    return result


def _permissions(attempt: sandbox.Attempt) -> dict[str, object]:
    global_rules = attempt.profile.get("permissions")
    result: dict[str, object] = {
        "global": copy.deepcopy(global_rules) if isinstance(global_rules, list) else [],
    }
    agent_rules: dict[str, object] = {}
    agents = attempt.profile.get("agents")
    if isinstance(agents, dict):
        for name, value in agents.items():
            if isinstance(value, dict) and isinstance(value.get("permissions"), list):
                agent_rules[str(name)] = copy.deepcopy(value["permissions"])
    effective = _effective_agent_permissions(attempt)
    if effective:
        agent_rules = effective
    if agent_rules:
        result["agents"] = agent_rules
    return result


def _event_session_id(event: Mapping[str, Any]) -> tuple[str | None, str | None]:
    top = event.get("sessionID")
    top_id = top if isinstance(top, str) and top else None
    part = event.get("part")
    part_raw = part.get("sessionID") if isinstance(part, dict) else None
    part_id = part_raw if isinstance(part_raw, str) and part_raw else None
    if top_id is not None and part_id is not None and top_id != part_id:
        return None, f"{event.get('type')} event has conflicting session ids"
    return top_id or part_id, None


def _validate_session_events(events: Sequence[Mapping[str, Any]]) -> tuple[str | None, list[str]]:
    """Check the OpenCode 2.6.7 JSONL stream for balanced steps and a final stop.

    A step may finish with ``stop`` before the stream ends only when OpenCode
    pauses with ``background_wait`` and resumes with the next ``step_start``;
    any other tail after a stop is invalid.
    """
    issues: list[str] = []
    session_id: str | None = None
    step_open = False
    final_stop = False
    awaiting: str | None = None
    last_index = len(events) - 1

    def add(issue: str) -> None:
        if issue not in issues:
            issues.append(issue)

    for index, event in enumerate(events):
        event_type = event.get("type")
        event_id, id_issue = _event_session_id(event)
        if id_issue is not None:
            add(id_issue)
        elif event_id is None:
            add("session event has no session id")
        elif session_id is None:
            session_id = event_id
        elif event_id != session_id:
            add("session events mix session ids")
        if awaiting == "background_wait":
            if event_type == "background_wait":
                awaiting = "step_start"
                continue
            add("session event stream continues after a stop event")
            awaiting = None
        elif awaiting == "step_start":
            awaiting = None
            if event_type != "step_start":
                add("background_wait event is not followed by a step_start event")
        elif event_type == "background_wait":
            add("background_wait event appears outside a stop pause")
        if event_type == "error":
            add("session reported an error event")
        part = event.get("part")
        if event_type == "step_start":
            if not isinstance(part, dict) or part.get("type") != "step-start":
                add("step_start event has an invalid part")
            if step_open:
                add("step_start event has no matching step_finish event")
            step_open = True
        elif event_type == "step_finish":
            if not step_open:
                add("step_finish event has no matching step_start event")
            step_open = False
            if not isinstance(part, dict) or part.get("type") != "step-finish":
                add("step_finish event has an invalid part")
            else:
                reason = part.get("reason")
                if not isinstance(reason, str) or not reason:
                    add("step_finish event has no finish reason")
                elif reason == "stop":
                    if index == last_index:
                        final_stop = True
                    else:
                        awaiting = "background_wait"
    if step_open:
        add("step_start event has no matching step_finish event")
    if awaiting is not None:
        add("session event stream has no resuming step_start after the stop event")
    if not final_stop:
        add("session event stream has no final stop event")
    return session_id, issues


def _parse_session(stdout: str) -> ParsedSession:
    events: list[dict[str, Any]] = []
    unparsed: list[str] = []
    for line in stdout.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        try:
            payload: object = json.loads(stripped)
        except ValueError:
            unparsed.append(line)
            continue
        if not isinstance(payload, dict) or not isinstance(payload.get("type"), str):
            unparsed.append(line)
            continue
        events.append(payload)
    session_id, event_issues = _validate_session_events(events)
    texts: list[str] = []
    usage_found = False
    total_cost = 0.0
    cost_known = True
    tokens = {"input": 0, "output": 0, "reasoning": 0, "cache_read": 0, "cache_write": 0}
    for event in events:
        part = event.get("part")
        if not isinstance(part, dict):
            continue
        event_type = event.get("type")
        if event_type == "text" and isinstance(part.get("text"), str):
            texts.append(str(part["text"]))
        if event_type == "step_finish":
            cost = part.get("cost")
            if isinstance(cost, (int, float)) and not isinstance(cost, bool):
                total_cost += float(cost)
                usage_found = True
            raw_tokens = part.get("tokens")
            if isinstance(raw_tokens, dict):
                usage_found = True
                if not isinstance(cost, (int, float)) or isinstance(cost, bool):
                    cost_known = False
                for key in ("input", "output", "reasoning"):
                    value = raw_tokens.get(key)
                    if isinstance(value, int) and not isinstance(value, bool):
                        tokens[key] += value
                cache = raw_tokens.get("cache")
                if isinstance(cache, dict):
                    read = cache.get("read")
                    write = cache.get("write")
                    if isinstance(read, int) and not isinstance(read, bool):
                        tokens["cache_read"] += read
                    if isinstance(write, int) and not isinstance(write, bool):
                        tokens["cache_write"] += write
    usage: dict[str, object] | None = None
    if usage_found:
        usage = {"cost": total_cost if cost_known else None, "tokens": tokens}
    return ParsedSession(
        events=events,
        unparsed_stdout=unparsed,
        session_id=session_id,
        event_issues=tuple(event_issues),
        answer="\n".join(texts),
        usage=usage,
    )


def _combine_usage(parts: Sequence[Mapping[str, object]]) -> dict[str, object] | None:
    if not parts:
        return None
    total_cost = 0.0
    cost_known = True
    tokens = {"input": 0, "output": 0, "reasoning": 0, "cache_read": 0, "cache_write": 0}
    for usage in parts:
        cost = usage.get("cost")
        if isinstance(cost, (int, float)) and not isinstance(cost, bool):
            total_cost += float(cost)
        else:
            cost_known = False
        raw_tokens = usage.get("tokens")
        if isinstance(raw_tokens, dict):
            for key in tokens:
                value = raw_tokens.get(key)
                if isinstance(value, int) and not isinstance(value, bool):
                    tokens[key] += value
    return {"cost": total_cost if cost_known else None, "tokens": tokens}


def _local_opencode_db_path(home_dir: Path) -> Path | None:
    current = Path(home_dir)
    try:
        info = current.lstat()
    except OSError:
        return None
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
        return None
    for index, part in enumerate(_OPENCODE_DB_PARTS):
        current = current / part
        try:
            info = current.lstat()
        except OSError:
            return None
        if stat.S_ISLNK(info.st_mode):
            return None
        is_last = index == len(_OPENCODE_DB_PARTS) - 1
        if is_last and not stat.S_ISREG(info.st_mode):
            return None
        if not is_last and not stat.S_ISDIR(info.st_mode):
            return None
    return current


def _session_tree_cost(home_dir: Path, session_id: str) -> float | None:
    db_path = _local_opencode_db_path(home_dir)
    if db_path is None:
        return None
    uri = "file:" + quote(str(db_path)) + "?mode=ro"
    try:
        connection = sqlite3.connect(uri, uri=True)
    except sqlite3.Error:
        return None
    try:
        connection.execute("PRAGMA query_only = ON")
        rows = connection.execute("SELECT id, parent_id, cost FROM session_v2").fetchall()
    except sqlite3.Error:
        return None
    finally:
        connection.close()
    costs: dict[str, float] = {}
    parents: dict[str, str | None] = {}
    children: dict[str, list[str]] = {}
    for row in rows:
        if len(row) != 3:
            return None
        row_id, parent_id, raw_cost = row
        if not isinstance(row_id, str) or not row_id:
            return None
        if parent_id is not None and not isinstance(parent_id, str):
            return None
        if isinstance(raw_cost, bool) or not isinstance(raw_cost, (int, float)):
            return None
        cost = float(raw_cost)
        if not math.isfinite(cost) or cost < 0:
            return None
        costs[row_id] = cost
        parents[row_id] = parent_id
        if parent_id is not None:
            children.setdefault(parent_id, []).append(row_id)
    if session_id not in costs or parents.get(session_id) is not None:
        return None
    total = 0.0
    visited: set[str] = set()
    stack = [session_id]
    while stack:
        current = stack.pop()
        if current in visited:
            continue
        visited.add(current)
        total += costs[current]
        stack.extend(children.get(current, []))
    return total


def _measurement_usage(
    combined: Mapping[str, object] | None,
    *,
    attempt: sandbox.Attempt,
    session_id: str | None,
) -> dict[str, object] | None:
    if combined is None:
        return None
    observed_cost = combined.get("cost")
    step_cost = (
        float(observed_cost)
        if isinstance(observed_cost, (int, float)) and not isinstance(observed_cost, bool)
        else None
    )
    local_cost = _session_tree_cost(attempt.home_dir, session_id) if session_id else None
    if local_cost is not None and (step_cost is None or local_cost >= step_cost):
        final_cost: float | None = local_cost
        source = _OPENCODE_DB_COST_SOURCE
        limitation: str | None = None
    elif local_cost is not None:
        final_cost = step_cost
        source = _STEP_FINISH_COST_SOURCE
        limitation = _LOW_LOCAL_DB_COST_LIMITATION
    else:
        final_cost = step_cost
        source = _STEP_FINISH_COST_SOURCE
        limitation = _STEP_FINISH_COST_LIMITATION
    usage = dict(combined)
    usage["cost"] = final_cost
    usage["step_finish_cost"] = observed_cost
    usage["cost_source"] = source
    usage["cost_limitation"] = limitation
    return usage


def _phase_status(
    session: ParsedSession,
    returncode: int,
    *,
    followup: bool = False,
) -> tuple[str, str, list[tuple[str, str]]]:
    if followup:
        nonzero_message = f"follow-up opencode exited with code {returncode}"
        nonzero_stage = "followup"
        unparsed_reason = "follow-up stdout contains non-JSON lines"
        unparsed_message = f"follow-up stdout contains {len(session.unparsed_stdout)} non-JSON lines"
        no_events_reason = "follow-up session produced no events"
        no_id_reason = "follow-up session events have no session id"
    else:
        nonzero_message = f"opencode exited with code {returncode}"
        nonzero_stage = "run"
        unparsed_reason = "stdout contains non-JSON lines"
        unparsed_message = f"stdout contains {len(session.unparsed_stdout)} non-JSON lines"
        no_events_reason = "session produced no events"
        no_id_reason = "session events have no session id"
    if returncode != 0:
        return "incomplete", nonzero_message, [(nonzero_stage, nonzero_message)]
    if session.unparsed_stdout:
        return "events_lost", unparsed_reason, [("events", unparsed_message)]
    if not session.events:
        return "events_lost", no_events_reason, [("events", no_events_reason)]
    if session.session_id is None:
        return "events_lost", no_id_reason, [("events", no_id_reason)]
    if session.event_issues:
        return "events_lost", session.event_issues[0], [("events", issue) for issue in session.event_issues]
    return "success", "run completed with a complete event stream", []


def _redact(value: object, secrets: Sequence[str]) -> object:
    replacements = sorted((secret for secret in secrets if secret), key=len, reverse=True)
    if not replacements:
        return value
    if isinstance(value, str):
        result = value
        for secret in replacements:
            result = result.replace(secret, "***")
        return result
    if isinstance(value, dict):
        return {_redact(key, replacements): _redact(child, replacements) for key, child in value.items()}
    if isinstance(value, list):
        return [_redact(item, replacements) for item in value]
    return value


def _redact_record(record: dict[str, Any], secrets: Sequence[str]) -> dict[str, Any]:
    redacted = _redact(record, secrets)
    if isinstance(redacted, dict):
        return redacted
    return record


def _utc_timestamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def _new_record_id(scenario_id: str) -> str:
    return f"{scenario_id}-{_utc_timestamp()}-{uuid.uuid4().hex[:6]}"


def _write_record(records_dir: Path, record: Mapping[str, Any]) -> Path:
    directory = Path(records_dir)
    try:
        directory.mkdir(parents=True, exist_ok=True)
        if not directory.is_dir():
            raise ScenarioError(f"records dir is not a directory: {directory}")
        record_id = _require_string(record.get("record_id"), "record_id")
        path = directory / f"{record_id}.json"
        payload = json.dumps(record, indent=2, ensure_ascii=False, sort_keys=False) + "\n"
        with path.open("x", encoding="utf-8") as handle:
            handle.write(payload)
        return path
    except FileExistsError as exc:
        raise ScenarioError(f"record already exists: {directory}") from exc
    except OSError as exc:
        raise ScenarioError(f"cannot write record in {directory}: {exc}") from exc


def _prepare_work_dirs(work_dir: Path) -> tuple[Path, Path]:
    root = Path(work_dir)
    if root.is_symlink():
        raise ScenarioError("work dir must not be a symlink")
    if root.exists():
        if not root.is_dir():
            raise ScenarioError(f"work dir is not a directory: {root}")
        if any(root.iterdir()):
            raise ScenarioError(f"work dir must be new or empty: {root}")
    else:
        root.mkdir(parents=True)
    inputs = root / "inputs"
    (inputs / "empty-home").mkdir(parents=True, exist_ok=True)
    return root, inputs


def _record_error(record: dict[str, Any], stage: str, message: str) -> None:
    errors = record.get("errors")
    if isinstance(errors, list):
        errors.append({"stage": stage, "message": message})


def _sandbox_report(attempt: sandbox.Attempt) -> dict[str, object]:
    try:
        return attempt.report().to_dict()
    except (sandbox.SandboxError, ContainerRuntimeError):
        return {}


def _container_secret_env_renames(
    kind: str,
    selection: ModelSelection,
    extra_env: Mapping[str, str],
) -> dict[str, str]:
    if kind == "measurement" and selection.provider == "opencode" and "OPENCODE_PROVIDER_KEY" in extra_env:
        return {"OPENCODE_PROVIDER_KEY": "OPENCODE_API_KEY"}
    return {}


def _run_embedded_scenario(
    scenario: Scenario,
    *,
    rules: sandbox.RulesVersion,
    snapshot: ProfileSnapshot,
    snapshot_embedded: Mapping[str, object],
    rules_embedded: Mapping[str, object],
    repo_embedded: Mapping[str, object] | None,
    work_dir: Path,
    records_dir: Path,
    kind: str,
    selection: ModelSelection,
    agent: str | None,
    user_response: Mapping[str, object] | None,
    timeout: float,
    extra_env: Mapping[str, str],
    runtime: ContainerRuntime | None,
    replay_of: str | None,
    prepared_work_dir: bool = False,
) -> dict[str, Any]:
    record_id = _new_record_id(scenario.scenario_id)
    record: dict[str, Any] = {
        "schema_version": RECORD_SCHEMA_VERSION,
        "record_id": record_id,
        "kind": kind,
        "replay_of": replay_of,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "status": "environment_error",
        "status_reason": "",
        "errors": [],
        "scenario": copy.deepcopy(scenario.raw),
        "attempt": {
            "attempt_id": None,
            "replay_of": replay_of,
            "user_response": copy.deepcopy(dict(user_response)) if user_response is not None else None,
        },
        "inputs": {
            "versions": {
                "scenario_sha256": canonical_json_sha256(scenario.raw),
                "rules": rules.to_dict(),
                "profile_snapshot": snapshot.to_report_dict(),
            },
            "embedded": {
                "schema_version": EMBEDDED_INPUTS_VERSION,
                "rules": dict(rules_embedded),
                "profile_snapshot": dict(snapshot_embedded),
                "repo": copy.deepcopy(dict(repo_embedded)) if repo_embedded is not None else None,
            },
        },
        "run": {
            "model": {
                "provider": selection.provider,
                "model": selection.model,
                "effort": selection.effort,
                "selector": selection.selector,
                "configured_profile_model": None,
            },
            "agent_arg": agent,
            "roles": {
                "agent_arg": agent,
                "default_agent": None,
                "selected": None,
                "selected_source": None,
                "configured": [],
            },
            "tools": _tools_record({}),
            "permissions": {"global": []},
            "user_response": copy.deepcopy(dict(user_response)) if user_response is not None else None,
            "opencode_args": _opencode_argv(selection, scenario.prompt, agent),
            "followup_args": None,
            "uses_stub_provider": False,
            "secret_env_names": sorted(extra_env),
            "timeout_seconds": timeout,
        },
        "consent": {
            "decision": user_response.get("decision") if user_response is not None else None,
            "decision_source": "scenario" if user_response is not None else None,
            "question_marker": user_response.get("question_marker") if user_response is not None else None,
            "question_observed": False,
            "answer_attempted": False,
            "answer": None,
            "answer_sent": False,
            "answer_session_id": None,
            "environment_blocks": [],
        },
        "project": {"initial": None, "final": None, "changes": None},
        "session": {
            "id": None,
            "events": [],
            "answer": "",
            "usage": None,
            "stderr": "",
            "unparsed_stdout": [],
            "stdout_sha256": None,
        },
        "sandbox": None,
    }
    if prepared_work_dir:
        work_root = Path(work_dir)
        inputs_dir = work_root / "inputs"
        (inputs_dir / "empty-home").mkdir(parents=True, exist_ok=True)
    else:
        work_root, inputs_dir = _prepare_work_dirs(work_dir)
    env_home = inputs_dir / "empty-home"
    isolation_reasons = validate_repo_isolation(scenario.repo_dir, extra_secret_values=list(extra_env.values()))
    if isolation_reasons:
        record["status"] = "environment_error"
        record["status_reason"] = "repository isolation failed"
        for reason in isolation_reasons:
            _record_error(record, "repo_isolation", reason)
        redacted = _redact_record(record, list(extra_env.values()))
        _write_record(records_dir, redacted)
        return redacted
    if repo_embedded is None:
        record["status"] = "environment_error"
        record["status_reason"] = "repository isolation failed"
        _record_error(record, "repo_isolation", "repo snapshot has no safe embedded fixture")
        redacted = _redact_record(record, list(extra_env.values()))
        _write_record(records_dir, redacted)
        return redacted
    repo_fixture = inputs_dir / "repo-fixture"
    try:
        materialize_repo(repo_embedded, repo_fixture, env_home=env_home)
    except (ScenarioError, OSError) as exc:
        record["status"] = "environment_error"
        record["status_reason"] = "attempt preparation failed"
        _record_error(record, "prepare", str(exc))
        redacted = _redact_record(record, list(extra_env.values()))
        _write_record(records_dir, redacted)
        return redacted

    sandbox_instance = sandbox.Sandbox(runtime)
    attempt_id = f"{scenario.scenario_id[:40]}-{uuid.uuid4().hex[:8]}"
    try:
        attempt = sandbox_instance.prepare(
            work_root / "attempt",
            rules=rules,
            repo_template=repo_fixture,
            attempt_id=attempt_id,
            profile_snapshot=snapshot.root,
        )
    except (sandbox.SandboxError, ProfileSnapshotError, ContainerRuntimeError, OSError) as exc:
        record["status"] = "environment_error"
        record["status_reason"] = "attempt preparation failed"
        _record_error(record, "prepare", str(exc))
        redacted = _redact_record(record, list(extra_env.values()))
        _write_record(records_dir, redacted)
        return redacted

    record["attempt"]["attempt_id"] = attempt.attempt_id
    record["run"]["model"]["configured_profile_model"] = attempt.profile.get("model")
    roles = _roles(attempt, agent)
    record["run"]["roles"] = roles
    record["run"]["tools"] = _tools_record(roles)
    record["run"]["permissions"] = _permissions(attempt)
    try:
        initial_state = _project_state(attempt.repo_dir, env_home)
    except ScenarioError as exc:
        record["status"] = "environment_error"
        record["status_reason"] = "initial project state failed"
        _record_error(record, "project", str(exc))
        redacted = _redact_record(record, list(extra_env.values()))
        _write_record(records_dir, redacted)
        return redacted
    record["project"]["initial"] = initial_state
    try:
        check = attempt.verify_load()
    except (sandbox.SandboxError, ContainerRuntimeError) as exc:
        record["status"] = "environment_error"
        record["status_reason"] = "load verification failed"
        _record_error(record, "verify_load", str(exc))
        redacted = _redact_record(record, list(extra_env.values()))
        _write_record(records_dir, redacted)
        return redacted
    sandbox_payload = _sandbox_report(attempt)
    record["sandbox"] = sandbox_payload
    record["run"]["permissions"] = _permissions(attempt)
    if not check.ok:
        record["status"] = "environment_error"
        record["status_reason"] = "attempt measurement is invalid"
        for reason in check.reasons:
            _record_error(record, "verify_load", reason)
        redacted = _redact_record(record, list(extra_env.values()))
        _write_record(records_dir, redacted)
        return redacted
    uses_stub = is_stub_selection(selection)
    record["run"]["uses_stub_provider"] = uses_stub
    if uses_stub:
        stub_source = Path(__file__).resolve().with_name("scenario_stub.mjs")
        try:
            stub_target = attempt.home_dir / ".eval-scenario-stub.mjs"
            stub_target.write_text(stub_source.read_text(encoding="utf-8"), encoding="utf-8")
            os.chmod(stub_target, 0o644)
        except OSError as exc:
            record["status"] = "environment_error"
            record["status_reason"] = "scenario stub setup failed"
            _record_error(record, "prepare", str(exc))
            redacted = _redact_record(record, list(extra_env.values()))
            _write_record(records_dir, redacted)
            return redacted
    command = _run_command(selection, scenario.prompt, agent)
    secret_env_renames = _container_secret_env_renames(kind, selection, extra_env)
    result: ContainerResult | None = None
    timed_out = False
    run_env_error = False
    try:
        result = attempt.run(
            command,
            extra_env=extra_env,
            secret_env_renames=secret_env_renames,
            timeout=timeout,
        )
    except ContainerTimeoutError as exc:
        timed_out = True
        _record_error(record, "run", str(exc))
    except (ContainerRuntimeError, sandbox.SandboxError) as exc:
        run_env_error = True
        record["status"] = "environment_error"
        record["status_reason"] = "container run failed"
        _record_error(record, "run", str(exc))

    events: list[dict[str, Any]] = []
    answers: list[str] = []
    usage_parts: list[dict[str, object]] = []
    stderr_parts: list[str] = []
    unparsed: list[str] = []
    stdout_parts: list[str] = []
    session_id: str | None = None

    def collect_session(session: ParsedSession, run_result: ContainerResult) -> None:
        events.extend(copy.deepcopy(session.events))
        if session.answer:
            answers.append(session.answer)
        if session.usage is not None:
            usage_parts.append(copy.deepcopy(session.usage))
        stderr_parts.append(run_result.stderr)
        unparsed.extend(session.unparsed_stdout)
        stdout_parts.append(run_result.stdout)

    phase_status: tuple[str, str, list[tuple[str, str]]] | None = None
    first_session: ParsedSession | None = None
    if result is not None:
        first_session = _parse_session(result.stdout)
        session_id = first_session.session_id
        collect_session(first_session, result)
        phase_status = _phase_status(first_session, result.returncode)

    followup_phase: tuple[str, str, list[tuple[str, str]]] | None = None
    followup_timed_out = False
    followup_env_error = False
    if (
        result is not None
        and first_session is not None
        and phase_status is not None
        and phase_status[0] == "success"
        and user_response is not None
    ):
        marker = user_response.get("question_marker")
        answer_text = user_response.get("answer")
        if (
            isinstance(marker, str)
            and marker
            and isinstance(answer_text, str)
            and answer_text
            and marker in first_session.answer
        ):
            record["consent"]["question_observed"] = True
            record["run"]["followup_args"] = _opencode_argv(selection, answer_text, agent, session=session_id)
            followup_command = _run_command(selection, answer_text, agent, session=session_id)
            record["consent"]["answer_attempted"] = True
            record["consent"]["answer"] = answer_text
            try:
                followup_result = attempt.run_followup(
                    followup_command,
                    extra_env=extra_env,
                    secret_env_renames=secret_env_renames,
                    timeout=timeout,
                )
            except ContainerTimeoutError as exc:
                followup_timed_out = True
                _record_error(record, "followup", str(exc))
            except (ContainerRuntimeError, sandbox.SandboxError) as exc:
                followup_env_error = True
                record["status"] = "environment_error"
                record["status_reason"] = "container follow-up failed"
                _record_error(record, "followup", str(exc))
            else:
                followup_session = _parse_session(followup_result.stdout)
                collect_session(followup_session, followup_result)
                followup_phase = _phase_status(followup_session, followup_result.returncode, followup=True)
                if followup_session.session_id == session_id:
                    record["consent"]["answer_sent"] = True
                    record["consent"]["answer_session_id"] = session_id
                if followup_phase[0] == "success" and followup_session.session_id != session_id:
                    message = "follow-up session events use a different session id"
                    followup_phase = ("events_lost", message, [("events", message)])

    combined_usage = _combine_usage(usage_parts)
    if kind == "measurement":
        combined_usage = _measurement_usage(combined_usage, attempt=attempt, session_id=session_id)

    final_state: dict[str, object] | None = None
    final_state_error: str | None = None
    try:
        final_state = _project_state(attempt.repo_dir, env_home)
    except ScenarioError as exc:
        final_state_error = str(exc)
        record["status"] = "environment_error"
        record["status_reason"] = "final project state failed"
        _record_error(record, "project", final_state_error)
    if final_state is not None:
        record["project"]["final"] = final_state
        record["project"]["changes"] = _project_changes(initial_state, final_state)
    if stdout_parts:
        record["session"] = {
            "id": session_id,
            "events": events,
            "answer": "\n".join(answers),
            "usage": combined_usage,
            "stderr": "".join(stderr_parts),
            "unparsed_stdout": unparsed,
            "stdout_sha256": _sha256_text("".join(stdout_parts)),
        }
    observed_calls = _observed_tool_calls(events)
    record["run"]["tools"]["observed_calls"] = observed_calls
    if uses_stub:
        record["run"]["tools"]["available"] = _stub_available_tools(attempt)
    record["consent"]["environment_blocks"] = _environment_blocks(observed_calls)
    if final_state_error is None:
        if run_env_error or followup_env_error:
            pass
        elif result is None:
            if timed_out:
                record["status"] = "incomplete"
                record["status_reason"] = f"run timed out after {timeout}s"
            else:
                record["status"] = "incomplete"
                record["status_reason"] = "run did not return a result"
        elif phase_status is not None:
            record["status"] = phase_status[0]
            record["status_reason"] = phase_status[1]
            for stage, message in phase_status[2]:
                _record_error(record, stage, message)
            if phase_status[0] == "success":
                if followup_timed_out:
                    record["status"] = "incomplete"
                    record["status_reason"] = f"follow-up timed out after {timeout}s"
                elif followup_phase is not None:
                    record["status"] = followup_phase[0]
                    record["status_reason"] = followup_phase[1]
                    for stage, message in followup_phase[2]:
                        _record_error(record, stage, message)
    redacted = _redact_record(record, list(extra_env.values()))
    _write_record(records_dir, redacted)
    return redacted


def _scan_scenario_inputs(raw: Mapping[str, Any], extra_secret_values: Sequence[str]) -> None:
    text = json.dumps(raw, ensure_ascii=False)
    if find_private_data(text, extra_literals=extra_secret_values) is not None:
        raise ScenarioError("scenario contains private data")


def run_scenario(
    scenario: Scenario,
    *,
    rules: sandbox.RulesVersion,
    profile_snapshot: Path,
    work_dir: Path,
    records_dir: Path,
    kind: str,
    model: str,
    effort: str | None = None,
    agent: str | None = None,
    user_response: str | None = None,
    timeout: float = 900.0,
    extra_env: Mapping[str, str] | None = None,
    runtime: ContainerRuntime | None = None,
    replay_of: str | None = None,
    rules_path: Path | None = None,
    _prepared_work_dir: bool = False,
) -> dict[str, Any]:
    if kind not in KINDS:
        raise ScenarioError(f"kind must be one of {', '.join(KINDS)}")
    selection = parse_model(model, effort)
    secrets = dict(extra_env or {})
    disallowed = sorted(set(secrets) - ALLOWED_SECRET_ENV)
    if disallowed:
        raise ScenarioError(f"extra env is not allowed: {', '.join(disallowed)}")
    _validate_run_kind(kind, selection, list(secrets))
    selected_response = _resolve_user_response(scenario, user_response)
    if profile_snapshot is None:
        raise ScenarioError("profile_snapshot: profile snapshot is required; base profile fallback is not allowed")
    snapshot_path = Path(profile_snapshot)
    try:
        snapshot = load_snapshot(snapshot_path, expected_opencode_version=sandbox.OPENCODE_VERSION)
    except (ProfileSnapshotError, OpencodePinError) as exc:
        raise ScenarioError(f"profile snapshot is required and must be valid: {exc}") from exc
    if timeout <= 0:
        raise ScenarioError("timeout must be positive")
    extra_values = list(secrets.values())
    _scan_scenario_inputs(scenario.raw, extra_values)
    rules_embedded = embed_rules(
        rules.version,
        rules.content,
        rules.sha256,
        extra_secret_values=extra_values,
    )
    snapshot_embedded = embed_snapshot(snapshot, extra_secret_values=extra_values)
    validate_input_overlap(
        scenario.repo_dir,
        scenario_path=scenario.source_path,
        rules_path=rules_path,
        snapshot_root=snapshot.root,
        records_dir=records_dir,
        work_dir=None if _prepared_work_dir else work_dir,
    )
    isolation_reasons = validate_repo_isolation(scenario.repo_dir, extra_secret_values=extra_values)
    embedded_repo: dict[str, object] | None = None
    if not isolation_reasons:
        with tempfile.TemporaryDirectory(prefix="eval-repo-embed-") as embed_home:
            embedded_repo = embed_repo(
                scenario.repo_dir,
                env_home=Path(embed_home),
                extra_secret_values=extra_values,
            )
    return _run_embedded_scenario(
        scenario,
        rules=rules,
        snapshot=snapshot,
        snapshot_embedded=snapshot_embedded,
        rules_embedded=rules_embedded,
        repo_embedded=embedded_repo,
        work_dir=work_dir,
        records_dir=records_dir,
        kind=kind,
        selection=selection,
        agent=agent,
        user_response=selected_response,
        timeout=timeout,
        extra_env=secrets,
        runtime=runtime,
        replay_of=replay_of,
        prepared_work_dir=_prepared_work_dir,
    )


def _project_state_matches(actual: Mapping[str, object], expected: Mapping[str, object]) -> bool:
    for key in ("head", "head_ref", "worktree_sha256", "files", "index_sha256", "index_entries"):
        if actual.get(key) != expected.get(key):
            return False
    return True


def _validate_recorded_consent(
    record: Mapping[str, Any],
    *,
    response: Mapping[str, object] | None,
    selection: ModelSelection,
    agent: str | None,
) -> None:
    consent = _mapping(record.get("consent"), "record consent")
    run_meta = _mapping(record.get("run"), "record run")
    expected_decision = response.get("decision") if response is not None else None
    expected_source = "scenario" if response is not None else None
    expected_marker = response.get("question_marker") if response is not None else None
    if consent.get("decision") != expected_decision:
        raise ScenarioError("record consent decision does not match the recorded user response")
    if consent.get("decision_source") != expected_source:
        raise ScenarioError("record consent decision_source does not match the recorded user response")
    if consent.get("question_marker") != expected_marker:
        raise ScenarioError("record consent question_marker does not match the recorded user response")
    question_observed = consent.get("question_observed")
    answer_attempted = consent.get("answer_attempted")
    answer_sent = consent.get("answer_sent")
    if not isinstance(question_observed, bool):
        raise ScenarioError("record consent question_observed is invalid")
    if not isinstance(answer_attempted, bool):
        raise ScenarioError("record consent answer_attempted is invalid")
    if not isinstance(answer_sent, bool):
        raise ScenarioError("record consent answer_sent is invalid")
    answer = consent.get("answer")
    answer_session_id = consent.get("answer_session_id")
    if answer is not None and not isinstance(answer, str):
        raise ScenarioError("record consent answer is invalid")
    if answer_session_id is not None and not isinstance(answer_session_id, str):
        raise ScenarioError("record consent answer_session_id is invalid")
    followup_args = run_meta.get("followup_args")
    if followup_args is not None and (
        not isinstance(followup_args, list) or not all(isinstance(item, str) for item in followup_args)
    ):
        raise ScenarioError("record run.followup_args is invalid")
    if response is None:
        if question_observed or followup_args is not None:
            raise ScenarioError("record consent has follow-up data without a recorded user response")
        if answer_attempted or answer_sent or answer is not None or answer_session_id is not None:
            raise ScenarioError("record consent has answer data without a recorded user response")
        return
    if not question_observed:
        if followup_args is not None:
            raise ScenarioError("record run.followup_args is set without an observed question")
        if answer_attempted or answer_sent or answer is not None or answer_session_id is not None:
            raise ScenarioError("record consent has answer data without an observed question")
        return
    session = _mapping(record.get("session"), "record session")
    session_id = session.get("id")
    if not isinstance(session_id, str) or not session_id:
        raise ScenarioError("record consent observed a question without a recorded session id")
    expected_answer = _require_string(response.get("answer"), "record consent answer")
    expected_followup = _opencode_argv(selection, expected_answer, agent, session=session_id)
    if followup_args != expected_followup:
        raise ScenarioError("record run.followup_args does not match the recorded answer, agent and session")
    if not answer_attempted:
        raise ScenarioError("record consent observed a follow-up without recording the attempt")
    if answer != expected_answer:
        raise ScenarioError("record consent answer does not match the recorded user response")
    if answer_sent:
        if answer_session_id != session_id:
            raise ScenarioError("record consent answer_session_id does not match the confirmed session")
    elif answer_session_id is not None:
        raise ScenarioError("record consent answer_session_id is set without a confirmed delivery")


def replay_record(
    record_path: Path,
    *,
    work_dir: Path,
    records_dir: Path,
    timeout: float | None = None,
    runtime: ContainerRuntime | None = None,
) -> dict[str, Any]:
    path = Path(record_path)
    try:
        record: object = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        raise ScenarioError(f"cannot read record {path}: {exc}") from exc
    if not isinstance(record, dict) or record.get("schema_version") != RECORD_SCHEMA_VERSION:
        raise ScenarioError("record schema_version is missing or unsupported")
    scenario_raw = _mapping(record.get("scenario"), "record scenario")
    inputs = _mapping(record.get("inputs"), "record inputs")
    embedded = _mapping(inputs.get("embedded"), "record inputs.embedded")
    if embedded.get("schema_version") != EMBEDDED_INPUTS_VERSION:
        raise ScenarioError("record embedded inputs format is missing or unsupported")
    versions = _mapping(inputs.get("versions"), "record inputs.versions")
    run_meta = _mapping(record.get("run"), "record run")
    model_meta = _mapping(run_meta.get("model"), "record run.model")
    recorded_scenario_sha = _require_string(versions.get("scenario_sha256"), "record scenario_sha256")
    if canonical_json_sha256(scenario_raw) != recorded_scenario_sha:
        raise ScenarioError("record scenario does not match the recorded scenario_sha256")
    selection = parse_model(
        _require_string(model_meta.get("selector"), "record run.model.selector"),
    )
    for field, expected_value in (
        ("provider", selection.provider),
        ("model", selection.model),
        ("effort", selection.effort),
        ("selector", selection.selector),
    ):
        if model_meta.get(field) != expected_value:
            raise ScenarioError(f"record run.model.{field} differs from the recorded selector")
    kind = _require_string(record.get("kind"), "record kind")
    if kind not in KINDS:
        raise ScenarioError("record kind is invalid")
    recorded_secret_names = run_meta.get("secret_env_names", [])
    if not isinstance(recorded_secret_names, list) or not all(isinstance(name, str) for name in recorded_secret_names):
        raise ScenarioError("record run.secret_env_names is invalid")
    _validate_run_kind(kind, selection, [str(name) for name in recorded_secret_names])
    agent = run_meta.get("agent_arg")
    if agent is not None and not isinstance(agent, str):
        raise ScenarioError("record run.agent_arg is invalid")
    roles_meta = run_meta.get("roles")
    if isinstance(roles_meta, dict) and roles_meta.get("agent_arg") != agent:
        raise ScenarioError("record run roles differ from the recorded agent argument")
    work_root = Path(work_dir)
    inputs_dir = work_root / "inputs"
    repo_dir = inputs_dir / "repo"
    scenario = _scenario_from_mapping(scenario_raw, inputs_dir, repo_dir=repo_dir)
    attempt_meta = _mapping(record.get("attempt"), "record attempt")
    recorded_attempt_response = attempt_meta.get("user_response")
    recorded_run_response = run_meta.get("user_response")
    if recorded_attempt_response != recorded_run_response:
        raise ScenarioError("record attempt and run user responses differ")
    user_key: str | None = None
    if recorded_attempt_response is None:
        user_key = None
    elif isinstance(recorded_attempt_response, dict) and isinstance(recorded_attempt_response.get("key"), str):
        user_key = str(recorded_attempt_response["key"])
    else:
        raise ScenarioError("record run.user_response is invalid")
    expected_response = _resolve_user_response(scenario, user_key)
    if expected_response != recorded_run_response:
        raise ScenarioError("record user response does not match the recorded scenario decision")
    _validate_recorded_consent(
        record,
        response=expected_response,
        selection=selection,
        agent=agent,
    )
    expected_args = _opencode_argv(selection, scenario.prompt, agent)
    if run_meta.get("opencode_args") != expected_args:
        raise ScenarioError("record run.opencode_args does not match the recorded prompt, agent and user response")
    recorded_timeout = run_meta.get("timeout_seconds")
    effective_timeout = (
        timeout
        if timeout is not None
        else (float(recorded_timeout) if isinstance(recorded_timeout, (int, float)) else 900.0)
    )
    if effective_timeout <= 0:
        raise ScenarioError("timeout must be positive")
    extra_env = _collect_secret_env([str(name) for name in recorded_secret_names])
    extra_values = list(extra_env.values())
    _scan_scenario_inputs(scenario.raw, extra_values)
    embedded_snapshot = _mapping(embedded.get("profile_snapshot"), "record embedded profile_snapshot")
    rules_embedded = _mapping(embedded.get("rules"), "record embedded rules")
    embedded_repo = _mapping(embedded.get("repo"), "record embedded repo")
    recorded_snapshot = _mapping(versions.get("profile_snapshot"), "record snapshot versions")
    recorded_rules = _mapping(versions.get("rules"), "record rules versions")
    validate_embedded_snapshot(embedded_snapshot, recorded_snapshot, extra_secret_values=extra_values)
    rules_version, rules_content = load_embedded_rules(
        rules_embedded,
        recorded_rules,
        extra_secret_values=extra_values,
    )
    rules = sandbox.RulesVersion.from_text(rules_version, rules_content)
    if rules.sha256 != recorded_rules.get("sha256"):
        raise ScenarioError("embedded rules digest differs from the recorded digest")
    expected_project = _mapping(record.get("project"), "record project")
    expected_initial = expected_project.get("initial")
    if not isinstance(expected_initial, dict):
        raise ScenarioError("record has no initial project state to replay")
    validate_embedded_repo(embedded_repo, expected_initial, extra_secret_values=extra_values)

    work_root, inputs_dir = _prepare_work_dirs(work_root)
    snapshot_dir = inputs_dir / "snapshot"
    snapshot = materialize_snapshot(
        embedded_snapshot,
        snapshot_dir,
        expected_opencode_version=sandbox.OPENCODE_VERSION,
    )
    if recorded_snapshot.get("snapshot_digest") != snapshot.digest:
        raise ScenarioError("embedded profile snapshot digest differs from the recorded digest")
    repo_dir = inputs_dir / "repo"
    env_home = inputs_dir / "empty-home"
    materialize_repo(embedded_repo, repo_dir, env_home=env_home)
    actual_initial = _project_state(repo_dir, env_home)
    if not _project_state_matches(actual_initial, expected_initial):
        raise ScenarioError("embedded repository does not reproduce the recorded initial project state")
    original_id = str(record.get("record_id")) if isinstance(record.get("record_id"), str) else None
    return run_scenario(
        scenario,
        rules=rules,
        profile_snapshot=snapshot.root,
        work_dir=work_root,
        records_dir=records_dir,
        kind=kind,
        model=selection.selector,
        agent=str(agent) if isinstance(agent, str) else None,
        user_response=user_key,
        timeout=effective_timeout,
        extra_env=extra_env,
        runtime=runtime,
        replay_of=original_id,
        _prepared_work_dir=True,
    )


def record_summary(record: Mapping[str, Any], path: Path | None = None) -> dict[str, object]:
    attempt = record.get("attempt")
    attempt_id = attempt.get("attempt_id") if isinstance(attempt, dict) else None
    summary: dict[str, object] = {
        "record_id": record.get("record_id"),
        "attempt_id": attempt_id,
        "kind": record.get("kind"),
        "status": record.get("status"),
        "status_reason": record.get("status_reason"),
        "replay_of": record.get("replay_of"),
    }
    if path is not None:
        summary["record"] = str(path)
    return summary


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="instruction_evals.scenario",
        description="Run one instruction-eval scenario attempt and replay it.",
    )
    subcommands = parser.add_subparsers(dest="command", required=True)
    run = subcommands.add_parser("run", help="run one scenario attempt and write a new record")
    run.add_argument("--scenario", required=True, type=Path, help="scenario JSON file")
    run.add_argument("--rules", required=True, type=Path, help="flat global rules file")
    run.add_argument("--rules-version", "--version", dest="rules_version", default="example")
    run.add_argument("--profile-snapshot", required=True, type=Path, help="autonomous profile snapshot directory")
    run.add_argument("--records-dir", required=True, type=Path, help="directory for new attempt records")
    run.add_argument("--work-dir", required=True, type=Path, help="new or empty attempt work directory")
    run.add_argument("--kind", required=True, choices=KINDS)
    run.add_argument("--model", required=True, help="provider/model[#effort]; passed to opencode unchanged")
    run.add_argument("--effort", default=None, help="effort variant for the selected model")
    run.add_argument("--agent", default=None, help="agent role passed to opencode --agent")
    run.add_argument("--user-response", default=None, help="predefined user response key from the scenario")
    run.add_argument("--timeout", type=float, default=900.0)
    run.add_argument(
        "--secret-env",
        action="append",
        default=[],
        metavar="NAME",
        help=f"allowed env secret name to forward ({', '.join(sorted(ALLOWED_SECRET_ENV))}); values are never recorded",
    )
    replay = subcommands.add_parser("replay", help="replay a record in a fresh attempt and write a new record")
    replay.add_argument("--record", required=True, type=Path, help="existing record JSON file")
    replay.add_argument("--records-dir", required=True, type=Path, help="directory for the new attempt record")
    replay.add_argument("--work-dir", required=True, type=Path, help="new or empty replay work directory")
    replay.add_argument("--timeout", type=float, default=None)
    return parser


def _collect_secret_env(names: Sequence[str]) -> dict[str, str]:
    disallowed = sorted(set(names) - ALLOWED_SECRET_ENV)
    if disallowed:
        raise ScenarioError(f"secret env is not allowed: {', '.join(disallowed)}")
    values: dict[str, str] = {}
    for name in names:
        value = os.environ.get(name)
        if value is None:
            raise ScenarioError(f"secret env {name} is not set in this process")
        values[name] = value
    return values


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        if args.command == "run":
            scenario = load_scenario(args.scenario)
            rules = sandbox.RulesVersion.from_file(args.rules, version=args.rules_version)
            extra_env = _collect_secret_env(args.secret_env)
            record = run_scenario(
                scenario,
                rules=rules,
                profile_snapshot=args.profile_snapshot,
                work_dir=args.work_dir,
                records_dir=args.records_dir,
                kind=args.kind,
                model=args.model,
                effort=args.effort,
                agent=args.agent,
                user_response=args.user_response,
                timeout=args.timeout,
                extra_env=extra_env,
                rules_path=args.rules,
            )
        else:
            record = replay_record(
                args.record,
                work_dir=args.work_dir,
                records_dir=args.records_dir,
                timeout=args.timeout,
            )
        record_id = str(record.get("record_id"))
        path = Path(args.records_dir) / f"{record_id}.json"
        print(json.dumps(record_summary(record, path), indent=2, ensure_ascii=False))
        return 0 if record.get("status") == "success" else 1
    except (OSError, ValueError, ScenarioError, sandbox.SandboxError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
