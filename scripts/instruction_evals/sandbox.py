"""Autonomous OpenCode sandbox for instruction evals.

One ``Sandbox.prepare`` call creates an attempt: a disposable copy of a Git
repository, a fresh container home with one global rules file and the
autonomous OpenCode profile, and nothing else from the host. ``Attempt`` proves
before the measured run that OpenCode loaded exactly the selected global rules
once, then runs one container command and reports the image, OpenCode and rules
versions.

Stdlib only, Python 3.9+ (the repo runs scripts under the system python3).
"""

from __future__ import annotations

import argparse
import copy
import hashlib
import json
import os
import re
import shutil
import sys
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from instruction_evals.sandbox_runtime import (
    ContainerResult,
    ContainerRuntime,
    ContainerRuntimeError,
    ContainerTimeoutError,
    DockerRuntime,
    RunSpec,
)

OPENCODE_VERSION = "2.2.4"
IMAGE_REF = f"instruction-evals-opencode:{OPENCODE_VERSION}"
CONTAINER_DIR = Path(__file__).resolve().parent / "container"

CONTAINER_HOME = "/home/node"
CONTAINER_REPO = "/home/node/repo"
CONTAINER_ARTIFACTS = "/var/eval"
GLOBAL_RULES_PATH = "/home/node/.config/opencode/AGENTS.md"

OPENCODE_VERSION_LABEL = "org.ai-settings.opencode-version"
CONTAINER_SHA_LABEL = "org.ai-settings.container-sha256"
CONTAINER_SHA_BUILD_ARG = "EVAL_CONTAINER_SHA"

BASE_ENV = {
    "HOME": CONTAINER_HOME,
    "OPENCODE_DISABLE_AUTOUPDATE": "1",
}

PROBE_COMMAND = "eval-load-probe"
PROBE_MODEL = "eval-stub/stub"
PROBE_PROVIDER = "eval-stub"
EXAMPLE_TASK_COMMAND = "eval-example-task"
EXAMPLE_PROMPT = "Reply with EVAL-STUB-OK. Do not call any tools."

ALLOWED_SECRET_ENV = frozenset({"OPENCODE_PROVIDER_KEY", "EVAL_PROVIDER_KEY"})
SAFE_PROFILE_CHANGE_KEYS = frozenset({"model", "default_agent", "agents", "providers"})
FIXED_PROFILE_KEYS = ("shell", "update", "share")
RESTRICTED_PROFILE_KEYS = frozenset({"permissions", "permission", "policies", "plugins", "plugin"})

_ATTEMPT_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
_OPENCODE_VERSION_RE = re.compile(r"opencode\s+v?(\d+\.\d+\.\d+)")
_INSTRUCTIONS_SOURCE_RE = re.compile(r"(?m)^Instructions from: (.+)$")
_MAX_SCAN_BYTES = 5 * 1024 * 1024


class SandboxError(Exception):
    """The sandbox could not prepare or verify an attempt."""


class InvalidMeasurement(SandboxError):
    """The attempt cannot be measured: its rules load is not proven or is duplicated."""

    def __init__(self, check: LoadCheck) -> None:
        self.check = check
        reasons = "; ".join(check.reasons) or "load verification failed"
        super().__init__(f"invalid measurement: {reasons}")


@dataclass(frozen=True)
class RulesVersion:
    version: str
    content: str

    def __post_init__(self) -> None:
        if not self.version.strip():
            raise ValueError("rules version name must not be empty")
        if not self.content.strip():
            raise ValueError("rules content must not be empty")

    @property
    def sha256(self) -> str:
        return hashlib.sha256(self.content.encode("utf-8")).hexdigest()

    @classmethod
    def from_text(cls, version: str, content: str) -> RulesVersion:
        return cls(version=version, content=content)

    @classmethod
    def from_file(cls, path: Path, version: str | None = None) -> RulesVersion:
        return cls(version=version or path.name, content=path.read_text(encoding="utf-8"))

    def to_dict(self) -> dict[str, str]:
        return {"version": self.version, "sha256": self.sha256}


