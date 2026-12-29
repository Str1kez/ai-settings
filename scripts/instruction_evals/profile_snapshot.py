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
import os
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any

SNAPSHOT_SCHEMA_VERSION = 1
SNAPSHOT_MANIFEST = "manifest.json"
SNAPSHOT_HOME_REL = Path("home/.config/opencode")
ALLOWED_SECRET_ENV = frozenset({"OPENCODE_PROVIDER_KEY", "EVAL_PROVIDER_KEY"})


def collect_secret_env(names: Sequence[str]) -> dict[str, str]:
    disallowed = sorted(set(names) - ALLOWED_SECRET_ENV)
    if disallowed:
        raise ProfileSnapshotError(f"secret env is not allowed: {', '.join(disallowed)}")
    values: dict[str, str] = {}
    for name in names:
        value = os.environ.get(name)
        if value is None:
            raise ProfileSnapshotError(f"secret env {name} is not set in this process")
        values[name] = value
    return values


SNAPSHOT_MANIFEST_VERSION = 1

_ENV_REF_RE = re.compile(r"\{env:([A-Za-z_][A-Za-z0-9_]*)\}")
_FILE_REF_RE = re.compile(r"\{file:")
_SECRET_KEY_NAMES = (
    r"api[_-]?key|access[_-]?token|auth[_-]?token|bearer[_-]?token|token|secret|"
    r"client[_-]?secret|password|passwd|credentials?|authorization|cookie|set-cookie"
)
_SECRET_KEY_RE = re.compile(rf"(?i)^(?:{_SECRET_KEY_NAMES})$")
_SAFE_TOP_ALLOW_ACTIONS = frozenset(
    {"shell", "read", "edit", "glob", "grep", "subagent", "skill", "question", "webfetch", "websearch"}
)
_SAFE_AGENT_ALLOW_ACTIONS = frozenset({"read", "grep", "glob", "skill", "edit"})
_FIXED_KEYS = ("shell", "update", "share")
_IMPORTED_KEYS = ("model", "default_agent", "agents", "providers", "compaction", "experimental")
_KNOWN_HOST_KEYS = frozenset({"permissions", *_IMPORTED_KEYS, *_FIXED_KEYS, "$schema", "mcp", "plugins"})
_PROFILE_KEYS = frozenset({*_FIXED_KEYS, "permissions", *_IMPORTED_KEYS})
_BLOCKED_PROFILE_KEYS = frozenset({"plugins", "plugin", "permission", "policies", "mcp"})
_RESTRICTED_PROFILE_KEYS = frozenset({*_BLOCKED_PROFILE_KEYS, "headers"})

_SAFE_SHELL_COMMANDS = frozenset(
    {
        "ls",
        "pwd",
        "cat",
        "head",
        "tail",
        "wc",
        "rg",
        "grep",
        "echo",
        "printf",
        "stat",
        "file",
        "basename",
        "dirname",
        "realpath",
        "true",
        "false",
        "date",
        "which",
        "type",
        "sort",
        "uniq",
        "cut",
        "tr",
        "diff",
        "cmp",
        "test",
    }
)
_SAFE_GIT_SUBCOMMANDS = frozenset(
    {
        "status",
        "diff",
        "log",
        "show",
        "branch",
        "add",
        "commit",
        "push",
        "fetch",
        "pull",
        "rev-parse",
        "ls-files",
        "grep",
        "blame",
        "describe",
        "tag",
        "stash",
        "checkout",
        "switch",
        "restore",
        "merge",
    }
)
_SAFE_PATH_USERS = frozenset(
    {
        "user",
        "username",
        "name",
        "you",
        "your",
        "yourname",
        "example",
        "sample",
        "placeholder",
        "test",
        "tester",
        "node",
        "root",
        "shared",
        "runner",
        "nobody",
    }
)
_PRIVATE_PATH_PATTERNS = (
    re.compile(r"(?<![A-Za-z0-9_.-])/(?:Users|home)/([A-Za-z0-9_.-]+)(?=[/\s'\"`]|$)"),
    re.compile(r"(?<![A-Za-z0-9_.-])/(?:private/)?var/folders/[^\s'\"`]+"),
    re.compile(r"(?<![A-Za-z0-9_.-])/tmp/pytest-[^\s'\"`]+"),
    re.compile(r"(?i)(?<![A-Za-z0-9_.-])[A-Za-z]:\\Users\\([A-Za-z0-9_.-]+)"),
)
_TOKEN_PATTERNS = (
    re.compile(r"(?<![A-Za-z0-9])sk-(?:proj-|ant-|live-|test-)?[A-Za-z0-9_-]{16,}"),
    re.compile(r"(?<![A-Za-z0-9])(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}"),
    re.compile(r"(?<![A-Za-z0-9])github_pat_[A-Za-z0-9_]{20,}"),
    re.compile(r"(?<![A-Za-z0-9])AKIA[0-9A-Z]{16}(?![A-Za-z0-9])"),
    re.compile(r"(?<![A-Za-z0-9])xox[baprs]-[A-Za-z0-9-]{10,}"),
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
    re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]{16,}"),
    re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}"),
    re.compile(
        r"(?i)(?<![A-Za-z0-9])(?:[A-Za-z0-9]+[-_])+(?:secret|token|password)(?:[-_][A-Za-z0-9]+)*(?![A-Za-z0-9])"
    ),
    re.compile(r"(?<![A-Za-z0-9])[A-Z0-9_-]*(?:SECRET|TOKEN|PASSWORD)[A-Z0-9_-]*(?![A-Za-z0-9])"),
)
_CREDENTIAL_ASSIGN_RE = re.compile(
    rf"""(?ix)
    (?<![A-Za-z0-9])
    (?P<quote>["']?)
    (?P<key>{_SECRET_KEY_NAMES})
    (?P=quote)
    (?![A-Za-z0-9])
    \s*
    (?<![=!<>:])
    (?P<op>[:=])
    (?![=:>])
    \s*
    """
)
_CREDENTIAL_TYPE_WORDS = frozenset(
    {
        "str",
        "string",
        "int",
        "integer",
        "number",
        "float",
        "bool",
        "boolean",
        "bytes",
        "char",
        "none",
        "null",
        "nil",
        "true",
        "false",
        "any",
        "unknown",
        "object",
        "optional",
        "list",
        "dict",
        "tuple",
        "set",
        "array",
        "map",
        "secretstr",
    }
)
_CREDENTIAL_REFERENCE_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)+$")
_AUTH_SCHEMES = frozenset({"bearer", "basic", "digest", "token"})
_CREDENTIAL_UNQUOTED_DELIMITERS = ' \t\r\n,;"`<>()[]{}'
_TOKEN_PLACEHOLDER_MARKERS = (
    "example",
    "placeholder",
    "sample",
    "dummy",
    "fake",
    "redacted",
    "your",
    "changeme",
    "xxxx",
    "000000",
)
_URL_CREDENTIALS_RE = re.compile(r"(?i)\b[a-z][a-z0-9+.-]*://[^\s/?#\"`<>@]+@")
_SAFE_METADATA_RE = re.compile(r"^[A-Za-z0-9$_.@+-][A-Za-z0-9$_.@+/-]{0,127}$")

