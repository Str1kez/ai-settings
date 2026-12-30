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
import fnmatch
import hashlib
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from instruction_evals.opencode_pin import (
    OpencodePin,
    OpencodePinError,
    fetch_opencode_pin,
    load_opencode_pin,
    parse_version_output,
    save_opencode_pin,
)
from instruction_evals.profile_snapshot import (
    ALLOWED_SECRET_ENV,
    ProfileSnapshot,
    ProfileSnapshotError,
    canonical_json_sha256,
    import_host_profile,
    load_snapshot,
)
from instruction_evals.sandbox_runtime import (
    ContainerResult,
    ContainerRuntime,
    ContainerRuntimeError,
    ContainerTimeoutError,
    DockerRuntime,
    RunSpec,
)

CONTAINER_DIR = Path(__file__).resolve().parent / "container"
CONTAINER_PIN = load_opencode_pin(CONTAINER_DIR)
OPENCODE_VERSION = CONTAINER_PIN.version
IMAGE_REF = f"instruction-evals-opencode:{OPENCODE_VERSION}"

CONTAINER_HOME = "/home/node"
CONTAINER_REPO = "/home/node/repo"
CONTAINER_ARTIFACTS = "/var/eval"
GLOBAL_RULES_PATH = "/home/node/.config/opencode/AGENTS.md"

OPENCODE_VERSION_LABEL = "org.ai-settings.opencode-version"
OPENCODE_ARCH_LABEL = "org.ai-settings.opencode-arch"
OPENCODE_ARCHIVE_SHA_LABEL = "org.ai-settings.opencode-archive-sha256"
OPENCODE_BINARY_SHA_LABEL = "org.ai-settings.opencode-binary-sha256"
CONTAINER_SHA_LABEL = "org.ai-settings.container-sha256"
CONTAINER_SHA_BUILD_ARG = "EVAL_CONTAINER_SHA"
OPENCODE_ARCHES = ("arm64", "amd64")

BASE_ENV = {
    "HOME": CONTAINER_HOME,
    "OPENCODE_DISABLE_AUTOUPDATE": "1",
}
_NATIVE_SECRET_ENV = frozenset({"OPENCODE_API_KEY"})

PROBE_COMMAND = "eval-load-probe"
PROFILE_PROBE_COMMAND = "eval-profile-probe"
PROBE_MODEL = "eval-stub/stub"
PROBE_PROVIDER = "eval-stub"
EXAMPLE_TASK_COMMAND = "eval-example-task"
EXAMPLE_PROMPT = "Reply with EVAL-STUB-OK. Do not call any tools."

SAFE_PROFILE_CHANGE_KEYS = frozenset({"model", "default_agent", "agents", "providers"})
FIXED_PROFILE_KEYS = ("shell", "update", "share")
RESTRICTED_PROFILE_KEYS = frozenset({"permissions", "permission", "policies", "plugins", "plugin", "mcp"})

_ATTEMPT_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
_OPENCODE_VERSION_RE = re.compile(r"opencode\s+v?(\d+\.\d+\.\d+)")
_INSTRUCTIONS_SOURCE_RE = re.compile(r"(?m)^Instructions from: (.+)$")
_AVAILABLE_SKILLS_RE = re.compile(r"<available_skills>(.*?)</available_skills>", re.DOTALL)
_SKILL_ID_RE = re.compile(r"<id>\s*([^<\s][^<]*?)\s*</id>")
_ENV_REF_RE = re.compile(r"^\{env:[A-Za-z_][A-Za-z0-9_]*\}$")
_SENSITIVE_KEY_RE = re.compile(r"(api[_-]?key|secret|token|password|authorization|headers?)", re.IGNORECASE)
_FORBIDDEN_RUNTIME_KEYS = frozenset({"plugins", "plugin", "mcp", "mcp_servers", "policies", "permission", "headers"})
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
    opencode_arch: str
    archive_sha256: str
    binary_sha256: str
    dockerfile_sha256: str
    container_sha256: str

    def to_dict(self) -> dict[str, str]:
        return {
            "ref": self.ref,
            "id": self.image_id,
            "opencode_version": self.opencode_version,
            "opencode_arch": self.opencode_arch,
            "archive_sha256": self.archive_sha256,
            "binary_sha256": self.binary_sha256,
            "dockerfile_sha256": self.dockerfile_sha256,
            "container_sha256": self.container_sha256,
        }


@dataclass(frozen=True)
class SettingCheck:
    status: str
    reasons: tuple[str, ...] = ()
    checked: int = 0
    denied: int = 0
    hidden: int = 0
    excluded: int = 0

    @property
    def ok(self) -> bool:
        return self.status in {"verified", "not_configured"}

    def to_dict(self) -> dict[str, object]:
        payload: dict[str, object] = {"status": self.status}
        if self.reasons:
            payload["reasons"] = list(self.reasons)
        if self.checked:
            payload["checked"] = self.checked
        if self.denied:
            payload["denied"] = self.denied
        if self.hidden:
            payload["hidden"] = self.hidden
        if self.excluded:
            payload["excluded"] = self.excluded
        return payload