@dataclass(frozen=True)
class ImageInfo:
    ref: str
    image_id: str
    opencode_version: str
    dockerfile_sha256: str
    container_sha256: str

    def to_dict(self) -> dict[str, str]:
        return {
            "ref": self.ref,
            "id": self.image_id,
            "opencode_version": self.opencode_version,
            "dockerfile_sha256": self.dockerfile_sha256,
            "container_sha256": self.container_sha256,
        }


@dataclass(frozen=True)
class LoadCheck:
    ok: bool
    reasons: tuple[str, ...]
    rules_occurrences: int
    sources: tuple[str, ...]
    probe_exit_code: int
    probe_session_id: str | None
    capture_sha256: str | None

    def to_dict(self) -> dict[str, object]:
        return {
            "ok": self.ok,
            "reasons": list(self.reasons),
            "rules_occurrences": self.rules_occurrences,
            "sources": list(self.sources),
            "probe_exit_code": self.probe_exit_code,
            "probe_session_id": self.probe_session_id,
            "capture_sha256": self.capture_sha256,
        }


@dataclass(frozen=True)
class AttemptReport:
    attempt_id: str
    image: ImageInfo
    rules_version: str
    rules_sha256: str
    profile_sha256: str
    load_check: LoadCheck

    @property
    def valid(self) -> bool:
        return self.load_check.ok

    def to_dict(self) -> dict[str, object]:
        return {
            "attempt_id": self.attempt_id,
            "valid": self.valid,
            "image": self.image.to_dict(),
            "rules": {"version": self.rules_version, "sha256": self.rules_sha256},
            "profile_sha256": self.profile_sha256,
            "load_check": self.load_check.to_dict(),
        }


def _file_sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def container_assets_sha256(container_dir: Path = CONTAINER_DIR) -> str:
    """Digest of every file baked into the sandbox image build context."""
    digest = hashlib.sha256()
    for path in sorted(container_dir.rglob("*")):
        if not path.is_file() or "__pycache__" in path.parts or path.name == ".DS_Store":
            continue
        rel = path.relative_to(container_dir).as_posix().encode("utf-8")
        digest.update(rel + b"\0" + path.read_bytes() + b"\0")
    return digest.hexdigest()