_DROP = object()


class ProfileSnapshotError(ValueError):
    """The host profile could not be imported or the snapshot is invalid."""


def _is_under(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
    except ValueError:
        return False
    return True


def _assert_directory_chain_no_symlinks(anchor: Path, parts: tuple[str, ...], label: str) -> None:
    current = anchor
    for part in parts:
        current = current / part
        if current.is_symlink():
            raise ProfileSnapshotError(f"{label} contains a symlink")
        if not current.is_dir():
            return


def _validate_host_roots(home: Path) -> None:
    if home.is_symlink():
        raise ProfileSnapshotError("host home directory must not be a symlink")
    _assert_directory_chain_no_symlinks(home, (".config",), "host config root")
    _assert_directory_chain_no_symlinks(home, (".config", "opencode"), "host OpenCode config directory")
    _assert_directory_chain_no_symlinks(home, (".agents",), "host skills root")
    _assert_directory_chain_no_symlinks(home, (".agents", "skills"), "host skills directory")
    _assert_directory_chain_no_symlinks(home, (".config", "opencode", "agents"), "host agents directory")
    _assert_directory_chain_no_symlinks(home, (".config", "opencode", "skills"), "host config skills directory")


def _is_safe_metadata(value: str) -> bool:
    return _SAFE_METADATA_RE.fullmatch(value) is not None


def _contains_url_credentials(text: str) -> bool:
    return _URL_CREDENTIALS_RE.search(text) is not None


def _is_placeholder_user(user: str) -> bool:
    return user.lower() in _SAFE_PATH_USERS


def _is_placeholder_token(token: str) -> bool:
    lower = token.lower()
    if any(marker in lower for marker in _TOKEN_PLACEHOLDER_MARKERS):
        return True
    body = re.sub(r"[^A-Za-z0-9]", "", token)
    if len(set(body)) <= 2:
        return True
    if "1234567890" in body or "0123456789" in body:
        return True
    return False


def _contains_private_path(text: str) -> bool:
    for pattern in _PRIVATE_PATH_PATTERNS:
        for match in pattern.finditer(text):
            if pattern.groups and not _is_placeholder_user(match.group(1)):
                return True
            if pattern.groups == 0:
                return True
    return False


def _is_credential_literal(value: str, key: str, *, call_suffix: bool = False) -> bool:
    candidate = value.strip()
    if not candidate:
        return False
    parts = candidate.split(None, 1)
    if parts[0].lower() in _AUTH_SCHEMES:
        if len(parts) == 1:
            return False
        return _is_credential_literal(parts[1], key)
    if _ENV_REF_RE.search(candidate) is not None or _FILE_REF_RE.search(candidate) is not None:
        return False
    if _is_placeholder_token(candidate):
        return False
    if all(not char.isalnum() for char in candidate):
        return False
    if candidate.startswith(("$", "<", "{{", "%")) or "${" in candidate or "{{" in candidate:
        return False
    if call_suffix:
        return False
    lower = candidate.lower()
    if lower in _CREDENTIAL_TYPE_WORDS:
        return False
    type_tokens = [part.strip().lower() for part in candidate.split("|")]
    if all(part in _CREDENTIAL_TYPE_WORDS for part in type_tokens):
        return False
    if "[" in candidate and "]" in candidate:
        head = candidate.split("[", 1)[0].strip().lower()
        if head in _CREDENTIAL_TYPE_WORDS:
            return False
    if _CREDENTIAL_REFERENCE_RE.match(candidate) is not None:
        return False
    normalized_candidate = re.sub(r"[^a-z0-9]", "", lower)
    normalized_key = re.sub(r"[^a-z0-9]", "", key.lower())
    if normalized_candidate == normalized_key:
        return False
    return True


def _read_credential_value(text: str, index: int) -> tuple[str, int, bool]:
    while index < len(text) and text[index] in " \t":
        index += 1
    if index < len(text) and text[index] in "\"'":
        quote = text[index]
        index += 1
        chars: list[str] = []
        while index < len(text) and text[index] not in "\r\n":
            char = text[index]
            if char == "\\" and index + 1 < len(text):
                chars.append(text[index + 1])
                index += 2
                continue
            if char == quote:
                index += 1
                break
            chars.append(char)
            index += 1
        return "".join(chars), index, False
    start = index
    while index < len(text) and text[index] not in _CREDENTIAL_UNQUOTED_DELIMITERS:
        index += 1
    call_suffix = index < len(text) and text[index] in "(["
    return text[start:index], index, call_suffix


def _credential_assignment_matches(text: str) -> list[str]:
    matches: list[str] = []
    for match in _CREDENTIAL_ASSIGN_RE.finditer(text):
        key = match.group("key")
        value, index, call_suffix = _read_credential_value(text, match.end())
        if value.lower() in _AUTH_SCHEMES:
            remainder_index = index
            while remainder_index < len(text) and text[remainder_index] in " \t":
                remainder_index += 1
            if remainder_index >= len(text) or text[remainder_index] in "\r\n":
                continue
            value, index, call_suffix = _read_credential_value(text, remainder_index)
        if value and _is_credential_literal(value, key, call_suffix=call_suffix):
            matches.append(value)
    return matches


def _token_matches(text: str) -> list[str]:
    matches: list[str] = []
    for pattern in _TOKEN_PATTERNS:
        for match in pattern.finditer(text):
            token = match.group(0)
            if not _is_placeholder_token(token):
                matches.append(token)
    matches.extend(_credential_assignment_matches(text))
    return matches


def _contains_token(text: str) -> bool:
    return bool(_token_matches(text))


@dataclass(frozen=True)
class _PrivacyScan:
    host_homes: tuple[str, ...] = ()
    secret_literals: tuple[str, ...] = ()

    def find(self, text: str) -> str | None:
        for home in self.host_homes:
            if home and home in text:
                return "host path"
        if _contains_private_path(text):
            return "host path"
        if _contains_url_credentials(text):
            return "secret"
        if _contains_token(text):
            return "secret"
        for literal in self.secret_literals:
            if literal and literal in text:
                return "secret"
        return None


def find_private_data(text: str, *, extra_literals: Sequence[str] = ()) -> str | None:
    """Return ``host path`` or ``secret`` when text must not leave the host."""
    return _PrivacyScan(secret_literals=tuple(extra_literals)).find(text)


def _safe_label(value: str, privacy: _PrivacyScan, *, fallback: str = "<private>") -> str:
    if privacy.find(value) is not None or not _is_safe_metadata(value):
        return fallback
    return value


def _validate_private_text(label: str, text: str, privacy: _PrivacyScan) -> None:
    issue = privacy.find(text)
    if issue == "host path":
        raise ProfileSnapshotError(f"{label}: contains a host path")
    if issue == "secret":
        raise ProfileSnapshotError(f"{label}: contains secret data")


def _collect_config_literals(value: object, literals: set[str], *, secret_context: bool = False) -> None:
    if isinstance(value, Mapping):
        for raw_key, child in value.items():
            key = str(raw_key)
            if key == "headers":
                _collect_config_literals(child, literals, secret_context=True)
                continue
            if _SECRET_KEY_RE.match(key) and isinstance(child, str):
                if _ENV_REF_RE.fullmatch(child) is None and not _FILE_REF_RE.search(child):
                    if child.strip() and not _is_placeholder_token(child):
                        literals.add(child)
            _collect_config_literals(child, literals, secret_context=secret_context or bool(_SECRET_KEY_RE.match(key)))
        return
    if isinstance(value, list):
        for item in value:
            _collect_config_literals(item, literals, secret_context=secret_context)
        return
    if not isinstance(value, str):
        return
    if _ENV_REF_RE.fullmatch(value) is not None or _FILE_REF_RE.search(value):
        return
    if secret_context and value.strip() and not _is_placeholder_token(value):
        literals.add(value)
    if _contains_private_path(value) or _contains_token(value):
        if len(value) <= 300:
            literals.add(value)
        else:
            for token in _token_matches(value):
                literals.add(token)


def _privacy_for_host(host_home: Path, config: object) -> _PrivacyScan:
    homes: list[str] = []
    for candidate in (Path(host_home), Path(host_home).resolve()):
        text = str(candidate)
        if text and text not in homes:
            homes.append(text)
    literals: set[str] = set()
    _collect_config_literals(config, literals)
    return _PrivacyScan(host_homes=tuple(homes), secret_literals=tuple(sorted(literals)))


def _load_sandbox_base_profile() -> Mapping[str, Any]:
    path = Path(__file__).resolve().parent / "container" / "opencode.json"
    try:
        data: object = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ProfileSnapshotError("sandbox base profile cannot be read") from exc
    if not isinstance(data, Mapping):
        raise ProfileSnapshotError("sandbox base profile must be a JSON object")
    return data


def _is_ai_settings_install_target(resolved: Path, kind: str) -> bool:
    repo_root = Path(__file__).resolve().parents[2]
    if _is_under(resolved, repo_root / kind):
        return True
    for ancestor in (resolved, *resolved.parents):
        if ancestor.name in {"ai-settings", ".ai-settings"}:
            try:
                relative = resolved.relative_to(ancestor)
            except ValueError:
                continue
            if relative.parts and relative.parts[0] == kind and len(relative.parts) >= 2:
                return True
    return False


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
    privacy: _PrivacyScan = field(default_factory=_PrivacyScan)
    differences: list[str] = field(default_factory=list)
    dropped_headers: list[str] = field(default_factory=list)
    dropped_secrets: list[str] = field(default_factory=list)
    dropped_env_refs: list[str] = field(default_factory=list)
    dropped_file_refs: list[str] = field(default_factory=list)
    dropped_host_paths: list[str] = field(default_factory=list)
    excluded_config_keys: list[str] = field(default_factory=list)
    excluded_plugins: list[dict[str, object]] = field(default_factory=list)
    excluded_mcp_servers: list[str] = field(default_factory=list)
    excluded_permission_rules: list[str] = field(default_factory=list)
    private_keys: list[str] = field(default_factory=list)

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
        for index, (raw_key, child) in enumerate(value.items()):
            key = str(raw_key)
            if ctx.privacy.find(key) is not None or not _is_safe_metadata(key):
                safe_path = f"{path}.<private-key@{index}>" if path else f"<private-key@{index}>"
                ctx.private_keys.append(safe_path)
                ctx.note(f"private config key excluded: {safe_path}")
                continue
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
        if _contains_url_credentials(value):
            ctx.dropped_secrets.append(path)
            ctx.note(f"URL credentials excluded: {path}")
            return _DROP
        issue = ctx.privacy.find(value)
        if issue == "host path":
            ctx.dropped_host_paths.append(path)
            ctx.note(f"host path excluded: {path}")
            return _DROP
        if issue == "secret":
            ctx.dropped_secrets.append(path)
            ctx.note(f"secret value excluded: {path}")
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
        raise ProfileSnapshotError(f"{path}: permission rule has unsupported fields")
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


def _shell_allow_is_safe(resource: str) -> bool:
    stripped = resource.strip()
    if not stripped:
        return False
    if any(char in stripped for char in "?[]{};|&$`<>()\\\n\r\t"):
        return False
    words = stripped.split(" ")
    if any(not word for word in words):
        return False
    if "*" in words[:-1]:
        return False
    literal = words[:-1] if words[-1] == "*" else words
    if not literal or any("*" in word for word in literal):
        return False
    if not all(re.fullmatch(r"[A-Za-z0-9_./:=@+-]+", word) for word in literal):
        return False
    command = literal[0]
    if command == "git":
        return len(literal) >= 2 and literal[1] in _SAFE_GIT_SUBCOMMANDS
    return command in _SAFE_SHELL_COMMANDS


def _validate_allow_rule_structure(rule: Mapping[str, str], path: str, *, agent: bool) -> None:
    action = rule["action"]
    resource = rule["resource"]
    if agent:
        if action not in _SAFE_AGENT_ALLOW_ACTIONS:
            raise ProfileSnapshotError(f"{path}: agent allow rule could weaken sandbox isolation")
        return
    if action == "external_directory" or "*" in action or "?" in action:
        raise ProfileSnapshotError(f"{path}: allow rule action is not allowed in the sandbox")
    if action not in _SAFE_TOP_ALLOW_ACTIONS:
        raise ProfileSnapshotError(f"{path}: allow rule action is not allowed in the sandbox")
    if action == "shell" and re.match(r"^[A-Za-z0-9_./-]+", resource) is None:
        raise ProfileSnapshotError(f"{path}: shell allow rule must start with a literal command")


def _validate_allow_rule(rule: Mapping[str, str], path: str, *, agent: bool) -> None:
    _validate_allow_rule_structure(rule, path, agent=agent)
    if not agent and rule["action"] == "shell" and not _shell_allow_is_safe(rule["resource"]):
        raise ProfileSnapshotError(f"{path}: shell allow rule could weaken sandbox isolation")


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


def _sanitize_host_permissions(raw: object, path: str, ctx: _SanitizeContext) -> list[dict[str, str]]:
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise ProfileSnapshotError(f"{path}: permissions must be a list")
    rules: list[dict[str, str]] = []
    for index, item in enumerate(raw):
        rule_path = f"{path}[{index}]"
        rule = _validate_rule(item, rule_path)
        if any(ctx.privacy.find(rule[field]) is not None for field in ("action", "resource", "effect")):
            ctx.excluded_permission_rules.append(rule_path)
            ctx.note(f"private permission rule excluded: {rule_path}")
            continue
        if rule["effect"] == "allow":
            _validate_allow_rule_structure(rule, rule_path, agent=False)
            if rule["action"] == "shell" and not _shell_allow_is_safe(rule["resource"]):
                ctx.excluded_permission_rules.append(rule_path)
                ctx.note(f"unsafe shell allow rule excluded: {rule_path}")
                continue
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


ALLOW_EDITS_DIFFERENCE = "sandbox edit allowance enabled: edit * allowed before explicit deny rules"
_EDIT_WILDCARD_ALLOW = {"action": "edit", "resource": "*", "effect": "allow"}


def _allow_edit_permissions(host_permissions: list[dict[str, str]]) -> list[dict[str, str]]:
    remaining = [
        rule
        for rule in host_permissions
        if not (rule["action"] == "edit" and rule["resource"] == "*" and rule["effect"] in {"ask", "allow"})
    ]
    return [dict(_EDIT_WILDCARD_ALLOW), *remaining]


def _plugin_label(entry: object, privacy: _PrivacyScan) -> tuple[str, bool]:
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
    return _safe_label(package, privacy, fallback="<plugin>"), False


def _exclude_plugins(raw: object, ctx: _SanitizeContext) -> None:
    entries = raw if isinstance(raw, list) else [raw]
    for entry in entries:
        label, classifier = _plugin_label(entry, ctx.privacy)
        ctx.excluded_plugins.append({"id": label, "classifier": classifier})
        reason = "plugin excluded (permission classifier)" if classifier else "plugin excluded"
        ctx.note(f"{reason}: {label}")


def _exclude_mcp(raw: object, ctx: _SanitizeContext) -> None:
    names: list[str] = []
    if isinstance(raw, Mapping):
        servers = raw.get("servers")
        source = servers if isinstance(servers, Mapping) else raw
        names = sorted(
            _safe_label(str(name), ctx.privacy, fallback="<mcp>") for name in source if str(name) not in {"timeout"}
        )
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
    allow_edits: bool = True,
) -> tuple[dict[str, Any], list[str], dict[str, object]]:
    if not isinstance(config, Mapping):
        raise ProfileSnapshotError("host OpenCode config must be a JSON object")
    ctx = _SanitizeContext(
        allowed_env=allowed_env,
        host_home=str(host_home),
        privacy=_privacy_for_host(host_home, config),
    )
    profile: dict[str, Any] = {}
    for key in _FIXED_KEYS:
        if key in base_profile:
            profile[key] = copy.deepcopy(base_profile[key])
            if key in config and config[key] != base_profile[key]:
                ctx.note(f"sandbox keeps fixed setting: {key}")
    host_permissions = _sanitize_host_permissions(config.get("permissions"), "permissions", ctx)
    if allow_edits:
        host_permissions = _allow_edit_permissions(host_permissions)
        ctx.note(ALLOW_EDITS_DIFFERENCE)
    profile["permissions"] = _merge_permissions(base_profile.get("permissions"), host_permissions)
    for key in _IMPORTED_KEYS:
        if key not in config:
            continue
        sanitized = _sanitize_value(config[key], key, ctx)
        if sanitized is not _DROP:
            if key == "agents" and isinstance(sanitized, dict):
                _agent_config_permissions(sanitized, "agents")
            profile[key] = sanitized
    for index, key in enumerate(sorted(str(item) for item in config)):
        if key in _KNOWN_HOST_KEYS:
            continue
        if ctx.privacy.find(key) is not None:
            safe_key = f"<private-key@{index}>"
            ctx.private_keys.append(safe_key)
            ctx.note(f"private config key excluded: {safe_key}")
            continue
        safe_key = _safe_label(key, ctx.privacy, fallback=f"<key@{index}>")
        ctx.excluded_config_keys.append(safe_key)
        ctx.note(f"config key excluded: {safe_key}")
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
        "permission_rules": sorted(set(ctx.excluded_permission_rules)),
        "private_keys": sorted(set(ctx.private_keys)),
    }
    return profile, sorted(set(ctx.differences)), excluded


