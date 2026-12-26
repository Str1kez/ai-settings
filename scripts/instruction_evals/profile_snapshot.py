"""Safe, reproducible snapshot of the host OpenCode profile.

The snapshot is the only way the sandbox receives the user's global profile:
it reads the host config, flat global AGENTS.md, agent files and skills, then
writes a sanitized copy whose hashes, differences and exclusions are recorded
in a manifest. The host home is never mounted, auth is never read, and raw
headers, tokens, host paths, plugins and MCP servers do not enter the snapshot.
"""

from __future__ import annotations

import copy
import hashlib
import json
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any
from urllib.parse import urlsplit

SNAPSHOT_SCHEMA_VERSION = 1
SNAPSHOT_MANIFEST = "manifest.json"
SNAPSHOT_HOME_REL = Path("home/.config/opencode")
ALLOWED_SECRET_ENV = frozenset({"OPENCODE_PROVIDER_KEY", "EVAL_PROVIDER_KEY"})
SNAPSHOT_MANIFEST_VERSION = 1

_ENV_REF_RE = re.compile(r"\{env:([A-Za-z_][A-Za-z0-9_]*)\}")
_FILE_REF_RE = re.compile(r"\{file:")
_SECRET_KEY_RE = re.compile(
    r"(?i)^(api[_-]?key|access[_-]?token|auth[_-]?token|bearer[_-]?token|token|secret|"
    r"client[_-]?secret|password|passwd|credentials?|authorization|cookie|set-cookie)$"
)
_SAFE_TOP_ALLOW_ACTIONS = frozenset(
    {"shell", "read", "edit", "glob", "grep", "subagent", "skill", "question", "webfetch", "websearch"}
)
_SAFE_AGENT_ALLOW_ACTIONS = frozenset({"read", "grep", "glob", "skill", "edit"})
_FIXED_KEYS = ("shell", "update", "share")
_IMPORTED_KEYS = ("model", "default_agent", "agents", "providers", "compaction", "experimental")
_KNOWN_HOST_KEYS = frozenset({"permissions", *_IMPORTED_KEYS, *_FIXED_KEYS, "$schema", "mcp", "plugins"})

_DROP = object()


class ProfileSnapshotError(ValueError):
    """The host profile could not be imported or the snapshot is invalid."""


def canonical_json_sha256(value: object) -> str:
    text = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _strip_jsonc_comments(text: str) -> str:
    out: list[str] = []
    i = 0
    length = len(text)
    in_string = False
    escaped = False
    while i < length:
        char = text[i]
        if in_string:
            out.append(char)
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
            i += 1
            continue
        if char == '"':
            in_string = True
            out.append(char)
            i += 1
            continue
        if char == "/" and i + 1 < length and text[i + 1] == "/":
            i += 2
            while i < length and text[i] != "\n":
                i += 1
            continue
        if char == "/" and i + 1 < length and text[i + 1] == "*":
            i += 2
            closed = False
            while i + 1 < length:
                if text[i] == "*" and text[i + 1] == "/":
                    i += 2
                    closed = True
                    break
                if text[i] == "\n":
                    out.append("\n")
                i += 1
            if not closed:
                raise ProfileSnapshotError("invalid JSONC config: unterminated block comment")
            continue
        out.append(char)
        i += 1
    return "".join(out)


def _strip_trailing_commas(text: str) -> str:
    out: list[str] = []
    in_string = False
    escaped = False
    length = len(text)
    for i, char in enumerate(text):
        if in_string:
            out.append(char)
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
            continue
        if char == '"':
            in_string = True
            out.append(char)
            continue
        if char == ",":
            j = i + 1
            while j < length and text[j] in " \t\r\n":
                j += 1
            if j < length and text[j] in "}]":
                continue
        out.append(char)
    return "".join(out)


