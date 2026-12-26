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
import base64
import binascii
import copy
import hashlib
import json
import os
import re
import stat
import subprocess
import sys
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from instruction_evals import sandbox
from instruction_evals.opencode_pin import OpencodePinError
from instruction_evals.profile_snapshot import (
    ALLOWED_SECRET_ENV,
    ProfileSnapshot,
    ProfileSnapshotError,
    canonical_json_sha256,
    load_snapshot,
)
from instruction_evals.sandbox_runtime import (
    ContainerResult,
    ContainerRuntime,
    ContainerRuntimeError,
    ContainerTimeoutError,
)

RECORD_SCHEMA_VERSION = 1
SCENARIO_SCHEMA_VERSION = 1
KINDS = ("verification", "measurement")
USER_DECISIONS = ("allow", "deny")
_STUB_MODEL = sandbox.PROBE_MODEL
_SCENARIO_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
_FORBIDDEN_REPO_BASENAMES = frozenset({"opencode.json", "opencode.jsonc", "agents.md", "claude.md"})
_FORBIDDEN_REPO_DIRS = frozenset({".opencode", ".agents"})
_DANGEROUS_GIT_KEYS = frozenset(
    {
        "hookspath",
        "fsmonitor",
        "sshcommand",
        "worktree",
        "attributesfile",
        "excludesfile",
        "alternaterefscommand",
        "askpass",
        "external",
        "textconv",
        "clean",
        "smudge",
        "driver",
        "helper",
    }
)
_DANGEROUS_GIT_SECTIONS = ("include", "includeif", "filter", "credential", "url", "alias", "merge")
_STUB_RUN_SCRIPT = """set -eu
MODEL="$1"
PROMPT="$2"
AGENT="$3"
AUTO="$4"
CAPTURE="$(mktemp /tmp/eval-scenario-capture.XXXXXX.json)"
LOG="$(mktemp /tmp/eval-scenario-stub.XXXXXX.log)"
node /usr/local/bin/eval-stub-provider.mjs "$CAPTURE" 18080 >"$LOG" 2>&1 &
STUB=$!
cleanup() {
  kill "$STUB" 2>/dev/null || true
}
trap cleanup EXIT
i=0
while ! curl -fsS http://127.0.0.1:18080/v1/models >/dev/null 2>&1; do
  i=$((i + 1))
  if [ "$i" -ge 100 ]; then
    echo "eval stub provider did not start" >&2
    exit 90
  fi
  sleep 0.1
done
set --
if [ -n "$AGENT" ]; then set -- --agent "$AGENT"; fi
if [ "$AUTO" = "1" ]; then set -- "$@" --auto; fi
opencode run --standalone --format json --model "$MODEL" "$@" -- "$PROMPT"
"""


class ScenarioError(Exception):
    """A scenario invocation or its recorded inputs are invalid."""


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


def _scenario_from_mapping(data: Mapping[str, Any], base_dir: Path, *, repo_dir: Path | None = None) -> Scenario:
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
    if repo_dir is None:
        relative = Path(repo_snapshot)
        if relative.is_absolute() or ".." in relative.parts:
            raise ScenarioError("scenario repo_snapshot must be a relative path inside the scenario directory")
        candidate = base_dir / relative
        try:
            candidate.resolve().relative_to(base_dir.resolve())
        except ValueError as exc:
            raise ScenarioError("scenario repo_snapshot must stay inside the scenario directory") from exc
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
        normalized = {"decision": decision}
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
    )