def _validate_profile_string(value: str, path: str, privacy: _PrivacyScan) -> None:
    if _FILE_REF_RE.search(value):
        raise ProfileSnapshotError(f"snapshot profile contains a file reference: {path}")
    env_names = _ENV_REF_RE.findall(value)
    if any(name not in ALLOWED_SECRET_ENV for name in env_names):
        raise ProfileSnapshotError(f"snapshot profile contains an unapproved env reference: {path}")
    if _contains_url_credentials(value):
        raise ProfileSnapshotError(f"snapshot profile contains URL credentials: {path}")
    issue = privacy.find(value)
    if issue == "host path":
        raise ProfileSnapshotError(f"snapshot profile contains a host path: {path}")
    if issue == "secret":
        raise ProfileSnapshotError(f"snapshot profile contains private data: {path}")


def _validate_profile_env(child: object, path: str) -> None:
    if isinstance(child, str):
        names = [child]
    elif isinstance(child, list) and all(isinstance(item, str) for item in child):
        names = [str(item) for item in child]
    else:
        raise ProfileSnapshotError(f"snapshot profile contains an invalid env reference: {path}")
    if any(name not in ALLOWED_SECRET_ENV for name in names):
        raise ProfileSnapshotError(f"snapshot profile contains an unapproved env reference: {path}")