@dataclass(frozen=True)
class ProfileCheck:
    ok: bool
    status: str
    reasons: tuple[str, ...]
    checks: Mapping[str, SettingCheck]
    scope: str = "attempt_profile"
    source: str = "base"
    uses_stub: bool = False

    def to_dict(self) -> dict[str, object]:
        return {
            "ok": self.ok,
            "status": self.status,
            "scope": self.scope,
            "source": self.source,
            "uses_stub": self.uses_stub,
            "reasons": list(self.reasons),
            "checks": {name: check.to_dict() for name, check in self.checks.items()},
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
    profile: ProfileCheck

    def to_dict(self) -> dict[str, object]:
        return {
            "ok": self.ok,
            "reasons": list(self.reasons),
            "rules_occurrences": self.rules_occurrences,
            "sources": list(self.sources),
            "probe_exit_code": self.probe_exit_code,
            "probe_session_id": self.probe_session_id,
            "capture_sha256": self.capture_sha256,
            "probe_model": PROBE_MODEL,
            "probe_provider": PROBE_PROVIDER,
            "uses_stub": True,
        }


@dataclass(frozen=True)
class AttemptReport:
    attempt_id: str
    image: ImageInfo
    rules_version: str
    rules_sha256: str
    profile_sha256: str
    load_check: LoadCheck
    profile_check: ProfileCheck
    snapshot: ProfileSnapshot | None = None

    @property
    def valid(self) -> bool:
        return self.load_check.ok and self.profile_check.ok

    def to_dict(self) -> dict[str, object]:
        payload: dict[str, object] = {
            "attempt_id": self.attempt_id,
            "valid": self.valid,
            "image": self.image.to_dict(),
            "rules": {"version": self.rules_version, "sha256": self.rules_sha256},
            "profile_sha256": self.profile_sha256,
            "load_check": self.load_check.to_dict(),
            "profile_check": self.profile_check.to_dict(),
        }
        if self.snapshot is not None:
            snapshot_payload = self.snapshot.to_report_dict()
            source_sha = snapshot_payload.pop("rules_sha256", None)
            if isinstance(source_sha, str):
                snapshot_payload["source_agents_sha256"] = source_sha
            payload["profile_snapshot"] = snapshot_payload
        return payload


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
    return canonical_json_sha256(profile)


def _validate_profile(profile: Mapping[str, Any], origin: object) -> None:
    if "plugins" in profile:
        raise SandboxError(f"{origin}: plugins are not allowed in the autonomous sandbox profile")
    if "mcp" in profile:
        raise SandboxError(f"{origin}: MCP is not allowed in the autonomous sandbox profile")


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


def host_opencode_version(opencode: str = "opencode") -> str:
    try:
        proc = subprocess.run(
            [opencode, "--version"],
            check=False,
            capture_output=True,
            text=True,
            timeout=30,
        )
    except FileNotFoundError as exc:
        raise SandboxError(f"cannot confirm host OpenCode version: {opencode} was not found") from exc
    except subprocess.TimeoutExpired as exc:
        raise SandboxError(f"cannot confirm host OpenCode version: {opencode} --version timed out") from exc
    except OSError as exc:
        raise SandboxError(f"cannot confirm host OpenCode version: {exc}") from exc
    if proc.returncode != 0:
        raise SandboxError(f"cannot confirm host OpenCode version: {opencode} --version exited {proc.returncode}")
    try:
        return parse_version_output(proc.stdout + proc.stderr)
    except OpencodePinError as exc:
        raise SandboxError(f"cannot confirm host OpenCode version: {exc}") from exc


def _stub_provider() -> dict[str, object]:
    return {
        "name": "Eval Stub",
        "package": "@opencode/ai/providers/openai-compatible",
        "settings": {"baseURL": "http://127.0.0.1:18080/v1"},
        "models": {
            "stub": {
                "modelID": "stub",
                "capabilities": {"tools": False, "input": ["text"], "output": ["text"]},
                "limit": {"context": 200000, "output": 4096},
            }
        },
    }


def _stub_profile_changes() -> dict[str, object]:
    return {"model": PROBE_MODEL, "providers": {PROBE_PROVIDER: _stub_provider()}}


def _is_sensitive_key(key: str) -> bool:
    return bool(_SENSITIVE_KEY_RE.search(key))


def _matches_redacted(expected: object, actual: object) -> bool:
    if isinstance(expected, Mapping):
        if not isinstance(actual, Mapping):
            return False
        for key, expected_value in expected.items():
            key_text = str(key)
            if key not in actual:
                return False
            actual_value = actual[key]
            if _is_sensitive_key(key_text) and expected_value not in (None, "", {}, []):
                if actual_value != "***":
                    return False
            elif isinstance(expected_value, str) and _ENV_REF_RE.match(expected_value):
                if actual_value != "***":
                    return False
            elif not _matches_redacted(expected_value, actual_value):
                return False
        return True
    if isinstance(expected, list):
        if not isinstance(actual, list) or len(expected) != len(actual):
            return False
        return all(_matches_redacted(item, actual[index]) for index, item in enumerate(expected))
    if expected is None:
        return actual is None
    return bool(expected == actual)


def _model_matches(expected: object, actual: object) -> bool:
    if isinstance(expected, str) and "/" in expected:
        provider, model = expected.split("/", 1)
        return actual == {"providerID": provider, "model": model}
    if isinstance(expected, str) and isinstance(actual, Mapping):
        actual_provider = actual.get("providerID")
        actual_model = actual.get("model")
        return (
            isinstance(actual_provider, str)
            and isinstance(actual_model, str)
            and expected == f"{actual_provider}/{actual_model}"
        )
    return bool(expected == actual)


def _find_forbidden_keys(value: object, path: str = "") -> list[str]:
    found: list[str] = []
    if isinstance(value, Mapping):
        for key, child in value.items():
            key_text = str(key)
            child_path = f"{path}.{key_text}" if path else key_text
            if key_text in _FORBIDDEN_RUNTIME_KEYS:
                found.append(child_path)
            found.extend(_find_forbidden_keys(child, child_path))
    elif isinstance(value, list):
        for index, item in enumerate(value):
            found.extend(_find_forbidden_keys(item, f"{path}[{index}]"))
    return found


class _FrontmatterError(SandboxError, ValueError):
    """Frontmatter scalar uses syntax outside the supported YAML subset."""


@dataclass(frozen=True)
class _ExpectedSkill:
    description: str = ""
    hidden: bool = False
    error: str | None = None


_YAML_DOUBLE_QUOTED_ESCAPES = {
    "0": "\x00",
    "a": "\x07",
    "b": "\x08",
    "t": "\t",
    "n": "\n",
    "v": "\x0b",
    "f": "\x0c",
    "r": "\r",
    "e": "\x1b",
    " ": " ",
    '"': '"',
    "/": "/",
    "\\": "\\",
    "N": "\u0085",
    "_": "\u00a0",
    "L": "\u2028",
    "P": "\u2029",
}
_YAML_HEX_ESCAPE_LENGTHS = {"x": 2, "u": 4, "U": 8}


def _decode_double_quoted_scalar(raw: str) -> str:
    if len(raw) < 2 or raw[0] != '"' or raw[-1] != '"':
        raise _FrontmatterError("unterminated double-quoted value")
    chars: list[str] = []
    index = 1
    end = len(raw) - 1
    while index < end:
        char = raw[index]
        if char == '"':
            raise _FrontmatterError("unexpected quote in double-quoted value")
        if char != "\\":
            chars.append(char)
            index += 1
            continue
        index += 1
        if index >= end:
            raise _FrontmatterError("unterminated escape in double-quoted value")
        escape = raw[index]
        if escape in _YAML_DOUBLE_QUOTED_ESCAPES:
            chars.append(_YAML_DOUBLE_QUOTED_ESCAPES[escape])
            index += 1
            continue
        width = _YAML_HEX_ESCAPE_LENGTHS.get(escape)
        if width is None:
            raise _FrontmatterError("unsupported escape sequence")
        digits = raw[index + 1 : index + 1 + width]
        if len(digits) != width or any(digit not in "0123456789abcdefABCDEF" for digit in digits):
            raise _FrontmatterError("invalid hexadecimal escape sequence")
        codepoint = int(digits, 16)
        index += 1 + width
        if escape == "u" and 0xD800 <= codepoint <= 0xDBFF:
            if raw[index : index + 2] != "\\u":
                raise _FrontmatterError("unpaired surrogate in escape sequence")
            low_digits = raw[index + 2 : index + 6]
            if len(low_digits) != 4 or any(digit not in "0123456789abcdefABCDEF" for digit in low_digits):
                raise _FrontmatterError("invalid surrogate escape sequence")
            low = int(low_digits, 16)
            if not 0xDC00 <= low <= 0xDFFF:
                raise _FrontmatterError("invalid surrogate escape sequence")
            codepoint = 0x10000 + ((codepoint - 0xD800) << 10) + (low - 0xDC00)
            index += 6
        elif 0xD800 <= codepoint <= 0xDFFF:
            raise _FrontmatterError("unpaired surrogate in escape sequence")
        if codepoint > 0x10FFFF:
            raise _FrontmatterError("invalid Unicode escape sequence")
        chars.append(chr(codepoint))
    return "".join(chars)


def _decode_single_quoted_scalar(raw: str) -> str:
    if len(raw) < 2 or raw[0] != "'" or raw[-1] != "'":
        raise _FrontmatterError("unterminated single-quoted value")
    inner = raw[1:-1]
    chars: list[str] = []
    index = 0
    while index < len(inner):
        char = inner[index]
        if char == "'":
            if index + 1 >= len(inner) or inner[index + 1] != "'":
                raise _FrontmatterError("unexpected quote in single-quoted value")
            chars.append("'")
            index += 2
            continue
        chars.append(char)
        index += 1
    return "".join(chars)


def _unquote_frontmatter_value(value: str) -> str:
    value = value.strip()
    if value.startswith('"'):
        return _decode_double_quoted_scalar(value)
    if value.startswith("'"):
        return _decode_single_quoted_scalar(value)
    return value


def _parse_yaml_boolean(value: str, key: str) -> str:
    value = value.strip()
    if value in {"true", "false"}:
        return value
    raise _FrontmatterError(f"unsupported {key} value")


def _split_frontmatter(text: str) -> tuple[list[str], str]:
    lines = text.splitlines()
    if lines and lines[0].strip() == "---":
        end = next((index for index in range(1, len(lines)) if lines[index].strip() == "---"), None)
        if end is not None:
            return lines[1:end], "\n".join(lines[end + 1 :]).strip()
    return [], text.strip()


def _parse_markdown_agent_file(path: Path) -> dict[str, Any]:
    text = path.read_text(encoding="utf-8")
    frontmatter, body = _split_frontmatter(text)
    result: dict[str, Any] = {"system": body, "permissions": []}
    index = 0
    while index < len(frontmatter):
        line = frontmatter[index]
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or line[0].isspace() or ":" not in line:
            index += 1
            continue
        key, raw_value = line.split(":", 1)
        key = key.strip()
        value = raw_value.strip()
        if key == "permissions":
            if not value:
                entries: list[dict[str, str]] = []
                current: dict[str, str] | None = None
                cursor = index + 1
                while cursor < len(frontmatter):
                    item_line = frontmatter[cursor]
                    item_stripped = item_line.strip()
                    if item_line and not item_line[0].isspace() and not item_stripped.startswith("-"):
                        break
                    if not item_stripped or item_stripped.startswith("#"):
                        cursor += 1
                        continue
                    if item_stripped.startswith("- "):
                        if current is not None:
                            entries.append(current)
                        current = {}
                        item = item_stripped[2:].strip()
                        if ":" in item:
                            item_key, item_value = item.split(":", 1)
                            current[item_key.strip()] = _unquote_frontmatter_value(item_value)
                    elif current is not None and ":" in item_stripped:
                        item_key, item_value = item_stripped.split(":", 1)
                        current[item_key.strip()] = _unquote_frontmatter_value(item_value)
                    cursor += 1
                if current is not None:
                    entries.append(current)
                result["permissions"] = entries
                index = cursor
                continue
            result["permissions"] = []
        elif key in {"description", "mode", "name"}:
            result[key] = _unquote_frontmatter_value(value)
        index += 1
    return result


def _parse_skill_frontmatter(path: Path) -> dict[str, str]:
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return {}
    frontmatter, _ = _split_frontmatter(text)
    metadata: dict[str, str] = {}
    for line in frontmatter:
        if not line.strip() or line[0].isspace() or ":" not in line:
            continue
        key, raw_value = line.split(":", 1)
        key = key.strip()
        if key in {"name", "description"}:
            metadata[key] = _unquote_frontmatter_value(raw_value)
        elif key == "disable-model-invocation":
            metadata[key] = _parse_yaml_boolean(raw_value, key)
    return metadata


def _expected_agents(config_dir: Path, profile: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    expected: dict[str, dict[str, Any]] = {}
    configured = profile.get("agents")
    if isinstance(configured, Mapping):
        for raw_name, raw_agent in configured.items():
            if not isinstance(raw_agent, Mapping):
                continue
            entry: dict[str, Any] = {"permissions": raw_agent.get("permissions", [])}
            if isinstance(raw_agent.get("description"), str):
                entry["description"] = raw_agent["description"]
            if isinstance(raw_agent.get("mode"), str):
                entry["mode"] = raw_agent["mode"]
            expected[str(raw_name)] = entry
    agents_dir = config_dir / "agents"
    if agents_dir.is_dir():
        for path in sorted(agents_dir.iterdir(), key=lambda item: item.name):
            if path.name.startswith(".") or path.suffix != ".md" or not path.is_file():
                continue
            try:
                expected[path.stem] = _parse_markdown_agent_file(path)
            except OSError:
                continue
            except _FrontmatterError as exc:
                expected[path.stem] = {"permissions": [], "frontmatter_error": str(exc)}
    return expected


def _expected_skills(config_dir: Path) -> dict[str, _ExpectedSkill]:
    skills: dict[str, _ExpectedSkill] = {}
    root = config_dir / "skills"
    if not root.is_dir():
        return skills
    for entry in sorted(root.iterdir(), key=lambda item: item.name):
        if entry.name.startswith(".") or entry.name == "node_modules":
            continue
        if entry.is_file() and entry.suffix == ".md":
            path = entry
            fallback_id = entry.stem
        elif entry.is_dir():
            path = entry / "SKILL.md"
            if not path.is_file():
                continue
            fallback_id = entry.name
        else:
            continue
        try:
            metadata = _parse_skill_frontmatter(path)
        except _FrontmatterError as exc:
            skills[fallback_id] = _ExpectedSkill(error=str(exc))
            continue
        skill_id = metadata.get("name") or fallback_id
        skills[skill_id] = _ExpectedSkill(
            description=metadata.get("description", ""),
            hidden=metadata.get("disable-model-invocation") == "true",
        )
    return skills


def _match_rule_subsequence(actual: Sequence[object], expected: Sequence[object], start: int = 0) -> int | None:
    cursor = start
    for rule in expected:
        matched = False
        while cursor < len(actual):
            if actual[cursor] == rule:
                cursor += 1
                matched = True
                break
            cursor += 1
        if not matched:
            return None
    return cursor


def _glob_matches(pattern: object, value: str) -> bool:
    return isinstance(pattern, str) and fnmatch.fnmatchcase(value, pattern)


def _skill_effect(rules: Sequence[object], skill_id: str) -> str | None:
    effect: str | None = None
    for rule in rules:
        if not isinstance(rule, Mapping):
            continue
        action = rule.get("action")
        resource = rule.get("resource")
        rule_effect = rule.get("effect")
        if isinstance(rule_effect, str) and _glob_matches(action, "skill") and _glob_matches(resource, skill_id):
            effect = rule_effect
    return effect


def _capture_available_skills(payload: object) -> tuple[bool, set[str]]:
    found = False
    ids: set[str] = set()
    for text in _iter_request_texts(payload):
        for match in _AVAILABLE_SKILLS_RE.finditer(text):
            found = True
            for skill_id in _SKILL_ID_RE.findall(match.group(1)):
                ids.add(skill_id.strip())
    return found, ids


def _iter_request_texts(payload: object) -> list[str]:
    if not isinstance(payload, dict):
        return []
    requests = payload.get("requests")
    if not isinstance(requests, list):
        return []
    request_texts: list[str] = []
    for request in requests:
        if not isinstance(request, dict):
            continue
        body = request.get("body")
        if not isinstance(body, dict):
            continue
        messages = body.get("messages")
        if not isinstance(messages, list):
            continue
        texts: list[str] = []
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
        if texts:
            request_texts.append("\n".join(texts))
    return request_texts


def _analyze_capture(payload: object, rules: RulesVersion) -> tuple[int, tuple[str, ...], list[str]]:
    reasons: list[str] = []
    request_texts = _iter_request_texts(payload)
    if not request_texts:
        return 0, (), ["load probe capture contains no model messages"]
    needle = rules.content.strip()
    occurrences = 0
    sources: list[str] = []
    for combined in request_texts:
        request_occurrences = combined.count(needle)
        request_sources = [match.strip() for match in _INSTRUCTIONS_SOURCE_RE.findall(combined)]
        occurrences = max(occurrences, request_occurrences)
        for source in request_sources:
            if source not in sources:
                sources.append(source)
        if request_occurrences > 1:
            reasons.append(f"selected rules appear {request_occurrences} times in the model request")
        if request_occurrences == 0 and GLOBAL_RULES_PATH in request_sources:
            reasons.append(f"global rules source {GLOBAL_RULES_PATH} was loaded without selected rules")
        if request_occurrences > 0 and GLOBAL_RULES_PATH not in request_sources:
            reasons.append(f"global rules source {GLOBAL_RULES_PATH} was not loaded with the selected rules")
        if request_occurrences > 0 and request_sources.count(GLOBAL_RULES_PATH) > 1:
            reasons.append(f"global rules source was loaded {request_sources.count(GLOBAL_RULES_PATH)} times")
    if occurrences == 0:
        reasons.append("selected rules were not loaded in the model request")
    if GLOBAL_RULES_PATH not in sources:
        reasons.append(f"global rules source {GLOBAL_RULES_PATH} was not loaded")
    return occurrences, tuple(sources), reasons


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
    base: dict[str, object] = {
        "prompt": prompt,
        "stub": True,
        "model": PROBE_MODEL,
    }
    if result is None:
        return {**base, "returncode": None, "session_id": None, "output": None}
    return {
        **base,
        "returncode": result.returncode,
        "session_id": _extract_session_id(result.stdout),
        "output": _extract_text_output(result.stdout),
    }


def native_secret_env_renames(provider: str, secret_env: Mapping[str, str]) -> dict[str, str]:
    """Map the provider key to the native env name OpenCode expects inside the container.

    OpenCode 2.6.7 does not enable the built-in ``opencode`` provider models through
    ``providers.opencode.env``; only ``OPENCODE_API_KEY`` works for it. Other providers
    keep the explicit env mapping.
    """
    if provider == "opencode" and "OPENCODE_PROVIDER_KEY" in secret_env:
        return {"OPENCODE_PROVIDER_KEY": "OPENCODE_API_KEY"}
    return {}


def container_secret_env(
    secret_env: Mapping[str, str],
    secret_env_renames: Mapping[str, str] | None,
) -> dict[str, str]:
    renames = dict(secret_env_renames or {})
    if not renames:
        return dict(secret_env)
    for source, target in renames.items():
        if source not in secret_env:
            raise SandboxError(f"secret env rename source is not provided: {source}")
        if target not in _NATIVE_SECRET_ENV:
            raise SandboxError(f"secret env rename target is not allowed: {target}")
    if len(set(renames.values())) != len(renames):
        raise SandboxError("secret env rename targets must be unique")
    if any(target in BASE_ENV or target in secret_env for target in renames.values()):
        raise SandboxError("secret env rename target conflicts with sandbox env")
    return {renames.get(name, name): value for name, value in secret_env.items()}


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
        snapshot: ProfileSnapshot | None = None,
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
        self.snapshot = snapshot
        self._load_check: LoadCheck | None = None
        self._ran = False
        self._followup_ran = False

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
        stale_profile = ProfileCheck(
            ok=False,
            status="unverified",
            reasons=tuple(reasons),
            checks={},
            source=self._profile_source(),
        )
        return LoadCheck(
            ok=False,
            reasons=tuple(reasons),
            rules_occurrences=cached.rules_occurrences,
            sources=cached.sources,
            probe_exit_code=cached.probe_exit_code,
            probe_session_id=cached.probe_session_id,
            capture_sha256=cached.capture_sha256,
            profile=stale_profile,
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
            profile_check=check.profile,
            snapshot=self.snapshot,
        )

    def _run_spec(
        self,
        command: Sequence[str],
        *,
        extra_env: Mapping[str, str] | None,
        secret_env_renames: Mapping[str, str] | None,
        timeout: float | None,
        name: str,
    ) -> RunSpec:
        if not command:
            raise SandboxError("command must not be empty")
        secret_env = dict(extra_env or {})
        overlap = set(secret_env) & set(BASE_ENV)
        if overlap:
            raise SandboxError(f"extra env overrides sandbox env: {', '.join(sorted(overlap))}")
        disallowed = sorted(set(secret_env) - ALLOWED_SECRET_ENV)
        if disallowed:
            raise SandboxError(f"extra env is not allowed in the sandbox: {', '.join(disallowed)}")
        resolved_secret_env = container_secret_env(secret_env, secret_env_renames)
        return RunSpec(
            image_ref=self.image.ref,
            mounts=((self.repo_dir, CONTAINER_REPO), (self.home_dir, CONTAINER_HOME)),
            workdir=CONTAINER_REPO,
            command=tuple(command),
            env=dict(BASE_ENV),
            secret_env=resolved_secret_env,
            timeout=timeout,
            name=name,
        )

    def run(
        self,
        command: Sequence[str],
        *,
        extra_env: Mapping[str, str] | None = None,
        secret_env_renames: Mapping[str, str] | None = None,
        timeout: float | None = 900.0,
    ) -> ContainerResult:
        check = self.verify_load()
        if not check.ok:
            raise InvalidMeasurement(check)
        if self._ran:
            raise SandboxError("attempt has already run; prepare a fresh attempt for a new session")
        spec = self._run_spec(
            command,
            extra_env=extra_env,
            secret_env_renames=secret_env_renames,
            timeout=timeout,
            name=f"eval-run-{self.attempt_id}",
        )
        self._ran = True
        return self.sandbox.runtime.run(spec)

    def run_followup(
        self,
        command: Sequence[str],
        *,
        extra_env: Mapping[str, str] | None = None,
        secret_env_renames: Mapping[str, str] | None = None,
        timeout: float | None = 900.0,
    ) -> ContainerResult:
        """Run one follow-up invocation in the same attempt mounts and home."""
        if not self._ran:
            raise SandboxError("attempt has not run yet; call run before run_followup")
        check = self.verify_load()
        if not check.ok:
            raise InvalidMeasurement(check)
        if self._followup_ran:
            raise SandboxError("attempt follow-up has already run; prepare a fresh attempt for a new session")
        spec = self._run_spec(
            command,
            extra_env=extra_env,
            secret_env_renames=secret_env_renames,
            timeout=timeout,
            name=f"eval-followup-{self.attempt_id}",
        )
        self._followup_ran = True
        return self.sandbox.runtime.run(spec)

    def _snapshot_state_reasons(self, config_dir: Path) -> list[str]:
        reasons: list[str] = []
        assert self.snapshot is not None
        expected = dict(self.snapshot.files)
        actual_files: set[str] = set()
        actual_dirs: set[str] = set()
        if config_dir.is_dir():
            for path in sorted(config_dir.rglob("*")):
                rel = path.relative_to(config_dir).as_posix()
                if path.is_symlink():
                    reasons.append(f"unexpected symlink in global config: {rel}")
                elif path.is_file():
                    actual_files.add(rel)
                elif path.is_dir():
                    actual_dirs.add(rel)
                else:
                    reasons.append(f"unexpected entry in global config: {rel}")
        if actual_files != set(expected):
            diff = sorted(actual_files.symmetric_difference(expected))
            reasons.append(f"global config files do not match profile snapshot: {diff}")
        allowed_dirs: set[str] = set()
        for rel in expected:
            parents = list(Path(*rel.split("/")).parents)
            allowed_dirs.update(parent.as_posix() for parent in parents if parent.as_posix() != ".")
        unexpected_dirs = sorted(actual_dirs - allowed_dirs)
        if unexpected_dirs:
            reasons.append(f"unexpected directories in global config: {unexpected_dirs}")
        for rel, expected_sha in sorted(expected.items()):
            if rel in {"opencode.json", "AGENTS.md"}:
                continue
            if rel not in actual_files:
                continue
            try:
                actual_sha = _file_sha256(config_dir / Path(*rel.split("/")))
            except OSError as exc:
                reasons.append(f"profile snapshot file cannot be read: {rel}: {exc}")
                continue
            if actual_sha != expected_sha:
                reasons.append(f"profile snapshot file changed: {rel}")
        return reasons

    def _state_reasons(self) -> list[str]:
        reasons: list[str] = []
        config_dir = self.home_dir / ".config/opencode"
        if self.snapshot is None:
            expected_files = {"opencode.json", "AGENTS.md"}
            actual_files = {path.name for path in config_dir.iterdir()} if config_dir.is_dir() else set()
            if actual_files != expected_files:
                reasons.append(f"unexpected global config files: {sorted(actual_files)}")
        else:
            reasons.extend(self._snapshot_state_reasons(config_dir))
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
        shutil.copytree(self.home_dir / ".config/opencode", probe_config, dirs_exist_ok=True)
        probe_profile = merge_profile(self.profile, _stub_profile_changes())
        (probe_config / "opencode.json").write_text(
            json.dumps(probe_profile, indent=2, sort_keys=True, ensure_ascii=False) + "\n",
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
        capture_payload: object | None = None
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
                capture_payload = payload
                occurrences, sources, capture_reasons = _analyze_capture(payload, self.rules)
                reasons.extend(capture_reasons)

        profile_check = self._run_profile_probe(capture_payload)
        all_reasons = tuple(reasons) + (profile_check.reasons if not profile_check.ok else ())
        probe_session_id = _extract_session_id(result.stdout) if result is not None else None
        probe_exit_code = result.returncode if result is not None else -1
        return LoadCheck(
            ok=not all_reasons and profile_check.ok,
            reasons=all_reasons,
            rules_occurrences=occurrences,
            sources=sources,
            probe_exit_code=probe_exit_code,
            probe_session_id=probe_session_id,
            capture_sha256=capture_sha,
            profile=profile_check,
        )

    def _profile_source(self) -> str:
        return "snapshot" if self.snapshot is not None else "base"

    def _unverified_profile(self, reasons: tuple[str, ...]) -> ProfileCheck:
        return ProfileCheck(
            ok=False,
            status="unverified",
            reasons=reasons,
            checks={},
            source=self._profile_source(),
        )

    def _run_profile_probe(self, capture_payload: object | None) -> ProfileCheck:
        source = self._profile_source()
        probe_root = self.root / f"profile-probe-{uuid.uuid4().hex[:8]}"
        probe_repo = probe_root / "repo"
        probe_home = probe_root / "home"
        probe_config = probe_home / ".config/opencode"
        probe_artifacts = probe_root / "artifacts"
        probe_config.mkdir(parents=True)
        probe_artifacts.mkdir(parents=True)
        shutil.copytree(self.repo_dir, probe_repo, symlinks=True)
        shutil.copytree(self.home_dir / ".config/opencode", probe_config, dirs_exist_ok=True)
        spec = RunSpec(
            image_ref=self.image.ref,
            mounts=(
                (probe_repo, CONTAINER_REPO),
                (probe_home, CONTAINER_HOME),
                (probe_artifacts, CONTAINER_ARTIFACTS),
            ),
            workdir=CONTAINER_REPO,
            command=(PROFILE_PROBE_COMMAND, CONTAINER_ARTIFACTS),
            env=dict(BASE_ENV),
            secret_env={},
            timeout=120.0,
            name=f"eval-profile-{self.attempt_id}",
        )
        try:
            result = self.sandbox.runtime.run(spec)
        except ContainerTimeoutError as exc:
            return self._unverified_profile((str(exc),))
        if result.returncode != 0:
            return self._unverified_profile((f"profile probe failed with exit code {result.returncode}",))

        config_path = probe_artifacts / "profile-config.json"
        agents_path = probe_artifacts / "profile-agents.json"
        models_path = probe_artifacts / "profile-models.txt"
        try:
            config_info: object = json.loads(config_path.read_text(encoding="utf-8"))
            agents_data: object = json.loads(agents_path.read_text(encoding="utf-8"))
            models_text = models_path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError, ValueError):
            return self._unverified_profile(("profile probe output is missing or invalid",))
        if not isinstance(config_info, dict) or not isinstance(agents_data, list):
            return self._unverified_profile(("profile probe output has an unexpected shape",))
        return self._verify_profile(config_info, agents_data, models_text, capture_payload, source)

    def _verify_profile(
        self,
        config_info: Mapping[str, Any],
        agents_data: Sequence[object],
        models_text: str,
        capture_payload: object | None,
        source: str,
    ) -> ProfileCheck:
        config_dir = self.home_dir / ".config/opencode"
        expected_agents = _expected_agents(config_dir, self.profile)
        expected_skills = _expected_skills(config_dir)
        if not expected_skills and self.snapshot is not None:
            expected_skills = {name: _ExpectedSkill() for name in self.snapshot.skills}
        checks: dict[str, SettingCheck] = {}

        fixed_reasons: list[str] = []
        fixed_checked = 0
        for key in FIXED_PROFILE_KEYS:
            if key in self.profile:
                fixed_checked += 1
                if config_info.get(key) != self.profile[key]:
                    fixed_reasons.append(f"fixed setting '{key}' differs from the attempt profile")
        checks["fixed_settings"] = SettingCheck(
            status="mismatch" if fixed_reasons else ("verified" if fixed_checked else "not_configured"),
            reasons=tuple(fixed_reasons),
            checked=fixed_checked,
        )

        permissions_check = self._check_permissions(config_info, agents_data, expected_agents)
        checks["permissions"] = permissions_check

        for name in ("compaction", "experimental"):
            if name not in self.profile:
                checks[name] = SettingCheck(status="not_configured")
                continue
            if config_info.get(name) == self.profile[name]:
                checks[name] = SettingCheck(status="verified", checked=1)
            else:
                checks[name] = SettingCheck(
                    status="mismatch",
                    reasons=(f"{name} settings differ from the attempt profile",),
                    checked=1,
                )

        agents_check = self._check_agents(config_info, agents_data, expected_agents)
        checks["agents"] = agents_check

        skills_check = self._check_skills(agents_data, expected_skills, capture_payload)
        checks["skills"] = skills_check

        if "model" not in self.profile:
            checks["model"] = SettingCheck(status="not_configured")
        elif _model_matches(self.profile["model"], config_info.get("model")):
            checks["model"] = SettingCheck(status="verified", checked=1)
        else:
            checks["model"] = SettingCheck(
                status="mismatch",
                reasons=("active model differs from the attempt profile",),
                checked=1,
            )

        checks["providers"] = self._check_providers(config_info, models_text)
        checks["exclusions"] = self._check_exclusions(config_info)

        ordered_checks = {
            name: checks[name]
            for name in (
                "fixed_settings",
                "permissions",
                "compaction",
                "experimental",
                "agents",
                "skills",
                "model",
                "providers",
                "exclusions",
            )
        }
        all_reasons = tuple(reason for check in ordered_checks.values() for reason in check.reasons)
        ok = all(check.ok for check in ordered_checks.values())
        return ProfileCheck(
            ok=ok,
            status="verified" if ok else "mismatch",
            reasons=all_reasons,
            checks=ordered_checks,
            source=source,
        )

    def _check_permissions(
        self,
        config_info: Mapping[str, Any],
        agents_data: Sequence[object],
        expected_agents: Mapping[str, Mapping[str, Any]],
    ) -> SettingCheck:
        expected_top = self.profile.get("permissions")
        if not isinstance(expected_top, list):
            return SettingCheck(status="not_configured")
        reasons: list[str] = []
        if config_info.get("permissions") != expected_top:
            reasons.append("top-level permissions differ from the attempt profile")
        deny_count = sum(1 for rule in expected_top if isinstance(rule, Mapping) and rule.get("effect") == "deny")
        for expected_agent in expected_agents.values():
            agent_rules = expected_agent.get("permissions")
            if isinstance(agent_rules, list):
                deny_count += sum(
                    1 for rule in agent_rules if isinstance(rule, Mapping) and rule.get("effect") == "deny"
                )
        checked = 0
        if not agents_data:
            reasons.append("runtime returned no effective agents")
        debug_agents: dict[str, Mapping[str, Any]] = {}
        for item in agents_data:
            if not isinstance(item, Mapping) or not isinstance(item.get("id"), str):
                reasons.append("runtime returned a malformed agent entry")
                continue
            debug_agents[str(item["id"])] = item
        for agent_id, item in sorted(debug_agents.items()):
            checked += 1
            actual_permissions = item.get("permissions")
            if not isinstance(actual_permissions, list):
                reasons.append(f"agent '{agent_id}' has no effective permissions list")
                continue
            after_top = _match_rule_subsequence(actual_permissions, expected_top)
            if after_top is None:
                reasons.append(f"agent '{agent_id}' effective permissions do not include the attempt profile rules")
                continue
            agent_spec = expected_agents.get(agent_id)
            if agent_spec is None:
                continue
            agent_rules = agent_spec.get("permissions")
            if isinstance(agent_rules, list) and agent_rules:
                if _match_rule_subsequence(actual_permissions, agent_rules, after_top) is None:
                    reasons.append(f"agent '{agent_id}' effective permissions do not include agent profile rules")
        return SettingCheck(
            status="mismatch" if reasons else "verified",
            reasons=tuple(reasons),
            checked=checked,
            denied=deny_count,
        )

    def _check_agents(
        self,
        config_info: Mapping[str, Any],
        agents_data: Sequence[object],
        expected_agents: Mapping[str, Mapping[str, Any]],
    ) -> SettingCheck:
        configured = "default_agent" in self.profile or bool(expected_agents)
        if not configured:
            return SettingCheck(status="not_configured")
        reasons: list[str] = []
        debug_agents: dict[str, Mapping[str, Any]] = {}
        for item in agents_data:
            if isinstance(item, Mapping) and isinstance(item.get("id"), str):
                debug_agents[str(item["id"])] = item
        checked = 0
        for agent_id, expected in sorted(expected_agents.items()):
            checked += 1
            error = expected.get("frontmatter_error")
            if isinstance(error, str):
                reasons.append(f"agent '{agent_id}' frontmatter is unsupported: {error}")
                continue
            actual = debug_agents.get(agent_id)
            if actual is None:
                reasons.append(f"agent '{agent_id}' was not loaded")
                continue
            if isinstance(expected.get("description"), str) and actual.get("description") != expected["description"]:
                reasons.append(f"agent '{agent_id}' description differs from the profile")
            if isinstance(expected.get("mode"), str) and actual.get("mode") != expected["mode"]:
                reasons.append(f"agent '{agent_id}' mode differs from the profile")
            body = expected.get("system")
            if isinstance(body, str) and body:
                actual_system = actual.get("system")
                if not isinstance(actual_system, str) or actual_system.strip() != body.strip():
                    reasons.append(f"agent '{agent_id}' prompt was not loaded")
        configured_agents = self.profile.get("agents")
        if isinstance(configured_agents, Mapping) and configured_agents:
            if config_info.get("agents") != configured_agents:
                reasons.append("JSON agent settings differ from the attempt profile")
        if "default_agent" in self.profile:
            checked += 1
            if config_info.get("default_agent") != self.profile["default_agent"]:
                reasons.append("default agent setting differs from the attempt profile")
        return SettingCheck(
            status="mismatch" if reasons else "verified",
            reasons=tuple(reasons),
            checked=checked,
        )

    def _check_skills(
        self,
        agents_data: Sequence[object],
        expected_skills: Mapping[str, _ExpectedSkill],
        capture_payload: object | None,
    ) -> SettingCheck:
        if not expected_skills:
            return SettingCheck(status="not_configured")
        build_permissions: list[object] | None = None
        for item in agents_data:
            if isinstance(item, Mapping) and item.get("id") == "build":
                permissions = item.get("permissions")
                if isinstance(permissions, list):
                    build_permissions = list(permissions)
                break
        if build_permissions is None:
            return SettingCheck(
                status="unverified",
                reasons=("runtime did not report the build agent permissions",),
                checked=len(expected_skills),
            )
        denied_skills = sorted(
            skill_id for skill_id in expected_skills if _skill_effect(build_permissions, skill_id) == "deny"
        )
        denied_set = set(denied_skills)
        hidden_skills = sorted(
            skill_id for skill_id, skill in expected_skills.items() if skill.hidden and skill_id not in denied_set
        )
        hidden_set = set(hidden_skills)
        reasons: list[str] = []
        if capture_payload is None:
            reasons.append("request capture is unavailable for skill verification")
            found = False
            available: set[str] = set()
        else:
            found, available = _capture_available_skills(capture_payload)
            if not found:
                reasons.append("runtime request did not advertise available skills")
        for skill_id in sorted(expected_skills):
            skill = expected_skills[skill_id]
            if skill.error is not None:
                reasons.append(f"skill '{skill_id}' frontmatter is unsupported: {skill.error}")
            elif skill_id in denied_set:
                if skill_id in available:
                    reasons.append(f"denied skill '{skill_id}' is still available")
            elif skill_id in hidden_set:
                if skill_id in available:
                    reasons.append(f"hidden skill '{skill_id}' is still available")
            elif skill_id not in available:
                reasons.append(f"skill '{skill_id}' was not loaded")
        return SettingCheck(
            status="mismatch" if reasons else "verified",
            reasons=tuple(reasons),
            checked=len(expected_skills),
            denied=len(denied_skills),
            hidden=len(hidden_skills),
        )

    def _check_providers(self, config_info: Mapping[str, Any], models_text: str) -> SettingCheck:
        expected_providers = self.profile.get("providers")
        if not isinstance(expected_providers, Mapping) or not expected_providers:
            return SettingCheck(status="not_configured")
        reasons: list[str] = []
        actual_providers = config_info.get("providers")
        if not isinstance(actual_providers, Mapping):
            reasons.append("runtime did not report configured providers")
        else:
            expected_ids = {str(key) for key in expected_providers}
            actual_ids = {str(key) for key in actual_providers}
            if actual_ids != expected_ids:
                reasons.append("provider set differs from the attempt profile")
            for provider_id, expected_provider in expected_providers.items():
                actual_provider = actual_providers.get(provider_id)
                if not _matches_redacted(expected_provider, actual_provider):
                    reasons.append(
                        "provider configuration differs from the attempt profile or secrets were not redacted"
                    )
            model_lines = {line.strip().split()[0] for line in models_text.splitlines() if line.strip()}
            missing_model = False
            for provider_id, provider_config in expected_providers.items():
                if not isinstance(provider_config, Mapping):
                    continue
                models = provider_config.get("models")
                if not isinstance(models, Mapping):
                    continue
                for alias, model_config in models.items():
                    model_id = str(alias)
                    if isinstance(model_config, Mapping) and isinstance(model_config.get("modelID"), str):
                        model_id = model_config["modelID"]
                    candidates = {f"{provider_id}/{model_id}", f"{provider_id}/{alias}"}
                    if not candidates & model_lines:
                        missing_model = True
            if missing_model:
                reasons.append("configured provider models are not listed by OpenCode")
        return SettingCheck(
            status="mismatch" if reasons else "verified",
            reasons=tuple(reasons),
            checked=len(expected_providers),
        )

    def _check_exclusions(self, config_info: Mapping[str, Any]) -> SettingCheck:
        reasons: list[str] = []
        forbidden = sorted(set(_find_forbidden_keys(config_info)))
        if forbidden:
            reasons.append("runtime config contains excluded settings: " + ", ".join(forbidden))
        excluded_count = 0
        if self.snapshot is not None:
            excluded = self.snapshot.excluded
            config_keys = excluded.get("config_keys")
            if isinstance(config_keys, list):
                excluded_count += len(config_keys)
                for key in config_keys:
                    if not isinstance(key, str) or key == "$schema":
                        continue
                    if key in config_info:
                        reasons.append(f"excluded config key '{key}' is present in runtime config")
            plugins = excluded.get("plugins")
            if isinstance(plugins, list):
                excluded_count += len(plugins)
            mcp_servers = excluded.get("mcp_servers")
            if isinstance(mcp_servers, list):
                excluded_count += len(mcp_servers)
        return SettingCheck(
            status="mismatch" if reasons else "verified",
            reasons=tuple(reasons),
            excluded=excluded_count,
        )


def host_arch() -> str:
    machine = platform.machine().lower()
    if machine in {"arm64", "aarch64"}:
        return "arm64"
    if machine in {"x86_64", "amd64"}:
        return "amd64"
    raise SandboxError(f"unsupported host architecture: {machine}")


def opencode_build_args(pin: OpencodePin, container_sha: str, arch: str) -> dict[str, str]:
    asset = pin.asset(arch)
    args = {
        CONTAINER_SHA_BUILD_ARG: container_sha,
        "OPENCODE_VERSION": pin.version,
        "OPENCODE_ARCH": arch,
        "OPENCODE_ARCHIVE_SHA": asset.sha256,
        "OPENCODE_BINARY_SHA": asset.binary_sha256,
    }
    for name in OPENCODE_ARCHES:
        pinned = pin.asset(name)
        args[f"OPENCODE_ARCHIVE_SHA_{name.upper()}"] = pinned.sha256
        args[f"OPENCODE_BINARY_SHA_{name.upper()}"] = pinned.binary_sha256
    return args


class Sandbox:
    def __init__(
        self,
        runtime: ContainerRuntime,
        *,
        container_dir: Path = CONTAINER_DIR,
        image_ref: str = IMAGE_REF,
    ) -> None:
        self.runtime = runtime
        self.container_dir = Path(container_dir)
        self.image_ref = image_ref
        self._image: ImageInfo | None = None

    def pin(self) -> OpencodePin:
        try:
            return load_opencode_pin(self.container_dir)
        except OpencodePinError as exc:
            raise SandboxError(str(exc)) from exc

    def snapshot_profile(
        self,
        destination: Path,
        *,
        host_home: Path | None = None,
        opencode: str = "opencode",
        allow_edits: bool = True,
    ) -> ProfileSnapshot:
        pin = self.pin()
        host_version = host_opencode_version(opencode)
        if host_version != pin.version:
            raise SandboxError(
                f"host OpenCode {host_version} does not match pinned version {pin.version}; "
                "cannot confirm which OpenCode profile is being snapshotted"
            )
        return import_host_profile(
            destination,
            host_home=host_home,
            base_profile=load_base_profile(self.container_dir),
            opencode_version=host_version,
            allow_edits=allow_edits,
        )

    def _build_args(self, pin: OpencodePin, container_sha: str) -> dict[str, str]:
        try:
            return opencode_build_args(pin, container_sha, host_arch())
        except OpencodePinError as exc:
            raise SandboxError(str(exc)) from exc

    def build_image(self) -> ImageInfo:
        pin = self.pin()
        container_sha = container_assets_sha256(self.container_dir)
        self.runtime.build_image(
            self.container_dir,
            self.image_ref,
            self._build_args(pin, container_sha),
        )
        self._image = None
        return self.ensure_image()

    def ensure_image(self) -> ImageInfo:
        if self._image is not None:
            return self._image
        pin = self.pin()
        arch = host_arch()
        asset = pin.asset(arch)
        container_sha = container_assets_sha256(self.container_dir)
        dockerfile_sha = _file_sha256(self.container_dir / "Dockerfile")
        metadata = self.runtime.image_inspect(self.image_ref)
        if metadata is not None and metadata.labels.get(CONTAINER_SHA_LABEL) != container_sha:
            metadata = None
        if metadata is None:
            self.runtime.build_image(
                self.container_dir,
                self.image_ref,
                self._build_args(pin, container_sha),
            )
            metadata = self.runtime.image_inspect(self.image_ref)
            if metadata is None:
                raise SandboxError(f"image {self.image_ref} is missing after build")
        expected_labels = {
            OPENCODE_VERSION_LABEL: pin.version,
            OPENCODE_ARCH_LABEL: arch,
            OPENCODE_ARCHIVE_SHA_LABEL: asset.sha256,
            OPENCODE_BINARY_SHA_LABEL: asset.binary_sha256,
        }
        for label, expected in expected_labels.items():
            actual = metadata.labels.get(label)
            if actual != expected:
                raise SandboxError(f"image {self.image_ref}: {label} mismatch: expected {expected!r}, got {actual!r}")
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
        try:
            binary_version = parse_version_output(version_result.stdout + version_result.stderr)
        except OpencodePinError as exc:
            raise SandboxError(str(exc)) from exc
        if binary_version != pin.version:
            raise SandboxError(
                f"image {self.image_ref}: OpenCode binary version {binary_version!r} "
                f"does not match pinned version {pin.version!r}"
            )
        self._image = ImageInfo(
            ref=self.image_ref,
            image_id=metadata.image_id,
            opencode_version=binary_version,
            opencode_arch=arch,
            archive_sha256=asset.sha256,
            binary_sha256=asset.binary_sha256,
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
        profile_snapshot: Path | None = None,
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
        snapshot: ProfileSnapshot | None = None
        if profile_snapshot is None:
            base_profile = load_base_profile(self.container_dir)
        else:
            try:
                snapshot = load_snapshot(Path(profile_snapshot), expected_opencode_version=self.pin().version)
            except (ProfileSnapshotError, OpencodePinError) as exc:
                raise SandboxError(str(exc)) from exc
            base_profile = snapshot.profile
        profile = merge_profile(base_profile, profile_changes)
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
        if snapshot is not None:
            for rel, expected_sha in sorted(snapshot.files.items()):
                if rel in {"opencode.json", "AGENTS.md"}:
                    continue
                destination = config_dir / Path(*rel.split("/"))
                destination.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(snapshot.config_dir / Path(*rel.split("/")), destination)
                if _file_sha256(destination) != expected_sha:
                    raise SandboxError(f"profile snapshot file changed while copying: {rel}")
        (config_dir / "opencode.json").write_text(
            json.dumps(profile, indent=2, sort_keys=True, ensure_ascii=False) + "\n",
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
            snapshot=snapshot,
        )


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="instruction_evals.sandbox",
        description="Autonomous OpenCode sandbox for instruction evals.",
    )
    subcommands = parser.add_subparsers(dest="command", required=True)
    subcommands.add_parser("build", help="build the pinned sandbox image")
    snapshot = subcommands.add_parser(
        "snapshot",
        help="import a safe reproducible snapshot of the host OpenCode profile into a private directory",
    )
    snapshot.add_argument("--out", required=True, type=Path, help="new or empty snapshot directory outside Git")
    snapshot.add_argument("--home", type=Path, default=None, help="host home directory (defaults to $HOME)")
    snapshot.add_argument("--opencode", default="opencode", help="host OpenCode executable")
    snapshot.add_argument(
        "--allow-edits",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="allow edit * in fresh snapshots before explicit deny rules (default); --no-allow-edits keeps host ask",
    )
    update_pin = subcommands.add_parser(
        "update-pin",
        aliases=["sync-pin"],
        help="download the pinned OpenCode release assets and update opencode.lock.json",
    )
    update_pin.add_argument("--version", required=True, help="OpenCode release version, e.g. 2.6.7")
    update_pin.add_argument("--container-dir", type=Path, default=CONTAINER_DIR)
    check_pin = subcommands.add_parser(
        "check-pin",
        help="compare the pinned OpenCode version with the host opencode --version",
    )
    check_pin.add_argument("--container-dir", type=Path, default=CONTAINER_DIR)
    check_pin.add_argument("--opencode", default="opencode", help="host OpenCode executable")
    example = subcommands.add_parser(
        "example",
        help="prepare one disposable attempt, verify loaded rules, run one stub-model task and write report.json",
    )
    example.add_argument("--rules", required=True, type=Path, help="flat global rules file")
    example.add_argument("--repo", required=True, type=Path, help="Git repository template to copy")
    example.add_argument("--work-dir", required=True, type=Path, help="new or empty attempt directory")
    example.add_argument("--version", default="example", help="rules version name in the report")
    example.add_argument("--prompt", default=EXAMPLE_PROMPT, help="task prompt for the local stub model")
    example.add_argument(
        "--profile-snapshot",
        type=Path,
        default=None,
        help="verified profile snapshot directory created by the snapshot command",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        if args.command == "build":
            info = Sandbox(DockerRuntime()).build_image()
            print(json.dumps(info.to_dict(), indent=2, ensure_ascii=False))
            return 0
        if args.command in {"update-pin", "sync-pin"}:
            pin = fetch_opencode_pin(args.version)
            path = save_opencode_pin(args.container_dir, pin)
            print(json.dumps({"path": str(path), **pin.to_dict()}, indent=2, sort_keys=True))
            return 0
        if args.command == "check-pin":
            pin = load_opencode_pin(args.container_dir)
            host_version = host_opencode_version(args.opencode)
            if host_version != pin.version:
                raise SandboxError(
                    f"host OpenCode {host_version} does not match pinned version {pin.version}; "
                    "update the pin with update-pin and verify the image"
                )
            print(json.dumps({"version": pin.version, "host_version": host_version}, sort_keys=True))
            return 0
        if args.command == "snapshot":
            sandbox = Sandbox(DockerRuntime())
            profile_snapshot = sandbox.snapshot_profile(
                args.out,
                host_home=args.home,
                opencode=args.opencode,
                allow_edits=args.allow_edits,
            )
            print(
                json.dumps(
                    {
                        "snapshot_dir": str(profile_snapshot.root),
                        **profile_snapshot.to_report_dict(),
                        "files": len(profile_snapshot.files),
                    },
                    indent=2,
                    sort_keys=True,
                    ensure_ascii=False,
                )
            )
            return 0
        rules = RulesVersion.from_file(args.rules, version=args.version)
        attempt = Sandbox(DockerRuntime()).prepare(
            args.work_dir,
            rules=rules,
            repo_template=args.repo,
            profile_changes=_stub_profile_changes(),
            profile_snapshot=args.profile_snapshot,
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