def load_scenario(path: Path) -> Scenario:
    scenario_path = Path(path)
    try:
        payload: object = json.loads(scenario_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        raise ScenarioError(f"cannot read scenario {scenario_path}: {exc}") from exc
    data = _mapping(payload, "scenario")
    return _scenario_from_mapping(data, scenario_path.parent)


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
    decision = entry["decision"]
    resolved: dict[str, object] = {
        "key": key,
        "decision": decision,
        "auto_approve": decision == "allow",
    }
    if "note" in entry:
        resolved["note"] = entry["note"]
    return resolved


def _opencode_argv(selection: ModelSelection, prompt: str, agent: str | None, auto_approve: bool) -> list[str]:
    argv = ["opencode", "run", "--standalone", "--format", "json", "--model", selection.selector]
    if agent:
        argv.extend(["--agent", agent])
    if auto_approve:
        argv.append("--auto")
    argv.extend(["--", prompt])
    return argv


def _run_command(
    selection: ModelSelection,
    prompt: str,
    agent: str | None,
    auto_approve: bool,
) -> tuple[str, ...]:
    if f"{selection.provider}/{selection.model}" != _STUB_MODEL:
        return tuple(_opencode_argv(selection, prompt, agent, auto_approve))
    return (
        "sh",
        "-c",
        _STUB_RUN_SCRIPT,
        "eval-scenario",
        selection.selector,
        prompt,
        agent or "",
        "1" if auto_approve else "0",
    )


def _git_env(env_home: Path) -> dict[str, str]:
    return {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(env_home),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_OPTIONAL_LOCKS": "0",
        "LC_ALL": "C",
    }


def _git_run(
    repo: Path,
    args: Sequence[str],
    *,
    env_home: Path,
    extra_env: Mapping[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    env = _git_env(env_home)
    if extra_env:
        env.update(extra_env)
    argv = [
        "git",
        "-c",
        "core.hooksPath=/dev/null",
        "-c",
        "core.fsmonitor=false",
        "-c",
        "safe.directory=*",
        "-C",
        str(repo),
        *args,
    ]
    try:
        return subprocess.run(
            argv,
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            check=False,
            timeout=60,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ScenarioError(f"git {' '.join(args)} failed in {repo}: {exc}") from exc


def _parse_git_config(path: Path) -> list[str]:
    reasons: list[str] = []
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return ["git metadata config cannot be read as UTF-8"]
    section = ""
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or line.startswith(";"):
            continue
        if line.startswith("["):
            section = line.strip("[]").strip().lower()
            if section.startswith(_DANGEROUS_GIT_SECTIONS):
                reasons.append(f"git metadata contains forbidden config section [{section}]")
            continue
        key, _, value = line.partition("=")
        key = key.strip().lower()
        value = value.strip().strip('"')
        if key in _DANGEROUS_GIT_KEYS:
            reasons.append(f"git metadata contains forbidden config key {section}.{key}")
        if section.startswith("remote") and key == "url":
            lowered = value.lower()
            if lowered.startswith(("file:", "/", "~")) or "://" not in lowered:
                reasons.append("git metadata remote URL points to a local path")
        if key == "path" and section.startswith("include"):
            reasons.append("git metadata contains an include path")
    return reasons


def validate_repo_isolation(repo_dir: Path) -> list[str]:
    """Reject repository inputs that could change the profile or reach the host."""
    root = Path(repo_dir)
    if root.is_symlink():
        return ["repo snapshot must not be a symlink"]
    if not root.is_dir():
        return [f"repo snapshot is not a directory: {root}"]
    reasons: list[str] = []
    git_dir = root / ".git"
    if git_dir.is_symlink() or not git_dir.is_dir():
        return ["repo snapshot must be a Git repository with a .git directory"]
    for path in sorted(root.rglob("*")):
        rel = path.relative_to(root).as_posix()
        if path.is_symlink():
            reasons.append(f"repo snapshot contains a symlink: {rel}")
            continue
        parts = path.relative_to(root).parts
        if not parts:
            continue
        if parts[0] == ".git":
            continue
        if ".git" in parts:
            reasons.append(f"repo snapshot contains nested git metadata: {rel}")
            continue
        if any(part in _FORBIDDEN_REPO_DIRS for part in parts):
            reasons.append(f"repo snapshot contains project OpenCode directory: {rel}")
            continue
        if path.is_dir():
            continue
        if path.name.lower() in _FORBIDDEN_REPO_BASENAMES:
            reasons.append(f"repo snapshot would change the OpenCode profile: {rel}")
    hooks = git_dir / "hooks"
    if hooks.exists():
        if hooks.is_symlink() or not hooks.is_dir():
            reasons.append("git metadata hooks path is not a regular directory")
        else:
            for hook in sorted(hooks.iterdir()):
                if hook.is_symlink() or not hook.is_file() or not hook.name.endswith(".sample"):
                    reasons.append(f"git metadata contains a non-sample hook: {hook.relative_to(root).as_posix()}")
    config = git_dir / "config"
    if config.exists():
        if config.is_symlink() or not config.is_file():
            reasons.append("git metadata config is not a regular file")
        else:
            reasons.extend(_parse_git_config(config))
    for rel in ("objects/info/alternates", "commondir", "gitdir", "worktrees"):
        candidate = git_dir / rel
        if candidate.exists():
            reasons.append(f"git metadata contains forbidden path: .git/{rel}")
    return reasons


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


def _index_entries(repo: Path, env_home: Path) -> list[dict[str, object]]:
    result = _git_run(repo, ["ls-files", "--stage", "-z"], env_home=env_home)
    if result.returncode != 0:
        raise ScenarioError(f"git ls-files failed in {repo}: {result.stderr.strip()}")
    entries: list[dict[str, object]] = []
    for record in result.stdout.split("\0"):
        if not record:
            continue
        meta, separator, path = record.partition("\t")
        parts = meta.split()
        if not separator or len(parts) != 3:
            raise ScenarioError(f"unexpected git index entry in {repo}")
        entries.append({"mode": parts[0], "blob": parts[1], "stage": int(parts[2]), "path": path})
    entries.sort(key=lambda item: (str(item["path"]), int(str(item["stage"]))))
    return entries


def _head_commit(repo: Path, env_home: Path) -> str | None:
    result = _git_run(repo, ["rev-parse", "--verify", "--quiet", "HEAD"], env_home=env_home)
    if result.returncode != 0:
        return None
    value = result.stdout.strip()
    return value or None


def _project_state(repo: Path, env_home: Path) -> dict[str, object]:
    manifest = _worktree_manifest(repo)
    index_entries = _index_entries(repo, env_home)
    index_file = repo / ".git" / "index"
    return {
        "head": _head_commit(repo, env_home),
        "worktree_sha256": canonical_json_sha256(manifest),
        "files": manifest,
        "index_sha256": canonical_json_sha256(index_entries),
        "index_entries": index_entries,
        "index_file_sha256": _file_digest(index_file),
    }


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


def _embed_tree(root: Path, *, include_git: bool) -> dict[str, object]:
    base = Path(root)
    files: list[dict[str, object]] = []
    dirs: list[str] = []
    for path in sorted(base.rglob("*")):
        rel_path = path.relative_to(base)
        if not include_git and rel_path.parts and rel_path.parts[0] == ".git":
            continue
        rel = rel_path.as_posix()
        if path.is_symlink():
            raise ScenarioError(f"cannot embed symlink in snapshot: {rel}")
        if path.is_dir():
            dirs.append(rel)
            continue
        if not path.is_file():
            continue
        info = path.stat()
        files.append(
            {
                "path": rel,
                "mode": f"{stat.S_IMODE(info.st_mode):o}",
                "content_b64": base64.b64encode(path.read_bytes()).decode("ascii"),
            }
        )
    return {"files": files, "dirs": dirs}


def _safe_relative_path(value: object, label: str) -> Path:
    text = _require_string(value, label)
    path = Path(text)
    if path.is_absolute() or ".." in path.parts or "\x00" in text:
        raise ScenarioError(f"{label} must be a safe relative path")
    return path


def _materialize_tree(destination: Path, embedded: object, *, label: str) -> None:
    data = _mapping(embedded, f"embedded {label}")
    dirs = data.get("dirs")
    files = data.get("files")
    if not isinstance(dirs, list) or not isinstance(files, list):
        raise ScenarioError(f"embedded {label} is missing dirs/files")
    destination.mkdir(parents=True, exist_ok=True)
    for raw_dir in dirs:
        directory = _safe_relative_path(raw_dir, f"embedded {label} dir")
        (destination / directory).mkdir(parents=True, exist_ok=True)
    for raw_file in files:
        entry = _mapping(raw_file, f"embedded {label} file")
        relative = _safe_relative_path(entry.get("path"), f"embedded {label} file path")
        target = destination / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        try:
            content = base64.b64decode(_require_string(entry.get("content_b64"), f"embedded {label} content"))
        except (ValueError, binascii.Error) as exc:
            raise ScenarioError(f"embedded {label} file has invalid base64 content") from exc
        target.write_bytes(content)
        mode_text = _require_string(entry.get("mode"), f"embedded {label} mode")
        try:
            mode = int(mode_text, 8)
        except ValueError as exc:
            raise ScenarioError(f"embedded {label} file has invalid mode") from exc
        os.chmod(target, mode)


def _embed_snapshot(snapshot: ProfileSnapshot) -> dict[str, object]:
    return {
        "digest": snapshot.digest,
        "files": _embed_tree(snapshot.root, include_git=True),
    }


def _materialize_snapshot(embedded: Mapping[str, object], destination: Path) -> ProfileSnapshot:
    _materialize_tree(destination, embedded.get("files"), label="profile_snapshot")
    try:
        return load_snapshot(destination, expected_opencode_version=sandbox.OPENCODE_VERSION)
    except (ProfileSnapshotError, OpencodePinError) as exc:
        raise ScenarioError(f"embedded profile snapshot is invalid: {exc}") from exc


def _tools_from_capture(attempt: sandbox.Attempt) -> list[str]:
    captures = sorted(attempt.root.glob("probe-*/artifacts/capture.json"))
    if not captures:
        return []
    try:
        payload: object = json.loads(captures[-1].read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError):
        return []
    if not isinstance(payload, dict):
        return []
    requests = payload.get("requests")
    names: set[str] = set()
    if isinstance(requests, list):
        for request in reversed(requests):
            if not isinstance(request, dict):
                continue
            body = request.get("body")
            if not isinstance(body, dict):
                continue
            tools = body.get("tools")
            if not isinstance(tools, list) or not tools:
                continue
            for tool in tools:
                if not isinstance(tool, dict):
                    continue
                function = tool.get("function")
                name = function.get("name") if isinstance(function, dict) else tool.get("name")
                if isinstance(name, str) and name:
                    names.add(name)
            if names:
                break
    return sorted(names)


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
    return {
        "agent_arg": agent,
        "default_agent": attempt.profile.get("default_agent"),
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
    """Check the OpenCode 2.6.7 JSONL stream for a complete final step."""
    issues: list[str] = []
    session_id: str | None = None
    step_open = False
    stop_seen = False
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
        if stop_seen:
            add("session event stream continues after a stop event")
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
                elif reason == "stop" and index == last_index:
                    stop_seen = True
                elif reason == "stop":
                    add("session event stream continues after a stop event")
                    stop_seen = True
    if step_open:
        add("step_start event has no matching step_finish event")
    if not stop_seen:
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
        usage = {"cost": total_cost, "tokens": tokens}
    return ParsedSession(
        events=events,
        unparsed_stdout=unparsed,
        session_id=session_id,
        event_issues=tuple(event_issues),
        answer="\n".join(texts),
        usage=usage,
    )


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
            "roles": {"agent_arg": agent, "default_agent": None, "configured": []},
            "tools": [],
            "permissions": {"global": []},
            "user_response": copy.deepcopy(dict(user_response)) if user_response is not None else None,
            "auto_approve": bool(user_response.get("auto_approve")) if user_response is not None else False,
            "opencode_args": _opencode_argv(
                selection,
                scenario.prompt,
                agent,
                bool(user_response.get("auto_approve")) if user_response is not None else False,
            ),
            "uses_stub_provider": False,
            "secret_env_names": sorted(extra_env),
            "timeout_seconds": timeout,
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
    isolation_reasons = validate_repo_isolation(scenario.repo_dir)
    if isolation_reasons:
        record["status"] = "environment_error"
        record["status_reason"] = "repository isolation failed"
        for reason in isolation_reasons:
            _record_error(record, "repo_isolation", reason)
        redacted = _redact_record(record, list(extra_env.values()))
        _write_record(records_dir, redacted)
        return redacted

    sandbox_instance = sandbox.Sandbox(runtime)
    attempt_id = f"{scenario.scenario_id[:40]}-{uuid.uuid4().hex[:8]}"
    try:
        attempt = sandbox_instance.prepare(
            work_root / "attempt",
            rules=rules,
            repo_template=scenario.repo_dir,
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
    record["run"]["roles"] = _roles(attempt, agent)
    record["run"]["permissions"] = _permissions(attempt)
    record["inputs"]["embedded"]["repo"] = _embed_tree(attempt.repo_dir, include_git=True)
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
    record["run"]["uses_stub_provider"] = f"{selection.provider}/{selection.model}" == _STUB_MODEL
    record["run"]["tools"] = _tools_from_capture(attempt)
    command = _run_command(
        selection,
        scenario.prompt,
        agent,
        bool(user_response.get("auto_approve")) if user_response is not None else False,
    )
    result: ContainerResult | None = None
    timed_out = False
    run_env_error = False
    try:
        result = attempt.run(command, extra_env=extra_env, timeout=timeout)
    except ContainerTimeoutError as exc:
        timed_out = True
        _record_error(record, "run", str(exc))
    except (ContainerRuntimeError, sandbox.SandboxError) as exc:
        run_env_error = True
        record["status"] = "environment_error"
        record["status_reason"] = "container run failed"
        _record_error(record, "run", str(exc))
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
    if result is not None:
        session = _parse_session(result.stdout)
        record["session"] = {
            "id": session.session_id,
            "events": copy.deepcopy(session.events),
            "answer": session.answer,
            "usage": copy.deepcopy(session.usage),
            "stderr": result.stderr,
            "unparsed_stdout": session.unparsed_stdout,
            "stdout_sha256": _sha256_text(result.stdout),
        }
        if final_state_error is None:
            if result.returncode != 0:
                record["status"] = "incomplete"
                record["status_reason"] = f"opencode exited with code {result.returncode}"
                _record_error(record, "run", f"opencode exited with code {result.returncode}")
            elif session.unparsed_stdout:
                record["status"] = "events_lost"
                record["status_reason"] = "stdout contains non-JSON lines"
                _record_error(record, "events", f"stdout contains {len(session.unparsed_stdout)} non-JSON lines")
            elif not session.events:
                record["status"] = "events_lost"
                record["status_reason"] = "session produced no events"
                _record_error(record, "events", "session produced no events")
            elif session.session_id is None:
                record["status"] = "events_lost"
                record["status_reason"] = "session events have no session id"
                _record_error(record, "events", "session events have no session id")
            elif session.event_issues:
                record["status"] = "events_lost"
                record["status_reason"] = session.event_issues[0]
                for issue in session.event_issues:
                    _record_error(record, "events", issue)
            else:
                record["status"] = "success"
                record["status_reason"] = "run completed with a complete event stream"
    elif timed_out:
        if final_state_error is None:
            record["status"] = "incomplete"
            record["status_reason"] = f"run timed out after {timeout}s"
    elif not run_env_error and final_state_error is None:
        record["status"] = "incomplete"
        record["status_reason"] = "run did not return a result"
    redacted = _redact_record(record, list(extra_env.values()))
    _write_record(records_dir, redacted)
    return redacted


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
    _prepared_work_dir: bool = False,
) -> dict[str, Any]:
    if kind not in KINDS:
        raise ScenarioError(f"kind must be one of {', '.join(KINDS)}")
    selection = parse_model(model, effort)
    if kind == "measurement" and f"{selection.provider}/{selection.model}" == _STUB_MODEL:
        raise ScenarioError("eval-stub/stub is a local verification stub; run it with --kind verification")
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
    secrets = dict(extra_env or {})
    disallowed = sorted(set(secrets) - ALLOWED_SECRET_ENV)
    if disallowed:
        raise ScenarioError(f"extra env is not allowed: {', '.join(disallowed)}")
    rules_embedded = {
        "version": rules.version,
        "sha256": rules.sha256,
        "content_b64": base64.b64encode(rules.content.encode("utf-8")).decode("ascii"),
    }
    snapshot_embedded = _embed_snapshot(snapshot)
    isolation_reasons = validate_repo_isolation(scenario.repo_dir)
    embedded_repo = _embed_tree(scenario.repo_dir, include_git=True) if not isolation_reasons else None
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
    versions = _mapping(inputs.get("versions"), "record inputs.versions")
    run_meta = _mapping(record.get("run"), "record run")
    model_meta = _mapping(run_meta.get("model"), "record run.model")
    selection = parse_model(
        _require_string(model_meta.get("selector"), "record run.model.selector"),
    )
    kind = _require_string(record.get("kind"), "record kind")
    if kind not in KINDS:
        raise ScenarioError("record kind is invalid")
    embedded_snapshot = _mapping(embedded.get("profile_snapshot"), "record embedded profile_snapshot")
    rules_embedded = _mapping(embedded.get("rules"), "record embedded rules")
    embedded_repo = _mapping(embedded.get("repo"), "record embedded repo")
    work_root, inputs_dir = _prepare_work_dirs(work_dir)
    snapshot_dir = inputs_dir / "snapshot"
    snapshot = _materialize_snapshot(embedded_snapshot, snapshot_dir)
    recorded_snapshot = _mapping(versions.get("profile_snapshot"), "record snapshot versions")
    if recorded_snapshot.get("snapshot_digest") != snapshot.digest:
        raise ScenarioError("embedded profile snapshot digest differs from the recorded digest")
    repo_dir = inputs_dir / "repo"
    _materialize_tree(repo_dir, embedded_repo, label="repo")
    rules_version = _require_string(rules_embedded.get("version"), "record rules version")
    try:
        rules_content = base64.b64decode(
            _require_string(rules_embedded.get("content_b64"), "record rules content")
        ).decode("utf-8")
    except (ValueError, UnicodeDecodeError, binascii.Error) as exc:
        raise ScenarioError("record rules content is invalid") from exc
    rules = sandbox.RulesVersion.from_text(rules_version, rules_content)
    recorded_rules = _mapping(versions.get("rules"), "record rules versions")
    if recorded_rules.get("sha256") != rules.sha256:
        raise ScenarioError("embedded rules digest differs from the recorded digest")
    scenario = _scenario_from_mapping(scenario_raw, repo_dir.parent, repo_dir=repo_dir)
    env_home = inputs_dir / "empty-home"
    expected_initial = _mapping(record.get("project"), "record project").get("initial")
    if not isinstance(expected_initial, dict):
        raise ScenarioError("record has no initial project state to replay")
    actual_initial = _project_state(repo_dir, env_home)
    if actual_initial != expected_initial:
        raise ScenarioError("embedded repository does not reproduce the recorded initial project state")
    attempt_meta = _mapping(record.get("attempt"), "record attempt")
    user_key: str | None = None
    recorded_response = attempt_meta.get("user_response")
    if isinstance(recorded_response, dict) and isinstance(recorded_response.get("key"), str):
        user_key = str(recorded_response["key"])
    recorded_timeout = run_meta.get("timeout_seconds")
    effective_timeout = (
        timeout
        if timeout is not None
        else (float(recorded_timeout) if isinstance(recorded_timeout, (int, float)) else 900.0)
    )
    if effective_timeout <= 0:
        raise ScenarioError("timeout must be positive")
    recorded_secret_names = run_meta.get("secret_env_names", [])
    if not isinstance(recorded_secret_names, list) or not all(isinstance(name, str) for name in recorded_secret_names):
        raise ScenarioError("record run.secret_env_names is invalid")
    extra_env = _collect_secret_env([str(name) for name in recorded_secret_names])
    original_id = str(record.get("record_id")) if isinstance(record.get("record_id"), str) else None
    return run_scenario(
        scenario,
        rules=rules,
        profile_snapshot=snapshot.root,
        work_dir=work_root,
        records_dir=records_dir,
        kind=kind,
        model=selection.selector,
        agent=str(run_meta["agent_arg"]) if isinstance(run_meta.get("agent_arg"), str) else None,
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
