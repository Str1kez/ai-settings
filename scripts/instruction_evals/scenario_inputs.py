"""Safe input boundary, embedding and replay validation for scenario attempts.

The repository snapshot, profile snapshot and rules are host inputs. They are
validated and reduced to an explicit synthetic fixture before anything is
executed or written into a record: arbitrary ``.git`` metadata, environment
files, symlinks and private content never cross the boundary. Replay verifies
the embedded fixture and its recorded versions before extracting files.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import os
import re
import stat
import subprocess
import zlib
from collections.abc import Mapping, Sequence
from pathlib import Path, PurePosixPath
from typing import Any

from instruction_evals.opencode_pin import OpencodePinError
from instruction_evals.profile_snapshot import (
    ProfileSnapshot,
    ProfileSnapshotError,
    _manifest_digest,
    _validate_snapshot_file_layout,
    canonical_json_sha256,
    find_private_data,
    load_snapshot,
)

EMBEDDED_INPUTS_VERSION = 2
REPO_FIXTURE_FORMAT = "synthetic-git-fixture-v1"
_FORBIDDEN_REPO_BASENAMES = frozenset({"opencode.json", "opencode.jsonc", "agents.md", "claude.md"})
_FORBIDDEN_REPO_DIRS = frozenset({".opencode", ".agents"})
_SECRET_REPO_NAMES = frozenset(
    {
        ".env",
        ".git-credentials",
        ".netrc",
        "auth.json",
        "credentials.json",
        "id_rsa",
        "id_dsa",
        "id_ecdsa",
        "id_ed25519",
    }
)
_SECRET_REPO_SUFFIXES = (".pem", ".key")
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
_SAFE_REF_RE = re.compile(r"^refs/heads/[A-Za-z0-9._/-]+$")
_SHA1_RE = re.compile(r"^[0-9a-f]{40}$")
_SAFE_LABEL_RE = re.compile(r"^[A-Za-z0-9._/@+-]+$")
_SNAPSHOT_PREFIX = "home/.config/opencode/"
_GIT_MODES = frozenset({"100644", "100755"})
_TREE_MODES = frozenset({"40000", "100644", "100755"})
_OBJECT_TYPES = ("commit", "tree", "blob")


class ScenarioError(Exception):
    """A scenario invocation or its recorded inputs are invalid."""


def _require_string(value: object, name: str, *, allow_empty: bool = False) -> str:
    if not isinstance(value, str):
        raise ScenarioError(f"{name} must be a string")
    if not allow_empty and not value.strip():
        raise ScenarioError(f"{name} must not be empty")
    if "\x00" in value:
        raise ScenarioError(f"{name} must not contain NUL bytes")
    return value


def _mapping(value: object, name: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ScenarioError(f"{name} must be an object")
    return value


def _safe_label(value: str) -> str:
    if not _SAFE_LABEL_RE.fullmatch(value) or find_private_data(value) is not None:
        return "<private>"
    return value


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _private_issue(data: bytes, extra_literals: Sequence[str]) -> bool:
    for literal in extra_literals:
        if literal and literal.encode("utf-8") in data:
            return True
    return find_private_data(data.decode("utf-8", errors="replace"), extra_literals=extra_literals) is not None


def _scan_text(text: str, extra_literals: Sequence[str], label: str) -> None:
    if find_private_data(text, extra_literals=extra_literals) is not None:
        raise ScenarioError(f"{label} contain private data")


def _is_secret_repo_name(name: str) -> bool:
    lower = name.lower()
    return lower in _SECRET_REPO_NAMES or lower.startswith(".env.") or lower.endswith(_SECRET_REPO_SUFFIXES)


def _forbidden_repo_name(name: str) -> bool:
    lowered = name.lower()
    if lowered in _FORBIDDEN_REPO_BASENAMES or lowered in {item.lower() for item in _FORBIDDEN_REPO_DIRS}:
        return True
    return _is_secret_repo_name(name)


def _repo_path_reason(rel: str, *, is_dir: bool) -> str | None:
    parts = tuple(rel.split("/"))
    if ".git" in parts:
        return "contains nested git metadata"
    if any(part in _FORBIDDEN_REPO_DIRS for part in parts):
        return "contains project OpenCode directory"
    if is_dir:
        return None
    name = parts[-1]
    if name.lower() in _FORBIDDEN_REPO_BASENAMES:
        return "would change the OpenCode profile"
    if _is_secret_repo_name(name):
        return "contains a secret-like file"
    return None


def _parse_git_config_text(text: str) -> list[str]:
    reasons: list[str] = []
    section = ""
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or line.startswith(";"):
            continue
        if line.startswith("["):
            section = line.strip("[]").strip().lower()
            if section.startswith(_DANGEROUS_GIT_SECTIONS):
                reasons.append(f"git metadata contains forbidden config section [{_safe_label(section)}]")
            continue
        key, _, value = line.partition("=")
        key = key.strip().lower()
        value = value.strip().strip('"')
        if key in _DANGEROUS_GIT_KEYS:
            reasons.append(f"git metadata contains forbidden config key {_safe_label(section)}.{_safe_label(key)}")
        if section.startswith("remote") and key == "url":
            lowered = value.lower()
            if lowered.startswith(("file:", "/", "~")) or "://" not in lowered:
                reasons.append("git metadata remote URL points to a local path")
        if key == "path" and section.startswith("include"):
            reasons.append("git metadata contains an include path")
    return reasons


def validate_repo_isolation(repo_dir: Path, *, extra_secret_values: Sequence[str] = ()) -> list[str]:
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
        rel_path = path.relative_to(root)
        rel = rel_path.as_posix()
        label = _safe_label(rel)
        if path.is_symlink():
            reasons.append(f"repo snapshot contains a symlink: {label}")
            continue
        parts = rel_path.parts
        if not parts:
            continue
        if parts[0] == ".git":
            continue
        if _private_issue(rel.encode("utf-8"), extra_secret_values):
            reasons.append("repo snapshot path contains private data")
            continue
        reason = _repo_path_reason(rel, is_dir=path.is_dir())
        if reason is not None:
            reasons.append(f"repo snapshot {reason}: {label}")
            continue
        if path.is_dir():
            continue
        if not path.is_file():
            reasons.append(f"repo snapshot contains an unsupported entry: {label}")
            continue
        info = path.lstat()
        if stat.S_ISREG(info.st_mode) and info.st_nlink > 1:
            reasons.append(f"repo snapshot contains a hardlink: {label}")
            continue
        try:
            data = path.read_bytes()
        except OSError:
            reasons.append(f"repo snapshot file cannot be read: {label}")
            continue
        if _private_issue(data, extra_secret_values):
            reasons.append(f"repo snapshot file contains private data: {label}")
    hooks = git_dir / "hooks"
    if hooks.exists():
        if hooks.is_symlink() or not hooks.is_dir():
            reasons.append("git metadata hooks path is not a regular directory")
        else:
            for hook in sorted(hooks.iterdir()):
                if hook.is_symlink() or not hook.is_file() or not hook.name.endswith(".sample"):
                    label = _safe_label(hook.relative_to(root).as_posix())
                    reasons.append(f"git metadata contains a non-sample hook: {label}")
    config = git_dir / "config"
    if config.exists():
        if config.is_symlink() or not config.is_file():
            reasons.append("git metadata config is not a regular file")
        else:
            try:
                config_text = config.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                reasons.append("git metadata config cannot be read as UTF-8")
            else:
                reasons.extend(_parse_git_config_text(config_text))
                if _private_issue(config_text.encode("utf-8"), extra_secret_values):
                    reasons.append("git metadata contains private data")
    for rel in ("objects/info/alternates", "commondir", "gitdir", "worktrees"):
        candidate = git_dir / rel
        if candidate.exists():
            reasons.append(f"git metadata contains forbidden path: .git/{rel}")
    return reasons


def validate_scenario_boundary(scenario_path: Path, repo_dir: Path) -> None:
    source = Path(scenario_path).resolve()
    base = source.parent
    target = Path(repo_dir).resolve()
    try:
        target.relative_to(base)
    except ValueError as exc:
        raise ScenarioError("scenario repo_snapshot must stay inside the scenario directory") from exc
    if target == base:
        raise ScenarioError(
            "scenario repo_snapshot must be a subdirectory inside the scenario directory, not the scenario directory"
        )
    if source == target or source in target.parents:
        raise ScenarioError("scenario repo_snapshot must not contain the scenario file")


def _repo_has_same_file_inode(repo: Path, other: Path) -> bool:
    try:
        target = other.stat()
    except OSError:
        return False
    if not stat.S_ISREG(target.st_mode):
        return False
    for path in repo.rglob("*"):
        if path.is_symlink() or not path.is_file():
            continue
        try:
            info = path.stat()
        except OSError:
            continue
        if info.st_dev == target.st_dev and info.st_ino == target.st_ino:
            return True
    return False


def validate_input_overlap(
    repo_dir: Path,
    *,
    scenario_path: Path | None = None,
    rules_path: Path | None = None,
    snapshot_root: Path | None = None,
    records_dir: Path | None = None,
    work_dir: Path | None = None,
) -> None:
    repo = Path(repo_dir).resolve()
    protected: tuple[tuple[str, Path | None], ...] = (
        ("the scenario file", scenario_path),
        ("rules", rules_path),
        ("the profile snapshot", snapshot_root),
        ("records", records_dir),
        ("the work directory", work_dir),
    )
    for label, candidate in protected:
        if candidate is None:
            continue
        other = Path(candidate).resolve()
        if repo == other or repo in other.parents or other in repo.parents:
            raise ScenarioError(f"scenario repo_snapshot overlaps {label}")
        if candidate is scenario_path and _repo_has_same_file_inode(repo, other):
            raise ScenarioError(f"scenario repo_snapshot overlaps {label}")


def git_env(env_home: Path) -> dict[str, str]:
    return {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(env_home),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_OPTIONAL_LOCKS": "0",
        "LC_ALL": "C",
    }


def _git_argv(repo: Path, args: Sequence[str]) -> list[str]:
    return [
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


def git_run(
    repo: Path,
    args: Sequence[str],
    *,
    env_home: Path,
    extra_env: Mapping[str, str] | None = None,
    input_text: str | None = None,
) -> subprocess.CompletedProcess[str]:
    env = git_env(env_home)
    if extra_env:
        env.update(extra_env)
    try:
        return subprocess.run(
            _git_argv(repo, args),
            env=env,
            input=input_text,
            stdin=None if input_text is not None else subprocess.DEVNULL,
            capture_output=True,
            text=True,
            check=False,
            timeout=60,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ScenarioError(f"git {' '.join(args[:2])} failed while reading repository inputs") from exc


def _git_bytes(repo: Path, args: Sequence[str], env_home: Path) -> bytes:
    try:
        result = subprocess.run(
            _git_argv(repo, args),
            env=git_env(env_home),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            check=False,
            timeout=60,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ScenarioError(f"git {' '.join(args[:2])} failed while reading repository inputs") from exc
    if result.returncode != 0:
        raise ScenarioError(f"git {' '.join(args[:2])} failed while reading repository inputs")
    return result.stdout


def index_entries(repo: Path, env_home: Path) -> list[dict[str, object]]:
    result = git_run(repo, ["ls-files", "--stage", "-z"], env_home=env_home)
    if result.returncode != 0:
        raise ScenarioError(f"git ls-files failed in {repo}")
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


def head_commit(repo: Path, env_home: Path) -> str | None:
    result = git_run(repo, ["rev-parse", "--verify", "--quiet", "HEAD"], env_home=env_home)
    if result.returncode != 0:
        return None
    value = result.stdout.strip()
    return value or None


def _safe_relative_path(value: object, name: str) -> str:
    text = _require_string(value, name)
    if "\\" in text:
        raise ScenarioError(f"{name} must use forward slashes")
    parts = text.split("/")
    if not parts or any(part in ("", ".", "..") for part in parts):
        raise ScenarioError(f"{name} must be a safe relative path")
    pure = PurePosixPath(text)
    if pure.is_absolute() or ".." in pure.parts:
        raise ScenarioError(f"{name} must be a safe relative path")
    return pure.as_posix()


def _decode_tree(embedded: object, label: str) -> tuple[dict[str, tuple[int, bytes]], list[str]]:
    data = _mapping(embedded, f"embedded {label}")
    dirs_raw = data.get("dirs")
    files_raw = data.get("files")
    if not isinstance(dirs_raw, list) or not isinstance(files_raw, list):
        raise ScenarioError(f"embedded {label} is missing dirs/files")
    dirs: list[str] = []
    for raw_dir in dirs_raw:
        directory = _safe_relative_path(raw_dir, f"embedded {label} dir")
        if directory not in dirs:
            dirs.append(directory)
    files: dict[str, tuple[int, bytes]] = {}
    for raw_file in files_raw:
        entry = _mapping(raw_file, f"embedded {label} file")
        if entry.get("kind") not in (None, "file"):
            raise ScenarioError(f"embedded {label} contains an unsupported entry kind")
        relative = _safe_relative_path(entry.get("path"), f"embedded {label} file path")
        if relative in files:
            raise ScenarioError(f"embedded {label} contains duplicate file paths")
        content_text = _require_string(entry.get("content_b64"), f"embedded {label} content", allow_empty=True)
        try:
            content = base64.b64decode(content_text.encode("ascii"), validate=True)
        except (ValueError, UnicodeEncodeError, binascii.Error) as exc:
            raise ScenarioError(f"embedded {label} file has invalid base64 content") from exc
        mode_text = _require_string(entry.get("mode"), f"embedded {label} mode")
        try:
            mode = int(mode_text, 8)
        except ValueError as exc:
            raise ScenarioError(f"embedded {label} file has invalid mode") from exc
        if mode <= 0 or mode & ~0o777:
            raise ScenarioError(f"embedded {label} file has invalid mode")
        files[relative] = (mode, content)
    dir_set = set(dirs)
    for relative in files:
        if relative in dir_set:
            raise ScenarioError(f"embedded {label} has conflicting file and directory paths")
        parts = relative.split("/")
        for length in range(1, len(parts)):
            prefix = "/".join(parts[:length])
            if prefix in files:
                raise ScenarioError(f"embedded {label} has conflicting file and directory paths")
    return files, dirs


def _materialize_tree_entries(
    destination: Path,
    files: Mapping[str, tuple[int, bytes]],
    dirs: Sequence[str],
) -> None:
    root = Path(destination)
    if root.is_symlink():
        raise ScenarioError("materialized input directory must not be a symlink")
    if root.exists():
        if not root.is_dir() or any(root.iterdir()):
            raise ScenarioError("materialized input directory must be new or empty")
    else:
        root.mkdir(parents=True)
    for directory in sorted(dirs):
        target = root / Path(*directory.split("/"))
        current = root
        for part in directory.split("/"):
            current = current / part
            if current.is_symlink():
                raise ScenarioError("materialized input directory must not contain symlinks")
            if not current.exists():
                current.mkdir()
            elif not current.is_dir():
                raise ScenarioError("materialized input path conflicts with a file")
        target = current
    for relative in sorted(files):
        mode, content = files[relative]
        parts = relative.split("/")
        current = root
        for part in parts[:-1]:
            current = current / part
            if current.is_symlink():
                raise ScenarioError("materialized input path must not contain symlinks")
            if not current.exists():
                current.mkdir()
            elif not current.is_dir():
                raise ScenarioError("materialized input path conflicts with a file")
        target = current / parts[-1]
        if target.is_symlink() or target.exists():
            raise ScenarioError("materialized input target already exists")
        target.write_bytes(content)
        os.chmod(target, mode)


def embed_rules(
    version: str,
    content: str,
    sha256: str,
    *,
    extra_secret_values: Sequence[str] = (),
) -> dict[str, object]:
    _scan_text(content, extra_secret_values, "rules")
    return {
        "version": version,
        "sha256": sha256,
        "content_b64": base64.b64encode(content.encode("utf-8")).decode("ascii"),
    }


def load_embedded_rules(
    embedded: object,
    recorded: object,
    *,
    extra_secret_values: Sequence[str] = (),
) -> tuple[str, str]:
    data = _mapping(embedded, "record embedded rules")
    recorded_rules = _mapping(recorded, "record rules versions")
    version = _require_string(data.get("version"), "record rules version")
    sha256 = _require_string(data.get("sha256"), "record rules sha256")
    recorded_version = _require_string(recorded_rules.get("version"), "record rules version")
    recorded_sha = _require_string(recorded_rules.get("sha256"), "record rules sha256")
    if version != recorded_version or sha256 != recorded_sha:
        raise ScenarioError("embedded rules version or digest differs from the recorded versions")
    content_text = _require_string(data.get("content_b64"), "record rules content", allow_empty=True)
    try:
        content = base64.b64decode(content_text.encode("ascii"), validate=True).decode("utf-8")
    except (ValueError, UnicodeEncodeError, UnicodeDecodeError, binascii.Error) as exc:
        raise ScenarioError("record rules content is invalid") from exc
    if not content.strip():
        raise ScenarioError("record rules content must not be empty")
    if _sha256_bytes(content.encode("utf-8")) != sha256:
        raise ScenarioError("embedded rules digest differs from the recorded digest")
    _scan_text(content, extra_secret_values, "embedded rules")
    return version, content


def embed_snapshot(
    snapshot: ProfileSnapshot,
    *,
    extra_secret_values: Sequence[str] = (),
) -> dict[str, object]:
    manifest_text = json.dumps(dict(snapshot.manifest), indent=2, sort_keys=True, ensure_ascii=False) + "\n"
    _scan_text(manifest_text, extra_secret_values, "profile snapshot manifest")
    entries: dict[str, tuple[int, bytes]] = {"manifest.json": (0o644, manifest_text.encode("utf-8"))}
    dirs: set[str] = set()
    for rel, expected_sha in sorted(snapshot.files.items()):
        path = snapshot.config_dir / PurePosixPath(rel)
        if path.is_symlink() or not path.is_file():
            raise ScenarioError("profile snapshot file is missing or not a regular file")
        data = path.read_bytes()
        if _sha256_bytes(data) != expected_sha:
            raise ScenarioError("profile snapshot file hash mismatch")
        if _private_issue(data, extra_secret_values):
            raise ScenarioError("profile snapshot file contains private data")
        full_rel = f"{_SNAPSHOT_PREFIX}{rel}"
        mode = stat.S_IMODE(path.stat().st_mode)
        if mode <= 0 or mode & ~0o777:
            raise ScenarioError("profile snapshot file has unsupported permissions")
        entries[full_rel] = (mode, data)
        parts = full_rel.split("/")
        for length in range(1, len(parts)):
            dirs.add("/".join(parts[:length]))
    files_payload = [
        {
            "path": rel,
            "mode": f"{entries[rel][0]:o}",
            "content_b64": base64.b64encode(entries[rel][1]).decode("ascii"),
        }
        for rel in sorted(entries)
    ]
    return {
        "digest": snapshot.digest,
        "files": {"files": files_payload, "dirs": sorted(dirs)},
    }


def _validate_snapshot_layout(files: Mapping[str, str]) -> None:
    try:
        _validate_snapshot_file_layout(files)
    except ProfileSnapshotError as exc:
        raise ScenarioError(f"embedded profile snapshot layout is invalid: {exc}") from exc


def _manifest_snapshot_files(manifest: Mapping[str, Any], *, label: str) -> dict[str, str]:
    raw_files = manifest.get("files")
    if not isinstance(raw_files, Mapping) or not raw_files:
        raise ScenarioError(f"{label} has no files")
    manifest_files: dict[str, str] = {}
    for rel, sha in raw_files.items():
        if not isinstance(rel, str) or not isinstance(sha, str) or len(sha) != 64:
            raise ScenarioError(f"{label} has invalid file hashes")
        try:
            safe_rel = _safe_relative_path(rel, f"{label} file")
        except ScenarioError as exc:
            raise ScenarioError(f"{label} has invalid file paths") from exc
        manifest_files[safe_rel] = sha
    _validate_snapshot_layout(manifest_files)
    return manifest_files


def validate_embedded_snapshot(
    embedded: object,
    recorded: object,
    *,
    extra_secret_values: Sequence[str] = (),
) -> None:
    data = _mapping(embedded, "record embedded profile_snapshot")
    recorded_snapshot = _mapping(recorded, "record snapshot versions")
    digest = _require_string(data.get("digest"), "embedded profile snapshot digest")
    if digest != recorded_snapshot.get("snapshot_digest"):
        raise ScenarioError("embedded profile snapshot digest differs from the recorded snapshot digest")
    tree = _mapping(data.get("files"), "embedded profile snapshot files")
    files, dirs = _decode_tree(tree, "profile_snapshot")
    manifest_entry = files.get("manifest.json")
    if manifest_entry is None:
        raise ScenarioError("embedded profile snapshot has no manifest")
    try:
        manifest_data: object = json.loads(manifest_entry[1].decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise ScenarioError("embedded profile snapshot manifest is invalid") from exc
    manifest = _mapping(manifest_data, "embedded profile snapshot manifest")
    if manifest.get("digest") != digest:
        raise ScenarioError("embedded profile snapshot manifest digest mismatch")
    if _manifest_digest(manifest) != digest:
        raise ScenarioError("embedded profile snapshot manifest digest mismatch")
    manifest_files = _manifest_snapshot_files(manifest, label="embedded profile snapshot manifest")
    expected_paths = {"manifest.json"}
    for safe_rel in manifest_files:
        expected_paths.add(f"{_SNAPSHOT_PREFIX}{safe_rel}")
    if set(files) != expected_paths:
        raise ScenarioError("embedded profile snapshot contains unexpected files")
    for rel, sha in manifest_files.items():
        content = files[f"{_SNAPSHOT_PREFIX}{rel}"][1]
        if _sha256_bytes(content) != sha:
            raise ScenarioError("embedded profile snapshot file hash mismatch")
    if manifest.get("rules_sha256") != manifest_files.get("AGENTS.md"):
        raise ScenarioError("embedded profile snapshot rules hash mismatch")
    try:
        profile_data: object = json.loads(files[f"{_SNAPSHOT_PREFIX}opencode.json"][1].decode("utf-8"))
    except (KeyError, UnicodeDecodeError, ValueError) as exc:
        raise ScenarioError("embedded profile snapshot opencode.json is invalid") from exc
    profile = _mapping(profile_data, "embedded profile snapshot opencode.json")
    if manifest.get("profile_sha256") != canonical_json_sha256(profile):
        raise ScenarioError("embedded profile snapshot profile hash mismatch")
    derived = {
        "snapshot_digest": digest,
        "schema_version": manifest.get("schema_version"),
        "opencode_version": manifest.get("opencode_version"),
        "rules_sha256": manifest.get("rules_sha256"),
        "agents": manifest.get("agents"),
        "skills": manifest.get("skills"),
        "differences": manifest.get("differences"),
        "excluded": manifest.get("excluded"),
    }
    for key, value in derived.items():
        if key in recorded_snapshot and recorded_snapshot.get(key) != value:
            raise ScenarioError(f"embedded profile snapshot {key} differs from recorded versions")
    expected_dirs: set[str] = set()
    for path in expected_paths:
        parts = path.split("/")
        for length in range(1, len(parts)):
            expected_dirs.add("/".join(parts[:length]))
    if set(dirs) != expected_dirs:
        raise ScenarioError("embedded profile snapshot contains unexpected directories")
    _scan_text(manifest_entry[1].decode("utf-8", errors="replace"), extra_secret_values, "embedded profile snapshot")
    for content in (entry[1] for entry in files.values()):
        if _private_issue(content, extra_secret_values):
            raise ScenarioError("embedded profile snapshot contains private data")


def materialize_snapshot(
    embedded: Mapping[str, object],
    destination: Path,
    *,
    expected_opencode_version: str | None = None,
) -> ProfileSnapshot:
    tree = _mapping(embedded.get("files"), "embedded profile_snapshot files")
    files, dirs = _decode_tree(tree, "profile_snapshot")
    manifest_entry = files.get("manifest.json")
    if manifest_entry is None:
        raise ScenarioError("embedded profile snapshot has no manifest")
    try:
        manifest_data: object = json.loads(manifest_entry[1].decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise ScenarioError("embedded profile snapshot manifest is invalid") from exc
    manifest = _mapping(manifest_data, "embedded profile snapshot manifest")
    _manifest_snapshot_files(manifest, label="embedded profile snapshot manifest")
    _materialize_tree_entries(destination, files, dirs)
    try:
        return load_snapshot(destination, expected_opencode_version=expected_opencode_version)
    except (ProfileSnapshotError, OpencodePinError) as exc:
        raise ScenarioError(f"embedded profile snapshot is invalid: {exc}") from exc


def _safe_head_ref(ref: str) -> bool:
    if not _SAFE_REF_RE.fullmatch(ref) or ref.endswith("/") or "//" in ref or ".." in ref:
        return False
    return all(part not in ("", ".", "..") and not part.startswith(".") for part in ref.split("/"))


def _head_state(repo: Path, env_home: Path) -> dict[str, object]:
    head_path = repo / ".git" / "HEAD"
    if head_path.is_symlink() or not head_path.is_file():
        raise ScenarioError("repo snapshot must have a regular .git/HEAD file")
    try:
        raw = head_path.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeDecodeError) as exc:
        raise ScenarioError("repo snapshot .git/HEAD cannot be read") from exc
    commit = head_commit(repo, env_home)
    if commit is not None and not _SHA1_RE.fullmatch(commit):
        raise ScenarioError("repo snapshot HEAD commit is not a SHA-1 object id")
    if raw.startswith("ref: "):
        ref = raw[5:].strip()
        if not _safe_head_ref(ref):
            raise ScenarioError("repo snapshot HEAD ref is not a safe branch ref")
        return {"commit": commit, "ref": ref}
    if _SHA1_RE.fullmatch(raw):
        if commit is not None and commit != raw:
            raise ScenarioError("repo snapshot HEAD does not match the resolved commit")
        return {"commit": raw, "ref": None}
    raise ScenarioError("repo snapshot HEAD is not a direct commit or branch ref")


def head_ref(repo: Path, env_home: Path) -> str | None:
    state = _head_state(repo, env_home)
    ref = state.get("ref")
    return ref if isinstance(ref, str) else None


def _head_text(head: Mapping[str, object]) -> str:
    ref = head.get("ref")
    commit = head.get("commit")
    if isinstance(ref, str):
        return f"ref: {ref}\n"
    if isinstance(commit, str):
        return f"{commit}\n"
    raise ScenarioError("embedded repository has no usable HEAD")


def _validate_git_head_privacy(
    head: Mapping[str, object],
    head_bytes: bytes,
    extra_secret_values: Sequence[str],
    *,
    label: str,
) -> None:
    representations = (
        json.dumps(dict(head), sort_keys=True, ensure_ascii=False).encode("utf-8"),
        head_bytes,
        base64.b64encode(head_bytes),
    )
    for data in representations:
        if _private_issue(data, extra_secret_values):
            raise ScenarioError(f"{label} contains private data")


def _parse_tree_object(content: bytes, object_ids: set[str]) -> None:
    index = 0
    while index < len(content):
        space = content.find(b" ", index)
        if space <= index:
            raise ScenarioError("repo snapshot contains a malformed tree object")
        mode_text = content[index:space]
        try:
            mode = mode_text.decode("ascii")
        except UnicodeDecodeError as exc:
            raise ScenarioError("repo snapshot contains a malformed tree object") from exc
        if mode not in _TREE_MODES:
            raise ScenarioError("repo snapshot history contains unsupported tree entries")
        nul = content.find(b"\x00", space + 1)
        if nul <= space + 1 or nul + 21 > len(content):
            raise ScenarioError("repo snapshot contains a malformed tree object")
        try:
            name = content[space + 1 : nul].decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ScenarioError("repo snapshot contains an unsafe tree entry name") from exc
        if name in (".", "..") or "/" in name or _forbidden_repo_name(name):
            raise ScenarioError("repo snapshot history contains a forbidden tree entry")
        child = content[nul + 1 : nul + 21].hex()
        if child not in object_ids:
            raise ScenarioError("repo snapshot git object graph is incomplete")
        index = nul + 21


def _tree_references(content: bytes) -> list[str]:
    refs: list[str] = []
    index = 0
    while index < len(content):
        space = content.find(b" ", index)
        if space <= index:
            raise ScenarioError("embedded repository contains a malformed tree object")
        nul = content.find(b"\x00", space + 1)
        if nul <= space + 1 or nul + 21 > len(content):
            raise ScenarioError("embedded repository contains a malformed tree object")
        refs.append(content[nul + 1 : nul + 21].hex())
        index = nul + 21
    return refs


def _commit_references(content: bytes) -> list[str]:
    if not content.startswith(b"tree "):
        raise ScenarioError("embedded repository contains a malformed commit object")
    refs: list[str] = []
    for line in content.split(b"\n"):
        if line.startswith(b"tree ") or line.startswith(b"parent "):
            refs.append(line.split(b" ", 1)[1].decode("ascii", errors="ignore"))
    return refs


def _validate_repo_object(
    entry: object,
    object_ids: set[str],
    extra_secret_values: Sequence[str],
) -> tuple[str, str, bytes]:
    data = _mapping(entry, "embedded repository object")
    object_type = _require_string(data.get("type"), "embedded repository object type")
    if object_type not in _OBJECT_TYPES:
        raise ScenarioError("embedded repository contains an unsupported git object")
    oid = _require_string(data.get("oid"), "embedded repository object id")
    if not _SHA1_RE.fullmatch(oid):
        raise ScenarioError("embedded repository object id is invalid")
    content_text = _require_string(data.get("content_b64"), "embedded repository object content", allow_empty=True)
    try:
        content = base64.b64decode(content_text.encode("ascii"), validate=True)
    except (ValueError, UnicodeEncodeError, binascii.Error) as exc:
        raise ScenarioError("embedded repository object content is invalid") from exc
    digest = hashlib.sha1(f"{object_type} {len(content)}\0".encode("ascii") + content).hexdigest()
    if digest != oid:
        raise ScenarioError("embedded repository object hash mismatch")
    if _private_issue(content, extra_secret_values):
        raise ScenarioError("embedded repository object contains private data")
    if object_type == "tree":
        _parse_tree_object(content, object_ids)
    elif object_type == "commit":
        lines = content.split(b"\n")
        if not lines or not lines[0].startswith(b"tree "):
            raise ScenarioError("embedded repository contains a malformed commit object")
        for line in lines:
            if line.startswith(b"tree ") or line.startswith(b"parent "):
                oid_part = line.split(b" ", 1)[1].decode("ascii", errors="ignore")
                if not _SHA1_RE.fullmatch(oid_part) or oid_part not in object_ids:
                    raise ScenarioError("embedded repository git object graph is incomplete")
    return object_type, oid, content


def embed_repo(
    repo_dir: Path,
    *,
    env_home: Path,
    extra_secret_values: Sequence[str] = (),
) -> dict[str, object]:
    source = Path(repo_dir)
    files: list[dict[str, object]] = []
    dirs: list[str] = []
    for path in sorted(source.rglob("*")):
        rel_path = path.relative_to(source)
        if rel_path.parts and rel_path.parts[0] == ".git":
            continue
        rel = rel_path.as_posix()
        if path.is_symlink():
            raise ScenarioError("repo snapshot must not contain symlinks")
        if _private_issue(rel.encode("utf-8"), extra_secret_values):
            raise ScenarioError("repo snapshot path contains private data")
        reason = _repo_path_reason(rel, is_dir=path.is_dir())
        if reason is not None:
            raise ScenarioError(f"repo snapshot {reason}: {_safe_label(rel)}")
        if path.is_dir():
            dirs.append(rel)
            continue
        if not path.is_file():
            raise ScenarioError("repo snapshot must contain only regular files and directories")
        info = path.lstat()
        if stat.S_ISREG(info.st_mode) and info.st_nlink > 1:
            raise ScenarioError(f"repo snapshot contains a hardlink: {_safe_label(rel)}")
        data = path.read_bytes()
        if _private_issue(data, extra_secret_values):
            raise ScenarioError("repo snapshot file contains private data")
        mode = stat.S_IMODE(info.st_mode)
        if mode <= 0 or mode & ~0o777:
            raise ScenarioError("repo snapshot file has unsupported permissions")
        files.append(
            {
                "path": rel,
                "mode": f"{mode:o}",
                "content_b64": base64.b64encode(data).decode("ascii"),
            }
        )
    entries = index_entries(source, env_home)
    normalized_entries: list[dict[str, object]] = []
    for entry in entries:
        rel = _safe_relative_path(entry.get("path"), "repo snapshot index path")
        if _private_issue(rel.encode("utf-8"), extra_secret_values):
            raise ScenarioError("repo snapshot index path contains private data")
        if rel.startswith(".git/") or ".git" in rel.split("/"):
            raise ScenarioError("repo snapshot index contains git metadata paths")
        parts = rel.split("/")
        if any(part in _FORBIDDEN_REPO_DIRS for part in parts) or _forbidden_repo_name(parts[-1]):
            raise ScenarioError("repo snapshot index contains a forbidden path")
        if entry.get("mode") not in _GIT_MODES:
            raise ScenarioError("repo snapshot index contains unsupported file modes")
        blob = entry.get("blob")
        if not isinstance(blob, str) or not _SHA1_RE.fullmatch(blob):
            raise ScenarioError("repo snapshot index contains an invalid object id")
        stage = entry.get("stage")
        if type(stage) is not int or stage < 0 or stage > 3:
            raise ScenarioError("repo snapshot index contains an invalid stage")
        normalized_entries.append({"mode": entry["mode"], "blob": blob, "stage": stage, "path": rel})
    head = _head_state(source, env_home)
    head_text = _head_text(head)
    head_bytes = head_text.encode("utf-8")
    _validate_git_head_privacy(head, head_bytes, extra_secret_values, label="repo snapshot .git/HEAD")
    files.append(
        {
            "path": ".git/HEAD",
            "mode": "644",
            "content_b64": base64.b64encode(head_bytes).decode("ascii"),
        }
    )
    files.sort(key=lambda item: str(item["path"]))
    dirs.sort()
    object_ids: set[str] = set()
    commit = head.get("commit")
    if isinstance(commit, str):
        object_ids.add(commit)
        rev_list = git_run(source, ["rev-list", "--objects", "HEAD"], env_home=env_home)
        if rev_list.returncode != 0:
            raise ScenarioError("repo snapshot HEAD history cannot be read")
        for line in rev_list.stdout.splitlines():
            if line.strip():
                object_ids.add(line.split()[0])
    for entry in normalized_entries:
        object_ids.add(str(entry["blob"]))
    objects: list[dict[str, object]] = []
    for oid in sorted(object_ids):
        type_bytes = _git_bytes(source, ["cat-file", "-t", oid], env_home)
        try:
            object_type = type_bytes.decode("ascii").strip()
        except UnicodeDecodeError as exc:
            raise ScenarioError("repo snapshot git object type is invalid") from exc
        if object_type not in _OBJECT_TYPES:
            raise ScenarioError("repo snapshot contains an unsupported git object")
        content = _git_bytes(source, ["cat-file", object_type, oid], env_home)
        digest = hashlib.sha1(f"{object_type} {len(content)}\0".encode("ascii") + content).hexdigest()
        if digest != oid:
            raise ScenarioError("repo snapshot git object hash mismatch")
        if _private_issue(content, extra_secret_values):
            raise ScenarioError("repo snapshot git history contains private data")
        if object_type == "tree":
            _parse_tree_object(content, object_ids)
        elif object_type == "commit":
            lines = content.split(b"\n")
            if not lines or not lines[0].startswith(b"tree "):
                raise ScenarioError("repo snapshot contains a malformed commit object")
            for raw_line in lines:
                if raw_line.startswith(b"tree ") or raw_line.startswith(b"parent "):
                    linked = raw_line.split(b" ", 1)[1].decode("ascii", errors="ignore")
                    if not _SHA1_RE.fullmatch(linked) or linked not in object_ids:
                        raise ScenarioError("repo snapshot git object graph is incomplete")
        objects.append(
            {
                "type": object_type,
                "oid": oid,
                "content_b64": base64.b64encode(content).decode("ascii"),
            }
        )
    if isinstance(commit, str) and not any(item["oid"] == commit for item in objects):
        raise ScenarioError("repo snapshot HEAD object is missing")
    return {
        "format": REPO_FIXTURE_FORMAT,
        "schema_version": EMBEDDED_INPUTS_VERSION,
        "files": files,
        "dirs": dirs,
        "git": {
            "head": head,
            "objects": objects,
            "index_entries": normalized_entries,
        },
    }


def _validate_repo_embedded(embedded: object) -> dict[str, Any]:
    data = _mapping(embedded, "embedded repository")
    if data.get("schema_version") != EMBEDDED_INPUTS_VERSION or data.get("format") != REPO_FIXTURE_FORMAT:
        raise ScenarioError("embedded repository format is unsupported")
    return data


def validate_embedded_repo(
    embedded: object,
    expected_initial: object,
    *,
    extra_secret_values: Sequence[str] = (),
) -> None:
    data = _validate_repo_embedded(embedded)
    expected = _mapping(expected_initial, "record initial project state")
    files, dirs = _decode_tree(data, "repository")
    if any(".git" in directory.split("/") for directory in dirs):
        raise ScenarioError("embedded repository must not contain arbitrary git directories")
    git_paths = [path for path in files if path.startswith(".git/") or ".git" in path.split("/")]
    if git_paths != [".git/HEAD"]:
        raise ScenarioError("embedded repository may only carry .git/HEAD as git metadata")
    if ".git/HEAD" not in files:
        raise ScenarioError("embedded repository is missing .git/HEAD")
    for directory in dirs:
        if _private_issue(directory.encode("utf-8"), extra_secret_values):
            raise ScenarioError("embedded repository path contains private data")
        reason = _repo_path_reason(directory, is_dir=True)
        if reason is not None:
            raise ScenarioError(f"embedded repository {reason}: {_safe_label(directory)}")
    for rel in sorted(files):
        if rel == ".git/HEAD":
            continue
        if _private_issue(rel.encode("utf-8"), extra_secret_values):
            raise ScenarioError("embedded repository path contains private data")
        reason = _repo_path_reason(rel, is_dir=False)
        if reason is not None:
            raise ScenarioError(f"embedded repository {reason}: {_safe_label(rel)}")
        if _private_issue(files[rel][1], extra_secret_values):
            raise ScenarioError(f"embedded repository file contains private data: {_safe_label(rel)}")
    git_data = _mapping(data.get("git"), "embedded repository git state")
    head = _mapping(git_data.get("head"), "embedded repository git head")
    commit = head.get("commit")
    ref = head.get("ref")
    if commit is not None and (not isinstance(commit, str) or not _SHA1_RE.fullmatch(commit)):
        raise ScenarioError("embedded repository head commit is invalid")
    if ref is not None and (not isinstance(ref, str) or not _safe_head_ref(ref)):
        raise ScenarioError("embedded repository head ref is invalid")
    if commit is None and ref is None:
        raise ScenarioError("embedded repository head is invalid")
    expected_head_text = _head_text({"commit": commit, "ref": ref})
    expected_head_bytes = expected_head_text.encode("utf-8")
    if files[".git/HEAD"][1] != expected_head_bytes:
        raise ScenarioError("embedded repository .git/HEAD differs from its git state")
    _validate_git_head_privacy(head, expected_head_bytes, extra_secret_values, label="embedded repository .git/HEAD")
    raw_objects = git_data.get("objects")
    if not isinstance(raw_objects, list):
        raise ScenarioError("embedded repository objects are invalid")
    object_ids: set[str] = set()
    for item in raw_objects:
        entry = _mapping(item, "embedded repository object")
        oid = _require_string(entry.get("oid"), "embedded repository object id")
        if not _SHA1_RE.fullmatch(oid) or oid in object_ids:
            raise ScenarioError("embedded repository object id is invalid")
        object_ids.add(oid)
    parsed_objects: dict[str, tuple[str, bytes]] = {}
    for item in raw_objects:
        object_type, oid, content = _validate_repo_object(item, object_ids, extra_secret_values)
        parsed_objects[oid] = (object_type, content)
    if isinstance(commit, str) and parsed_objects.get(commit, ("", b""))[0] != "commit":
        raise ScenarioError("embedded repository head commit object is missing")
    reachable: set[str] = set()
    queue: list[str] = []
    if isinstance(commit, str):
        reachable.add(commit)
        queue.append(commit)
    raw_index = git_data.get("index_entries")
    if not isinstance(raw_index, list):
        raise ScenarioError("embedded repository index entries are invalid")
    index: list[dict[str, object]] = []
    seen_index: set[tuple[str, int]] = set()
    for item in raw_index:
        entry = _mapping(item, "embedded repository index entry")
        mode = _require_string(entry.get("mode"), "embedded repository index mode")
        if mode not in _GIT_MODES:
            raise ScenarioError("embedded repository index mode is invalid")
        blob = _require_string(entry.get("blob"), "embedded repository index blob")
        if not _SHA1_RE.fullmatch(blob):
            raise ScenarioError("embedded repository index blob is invalid")
        stage = entry.get("stage")
        if type(stage) is not int or stage < 0 or stage > 3:
            raise ScenarioError("embedded repository index stage is invalid")
        rel = _safe_relative_path(entry.get("path"), "embedded repository index path")
        if _private_issue(rel.encode("utf-8"), extra_secret_values):
            raise ScenarioError("embedded repository index path contains private data")
        if rel.startswith(".git/") or ".git" in rel.split("/"):
            raise ScenarioError("embedded repository index contains git metadata paths")
        parts = rel.split("/")
        if any(part in _FORBIDDEN_REPO_DIRS for part in parts) or _forbidden_repo_name(parts[-1]):
            raise ScenarioError("embedded repository index contains a forbidden path")
        key = (rel, stage)
        if key in seen_index:
            raise ScenarioError("embedded repository index contains duplicate entries")
        seen_index.add(key)
        if blob not in object_ids or parsed_objects[blob][0] != "blob":
            raise ScenarioError("embedded repository index blob object is missing")
        index.append({"mode": mode, "blob": blob, "stage": stage, "path": rel})
    index.sort(key=lambda item: (str(item["path"]), int(str(item["stage"]))))
    for entry in index:
        blob = str(entry["blob"])
        if blob not in reachable:
            reachable.add(blob)
            queue.append(blob)
    while queue:
        oid = queue.pop()
        parsed = parsed_objects.get(oid)
        if parsed is None:
            raise ScenarioError("embedded repository git object graph is incomplete")
        object_type, content = parsed
        if object_type == "commit":
            refs = _commit_references(content)
        elif object_type == "tree":
            refs = _tree_references(content)
        else:
            refs = []
        for linked in refs:
            if linked not in parsed_objects:
                raise ScenarioError("embedded repository git object graph is incomplete")
            if linked not in reachable:
                reachable.add(linked)
                queue.append(linked)
    if reachable != set(parsed_objects):
        raise ScenarioError("embedded repository contains unreachable git objects")
    worktree_files: list[dict[str, object]] = []
    for rel in sorted(files):
        if rel == ".git/HEAD":
            continue
        file_mode, content = files[rel]
        worktree_files.append(
            {
                "path": rel,
                "kind": "file",
                "mode": f"{file_mode:o}",
                "sha256": _sha256_bytes(content),
                "size": len(content),
            }
        )
    if canonical_json_sha256(worktree_files) != expected.get("worktree_sha256"):
        raise ScenarioError("embedded repository worktree does not match the recorded project state")
    if expected.get("files") != worktree_files:
        raise ScenarioError("embedded repository files do not match the recorded project state")
    if expected.get("head") != commit:
        raise ScenarioError("embedded repository HEAD differs from the recorded project state")
    if expected.get("head_ref") != ref:
        raise ScenarioError("embedded repository HEAD ref differs from the recorded project state")
    if expected.get("index_entries") != index:
        raise ScenarioError("embedded repository index differs from the recorded project state")
    if canonical_json_sha256(index) != expected.get("index_sha256"):
        raise ScenarioError("embedded repository index digest differs from the recorded project state")


def materialize_repo(
    embedded: Mapping[str, object],
    destination: Path,
    *,
    env_home: Path,
) -> None:
    data = _validate_repo_embedded(embedded)
    files, dirs = _decode_tree(data, "repository")
    git_paths = [path for path in files if path.startswith(".git/") or ".git" in path.split("/")]
    if git_paths != [".git/HEAD"]:
        raise ScenarioError("embedded repository may only carry .git/HEAD as git metadata")
    _materialize_tree_entries(destination, files, dirs)
    git_data = _mapping(data.get("git"), "embedded repository git state")
    head = _mapping(git_data.get("head"), "embedded repository git head")
    commit = head.get("commit")
    ref = head.get("ref")
    if isinstance(ref, str) and isinstance(commit, str):
        ref_path = destination / ".git" / Path(*ref.split("/"))
        ref_path.parent.mkdir(parents=True, exist_ok=True)
        ref_path.write_text(f"{commit}\n", encoding="utf-8")
    raw_objects = git_data.get("objects")
    if not isinstance(raw_objects, list):
        raise ScenarioError("embedded repository objects are invalid")
    for item in raw_objects:
        entry = _mapping(item, "embedded repository object")
        object_type = _require_string(entry.get("type"), "embedded repository object type")
        oid = _require_string(entry.get("oid"), "embedded repository object id")
        content_text = _require_string(entry.get("content_b64"), "embedded repository object content", allow_empty=True)
        content = base64.b64decode(content_text.encode("ascii"), validate=True)
        payload = zlib.compress(f"{object_type} {len(content)}\0".encode("ascii") + content)
        object_path = destination / ".git" / "objects" / oid[:2] / oid[2:]
        object_path.parent.mkdir(parents=True, exist_ok=True)
        if object_path.exists() or object_path.is_symlink():
            raise ScenarioError("embedded repository object already exists")
        object_path.write_bytes(payload)
        os.chmod(object_path, 0o444)
    raw_index = git_data.get("index_entries")
    if not isinstance(raw_index, list):
        raise ScenarioError("embedded repository index entries are invalid")
    if raw_index:
        lines = []
        for item in raw_index:
            entry = _mapping(item, "embedded repository index entry")
            lines.append(
                f"{_require_string(entry.get('mode'), 'index mode')} "
                f"{_require_string(entry.get('blob'), 'index blob')} "
                f"{entry.get('stage')}\t{_require_string(entry.get('path'), 'index path')}\0"
            )
        result = git_run(
            destination,
            ["update-index", "-z", "--index-info"],
            env_home=env_home,
            input_text="".join(lines),
        )
        if result.returncode != 0:
            raise ScenarioError("embedded repository index cannot be restored")