def loads_jsonc(text: str) -> object:
    if text.startswith("\ufeff"):
        text = text[1:]
    cleaned = _strip_trailing_commas(_strip_jsonc_comments(text))
    try:
        return json.loads(cleaned)
    except json.JSONDecodeError as exc:
        raise ProfileSnapshotError(f"invalid JSONC config (line {exc.lineno}, column {exc.colno})") from None


@dataclass
class _SanitizeContext:
    allowed_env: frozenset[str]
    host_home: str
    differences: list[str] = field(default_factory=list)
    dropped_headers: list[str] = field(default_factory=list)
    dropped_secrets: list[str] = field(default_factory=list)
    dropped_env_refs: list[str] = field(default_factory=list)
    dropped_file_refs: list[str] = field(default_factory=list)
    dropped_host_paths: list[str] = field(default_factory=list)
    excluded_config_keys: list[str] = field(default_factory=list)
    excluded_plugins: list[dict[str, object]] = field(default_factory=list)
    excluded_mcp_servers: list[str] = field(default_factory=list)

    def note(self, text: str) -> None:
        if text not in self.differences:
            self.differences.append(text)


def _approved_env_ref(value: object, allowed_env: frozenset[str]) -> str | None:
    if not isinstance(value, str):
        return None
    match = _ENV_REF_RE.fullmatch(value)
    if match is None or match.group(1) not in allowed_env:
        return None
    return value


def _sanitize_value(value: object, path: str, ctx: _SanitizeContext) -> object:
    if isinstance(value, Mapping):
        result: dict[str, object] = {}
        for raw_key, child in value.items():
            key = str(raw_key)
            child_path = f"{path}.{key}" if path else key
            if key == "headers":
                count = len(child) if isinstance(child, Mapping) else 1
                ctx.dropped_headers.append(child_path)
                ctx.note(f"raw headers excluded: {child_path} ({count})")
                continue
            if key == "env":
                if isinstance(child, list):
                    kept = [item for item in child if isinstance(item, str) and item in ctx.allowed_env]
                    if len(kept) != len(child):
                        ctx.dropped_env_refs.append(child_path)
                        ctx.note(f"unapproved env names excluded: {child_path}")
                    if kept:
                        result[key] = kept
                    continue
                if isinstance(child, str):
                    if child in ctx.allowed_env:
                        result[key] = child
                    else:
                        ctx.dropped_env_refs.append(child_path)
                        ctx.note(f"unapproved env names excluded: {child_path}")
                    continue
            if _SECRET_KEY_RE.match(key):
                approved = _approved_env_ref(child, ctx.allowed_env)
                if approved is None:
                    ctx.dropped_secrets.append(child_path)
                    ctx.note(f"secret value excluded: {child_path}")
                    continue
                result[key] = approved
                continue
            sanitized = _sanitize_value(child, child_path, ctx)
            if sanitized is _DROP:
                continue
            result[key] = sanitized
        return result
    if isinstance(value, str):
        if _FILE_REF_RE.search(value):
            ctx.dropped_file_refs.append(path)
            ctx.note(f"file reference excluded: {path}")
            return _DROP
        env_names = _ENV_REF_RE.findall(value)
        if any(name not in ctx.allowed_env for name in env_names):
            ctx.dropped_env_refs.append(path)
            ctx.note(f"unapproved env reference excluded: {path}")
            return _DROP
        if ctx.host_home and ctx.host_home in value:
            ctx.dropped_host_paths.append(path)
            ctx.note(f"host path excluded: {path}")
            return _DROP
        if re.match(r"^https?://", value):
            parts = urlsplit(value)
            if parts.username is not None or parts.password is not None:
                ctx.dropped_secrets.append(path)
                ctx.note(f"URL credentials excluded: {path}")
                return _DROP
        return value
    if isinstance(value, list):
        items: list[object] = []
        for index, item in enumerate(value):
            sanitized_item = _sanitize_value(item, f"{path}[{index}]", ctx)
            if sanitized_item is not _DROP:
                items.append(sanitized_item)
        return items
    return value