def canonical_profile_sha256(profile: Mapping[str, Any]) -> str:
    text = json.dumps(profile, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _validate_profile(profile: Mapping[str, Any], origin: object) -> None:
    if "plugins" in profile:
        raise SandboxError(f"{origin}: plugins are not allowed in the autonomous sandbox profile")


def _has_locked_restrictions(profile: Mapping[str, Any]) -> bool:
    if any(key in profile for key in FIXED_PROFILE_KEYS):
        return True
    permissions = profile.get("permissions")
    return isinstance(permissions, list) and any(
        isinstance(rule, Mapping) and rule.get("effect") in {"ask", "deny"} for rule in permissions
    )


def _reject_restricted_profile_keys(value: object, origin: str, path: str) -> None:
    if isinstance(value, Mapping):
        for key, child in value.items():
            key_text = str(key)
            child_path = f"{path}.{key_text}"
            if key_text in RESTRICTED_PROFILE_KEYS:
                raise SandboxError(f"{origin}: {child_path} is not allowed in profile changes")
            _reject_restricted_profile_keys(child, origin, child_path)
    elif isinstance(value, Sequence) and not isinstance(value, (str, bytes)):
        for index, item in enumerate(value):
            _reject_restricted_profile_keys(item, origin, f"{path}[{index}]")


def _validate_profile_changes(base: Mapping[str, Any], changes: Mapping[str, Any]) -> None:
    if _has_locked_restrictions(base):
        unsafe = sorted(set(changes) - SAFE_PROFILE_CHANGE_KEYS)
        if unsafe:
            raise SandboxError(f"profile_changes cannot set: {', '.join(unsafe)}")
    for key, value in changes.items():
        _reject_restricted_profile_keys(value, "profile_changes", str(key))


def _validate_base_restrictions(base: Mapping[str, Any], merged: Mapping[str, Any]) -> None:
    for key in FIXED_PROFILE_KEYS:
        if key in base and merged.get(key) != base.get(key):
            raise SandboxError(f"profile_changes cannot override fixed sandbox setting: {key}")
    base_permissions = base.get("permissions")
    if isinstance(base_permissions, list) and any(
        isinstance(rule, Mapping) and rule.get("effect") in {"ask", "deny"} for rule in base_permissions
    ):
        if merged.get("permissions") != base_permissions:
            raise SandboxError("profile_changes cannot override fixed sandbox permissions")


def load_base_profile(container_dir: Path = CONTAINER_DIR) -> dict[str, Any]:
    path = container_dir / "opencode.json"
    try:
        data: object = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise SandboxError(f"{path}: cannot read sandbox profile: {exc}") from exc
    if not isinstance(data, dict):
        raise SandboxError(f"{path}: sandbox profile must be a JSON object")
    profile: dict[str, Any] = {str(key): value for key, value in data.items()}
    _validate_profile(profile, path)
    return profile


def _deep_merge(left: Mapping[str, Any], right: Mapping[str, Any]) -> dict[str, Any]:
    merged: dict[str, Any] = {key: copy.deepcopy(value) for key, value in left.items()}
    for key, value in right.items():
        existing = merged.get(key)
        if isinstance(existing, dict) and isinstance(value, Mapping):
            merged[key] = _deep_merge(existing, value)
        else:
            merged[key] = copy.deepcopy(value)
    return merged


def merge_profile(base: Mapping[str, Any], changes: Mapping[str, Any] | None) -> dict[str, Any]:
    changes_map: Mapping[str, Any] = changes or {}
    _validate_profile_changes(base, changes_map)
    merged = _deep_merge(base, changes_map)
    _validate_profile(merged, "<merged profile>")
    _validate_base_restrictions(base, merged)
    return merged


def _parse_opencode_version(output: str) -> str:
    match = _OPENCODE_VERSION_RE.search(output)
    if match is None:
        raise SandboxError(f"cannot parse OpenCode version from: {output.strip()!r}")
    return match.group(1)


def _stub_provider() -> dict[str, object]:
    return {
        "name": "Eval Stub",
        "package": "@opencode/ai/providers/openai-compatible",
        "settings": {"baseURL": "http://127.0.0.1:18080/v1"},
        "models": {
            "stub": {
                "modelID": "stub",
                "capabilities": {"tools": False, "input": ["text"], "output": ["text"]},
                "limit": {"context": 32768, "output": 4096},
            }
        },
    }


def _stub_profile_changes() -> dict[str, object]:
    return {"model": PROBE_MODEL, "providers": {PROBE_PROVIDER: _stub_provider()}}


def _iter_message_texts(payload: object) -> list[str]:
    if not isinstance(payload, dict):
        return []
    requests = payload.get("requests")
    if not isinstance(requests, list):
        return []
    texts: list[str] = []
    for request in requests:
        if not isinstance(request, dict):
            continue
        body = request.get("body")
        if not isinstance(body, dict):
            continue
        messages = body.get("messages")
        if not isinstance(messages, list):
            continue
        for message in messages:
            if not isinstance(message, dict):
                continue
            content = message.get("content")
            if isinstance(content, str):
                texts.append(content)
            elif isinstance(content, list):
                parts: list[str] = []
                for part in content:
                    if isinstance(part, dict):
                        text = part.get("text")
                        if isinstance(text, str):
                            parts.append(text)
                texts.append("\n".join(parts))
    return texts


def _analyze_capture(payload: object, rules: RulesVersion) -> tuple[int, tuple[str, ...], list[str]]:
    reasons: list[str] = []
    texts = _iter_message_texts(payload)
    if not texts:
        return 0, (), ["load probe capture contains no model messages"]
    combined = "\n".join(texts)
    needle = rules.content.strip()
    occurrences = combined.count(needle)
    sources = tuple(match.strip() for match in _INSTRUCTIONS_SOURCE_RE.findall(combined))
    if occurrences == 0:
        reasons.append("selected rules were not loaded in the model request")
    elif occurrences > 1:
        reasons.append(f"selected rules appear {occurrences} times in the model request")
    if GLOBAL_RULES_PATH not in sources:
        reasons.append(f"global rules source {GLOBAL_RULES_PATH} was not loaded")
    elif sources.count(GLOBAL_RULES_PATH) > 1:
        reasons.append(f"global rules source was loaded {sources.count(GLOBAL_RULES_PATH)} times")
    return occurrences, sources, reasons


def find_rules_copies(repo_dir: Path, rules: RulesVersion) -> tuple[str, ...]:
    needle = rules.content.strip().encode("utf-8")
    if not needle:
        return ()
    matches: list[str] = []
    for path in sorted(repo_dir.rglob("*")):
        if path.is_symlink() or not path.is_file():
            continue
        rel = path.relative_to(repo_dir)
        if ".git" in rel.parts:
            continue
        try:
            if path.stat().st_size < len(needle) or path.stat().st_size > _MAX_SCAN_BYTES:
                continue
            if needle in path.read_bytes():
                matches.append(rel.as_posix())
        except OSError:
            continue
    return tuple(matches)


def _extract_session_id(stdout: str) -> str | None:
    for line in stdout.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            item: object = json.loads(line)
        except ValueError:
            continue
        if not isinstance(item, dict):
            continue
        sid = item.get("sessionID")
        if isinstance(sid, str):
            return sid
        part = item.get("part")
        if isinstance(part, dict):
            sid = part.get("sessionID")
            if isinstance(sid, str):
                return sid
    return None


def _extract_text_output(stdout: str) -> str:
    texts: list[str] = []
    for line in stdout.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            item: object = json.loads(line)
        except ValueError:
            continue
        if not isinstance(item, dict) or item.get("type") != "text":
            continue
        part = item.get("part")
        if isinstance(part, dict):
            text = part.get("text")
            if isinstance(text, str):
                texts.append(text)
    return "".join(texts)


def _example_task_result(prompt: str, result: ContainerResult | None) -> dict[str, object]:
    if result is None:
        return {"prompt": prompt, "returncode": None, "session_id": None, "output": None}
    return {
        "prompt": prompt,
        "returncode": result.returncode,
        "session_id": _extract_session_id(result.stdout),
        "output": _extract_text_output(result.stdout),
    }


class Attempt:
    def __init__(
        self,
        *,
        sandbox: Sandbox,
        attempt_id: str,
        root: Path,
        repo_dir: Path,
        home_dir: Path,
        artifacts_dir: Path,
        rules: RulesVersion,
        profile: Mapping[str, Any],
        image: ImageInfo,
    ) -> None:
        self.sandbox = sandbox
        self.attempt_id = attempt_id
        self.root = root
        self.repo_dir = repo_dir
        self.home_dir = home_dir
        self.artifacts_dir = artifacts_dir
        self.rules = rules
        self.profile = dict(profile)
        self.image = image
        self._load_check: LoadCheck | None = None
        self._ran = False

    def verify_load(self) -> LoadCheck:
        if self._load_check is None:
            self._load_check = self._run_load_check()
            return self._load_check
        cached = self._load_check
        if not cached.ok:
            return cached
        reasons = self._state_reasons()
        if not reasons:
            return cached
        return LoadCheck(
            ok=False,
            reasons=tuple(reasons),
            rules_occurrences=cached.rules_occurrences,
            sources=cached.sources,
            probe_exit_code=cached.probe_exit_code,
            probe_session_id=cached.probe_session_id,
            capture_sha256=cached.capture_sha256,
        )

    def report(self) -> AttemptReport:
        check = self.verify_load()
        return AttemptReport(
            attempt_id=self.attempt_id,
            image=self.image,
            rules_version=self.rules.version,
            rules_sha256=self.rules.sha256,
            profile_sha256=canonical_profile_sha256(self.profile),
            load_check=check,
        )

    def run(
        self,
        command: Sequence[str],
        *,
        extra_env: Mapping[str, str] | None = None,
        timeout: float | None = 900.0,
    ) -> ContainerResult:
        check = self.verify_load()
        if not check.ok:
            raise InvalidMeasurement(check)
        if self._ran:
            raise SandboxError("attempt has already run; prepare a fresh attempt for a new session")
        if not command:
            raise SandboxError("command must not be empty")
        secret_env = dict(extra_env or {})
        overlap = set(secret_env) & set(BASE_ENV)
        if overlap:
            raise SandboxError(f"extra env overrides sandbox env: {', '.join(sorted(overlap))}")
        disallowed = sorted(set(secret_env) - ALLOWED_SECRET_ENV)
        if disallowed:
            raise SandboxError(f"extra env is not allowed in the sandbox: {', '.join(disallowed)}")
        spec = RunSpec(
            image_ref=self.image.ref,
            mounts=((self.repo_dir, CONTAINER_REPO), (self.home_dir, CONTAINER_HOME)),
            workdir=CONTAINER_REPO,
            command=tuple(command),
            env=dict(BASE_ENV),
            secret_env=secret_env,
            timeout=timeout,
            name=f"eval-run-{self.attempt_id}",
        )
        self._ran = True
        return self.sandbox.runtime.run(spec)

    def _state_reasons(self) -> list[str]:
        reasons: list[str] = []
        config_dir = self.home_dir / ".config/opencode"
        expected_files = {"opencode.json", "AGENTS.md"}
        actual_files = {path.name for path in config_dir.iterdir()} if config_dir.is_dir() else set()
        if actual_files != expected_files:
            reasons.append(f"unexpected global config files: {sorted(actual_files)}")
        rules_bytes = self.rules.content.encode("utf-8")
        rules_file = config_dir / "AGENTS.md"
        if not rules_file.is_file():
            reasons.append("global AGENTS.md does not match the selected rules version")
        else:
            try:
                rules_match = rules_file.read_bytes() == rules_bytes
            except OSError as exc:
                reasons.append(f"global AGENTS.md cannot be read: {exc}")
            else:
                if not rules_match:
                    reasons.append("global AGENTS.md does not match the selected rules version")
        profile_file = config_dir / "opencode.json"
        if not profile_file.is_file():
            reasons.append("global opencode.json is missing")
        else:
            try:
                profile_data: object = json.loads(profile_file.read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                reasons.append(f"global opencode.json is not valid JSON: {exc}")
            else:
                if not isinstance(profile_data, dict) or profile_data != self.profile:
                    reasons.append("global opencode.json does not match the attempt profile")
        for rel in find_rules_copies(self.repo_dir, self.rules):
            reasons.append(f"duplicate rules copy in test repo: {rel}")
        return reasons

    def _run_load_check(self) -> LoadCheck:
        reasons: list[str] = self._state_reasons()

        probe_root = self.root / f"probe-{uuid.uuid4().hex[:8]}"
        probe_repo = probe_root / "repo"
        probe_home = probe_root / "home"
        probe_config = probe_home / ".config/opencode"
        probe_artifacts = probe_root / "artifacts"
        probe_config.mkdir(parents=True)
        probe_artifacts.mkdir(parents=True)
        shutil.copytree(self.repo_dir, probe_repo, symlinks=True)
        probe_profile = merge_profile(self.profile, _stub_profile_changes())
        (probe_config / "opencode.json").write_text(
            json.dumps(probe_profile, indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        (probe_config / "AGENTS.md").write_bytes(self.rules.content.encode("utf-8"))
        capture_path = probe_artifacts / "capture.json"
        spec = RunSpec(
            image_ref=self.image.ref,
            mounts=(
                (probe_repo, CONTAINER_REPO),
                (probe_home, CONTAINER_HOME),
                (probe_artifacts, CONTAINER_ARTIFACTS),
            ),
            workdir=CONTAINER_REPO,
            command=(PROBE_COMMAND, f"{CONTAINER_ARTIFACTS}/capture.json"),
            env=dict(BASE_ENV),
            secret_env={},
            timeout=120.0,
            name=f"eval-probe-{self.attempt_id}",
        )
        result: ContainerResult | None
        try:
            result = self.sandbox.runtime.run(spec)
        except ContainerTimeoutError as exc:
            result = None
            reasons.append(str(exc))
        if result is not None and result.returncode != 0:
            reasons.append(f"load probe failed with exit code {result.returncode}")

        capture_sha: str | None = None
        occurrences = 0
        sources: tuple[str, ...] = ()
        capture_bytes: bytes | None = None
        if capture_path.is_file():
            capture_bytes = capture_path.read_bytes()
            capture_sha = hashlib.sha256(capture_bytes).hexdigest()
        if capture_bytes is None:
            reasons.append("load probe produced no request capture")
        else:
            try:
                payload: object = json.loads(capture_bytes.decode("utf-8"))
            except (UnicodeDecodeError, ValueError) as exc:
                reasons.append(f"load probe capture is not valid JSON: {exc}")
            else:
                occurrences, sources, capture_reasons = _analyze_capture(payload, self.rules)
                reasons.extend(capture_reasons)

        probe_session_id = _extract_session_id(result.stdout) if result is not None else None
        probe_exit_code = result.returncode if result is not None else -1
        return LoadCheck(
            ok=not reasons,
            reasons=tuple(reasons),
            rules_occurrences=occurrences,
            sources=sources,
            probe_exit_code=probe_exit_code,
            probe_session_id=probe_session_id,
            capture_sha256=capture_sha,
        )


class Sandbox:
    def __init__(
        self,
        runtime: ContainerRuntime | None = None,
        *,
        container_dir: Path = CONTAINER_DIR,
        image_ref: str = IMAGE_REF,
    ) -> None:
        self.runtime: ContainerRuntime = runtime if runtime is not None else DockerRuntime()
        self.container_dir = Path(container_dir)
        self.image_ref = image_ref
        self._image: ImageInfo | None = None

    def build_image(self) -> ImageInfo:
        container_sha = container_assets_sha256(self.container_dir)
        self.runtime.build_image(
            self.container_dir,
            self.image_ref,
            {CONTAINER_SHA_BUILD_ARG: container_sha},
        )
        self._image = None
        return self.ensure_image()

    def ensure_image(self) -> ImageInfo:
        if self._image is not None:
            return self._image
        container_sha = container_assets_sha256(self.container_dir)
        dockerfile_sha = _file_sha256(self.container_dir / "Dockerfile")
        metadata = self.runtime.image_inspect(self.image_ref)
        if metadata is not None and metadata.labels.get(CONTAINER_SHA_LABEL) != container_sha:
            metadata = None
        if metadata is None:
            self.runtime.build_image(
                self.container_dir,
                self.image_ref,
                {CONTAINER_SHA_BUILD_ARG: container_sha},
            )
            metadata = self.runtime.image_inspect(self.image_ref)
            if metadata is None:
                raise SandboxError(f"image {self.image_ref} is missing after build")
        version_result = self.runtime.run(
            RunSpec(
                image_ref=self.image_ref,
                mounts=(),
                workdir=CONTAINER_REPO,
                command=("opencode", "--version"),
                env=dict(BASE_ENV),
                secret_env={},
                timeout=60.0,
                name=f"eval-version-{uuid.uuid4().hex[:12]}",
            )
        )
        if version_result.returncode != 0:
            raise SandboxError(f"opencode --version failed in {self.image_ref}: {version_result.stderr.strip()}")
        binary_version = _parse_opencode_version(version_result.stdout + version_result.stderr)
        label_version = metadata.labels.get(OPENCODE_VERSION_LABEL)
        if label_version != OPENCODE_VERSION or binary_version != label_version:
            raise SandboxError(
                f"image {self.image_ref}: expected OpenCode {OPENCODE_VERSION}, "
                f"label {label_version!r}, binary {binary_version!r}"
            )
        self._image = ImageInfo(
            ref=self.image_ref,
            image_id=metadata.image_id,
            opencode_version=binary_version,
            dockerfile_sha256=dockerfile_sha,
            container_sha256=container_sha,
        )
        return self._image

    def prepare(
        self,
        work_root: Path,
        *,
        rules: RulesVersion,
        repo_template: Path,
        attempt_id: str | None = None,
        profile_changes: Mapping[str, Any] | None = None,
    ) -> Attempt:
        root = Path(work_root)
        if root.exists():
            if not root.is_dir() or any(root.iterdir()):
                raise SandboxError(f"attempt work root must be new or empty: {root}")
        template = Path(repo_template)
        if not (template / ".git").is_dir():
            raise SandboxError(f"repo template must be a Git repository with a .git directory: {template}")
        lexical_root = Path(os.path.abspath(str(root)))
        lexical_template = Path(os.path.abspath(str(template)))
        resolved_root = root.resolve()
        resolved_template = template.resolve()
        for candidate_root, candidate_template in (
            (lexical_root, lexical_template),
            (resolved_root, resolved_template),
        ):
            if (
                candidate_template == candidate_root
                or candidate_root in candidate_template.parents
                or candidate_template in candidate_root.parents
            ):
                raise SandboxError("repo template and attempt work root must not contain each other")
        effective_id = attempt_id or uuid.uuid4().hex[:12]
        if not _ATTEMPT_ID_RE.match(effective_id):
            raise SandboxError(f"invalid attempt id: {effective_id!r}")
        profile = merge_profile(load_base_profile(self.container_dir), profile_changes)
        image = self.ensure_image()
        if not root.exists():
            root.mkdir(parents=True)
        repo_dir = root / "repo"
        home_dir = root / "home"
        artifacts_dir = root / "artifacts"
        try:
            shutil.copytree(template, repo_dir, symlinks=True)
        except OSError as exc:
            raise SandboxError(f"cannot copy repo template {template}: {exc}") from exc
        config_dir = home_dir / ".config/opencode"
        config_dir.mkdir(parents=True)
        (config_dir / "opencode.json").write_text(
            json.dumps(profile, indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        (config_dir / "AGENTS.md").write_bytes(rules.content.encode("utf-8"))
        artifacts_dir.mkdir()
        return Attempt(
            sandbox=self,
            attempt_id=effective_id,
            root=root,
            repo_dir=repo_dir,
            home_dir=home_dir,
            artifacts_dir=artifacts_dir,
            rules=rules,
            profile=profile,
            image=image,
        )


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="instruction_evals.sandbox",
        description="Autonomous OpenCode sandbox for instruction evals.",
    )
    subcommands = parser.add_subparsers(dest="command", required=True)
    subcommands.add_parser("build", help="build the pinned sandbox image")
    example = subcommands.add_parser(
        "example",
        help="prepare one disposable attempt, verify loaded rules, run one stub-model task and write report.json",
    )
    example.add_argument("--rules", required=True, type=Path, help="flat global rules file")
    example.add_argument("--repo", required=True, type=Path, help="Git repository template to copy")
    example.add_argument("--work-dir", required=True, type=Path, help="new or empty attempt directory")
    example.add_argument("--version", default="example", help="rules version name in the report")
    example.add_argument("--prompt", default=EXAMPLE_PROMPT, help="task prompt for the local stub model")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        if args.command == "build":
            info = Sandbox().build_image()
            print(json.dumps(info.to_dict(), indent=2, ensure_ascii=False))
            return 0
        rules = RulesVersion.from_file(args.rules, version=args.version)
        attempt = Sandbox().prepare(
            args.work_dir,
            rules=rules,
            repo_template=args.repo,
            profile_changes=_stub_profile_changes(),
        )
        attempt.verify_load()
        report = attempt.report()
        result: ContainerResult | None = None
        if report.valid:
            result = attempt.run((EXAMPLE_TASK_COMMAND, args.prompt))
        payload = report.to_dict()
        payload["example_task"] = _example_task_result(args.prompt, result)
        report_text = json.dumps(payload, indent=2, ensure_ascii=False) + "\n"
        (attempt.root / "report.json").write_text(report_text, encoding="utf-8")
        print(report_text, end="")
        return 0 if report.valid and result is not None and result.returncode == 0 else 1
    except (OSError, ValueError, SandboxError, ContainerRuntimeError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