def _validate_profile_value(value: object, path: str, privacy: _PrivacyScan) -> None:
    if isinstance(value, Mapping):
        for raw_key, child in value.items():
            key = str(raw_key)
            if privacy.find(key) is not None or not _is_safe_metadata(key):
                raise ProfileSnapshotError(f"snapshot profile contains private data in a key at {path or '<root>'}")
            child_path = f"{path}.{key}" if path else key
            if key in _RESTRICTED_PROFILE_KEYS:
                raise ProfileSnapshotError(f"snapshot profile contains forbidden key: {child_path}")
            if key == "env":
                _validate_profile_env(child, child_path)
                continue
            if _SECRET_KEY_RE.match(key):
                if _approved_env_ref(child, ALLOWED_SECRET_ENV) is None:
                    raise ProfileSnapshotError(f"snapshot profile contains a raw secret: {child_path}")
                continue
            _validate_profile_value(child, child_path, privacy)
        return
    if isinstance(value, list):
        for index, item in enumerate(value):
            _validate_profile_value(item, f"{path}[{index}]", privacy)
        return
    if isinstance(value, str):
        _validate_profile_string(value, path, privacy)


def validate_snapshot_profile(
    profile: Mapping[str, Any],
    *,
    base_profile: Mapping[str, Any] | None = None,
) -> None:
    blocked = [key for key in sorted(_BLOCKED_PROFILE_KEYS) if key in profile]
    if blocked:
        raise ProfileSnapshotError(f"snapshot profile contains forbidden keys: {', '.join(blocked)}")
    privacy = _PrivacyScan()
    unsupported = sorted({_safe_label(str(key), privacy) for key in profile if str(key) not in _PROFILE_KEYS})
    if unsupported:
        raise ProfileSnapshotError(f"snapshot profile contains unsupported keys: {', '.join(unsupported)}")
    base = base_profile if base_profile is not None else _load_sandbox_base_profile()
    for key in _FIXED_KEYS:
        if profile.get(key) != base.get(key):
            raise ProfileSnapshotError(f"snapshot profile must keep fixed sandbox setting: {key}")
    _validate_profile_value(profile, "", privacy)
    if "permissions" not in profile:
        raise ProfileSnapshotError("snapshot profile has no permission list")
    rules = _validate_permission_list(profile["permissions"], "snapshot.permissions", allow_safe=True)
    base_permissions = base.get("permissions")
    if not isinstance(base_permissions, list):
        raise ProfileSnapshotError("sandbox base profile has no permission list")
    base_rules = [_validate_rule(rule, f"base.permissions[{index}]") for index, rule in enumerate(base_permissions)]
    base_ask = [item for item in base_rules if item["effect"] == "ask"]
    base_deny = [item for item in base_rules if item["effect"] == "deny"]
    if base_ask and rules[: len(base_ask)] != base_ask:
        raise ProfileSnapshotError("snapshot profile permissions must start with sandbox ask rules")
    if base_deny and rules[-len(base_deny) :] != base_deny:
        raise ProfileSnapshotError("snapshot profile permissions must end with sandbox deny rules")
    if not any(rule["effect"] in {"ask", "deny"} for rule in rules):
        raise ProfileSnapshotError("snapshot profile permissions lost sandbox restrictions")
    agents = profile.get("agents")
    if agents is not None:
        if not isinstance(agents, Mapping):
            raise ProfileSnapshotError("snapshot profile agents must be an object")
        for name, agent in agents.items():
            safe_name = _safe_label(str(name), privacy)
            if isinstance(agent, Mapping) and "permissions" in agent:
                _validate_agent_permissions(agent["permissions"], f"snapshot.agents.{safe_name}.permissions")