def _validate_rule(rule: object, path: str) -> dict[str, str]:
    if not isinstance(rule, Mapping):
        raise ProfileSnapshotError(f"{path}: permission rule must be an object")
    allowed_fields = {"action", "resource", "effect"}
    extra = sorted(str(key) for key in rule if str(key) not in allowed_fields)
    if extra:
        raise ProfileSnapshotError(f"{path}: unsupported permission fields: {', '.join(extra)}")
    action = rule.get("action")
    resource = rule.get("resource")
    effect = rule.get("effect")
    if not isinstance(action, str) or not action:
        raise ProfileSnapshotError(f"{path}: permission action must be a non-empty string")
    if not isinstance(resource, str) or not resource:
        raise ProfileSnapshotError(f"{path}: permission resource must be a non-empty string")
    if effect not in {"allow", "ask", "deny"}:
        raise ProfileSnapshotError(f"{path}: permission effect must be allow, ask or deny")
    return {"action": action, "resource": resource, "effect": str(effect)}


def _validate_allow_rule(rule: Mapping[str, str], path: str, *, agent: bool) -> None:
    action = rule["action"]
    resource = rule["resource"]
    if agent:
        if action not in _SAFE_AGENT_ALLOW_ACTIONS:
            raise ProfileSnapshotError(f"{path}: allow rule for {action!r} could weaken sandbox isolation in an agent")
        return
    if action == "external_directory" or "*" in action or "?" in action:
        raise ProfileSnapshotError(f"{path}: allow rule cannot target {action!r} in the sandbox")
    if action not in _SAFE_TOP_ALLOW_ACTIONS:
        raise ProfileSnapshotError(f"{path}: allow rule for {action!r} is not allowed in the sandbox")
    if action == "shell" and re.match(r"^[A-Za-z0-9_./-]+", resource) is None:
        raise ProfileSnapshotError(f"{path}: shell allow rule must start with a literal command")


def _validate_permission_list(raw: object, path: str, *, allow_safe: bool) -> list[dict[str, str]]:
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise ProfileSnapshotError(f"{path}: permissions must be a list")
    rules: list[dict[str, str]] = []
    for index, item in enumerate(raw):
        rule = _validate_rule(item, f"{path}[{index}]")
        if rule["effect"] == "allow" and allow_safe:
            _validate_allow_rule(rule, f"{path}[{index}]", agent=False)
        rules.append(rule)
    return rules


def _validate_agent_permissions(raw: object, path: str) -> list[dict[str, str]]:
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise ProfileSnapshotError(f"{path}: permissions must be a list")
    rules: list[dict[str, str]] = []
    for index, item in enumerate(raw):
        rule = _validate_rule(item, f"{path}[{index}]")
        if rule["effect"] == "allow":
            _validate_allow_rule(rule, f"{path}[{index}]", agent=True)
        rules.append(rule)
    return rules


def _merge_permissions(base_permissions: object, host_permissions: list[dict[str, str]]) -> list[dict[str, str]]:
    if not isinstance(base_permissions, list):
        raise ProfileSnapshotError("base profile has no permission list")
    base_rules = [_validate_rule(rule, f"base.permissions[{index}]") for index, rule in enumerate(base_permissions)]
    base_ask = [item for item in base_rules if item["effect"] == "ask"]
    base_deny = [item for item in base_rules if item["effect"] == "deny"]
    host_extra = [item for item in host_permissions if item not in base_deny]
    merged: list[dict[str, str]] = []
    for rule in base_ask + host_extra + base_deny:
        if rule not in merged:
            merged.append(rule)
    return merged


def _plugin_label(entry: object) -> tuple[str, bool]:
    package = entry
    if isinstance(entry, Mapping):
        package = entry.get("package") or entry.get("name") or ""
    if not isinstance(package, str):
        return "<plugin>", False
    name = package[1:] if package.startswith("-") else package
    classifier = "opencode-allow-classifier" in name
    if name.startswith(("/", "./", "../", "~", "file:")) or "\\" in name:
        return ("opencode-allow-classifier" if classifier else "<local plugin>", classifier)
    if classifier:
        return "opencode-allow-classifier", True
    return package or "<plugin>", False


def _exclude_plugins(raw: object, ctx: _SanitizeContext) -> None:
    entries = raw if isinstance(raw, list) else [raw]
    for entry in entries:
        label, classifier = _plugin_label(entry)
        ctx.excluded_plugins.append({"id": label, "classifier": classifier})
        reason = "plugin excluded (permission classifier)" if classifier else "plugin excluded"
        ctx.note(f"{reason}: {label}")


def _exclude_mcp(raw: object, ctx: _SanitizeContext) -> None:
    names: list[str] = []
    if isinstance(raw, Mapping):
        servers = raw.get("servers")
        source = servers if isinstance(servers, Mapping) else raw
        names = sorted(str(name) for name in source if str(name) not in {"timeout"})
    if not names:
        ctx.note("MCP configuration excluded")
    for name in names:
        ctx.note(f"MCP server excluded: {name} (connected service)")
    ctx.excluded_mcp_servers.extend(names)


def _agent_config_permissions(raw: object, path: str) -> None:
    if not isinstance(raw, Mapping):
        return
    for name, agent in raw.items():
        if isinstance(agent, Mapping) and "permissions" in agent:
            _validate_agent_permissions(agent["permissions"], f"{path}.{name}.permissions")


def sanitize_host_config(
    config: object,
    *,
    base_profile: Mapping[str, Any],
    allowed_env: frozenset[str],
    host_home: Path,
) -> tuple[dict[str, Any], list[str], dict[str, object]]:
    if not isinstance(config, Mapping):
        raise ProfileSnapshotError("host OpenCode config must be a JSON object")
    ctx = _SanitizeContext(
        allowed_env=allowed_env,
        host_home=str(host_home),
    )
    profile: dict[str, Any] = {}
    for key in _FIXED_KEYS:
        if key in base_profile:
            profile[key] = copy.deepcopy(base_profile[key])
            if key in config and config[key] != base_profile[key]:
                ctx.note(f"sandbox keeps fixed setting: {key}")
    host_permissions = _validate_permission_list(config.get("permissions"), "permissions", allow_safe=True)
    profile["permissions"] = _merge_permissions(base_profile.get("permissions"), host_permissions)
    for key in _IMPORTED_KEYS:
        if key not in config:
            continue
        if key == "agents":
            _agent_config_permissions(config[key], "agents")
        sanitized = _sanitize_value(config[key], key, ctx)
        if sanitized is not _DROP:
            if key == "agents" and isinstance(sanitized, dict):
                _agent_config_permissions(sanitized, "agents")
            profile[key] = sanitized
    for key in sorted(config):
        if key in _KNOWN_HOST_KEYS:
            continue
        ctx.excluded_config_keys.append(key)
        ctx.note(f"config key excluded: {key}")
    if "$schema" in config:
        ctx.excluded_config_keys.append("$schema")
        ctx.note("config key excluded: $schema")
    if "plugins" in config:
        _exclude_plugins(config["plugins"], ctx)
        ctx.excluded_config_keys.append("plugins")
    if "mcp" in config:
        _exclude_mcp(config["mcp"], ctx)
        ctx.excluded_config_keys.append("mcp")
    excluded: dict[str, object] = {
        "config_keys": sorted(set(ctx.excluded_config_keys)),
        "plugins": sorted(ctx.excluded_plugins, key=lambda item: (str(item["id"]), bool(item["classifier"]))),
        "mcp_servers": sorted(set(ctx.excluded_mcp_servers)),
        "headers": sorted(set(ctx.dropped_headers)),
        "secrets": sorted(set(ctx.dropped_secrets)),
        "env_refs": sorted(set(ctx.dropped_env_refs)),
        "file_refs": sorted(set(ctx.dropped_file_refs)),
        "host_paths": sorted(set(ctx.dropped_host_paths)),
    }
    return profile, sorted(set(ctx.differences)), excluded