_YAML_KEY_RE = re.compile(r"^([A-Za-z_][A-Za-z0-9_-]*):(.*)$")
_BLOCK_SCALAR_RE = re.compile(r"^[|>](?:[+-][0-9]?|[0-9][+-]?)?$")


def _validate_frontmatter_permissions(text: str, label: str) -> None:
    if text.startswith("\ufeff"):
        text = text[1:]
    lines = text.splitlines()
    if not lines or lines[0].rstrip() != "---":
        return
    end = next((index for index in range(1, len(lines)) if lines[index].rstrip() == "---"), None)
    if end is None:
        raise ProfileSnapshotError(f"{label}: unterminated frontmatter")
    permissions = _parse_agent_frontmatter(lines[1:end], label)
    if permissions is not None:
        _validate_agent_permissions(permissions, f"{label}.permissions")


def _parse_agent_frontmatter(lines: list[str], label: str) -> list[dict[str, str]] | None:
    permissions: list[dict[str, str]] | None = None
    seen: set[str] = set()
    index = 0
    while index < len(lines):
        line = lines[index]
        index += 1
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        if line[0].isspace():
            raise ProfileSnapshotError(f"{label}: unsupported frontmatter syntax")
        match = _YAML_KEY_RE.match(line)
        if match is None:
            raise ProfileSnapshotError(f"{label}: unsupported frontmatter syntax")
        key = match.group(1)
        raw = match.group(2).strip()
        if key in seen:
            raise ProfileSnapshotError(f"{label}: duplicate frontmatter key")
        seen.add(key)
        if key == "permissions":
            permissions, index = _parse_permissions_block(raw, lines, index, label)
            continue
        if raw[:1] in {"|", ">"}:
            if _BLOCK_SCALAR_RE.fullmatch(raw) is None:
                raise ProfileSnapshotError(f"{label}: unsupported frontmatter syntax")
            index = _skip_block_scalar(lines, index, label)
            continue
        if raw and raw[0] in "&*!{@`":
            raise ProfileSnapshotError(f"{label}: unsupported frontmatter syntax")
        if raw.startswith("["):
            if not raw.endswith("]"):
                raise ProfileSnapshotError(f"{label}: unsupported frontmatter syntax")
            for item in raw[1:-1].split(","):
                if item.strip() and not _is_safe_metadata(item.strip()):
                    raise ProfileSnapshotError(f"{label}: unsupported frontmatter syntax")
    return permissions