def validate_snapshot_profile(profile: Mapping[str, Any]) -> None:
    blocked = [key for key in ("plugins", "plugin", "permission", "policies", "mcp") if key in profile]
    if blocked:
        raise ProfileSnapshotError(f"snapshot profile contains forbidden keys: {', '.join(blocked)}")
    if "permissions" in profile:
        rules = _validate_permission_list(profile["permissions"], "snapshot.permissions", allow_safe=True)
        if not any(rule["effect"] in {"ask", "deny"} for rule in rules):
            raise ProfileSnapshotError("snapshot profile permissions lost sandbox restrictions")


def _validate_frontmatter_permissions(text: str, label: str) -> None:
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return
    end = next((index for index in range(1, len(lines)) if lines[index].strip() == "---"), None)
    if end is None:
        raise ProfileSnapshotError(f"{label}: unterminated frontmatter")
    frontmatter = lines[1:end]
    start = next(
        (index for index, line in enumerate(frontmatter) if re.match(r"^permissions\s*:", line)),
        None,
    )
    if start is None:
        return
    remainder = frontmatter[start].split(":", 1)[1].strip()
    if remainder == "[]":
        return
    if remainder:
        raise ProfileSnapshotError(f"{label}: unsupported agent permissions format")
    entries: list[dict[str, str]] = []
    current: dict[str, str] | None = None
    for line in frontmatter[start + 1 :]:
        stripped = line.strip()
        if line and not line[0].isspace() and not stripped.startswith("-"):
            break
        if not stripped or stripped.startswith("#"):
            continue
        if stripped.startswith("- "):
            if current is not None:
                entries.append(current)
            current = {}
            item = stripped[2:].strip()
            if item:
                _parse_frontmatter_kv(item, current, label)
        elif current is not None:
            _parse_frontmatter_kv(stripped, current, label)
    if current is not None:
        entries.append(current)
    if not entries:
        raise ProfileSnapshotError(f"{label}: cannot verify agent permissions")
    _validate_agent_permissions(entries, f"{label}.permissions")


def _parse_frontmatter_kv(line: str, target: dict[str, str], label: str) -> None:
    if ":" not in line:
        raise ProfileSnapshotError(f"{label}: invalid agent permission entry")
    key, raw = line.split(":", 1)
    value = raw.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in {'"', "'"}:
        value = value[1:-1]
    target[key.strip()] = value


def _read_host_config(host_config_dir: Path) -> dict[str, Any]:
    candidates = (host_config_dir / "opencode.jsonc", host_config_dir / "opencode.json")
    path = next((candidate for candidate in candidates if candidate.is_file()), None)
    if path is None:
        raise ProfileSnapshotError("host OpenCode config not found (opencode.jsonc or opencode.json)")
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ProfileSnapshotError("cannot read host OpenCode config") from exc
    parsed = loads_jsonc(text)
    if not isinstance(parsed, Mapping):
        raise ProfileSnapshotError("host OpenCode config must be a JSON object")
    return {str(key): value for key, value in parsed.items()}


def _collect_agent_files(config_dir: Path, host_home: Path, ctx_names: list[str]) -> dict[str, bytes]:
    agents_dir = config_dir / "agents"
    files: dict[str, bytes] = {}
    if not agents_dir.is_dir():
        return files
    host_prefix = str(host_home)
    for entry in sorted(agents_dir.iterdir(), key=lambda item: item.name):
        if entry.name.startswith(".") or entry.suffix != ".md":
            continue
        resolved = entry.resolve()
        if not resolved.is_file():
            continue
        try:
            data = resolved.read_bytes()
            text = data.decode("utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            raise ProfileSnapshotError(f"agent file cannot be read: {entry.name}") from exc
        if host_prefix and host_prefix in text:
            raise ProfileSnapshotError(f"agent {entry.stem}: contains a host path")
        _validate_frontmatter_permissions(text, f"agent {entry.stem}")
        files[f"agents/{entry.name}"] = data
        ctx_names.append(entry.stem)
    return files


def _collect_skill_files(config_dir: Path, host_home: Path) -> tuple[dict[str, bytes], list[str]]:
    files: dict[str, bytes] = {}
    names: list[str] = []
    sources = (host_home / ".agents" / "skills", config_dir / "skills")
    for source in sources:
        if not source.is_dir():
            continue
        for entry in sorted(source.iterdir(), key=lambda item: item.name):
            if entry.name.startswith(".") or entry.name == "node_modules":
                continue
            resolved = entry.resolve()
            if entry.suffix == ".md" and resolved.is_file():
                identifier = entry.stem
                data = _read_skill_file(resolved, entry.name)
                prefix = f"skills/{entry.name}"
                files[prefix] = data
                names.append(identifier)
                continue
            if not resolved.is_dir():
                continue
            if not (resolved / "SKILL.md").is_file():
                continue
            identifier = entry.name
            names.append(identifier)
            for path in sorted(resolved.rglob("*"), key=lambda item: item.as_posix()):
                rel = path.relative_to(resolved)
                if any(part.startswith(".") or part == "node_modules" for part in rel.parts):
                    continue
                if path.is_symlink():
                    raise ProfileSnapshotError(f"skill {identifier}: nested symlink is not supported")
                if path.is_file():
                    data = _read_skill_file(path, f"{identifier}/{rel.as_posix()}")
                    files[f"skills/{identifier}/{rel.as_posix()}"] = data
    return files, sorted(set(names))


def _read_skill_file(path: Path, label: str) -> bytes:
    try:
        return path.read_bytes()
    except OSError as exc:
        raise ProfileSnapshotError(f"skill file cannot be read: {label}") from exc


def _check_snapshot_destination(destination: Path, host_home: Path) -> Path:
    resolved = destination.resolve()
    if resolved.exists() and (not resolved.is_dir() or any(resolved.iterdir())):
        raise ProfileSnapshotError(f"snapshot destination must be new or empty: {destination}")
    if resolved == host_home.resolve() or host_home.resolve() in (resolved, *resolved.parents):
        raise ProfileSnapshotError("snapshot destination must be outside the host home directory")
    resolved_home = host_home.resolve()
    if resolved == resolved_home or resolved in resolved_home.parents:
        raise ProfileSnapshotError("snapshot destination must not contain the host home")
    for candidate in (resolved, *resolved.parents):
        if (candidate / ".git").exists():
            raise ProfileSnapshotError("snapshot destination must be outside a Git repository")
    return resolved


def _manifest_digest(manifest: Mapping[str, Any]) -> str:
    without_digest = {key: value for key, value in manifest.items() if key != "digest"}
    return canonical_json_sha256(without_digest)


@dataclass(frozen=True)
class ProfileSnapshot:
    root: Path
    manifest: Mapping[str, Any]
    config_dir: Path
    profile: dict[str, Any]

    @property
    def digest(self) -> str:
        return str(self.manifest["digest"])

    @property
    def files(self) -> Mapping[str, str]:
        return {str(key): str(value) for key, value in self.manifest["files"].items()}

    @property
    def agents(self) -> tuple[str, ...]:
        return tuple(str(item) for item in self.manifest["agents"])

    @property
    def skills(self) -> tuple[str, ...]:
        return tuple(str(item) for item in self.manifest["skills"])

    @property
    def differences(self) -> tuple[str, ...]:
        return tuple(str(item) for item in self.manifest["differences"])

    @property
    def excluded(self) -> Mapping[str, Any]:
        value = self.manifest["excluded"]
        if not isinstance(value, Mapping):
            raise ProfileSnapshotError("snapshot manifest excluded section must be an object")
        return value

    def to_report_dict(self) -> dict[str, object]:
        return {
            "snapshot_digest": self.digest,
            "schema_version": self.manifest["schema_version"],
            "opencode_version": self.manifest["opencode_version"],
            "rules_sha256": self.manifest["rules_sha256"],
            "agents": list(self.agents),
            "skills": list(self.skills),
            "differences": list(self.differences),
            "excluded": copy.deepcopy(dict(self.excluded)),
        }


def import_host_profile(
    destination: Path,
    *,
    host_home: Path | None = None,
    base_profile: Mapping[str, Any],
    opencode_version: str,
    allowed_env: frozenset[str] = ALLOWED_SECRET_ENV,
) -> ProfileSnapshot:
    home = Path(host_home) if host_home is not None else Path.home()
    host_config_dir = home / ".config" / "opencode"
    target = _check_snapshot_destination(Path(destination), home)
    raw_config = _read_host_config(host_config_dir)
    rules_path = host_config_dir / "AGENTS.md"
    if not rules_path.is_file():
        raise ProfileSnapshotError("host global AGENTS.md not found")
    try:
        rules_bytes = rules_path.read_bytes()
        rules_text = rules_bytes.decode("utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise ProfileSnapshotError("cannot read host global AGENTS.md") from exc
    if not rules_text.strip():
        raise ProfileSnapshotError("host global AGENTS.md is empty")

    profile, differences, excluded = sanitize_host_config(
        raw_config,
        base_profile=base_profile,
        allowed_env=allowed_env,
        host_home=home,
    )
    validate_snapshot_profile(profile)
    agents: list[str] = []
    config_agents = profile.get("agents")
    if isinstance(config_agents, Mapping):
        agents.extend(str(name) for name in config_agents)
    files: dict[str, bytes] = {}
    files.update(_collect_agent_files(host_config_dir, home, agents))
    skill_files, skills = _collect_skill_files(host_config_dir, home)
    files.update(skill_files)
    files["opencode.json"] = (json.dumps(profile, indent=2, sort_keys=True, ensure_ascii=False) + "\n").encode("utf-8")
    files["AGENTS.md"] = rules_bytes

    manifest_files = {rel: _sha256_bytes(files[rel]) for rel in sorted(files)}
    manifest: dict[str, Any] = {
        "schema_version": SNAPSHOT_SCHEMA_VERSION,
        "opencode_version": opencode_version,
        "rules_sha256": manifest_files["AGENTS.md"],
        "profile_sha256": canonical_json_sha256(profile),
        "files": manifest_files,
        "agents": sorted(set(agents)),
        "skills": skills,
        "differences": differences,
        "excluded": excluded,
    }
    manifest["digest"] = _manifest_digest(manifest)

    config_dir = target / SNAPSHOT_HOME_REL
    config_dir.mkdir(parents=True, exist_ok=True)
    for rel in sorted(files):
        destination_path = config_dir / PurePosixPath(rel)
        destination_path.parent.mkdir(parents=True, exist_ok=True)
        destination_path.write_bytes(files[rel])
    (target / SNAPSHOT_MANIFEST).write_text(
        json.dumps(manifest, indent=2, sort_keys=True, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    return load_snapshot(target, expected_opencode_version=opencode_version)


def _validate_relative_path(rel: str) -> PurePosixPath:
    path = PurePosixPath(rel)
    if not rel or path.is_absolute() or ".." in path.parts or "\\" in rel:
        raise ProfileSnapshotError("snapshot manifest contains an unsafe file path")
    return path


def load_snapshot(root: Path, *, expected_opencode_version: str | None = None) -> ProfileSnapshot:
    root = Path(root)
    manifest_path = root / SNAPSHOT_MANIFEST
    try:
        manifest_data: object = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ProfileSnapshotError("cannot read profile snapshot manifest") from exc
    if not isinstance(manifest_data, Mapping):
        raise ProfileSnapshotError("profile snapshot manifest must be a JSON object")
    manifest = dict(manifest_data)
    digest = manifest.get("digest")
    if not isinstance(digest, str) or digest != _manifest_digest(manifest):
        raise ProfileSnapshotError("profile snapshot manifest digest mismatch")
    if manifest.get("schema_version") != SNAPSHOT_SCHEMA_VERSION:
        raise ProfileSnapshotError("unsupported profile snapshot schema version")
    version = manifest.get("opencode_version")
    if not isinstance(version, str) or not version:
        raise ProfileSnapshotError("profile snapshot has no OpenCode version")
    if expected_opencode_version is not None and version != expected_opencode_version:
        raise ProfileSnapshotError(
            f"profile snapshot OpenCode version {version} does not match image version {expected_opencode_version}"
        )
    raw_files = manifest.get("files")
    if not isinstance(raw_files, Mapping):
        raise ProfileSnapshotError("profile snapshot manifest has no files")
    files: dict[str, str] = {}
    for rel, sha in raw_files.items():
        _validate_relative_path(str(rel))
        if not isinstance(sha, str) or len(sha) != 64:
            raise ProfileSnapshotError(f"profile snapshot has an invalid hash for {rel}")
        files[str(rel)] = sha
    if "opencode.json" not in files or "AGENTS.md" not in files:
        raise ProfileSnapshotError("profile snapshot is missing opencode.json or AGENTS.md")
    config_dir = root / SNAPSHOT_HOME_REL
    if not config_dir.is_dir():
        raise ProfileSnapshotError("profile snapshot config directory is missing")
    actual: set[str] = set()
    for path in sorted(config_dir.rglob("*")):
        rel = path.relative_to(config_dir).as_posix()
        if path.is_symlink():
            raise ProfileSnapshotError(f"profile snapshot contains a symlink: {rel}")
        if path.is_file():
            actual.add(rel)
        elif not path.is_dir():
            raise ProfileSnapshotError(f"profile snapshot contains an unsupported entry: {rel}")
    if actual != set(files):
        missing = sorted(set(files) - actual)
        extra = sorted(actual - set(files))
        detail = f"missing={missing[:3]} extra={extra[:3]}"
        raise ProfileSnapshotError(f"profile snapshot files do not match manifest ({detail})")
    for rel, expected_sha in files.items():
        data = (config_dir / PurePosixPath(rel)).read_bytes()
        if _sha256_bytes(data) != expected_sha:
            raise ProfileSnapshotError(f"profile snapshot file hash mismatch: {rel}")
    if manifest.get("rules_sha256") != files["AGENTS.md"]:
        raise ProfileSnapshotError("profile snapshot rules hash mismatch")
    try:
        profile_data: object = json.loads((config_dir / "opencode.json").read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ProfileSnapshotError("profile snapshot opencode.json is invalid") from exc
    if not isinstance(profile_data, dict):
        raise ProfileSnapshotError("profile snapshot opencode.json must be a JSON object")
    profile = {str(key): value for key, value in profile_data.items()}
    if manifest.get("profile_sha256") != canonical_json_sha256(profile):
        raise ProfileSnapshotError("profile snapshot profile hash mismatch")
    validate_snapshot_profile(profile)
    agents = manifest.get("agents")
    skills = manifest.get("skills")
    differences = manifest.get("differences")
    excluded = manifest.get("excluded")
    if not isinstance(agents, list) or not all(isinstance(item, str) for item in agents):
        raise ProfileSnapshotError("profile snapshot agents list is invalid")
    if not isinstance(skills, list) or not all(isinstance(item, str) for item in skills):
        raise ProfileSnapshotError("profile snapshot skills list is invalid")
    if not isinstance(differences, list) or not all(isinstance(item, str) for item in differences):
        raise ProfileSnapshotError("profile snapshot differences list is invalid")
    if not isinstance(excluded, Mapping):
        raise ProfileSnapshotError("profile snapshot exclusions are invalid")
    return ProfileSnapshot(root=root, manifest=manifest, config_dir=config_dir, profile=profile)