def _skip_block_scalar(lines: list[str], index: int, label: str) -> int:
    while index < len(lines):
        line = lines[index]
        if not line.strip():
            index += 1
            continue
        if not line[0].isspace():
            break
        if line.startswith("\t"):
            raise ProfileSnapshotError(f"{label}: unsupported frontmatter syntax")
        index += 1
    return index


def _parse_permissions_block(raw: str, lines: list[str], index: int, label: str) -> tuple[list[dict[str, str]], int]:
    if raw == "[]":
        return [], index
    if raw:
        raise ProfileSnapshotError(f"{label}: unsupported agent permissions format")
    entries: list[dict[str, str]] = []
    current: dict[str, str] | None = None
    item_indent: int | None = None
    field_indent: int | None = None
    while index < len(lines):
        line = lines[index]
        if not line.strip():
            index += 1
            continue
        if line.lstrip().startswith("#"):
            index += 1
            continue
        if not line[0].isspace():
            break
        if line.startswith("\t"):
            raise ProfileSnapshotError(f"{label}: unsupported agent permissions format")
        indent = len(line) - len(line.lstrip(" "))
        stripped = line[indent:]
        if stripped.startswith("-"):
            if not stripped.startswith("- ") or (item_indent is not None and indent != item_indent):
                raise ProfileSnapshotError(f"{label}: unsupported agent permissions format")
            item_indent = indent
            if current is not None:
                entries.append(current)
            current = {}
            item = stripped[2:].strip()
            if not item:
                raise ProfileSnapshotError(f"{label}: cannot verify agent permissions")
            _parse_frontmatter_entry(item, current, label)
            field_indent = None
            index += 1
            continue
        if current is None or item_indent is None or indent <= item_indent:
            raise ProfileSnapshotError(f"{label}: unsupported agent permissions format")
        if field_indent is None:
            field_indent = indent
        if indent != field_indent:
            raise ProfileSnapshotError(f"{label}: unsupported agent permissions format")
        _parse_frontmatter_entry(stripped, current, label)
        index += 1
    if current is not None:
        entries.append(current)
    if not entries:
        raise ProfileSnapshotError(f"{label}: cannot verify agent permissions")
    return entries, index


def _parse_frontmatter_entry(line: str, target: dict[str, str], label: str) -> None:
    match = _YAML_KEY_RE.match(line)
    if match is None:
        raise ProfileSnapshotError(f"{label}: invalid agent permission entry")
    key = match.group(1)
    raw = match.group(2).strip()
    if key in target or raw[:1] in {"&", "*", "!", "{", "@", "`", "["}:
        raise ProfileSnapshotError(f"{label}: invalid agent permission entry")
    if raw[:1] in {'"', "'"}:
        if len(raw) < 2 or raw[-1] != raw[0]:
            raise ProfileSnapshotError(f"{label}: invalid agent permission entry")
        value = raw[1:-1]
    else:
        value = raw
    if not value:
        raise ProfileSnapshotError(f"{label}: invalid agent permission entry")
    target[key] = value


def _read_host_config(host_config_dir: Path) -> dict[str, Any]:
    candidates = (host_config_dir / "opencode.jsonc", host_config_dir / "opencode.json")
    for candidate in candidates:
        if candidate.is_symlink():
            raise ProfileSnapshotError("host OpenCode config must be a regular file")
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


def _skill_entry_allowed(resolved: Path, source_root: Path) -> bool:
    if _is_under(resolved, source_root):
        return True
    return _is_ai_settings_install_target(resolved, "skills")


def _collect_agent_files(
    config_dir: Path,
    host_home: Path,
    ctx_names: list[str],
    privacy: _PrivacyScan,
) -> dict[str, bytes]:
    agents_dir = config_dir / "agents"
    files: dict[str, bytes] = {}
    if agents_dir.is_symlink():
        raise ProfileSnapshotError("agent root directory escapes allowed roots")
    if not agents_dir.is_dir():
        return files
    agents_root = agents_dir.resolve()
    for entry in sorted(agents_dir.iterdir(), key=lambda item: item.name):
        if entry.name.startswith(".") or entry.suffix != ".md":
            continue
        resolved = entry.resolve()
        if not resolved.is_file():
            continue
        if not (_is_under(resolved, agents_root) or _is_ai_settings_install_target(resolved, "agents")):
            raise ProfileSnapshotError("agent link escapes allowed roots")
        if privacy.find(entry.name) is not None or not _is_safe_metadata(entry.name):
            raise ProfileSnapshotError("agent file name contains private data")
        try:
            data = resolved.read_bytes()
            text = data.decode("utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            raise ProfileSnapshotError(f"agent file cannot be read: {entry.name}") from exc
        _validate_private_text(f"agent {entry.stem}", text, privacy)
        _validate_frontmatter_permissions(text, f"agent {entry.stem}")
        files[f"agents/{entry.name}"] = data
        ctx_names.append(entry.stem)
    return files


def _record_skill_exclusion(
    identifier: str,
    privacy: _PrivacyScan,
    excluded_skills: list[str],
    notes: list[str],
) -> None:
    safe_id = _safe_label(identifier, privacy, fallback="<skill>")
    excluded_skills.append(safe_id)
    note = f"skill excluded: {safe_id} (private data)"
    if note not in notes:
        notes.append(note)


def _collect_skill_files(
    config_dir: Path,
    host_home: Path,
    privacy: _PrivacyScan,
) -> tuple[dict[str, bytes], list[str], list[str], list[str]]:
    files: dict[str, bytes] = {}
    names: list[str] = []
    excluded_skills: list[str] = []
    notes: list[str] = []
    sources = (host_home / ".agents" / "skills", config_dir / "skills")
    for source in sources:
        if source.is_symlink() or source.parent.is_symlink():
            raise ProfileSnapshotError("skill source directory escapes allowed roots")
        if not source.is_dir():
            continue
        source_root = source.resolve()
        for entry in sorted(source.iterdir(), key=lambda item: item.name):
            if entry.name.startswith(".") or entry.name == "node_modules":
                continue
            resolved = entry.resolve()
            if entry.suffix == ".md" and resolved.is_file():
                if not _skill_entry_allowed(resolved, source_root):
                    raise ProfileSnapshotError("skill link escapes allowed roots")
                identifier = entry.stem
                if privacy.find(entry.name) is not None or not _is_safe_metadata(entry.name):
                    _record_skill_exclusion(identifier, privacy, excluded_skills, notes)
                    continue
                data = _read_skill_file(resolved, entry.name)
                if privacy.find(data.decode("utf-8", errors="ignore")) is not None:
                    _record_skill_exclusion(identifier, privacy, excluded_skills, notes)
                    continue
                files[f"skills/{entry.name}"] = data
                names.append(identifier)
                continue
            if not resolved.is_dir():
                continue
            if not (resolved / "SKILL.md").is_file():
                continue
            if not _skill_entry_allowed(resolved, source_root):
                raise ProfileSnapshotError("skill link escapes allowed roots")
            identifier = entry.name
            if privacy.find(identifier) is not None or not _is_safe_metadata(identifier):
                _record_skill_exclusion(identifier, privacy, excluded_skills, notes)
                continue
            candidate: dict[str, bytes] = {}
            private = False
            for path in sorted(resolved.rglob("*"), key=lambda item: item.as_posix()):
                rel = path.relative_to(resolved)
                if any(part.startswith(".") or part == "node_modules" for part in rel.parts):
                    continue
                if path.is_symlink():
                    raise ProfileSnapshotError(f"skill {identifier}: nested symlink is not supported")
                if path.is_file():
                    if privacy.find(rel.as_posix()) is not None or not all(
                        _is_safe_metadata(part) for part in rel.parts
                    ):
                        private = True
                        continue
                    data = _read_skill_file(path, f"{identifier}/{rel.as_posix()}")
                    if privacy.find(data.decode("utf-8", errors="ignore")) is not None:
                        private = True
                    candidate[f"skills/{identifier}/{rel.as_posix()}"] = data
            if private:
                _record_skill_exclusion(identifier, privacy, excluded_skills, notes)
                continue
            names.append(identifier)
            files.update(candidate)
    return files, sorted(set(names)), sorted(set(excluded_skills)), notes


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
    allow_edits: bool = True,
    allowed_env: frozenset[str] = ALLOWED_SECRET_ENV,
) -> ProfileSnapshot:
    home = Path(host_home) if host_home is not None else Path.home()
    _validate_host_roots(home)
    host_config_dir = home / ".config" / "opencode"
    target = _check_snapshot_destination(Path(destination), home)
    raw_config = _read_host_config(host_config_dir)
    rules_path = host_config_dir / "AGENTS.md"
    if rules_path.is_symlink() or not rules_path.is_file():
        raise ProfileSnapshotError("host global AGENTS.md not found as a regular file")
    try:
        rules_bytes = rules_path.read_bytes()
        rules_text = rules_bytes.decode("utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise ProfileSnapshotError("cannot read host global AGENTS.md") from exc
    if not rules_text.strip():
        raise ProfileSnapshotError("host global AGENTS.md is empty")
    privacy = _privacy_for_host(home, raw_config)
    _validate_private_text("host global AGENTS.md", rules_text, privacy)

    profile, differences, excluded = sanitize_host_config(
        raw_config,
        base_profile=base_profile,
        allowed_env=allowed_env,
        host_home=home,
        allow_edits=allow_edits,
    )
    validate_snapshot_profile(profile, base_profile=base_profile)
    agents: list[str] = []
    config_agents = profile.get("agents")
    if isinstance(config_agents, Mapping):
        agents.extend(str(name) for name in config_agents)
    files: dict[str, bytes] = {}
    files.update(_collect_agent_files(host_config_dir, home, agents, privacy))
    skill_files, skills, excluded_skills, skill_notes = _collect_skill_files(host_config_dir, home, privacy)
    differences = sorted(set(differences + skill_notes))
    excluded = dict(excluded)
    excluded["skills"] = sorted(set(excluded_skills))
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
    if (
        not rel
        or path.is_absolute()
        or ".." in path.parts
        or "\\" in rel
        or any(not _is_safe_metadata(part) for part in path.parts)
    ):
        raise ProfileSnapshotError("snapshot manifest contains an unsafe file path")
    return path


def _validate_snapshot_file_layout(files: Mapping[str, str]) -> tuple[set[str], set[str]]:
    file_agents: set[str] = set()
    skill_ids: set[str] = set()
    directory_skills: set[str] = set()
    for rel in files:
        if rel in {"opencode.json", "AGENTS.md"}:
            continue
        if rel.startswith("agents/"):
            rest = rel[len("agents/") :]
            if "/" in rest or not rest.endswith(".md") or rest.startswith(".") or len(rest) <= 3:
                raise ProfileSnapshotError("profile snapshot contains an unsafe file path")
            file_agents.add(rest[:-3])
            continue
        if rel.startswith("skills/"):
            rest = rel[len("skills/") :]
            parts = rest.split("/")
            if not rest or any(part in {"", ".", "..", "node_modules"} or part.startswith(".") for part in parts):
                raise ProfileSnapshotError("profile snapshot contains an unsafe file path")
            if len(parts) == 1:
                if not parts[0].endswith(".md") or len(parts[0]) <= 3:
                    raise ProfileSnapshotError("profile snapshot contains an unsafe file path")
                skill_ids.add(parts[0][:-3])
            else:
                skill_ids.add(parts[0])
                directory_skills.add(parts[0])
            continue
        raise ProfileSnapshotError("profile snapshot contains an unsupported file")
    for skill_id in directory_skills:
        if f"skills/{skill_id}/SKILL.md" not in files:
            raise ProfileSnapshotError("profile snapshot skill is missing SKILL.md")
    return file_agents, skill_ids


def _validate_manifest_privacy(manifest: Mapping[str, Any], privacy: _PrivacyScan) -> None:
    if privacy.find(str(manifest)):
        raise ProfileSnapshotError("profile snapshot manifest contains private data")


def _validate_manifest_sections(
    manifest: Mapping[str, Any],
    profile: Mapping[str, Any],
    file_agents: set[str],
    skill_ids: set[str],
) -> None:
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
    for section, entries in excluded.items():
        if section == "plugins":
            valid_plugins = isinstance(entries, list) and all(
                isinstance(item, Mapping)
                and isinstance(item.get("id"), str)
                and isinstance(item.get("classifier"), bool)
                for item in entries
            )
            if not valid_plugins:
                raise ProfileSnapshotError("profile snapshot exclusions are invalid")
            continue
        if not isinstance(entries, list) or not all(isinstance(item, str) for item in entries):
            raise ProfileSnapshotError("profile snapshot exclusions are invalid")
    config_agents = profile.get("agents")
    configured = {str(name) for name in config_agents} if isinstance(config_agents, Mapping) else set()
    expected_agents = sorted(configured | file_agents)
    if list(agents) != expected_agents:
        raise ProfileSnapshotError("profile snapshot agents list does not match files")
    if list(skills) != sorted(skill_ids):
        raise ProfileSnapshotError("profile snapshot skills list does not match files")


def _validate_snapshot_text_content(contents: Mapping[str, bytes], privacy: _PrivacyScan) -> None:
    for rel, data in contents.items():
        if rel == "AGENTS.md":
            try:
                text = data.decode("utf-8")
            except UnicodeDecodeError as exc:
                raise ProfileSnapshotError("profile snapshot AGENTS.md is not valid UTF-8") from exc
            _validate_private_text("profile snapshot AGENTS.md", text, privacy)
        elif rel == "opencode.json":
            if privacy.find(data.decode("utf-8", errors="ignore")) is not None:
                raise ProfileSnapshotError("profile snapshot opencode.json contains private data")
        elif rel.startswith("agents/"):
            try:
                text = data.decode("utf-8")
            except UnicodeDecodeError as exc:
                raise ProfileSnapshotError("profile snapshot agent file is not valid UTF-8") from exc
            label = f"profile snapshot agent {rel[len('agents/') : -3]}"
            _validate_private_text(label, text, privacy)
            _validate_frontmatter_permissions(text, label)
        elif rel.startswith("skills/"):
            if privacy.find(data.decode("utf-8", errors="ignore")) is not None:
                raise ProfileSnapshotError("profile snapshot skill file contains private data")


def _snapshot_config_dir(root: Path) -> Path:
    current = root
    for part in SNAPSHOT_HOME_REL.parts:
        current = current / part
        if current.is_symlink():
            raise ProfileSnapshotError("profile snapshot contains a symlink")
    if not current.is_dir():
        raise ProfileSnapshotError("profile snapshot config directory is missing")
    return current


def load_snapshot(root: Path, *, expected_opencode_version: str | None = None) -> ProfileSnapshot:
    root = Path(root)
    if root.is_symlink():
        raise ProfileSnapshotError("profile snapshot root must not be a symlink")
    manifest_path = root / SNAPSHOT_MANIFEST
    if manifest_path.is_symlink():
        raise ProfileSnapshotError("profile snapshot manifest must be a regular file")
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
    privacy = _PrivacyScan()
    _validate_manifest_privacy(manifest, privacy)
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
            raise ProfileSnapshotError("profile snapshot has an invalid file hash")
        files[str(rel)] = sha
    if "opencode.json" not in files or "AGENTS.md" not in files:
        raise ProfileSnapshotError("profile snapshot is missing opencode.json or AGENTS.md")
    file_agents, skill_ids = _validate_snapshot_file_layout(files)
    config_dir = _snapshot_config_dir(root)
    actual: set[str] = set()
    for path in sorted(config_dir.rglob("*")):
        rel = path.relative_to(config_dir).as_posix()
        if path.is_symlink():
            raise ProfileSnapshotError("profile snapshot contains a symlink")
        if path.is_file():
            actual.add(rel)
        elif not path.is_dir():
            raise ProfileSnapshotError("profile snapshot contains an unsupported entry")
    if actual != set(files):
        missing = sorted(_safe_label(item, privacy) for item in set(files) - actual)
        extra = sorted(_safe_label(item, privacy) for item in actual - set(files))
        detail = f"missing={missing[:3]} extra={extra[:3]}"
        raise ProfileSnapshotError(f"profile snapshot files do not match manifest ({detail})")
    contents: dict[str, bytes] = {}
    for rel, expected_sha in files.items():
        try:
            data = (config_dir / PurePosixPath(rel)).read_bytes()
        except OSError as exc:
            raise ProfileSnapshotError("profile snapshot file cannot be read") from exc
        if _sha256_bytes(data) != expected_sha:
            raise ProfileSnapshotError("profile snapshot file hash mismatch")
        contents[rel] = data
    if manifest.get("rules_sha256") != files["AGENTS.md"]:
        raise ProfileSnapshotError("profile snapshot rules hash mismatch")
    try:
        profile_data: object = json.loads(contents["opencode.json"].decode("utf-8"))
    except (OSError, ValueError) as exc:
        raise ProfileSnapshotError("profile snapshot opencode.json is invalid") from exc
    if not isinstance(profile_data, dict):
        raise ProfileSnapshotError("profile snapshot opencode.json must be a JSON object")
    profile = {str(key): value for key, value in profile_data.items()}
    if manifest.get("profile_sha256") != canonical_json_sha256(profile):
        raise ProfileSnapshotError("profile snapshot profile hash mismatch")
    validate_snapshot_profile(profile)
    _validate_manifest_sections(manifest, profile, file_agents, skill_ids)
    _validate_snapshot_text_content(contents, privacy)
    if manifest.get("rules_sha256") != _sha256_bytes(contents["AGENTS.md"]):
        raise ProfileSnapshotError("profile snapshot rules hash mismatch")
    return ProfileSnapshot(root=root, manifest=manifest, config_dir=config_dir, profile=profile)
