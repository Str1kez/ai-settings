import hashlib
import json
import os
import shutil
from pathlib import Path
from typing import cast

import pytest

from instruction_evals import sandbox
from instruction_evals.profile_snapshot import (
    ALLOWED_SECRET_ENV,
    ProfileSnapshot,
    ProfileSnapshotError,
    canonical_json_sha256,
    import_host_profile,
    load_snapshot,
    loads_jsonc,
    validate_snapshot_profile,
)
from tests.test_eval_sandbox import FakeRuntime, _make_repo, _rules

HOST_RULES = "# Global rules\n\n- EVAL-HOST-MARKER: host-4b9c\n"
HOST_SECRETS = (
    "raw-provider-token",
    "raw-header-value",
    "raw-model-token",
    "raw-mcp-token-value",
    "hidden-lock-marker",
    "AUTH-SECRET-MARKER",
    "HOST_DISALLOWED_KEY",
    "private-rules-marker",
)


def make_host_home(root: Path) -> Path:
    home = root / "host-home"
    config_dir = home / ".config/opencode"
    config_dir.mkdir(parents=True)
    config = {
        "$schema": "https://opencode.ai/config.json",
        "shell": "/bin/zsh",
        "model": "zai/synthetic",
        "default_agent": "coder",
        "compaction": {"buffer": "75%", "background": False, "keep": {"tokens": 30000}},
        "experimental": {"todo": True, "subagent_depth": 2},
        "permissions": [
            {"action": "shell", "resource": "git commit *", "effect": "allow"},
            {"action": "shell", "resource": "git push *", "effect": "ask"},
            {"action": "shell", "resource": "rm -rf*", "effect": "deny"},
        ],
        "providers": {
            "zai": {
                "settings": {
                    "baseURL": "http://127.0.0.1:17321",
                    "apiKey": "{env:OPENCODE_PROVIDER_KEY}",
                    "cacheDir": f"{home}/cache",
                },
                "headers": {
                    "authorization": "Bearer raw-provider-token",
                    "x-raw": "raw-header-value",
                },
                "models": {"m": {"modelID": "m", "headers": {"x-model-token": "raw-model-token"}}},
            },
            "opencode": {
                "settings": {
                    "baseURL": "http://127.0.0.1:17321",
                    "apiKey": "{env:HOST_DISALLOWED_KEY}",
                },
                "headers": {"x-header": "raw-header-value"},
            },
            "openai": {
                "settings": {
                    "baseURL": "http://127.0.0.1:17321",
                    "promptFile": "{file:/etc/hostname}",
                }
            },
        },
        "agents": {
            "planner": {
                "description": "Planner",
                "mode": "subagent",
                "permissions": [
                    {"action": "read", "resource": "*", "effect": "allow"},
                    {"action": "edit", "resource": "*", "effect": "deny"},
                ],
            }
        },
        "mcp": {
            "servers": {
                "context7": {
                    "type": "remote",
                    "url": "https://mcp.context7.com/mcp",
                    "headers": {"CONTEXT7_API_KEY": "raw-mcp-token-value"},
                }
            }
        },
        "plugins": [
            "-opencode.provider.openai-context-caps",
            "@lidtop/opencode-context",
            {
                "package": f"{home}/plugins/opencode-allow-classifier",
                "options": {"enabled": False},
            },
        ],
        "instructions": [f"{home}/private/rules.md"],
        "theme": "synthetic",
    }
    raw = json.dumps(config, indent=2)
    raw = raw.replace('"shell": "/bin/zsh",', '// shell is fixed by the sandbox\n  "shell": "/bin/zsh",')
    raw = raw.replace('"theme": "synthetic"\n}', '"theme": "synthetic",\n  /* trailing comment */\n}')
    (config_dir / "opencode.jsonc").write_text(raw, encoding="utf-8")
    (config_dir / "AGENTS.md").write_text(HOST_RULES, encoding="utf-8")
    agents_dir = config_dir / "agents"
    agents_dir.mkdir()
    (agents_dir / "coder.md").write_text(
        "---\n"
        "# managed-by: ai-settings\n"
        'description: "Coder agent"\n'
        "mode: subagent\n"
        "permissions:\n"
        "  - action: read\n"
        '    resource: "*"\n'
        "    effect: allow\n"
        "  - action: edit\n"
        '    resource: "*"\n'
        "    effect: allow\n"
        "---\n"
        "You are coder.\n",
        encoding="utf-8",
    )
    skills_root = home / ".agents/skills"
    skill_one = skills_root / "skill-one"
    (skill_one / "references").mkdir(parents=True)
    (skill_one / "SKILL.md").write_text(
        '---\nname: skill-one\ndescription: "First synthetic skill"\n---\n# Skill One\n',
        encoding="utf-8",
    )
    (skill_one / "references/guide.md").write_text("skill guide\n", encoding="utf-8")
    external_skill = root / "ai-settings" / "skills" / "skill-two"
    external_skill.mkdir(parents=True)
    (external_skill / "SKILL.md").write_text(
        '---\nname: skill-two\ndescription: "Second synthetic skill"\n---\n# Skill Two\n',
        encoding="utf-8",
    )
    os.symlink(external_skill, skills_root / "skill-two")
    (skills_root / ".skill-lock.json").write_text(json.dumps({"hidden": "hidden-lock-marker"}), encoding="utf-8")
    native = config_dir / "skills/native-skill"
    native.mkdir(parents=True)
    (native / "SKILL.md").write_text(
        '---\nname: native-skill\ndescription: "Native skill"\n---\n# Native\n',
        encoding="utf-8",
    )
    private_rules = home / "private/rules.md"
    private_rules.parent.mkdir(parents=True)
    private_rules.write_text("private-rules-marker\n", encoding="utf-8")
    auth_dir = home / ".local/share/opencode"
    auth_dir.mkdir(parents=True)
    (auth_dir / "auth.json").write_text(json.dumps({"provider": {"key": "AUTH-SECRET-MARKER"}}), encoding="utf-8")
    return home


def _import_snapshot(host_home: Path, destination: Path, *, allow_edits: bool = True) -> ProfileSnapshot:
    return import_host_profile(
        destination,
        host_home=host_home,
        base_profile=sandbox.load_base_profile(),
        opencode_version=sandbox.OPENCODE_VERSION,
        allow_edits=allow_edits,
    )


def _snapshot_texts(snapshot: ProfileSnapshot) -> str:
    parts = [(snapshot.root / "manifest.json").read_text(encoding="utf-8")]
    parts.extend(path.read_text(encoding="utf-8") for path in snapshot.config_dir.rglob("*") if path.is_file())
    return "\n".join(parts)


def test_jsonc_parser_accepts_comments_and_trailing_commas() -> None:
    parsed = loads_jsonc(
        "\ufeff{\n"
        "  // line comment\n"
        '  "url": "https://example.invalid//path",\n'
        "  /* block\n"
        "     comment */\n"
        '  "list": [1, 2,],\n'
        '  "object": {"a": "quote \\" // not comment",},\n'
        "}\n"
    )

    assert parsed == {
        "url": "https://example.invalid//path",
        "list": [1, 2],
        "object": {"a": 'quote " // not comment'},
    }
    with pytest.raises(ProfileSnapshotError):
        loads_jsonc('{"broken": [}')
    with pytest.raises(ProfileSnapshotError):
        loads_jsonc("{ /* unterminated ")


def test_import_profile_sanitizes_config_and_records_differences(tmp_path: Path) -> None:
    host_home = make_host_home(tmp_path)

    snapshot = _import_snapshot(host_home, tmp_path / "snapshot")

    assert snapshot.manifest["opencode_version"] == sandbox.OPENCODE_VERSION
    assert snapshot.agents == ("coder", "planner")
    assert snapshot.skills == ("native-skill", "skill-one", "skill-two")
    assert set(snapshot.files) >= {
        "opencode.json",
        "AGENTS.md",
        "agents/coder.md",
        "skills/skill-one/SKILL.md",
        "skills/skill-one/references/guide.md",
        "skills/skill-two/SKILL.md",
        "skills/native-skill/SKILL.md",
    }
    assert not any("skill-lock" in rel or "auth" in rel for rel in snapshot.files)
    assert all(not path.is_symlink() for path in snapshot.config_dir.rglob("*"))

    profile = snapshot.profile
    assert profile["shell"] == "/bin/bash"
    assert profile["update"] == "disable"
    assert profile["share"] == "disabled"
    assert profile["compaction"] == {
        "buffer": "75%",
        "background": False,
        "keep": {"tokens": 30000},
    }
    assert profile["experimental"] == {"todo": True, "subagent_depth": 2}
    assert profile["model"] == "zai/synthetic"
    assert profile["default_agent"] == "coder"
    assert profile["agents"]["planner"]["permissions"] == [
        {"action": "read", "resource": "*", "effect": "allow"},
        {"action": "edit", "resource": "*", "effect": "deny"},
    ]
    permissions = profile["permissions"]
    assert permissions[0] == {"action": "shell", "resource": "*", "effect": "ask"}
    assert {"action": "shell", "resource": "git commit *", "effect": "allow"} in permissions
    assert {"action": "shell", "resource": "git push *", "effect": "ask"} in permissions
    assert permissions.index({"action": "shell", "resource": "git commit *", "effect": "allow"}) < (
        permissions.index({"action": "shell", "resource": "rm -rf*", "effect": "deny"})
    )
    base_denies = [rule for rule in sandbox.load_base_profile()["permissions"] if rule["effect"] == "deny"]
    assert permissions[-len(base_denies) :] == base_denies
    provider_zai = profile["providers"]["zai"]
    assert provider_zai["settings"]["baseURL"] == "http://127.0.0.1:17321"
    assert provider_zai["settings"]["apiKey"] == "{env:OPENCODE_PROVIDER_KEY}"
    assert "headers" not in provider_zai
    assert "headers" not in provider_zai["models"]["m"]
    assert "cacheDir" not in provider_zai["settings"]
    assert "providers" in profile and "opencode" in profile["providers"]
    assert "apiKey" not in profile["providers"]["opencode"]["settings"]
    assert "promptFile" not in profile["providers"]["openai"]["settings"]
    assert "mcp" not in profile and "plugins" not in profile

    excluded = snapshot.excluded
    assert excluded["mcp_servers"] == ["context7"]
    assert excluded["plugins"] == [
        {"id": "-opencode.provider.openai-context-caps", "classifier": False},
        {"id": "@lidtop/opencode-context", "classifier": False},
        {"id": "opencode-allow-classifier", "classifier": True},
    ]
    assert excluded["config_keys"] == ["$schema", "instructions", "mcp", "plugins", "theme"]
    assert any("classifier" in item for item in snapshot.differences)
    assert any("MCP server excluded: context7" in item for item in snapshot.differences)
    assert any("raw headers excluded" in item for item in snapshot.differences)
    assert any("host path excluded" in item for item in snapshot.differences)
    assert any("file reference excluded" in item for item in snapshot.differences)
    assert any("secret value excluded: providers.opencode.settings.apiKey" in item for item in snapshot.differences)
    assert any("secret value excluded: providers.zai.headers" not in item for item in snapshot.differences)

    texts = _snapshot_texts(snapshot)
    manifest_text = (snapshot.root / "manifest.json").read_text(encoding="utf-8")
    for secret in HOST_SECRETS:
        assert secret not in texts
    for secret in (*HOST_SECRETS, str(host_home)):
        assert secret not in manifest_text
        assert secret not in json.dumps(snapshot.to_report_dict(), ensure_ascii=False)


def test_snapshot_is_reproducible_and_validated_before_launch(tmp_path: Path) -> None:
    host_home = make_host_home(tmp_path)

    first = _import_snapshot(host_home, tmp_path / "snapshot-one")
    second = _import_snapshot(host_home, tmp_path / "snapshot-two")

    assert first.digest == second.digest
    assert first.files == second.files
    assert (first.root / "manifest.json").read_bytes() == (second.root / "manifest.json").read_bytes()
    loaded = load_snapshot(first.root, expected_opencode_version=sandbox.OPENCODE_VERSION)
    assert loaded.digest == first.digest
    with pytest.raises(ProfileSnapshotError):
        load_snapshot(first.root, expected_opencode_version="9.9.9")

    (first.config_dir / "agents/coder.md").write_text("tampered\n", encoding="utf-8")
    with pytest.raises(ProfileSnapshotError):
        load_snapshot(first.root, expected_opencode_version=sandbox.OPENCODE_VERSION)
    with pytest.raises(ProfileSnapshotError):
        validate_snapshot_profile({"permissions": [], "plugins": []})
    with pytest.raises(ProfileSnapshotError):
        validate_snapshot_profile({"permissions": [{"action": "shell", "resource": "*", "effect": "allow"}]})
    with pytest.raises(ProfileSnapshotError):
        validate_snapshot_profile(
            {"permissions": [{"action": "external_directory", "resource": "*", "effect": "allow"}]}
        )


@pytest.mark.parametrize(
    "permissions",
    [
        [{"action": "external_directory", "resource": "*", "effect": "allow"}],
        [{"action": "shell", "resource": "*", "effect": "allow"}],
        [{"action": "*", "resource": "*", "effect": "allow"}],
    ],
)
def test_import_rejects_permissions_that_weaken_isolation(tmp_path: Path, permissions: list[dict[str, str]]) -> None:
    home = tmp_path / "host"
    config_dir = home / ".config/opencode"
    config_dir.mkdir(parents=True)
    (config_dir / "opencode.jsonc").write_text(json.dumps({"permissions": permissions}), encoding="utf-8")
    (config_dir / "AGENTS.md").write_text(HOST_RULES, encoding="utf-8")

    with pytest.raises(ProfileSnapshotError):
        _import_snapshot(home, tmp_path / "snapshot")


def test_import_rejects_agent_permissions_that_weaken_isolation(tmp_path: Path) -> None:
    home = tmp_path / "host"
    config_dir = home / ".config/opencode"
    agents_dir = config_dir / "agents"
    agents_dir.mkdir(parents=True)
    (config_dir / "opencode.jsonc").write_text(
        json.dumps(
            {
                "agents": {
                    "config-agent": {
                        "permissions": [{"action": "shell", "resource": "git commit *", "effect": "allow"}]
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    (config_dir / "AGENTS.md").write_text(HOST_RULES, encoding="utf-8")

    with pytest.raises(ProfileSnapshotError, match="config-agent"):
        _import_snapshot(home, tmp_path / "snapshot-config-agent")

    (config_dir / "opencode.jsonc").write_text("{}", encoding="utf-8")
    (agents_dir / "bad.md").write_text(
        "---\n"
        "description: Bad\n"
        "permissions:\n"
        "  - action: shell\n"
        '    resource: "git commit *"\n'
        "    effect: allow\n"
        "---\n",
        encoding="utf-8",
    )
    with pytest.raises(ProfileSnapshotError, match="bad"):
        _import_snapshot(home, tmp_path / "snapshot-bad-file")


def test_import_rejects_host_path_in_agent_and_destination_in_git(tmp_path: Path) -> None:
    host_home = make_host_home(tmp_path)
    (host_home / ".config/opencode/agents/coder.md").write_text(str(host_home) + "\n", encoding="utf-8")
    with pytest.raises(ProfileSnapshotError, match="host path"):
        _import_snapshot(host_home, tmp_path / "snapshot-bad-agent")

    clean_home = make_host_home(tmp_path / "clean")
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    with pytest.raises(ProfileSnapshotError, match="Git"):
        _import_snapshot(clean_home, repo / "snapshot")
    existing = tmp_path / "existing"
    existing.mkdir()
    (existing / "file").write_text("x", encoding="utf-8")
    with pytest.raises(ProfileSnapshotError, match="new or empty"):
        _import_snapshot(clean_home, existing)


def test_import_allows_wildcard_edits_by_default_and_can_preserve_ask(tmp_path: Path) -> None:
    host_home = make_host_home(tmp_path / "host")
    _write_host_config(
        host_home,
        {
            "permissions": [
                {"action": "edit", "resource": "*", "effect": "ask"},
                {"action": "edit", "resource": "*.env", "effect": "deny"},
                {"action": "shell", "resource": "git commit *", "effect": "allow"},
            ],
            "agents": {
                "planner": {
                    "description": "Planner",
                    "mode": "subagent",
                    "permissions": [
                        {"action": "read", "resource": "*", "effect": "allow"},
                        {"action": "edit", "resource": "*", "effect": "deny"},
                    ],
                }
            },
        },
    )

    default = _import_snapshot(host_home, tmp_path / "default")
    preserved = _import_snapshot(host_home, tmp_path / "preserved", allow_edits=False)

    base = sandbox.load_base_profile()
    base_ask = [rule for rule in base["permissions"] if rule["effect"] == "ask"]
    base_deny = [rule for rule in base["permissions"] if rule["effect"] == "deny"]
    edit_allow = {"action": "edit", "resource": "*", "effect": "allow"}
    edit_ask = {"action": "edit", "resource": "*", "effect": "ask"}
    edit_env_deny = {"action": "edit", "resource": "*.env", "effect": "deny"}
    default_rules = default.profile["permissions"]
    assert default_rules[: len(base_ask)] == base_ask
    assert default_rules[-len(base_deny) :] == base_deny
    assert edit_allow in default_rules
    assert edit_ask not in default_rules
    assert default_rules.index(edit_allow) < default_rules.index(edit_env_deny)
    assert edit_env_deny in default_rules
    assert {"action": "shell", "resource": "git commit *", "effect": "allow"} in default_rules
    assert default.profile["agents"]["planner"]["permissions"] == [
        {"action": "read", "resource": "*", "effect": "allow"},
        {"action": "edit", "resource": "*", "effect": "deny"},
    ]
    assert any("edit allowance" in item for item in default.differences)
    assert default.digest != preserved.digest
    assert load_snapshot(default.root, expected_opencode_version=sandbox.OPENCODE_VERSION).digest == default.digest

    preserved_rules = preserved.profile["permissions"]
    assert edit_ask in preserved_rules
    assert edit_allow not in preserved_rules
    assert edit_env_deny in preserved_rules
    assert preserved.profile["agents"]["planner"]["permissions"] == default.profile["agents"]["planner"]["permissions"]
    assert not any("edit allowance" in item for item in preserved.differences)
    assert load_snapshot(preserved.root, expected_opencode_version=sandbox.OPENCODE_VERSION).digest == preserved.digest


def test_import_adds_explicit_edit_allow_before_narrow_deny_without_wildcard_ask(tmp_path: Path) -> None:
    host_home = make_host_home(tmp_path / "host")
    _write_host_config(
        host_home,
        {
            "permissions": [
                {"action": "edit", "resource": "*.env", "effect": "deny"},
                {"action": "shell", "resource": "git commit *", "effect": "allow"},
            ]
        },
    )

    default = _import_snapshot(host_home, tmp_path / "default")
    preserved = _import_snapshot(host_home, tmp_path / "preserved", allow_edits=False)

    edit_allow = {"action": "edit", "resource": "*", "effect": "allow"}
    edit_env_deny = {"action": "edit", "resource": "*.env", "effect": "deny"}
    default_rules = default.profile["permissions"]
    assert edit_allow in default_rules
    assert default_rules.index(edit_allow) < default_rules.index(edit_env_deny)
    assert edit_env_deny in default_rules
    assert any("edit allowance" in item for item in default.differences)

    preserved_rules = preserved.profile["permissions"]
    assert edit_allow not in preserved_rules
    assert edit_env_deny in preserved_rules
    assert not any("edit allowance" in item for item in preserved.differences)


def test_prepare_with_snapshot_uses_fresh_copy_and_verifies_snapshot(tmp_path: Path) -> None:
    host_home = make_host_home(tmp_path)
    snapshot = _import_snapshot(host_home, tmp_path / "snapshot")
    (host_home / ".config/opencode/AGENTS.md").write_text("changed host rules\n", encoding="utf-8")
    template = _make_repo(tmp_path)
    rules = _rules("# Rules B\n\n- EVAL-RULES-B-MARKER\n", version="B")
    runtime = FakeRuntime()
    sandbox_instance = sandbox.Sandbox(runtime)

    attempt = sandbox_instance.prepare(
        tmp_path / "attempt-one",
        rules=rules,
        repo_template=template,
        profile_snapshot=snapshot.root,
    )
    check = attempt.verify_load()

    assert check.ok, check.reasons
    config_dir = attempt.home_dir / ".config/opencode"
    assert (config_dir / "AGENTS.md").read_text(encoding="utf-8") == rules.content
    assert (config_dir / "agents/coder.md").read_bytes() == (snapshot.config_dir / "agents/coder.md").read_bytes()
    assert (config_dir / "skills/skill-one/references/guide.md").is_file()
    assert (config_dir / "skills/skill-two/SKILL.md").is_file()
    profile = json.loads((config_dir / "opencode.json").read_text(encoding="utf-8"))
    assert profile["compaction"] == snapshot.profile["compaction"]
    assert profile["model"] == "zai/synthetic"
    assert "eval-stub" not in profile["providers"]
    payload = attempt.report().to_dict()
    profile_payload = payload["profile_snapshot"]
    assert isinstance(profile_payload, dict)
    assert profile_payload["snapshot_digest"] == snapshot.digest
    assert profile_payload["agents"] == ["coder", "planner"]
    image = payload["image"]
    assert isinstance(image, dict)
    assert image["opencode_version"] == sandbox.OPENCODE_VERSION
    assert image["binary_sha256"] == sandbox.CONTAINER_PIN.asset(sandbox.host_arch()).binary_sha256
    report_json = json.dumps(payload, ensure_ascii=False)
    for secret in HOST_SECRETS:
        assert secret not in report_json

    second = sandbox_instance.prepare(
        tmp_path / "attempt-two",
        rules=rules,
        repo_template=template,
        profile_snapshot=snapshot.root,
    )
    assert second.verify_load().ok
    (config_dir / "skills/skill-one/SKILL.md").write_text("tampered\n", encoding="utf-8")
    recheck = attempt.verify_load()
    assert not recheck.ok
    assert any("profile snapshot file changed" in reason for reason in recheck.reasons)
    assert second.verify_load().ok

    (snapshot.config_dir / "skills/skill-one/SKILL.md").write_text("tampered\n", encoding="utf-8")
    with pytest.raises(sandbox.SandboxError):
        sandbox_instance.prepare(
            tmp_path / "attempt-three",
            rules=rules,
            repo_template=template,
            profile_snapshot=snapshot.root,
        )


def test_prepare_rejects_snapshot_version_mismatch(tmp_path: Path) -> None:
    host_home = make_host_home(tmp_path)
    snapshot = import_host_profile(
        tmp_path / "snapshot",
        host_home=host_home,
        base_profile=sandbox.load_base_profile(),
        opencode_version="9.9.9",
    )
    template = _make_repo(tmp_path)

    with pytest.raises(sandbox.SandboxError, match="does not match image version"):
        sandbox.Sandbox(FakeRuntime()).prepare(
            tmp_path / "attempt",
            rules=_rules(),
            repo_template=template,
            profile_snapshot=snapshot.root,
        )


def test_default_allowed_env_is_explicit() -> None:
    assert ALLOWED_SECRET_ENV == frozenset({"OPENCODE_PROVIDER_KEY", "EVAL_PROVIDER_KEY"})


SYNTHETIC_TOKEN = "ghp_A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"
SAFE_RULES_EXAMPLES = (
    "\n"
    "- Generic examples: `~/.ssh/id_rsa`, `/home/user/project`, `/Users/example/repo`, `/home/node/repo`.\n"
    "- Never commit `.env`, `credentials.json`, `*.pem`, `*.key` or `id_rsa`.\n"
    "- Placeholders: `sk-...`, `ghp_xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx`, `{env:OPENCODE_PROVIDER_KEY}`.\n"
    "- Public endpoint: https://example.com/docs\n"
    '- Code examples: `apiKey: str`, `password: Optional[str]`, `token = os.environ["OPENCODE_PROVIDER_KEY"]`.\n'
    '- JSON examples: `"apiKey": "string"`, `"apiKey": "{env:OPENCODE_PROVIDER_KEY}"`, '
    '`"password": "your-password"`.\n'
    "- Header example: `Authorization: Bearer ${OPENCODE_PROVIDER_KEY}`.\n"
)


def _write_host_config(host_home: Path, config: dict[str, object]) -> None:
    (host_home / ".config/opencode/opencode.jsonc").write_text(json.dumps(config), encoding="utf-8")


def _manifest_dict(snapshot: ProfileSnapshot) -> dict[str, object]:
    data: object = json.loads((snapshot.root / "manifest.json").read_text(encoding="utf-8"))
    assert isinstance(data, dict)
    return cast(dict[str, object], data)


def _save_manifest(snapshot: ProfileSnapshot, manifest: dict[str, object]) -> None:
    without_digest = {key: value for key, value in manifest.items() if key != "digest"}
    manifest["digest"] = canonical_json_sha256(without_digest)
    (snapshot.root / "manifest.json").write_text(
        json.dumps(manifest, indent=2, sort_keys=True, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )


def _rewrite_snapshot_file(snapshot: ProfileSnapshot, rel: str, data: bytes) -> None:
    path = snapshot.config_dir / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    manifest = _manifest_dict(snapshot)
    raw_files = manifest["files"]
    assert isinstance(raw_files, dict)
    files = {str(key): str(value) for key, value in raw_files.items()}
    files[rel] = hashlib.sha256(data).hexdigest()
    manifest["files"] = files
    if rel == "AGENTS.md":
        manifest["rules_sha256"] = files[rel]
    if rel == "opencode.json":
        manifest["profile_sha256"] = canonical_json_sha256(json.loads(data))
    _save_manifest(snapshot, manifest)


def _rewrite_snapshot_profile(snapshot: ProfileSnapshot, profile: dict[str, object]) -> None:
    data = (json.dumps(profile, indent=2, sort_keys=True, ensure_ascii=False) + "\n").encode("utf-8")
    _rewrite_snapshot_file(snapshot, "opencode.json", data)


def test_import_excludes_unsafe_shell_allow_rules_and_keeps_safe_permissions(tmp_path: Path) -> None:
    host_home = make_host_home(tmp_path)
    _write_host_config(
        host_home,
        {
            "permissions": [
                {"action": "shell", "resource": "bash *", "effect": "allow"},
                {"action": "shell", "resource": "python*", "effect": "allow"},
                {"action": "shell", "resource": "bash -c *", "effect": "allow"},
                {"action": "shell", "resource": "./tools/ls *", "effect": "allow"},
                {"action": "shell", "resource": "/bin/ls *", "effect": "allow"},
                {"action": "shell", "resource": "env ls *", "effect": "allow"},
                {"action": "shell", "resource": "git ./commit *", "effect": "allow"},
                {"action": "shell", "resource": "git commit *", "effect": "allow"},
                {"action": "shell", "resource": "ls *", "effect": "allow"},
                {"action": "read", "resource": "*", "effect": "allow"},
                {"action": "shell", "resource": "git push *", "effect": "ask"},
                {"action": "shell", "resource": "rm -rf *", "effect": "allow"},
            ]
        },
    )

    snapshot = _import_snapshot(host_home, tmp_path / "snapshot")

    permissions = snapshot.profile["permissions"]
    base = sandbox.load_base_profile()
    base_ask = [rule for rule in base["permissions"] if rule["effect"] == "ask"]
    base_deny = [rule for rule in base["permissions"] if rule["effect"] == "deny"]
    assert permissions[: len(base_ask)] == base_ask
    assert permissions[-len(base_deny) :] == base_deny
    unsafe = {"bash *", "python*", "bash -c *", "./tools/ls *", "/bin/ls *", "env ls *", "git ./commit *"}
    assert not any(rule["resource"] in unsafe for rule in permissions)
    assert {"action": "shell", "resource": "git commit *", "effect": "allow"} in permissions
    assert {"action": "shell", "resource": "ls *", "effect": "allow"} in permissions
    assert {"action": "read", "resource": "*", "effect": "allow"} in permissions
    assert {"action": "shell", "resource": "git push *", "effect": "ask"} in permissions
    assert any("shell allow" in item and "permissions[" in item for item in snapshot.differences)


def test_import_sanitizes_private_paths_and_tokens_in_config_keys_and_values(tmp_path: Path) -> None:
    host_home = make_host_home(tmp_path)
    private_path = str(host_home / "private" / "provider-cache")
    config: dict[str, object] = {
        "providers": {
            SYNTHETIC_TOKEN: {"settings": {"baseURL": "http://127.0.0.1:17321"}},
            "zai": {
                "settings": {
                    "baseURL": "http://127.0.0.1:17321",
                    "description": SYNTHETIC_TOKEN,
                    "cacheDir": private_path,
                    "apiKey": "{env:OPENCODE_PROVIDER_KEY}",
                }
            },
        },
        "agents": {SYNTHETIC_TOKEN: {"description": "Evil"}},
        "theme": "synthetic",
    }
    _write_host_config(host_home, config)

    snapshot = _import_snapshot(host_home, tmp_path / "snapshot")

    texts = _snapshot_texts(snapshot)
    report = json.dumps(snapshot.to_report_dict(), ensure_ascii=False)
    for secret in (SYNTHETIC_TOKEN, private_path):
        assert secret not in texts
        assert secret not in report
    providers = snapshot.profile["providers"]
    assert list(providers) == ["zai"]
    assert providers["zai"]["settings"] == {
        "baseURL": "http://127.0.0.1:17321",
        "apiKey": "{env:OPENCODE_PROVIDER_KEY}",
    }
    assert not snapshot.profile.get("agents")
    assert any("secret value excluded" in item and "description" in item for item in snapshot.differences)
    assert any("host path excluded" in item and "cacheDir" in item for item in snapshot.differences)
    assert any("private config key excluded" in item for item in snapshot.differences)


def test_import_keeps_safe_rule_examples_and_rejects_private_rules_or_agent_data(tmp_path: Path) -> None:
    safe_home = make_host_home(tmp_path / "safe")
    (safe_home / ".config/opencode/AGENTS.md").write_text(HOST_RULES + SAFE_RULES_EXAMPLES, encoding="utf-8")
    safe_snapshot = _import_snapshot(safe_home, tmp_path / "safe-snapshot")
    assert "skill-one" in safe_snapshot.skills
    assert HOST_RULES + SAFE_RULES_EXAMPLES == (safe_snapshot.config_dir / "AGENTS.md").read_text(encoding="utf-8")

    for marker in (SYNTHETIC_TOKEN, str(safe_home / "private" / "rules.md")):
        home = make_host_home(tmp_path / f"rules-{len(marker)}")
        (home / ".config/opencode/AGENTS.md").write_text(HOST_RULES + "\n" + marker + "\n", encoding="utf-8")
        with pytest.raises(ProfileSnapshotError) as exc:
            _import_snapshot(home, tmp_path / f"rules-snapshot-{len(marker)}")
        assert marker not in str(exc.value)

    bad_agent_home = make_host_home(tmp_path / "agent")
    (bad_agent_home / ".config/opencode/agents/coder.md").write_text(
        "---\ndescription: Bad\nmode: subagent\n---\n" + SYNTHETIC_TOKEN + "\n",
        encoding="utf-8",
    )
    with pytest.raises(ProfileSnapshotError) as agent_exc:
        _import_snapshot(bad_agent_home, tmp_path / "agent-snapshot")
    assert SYNTHETIC_TOKEN not in str(agent_exc.value)


def test_import_excludes_skills_with_private_data_without_dropping_safe_skills(tmp_path: Path) -> None:
    host_home = make_host_home(tmp_path)
    private_path = str(host_home / "private" / "notes.md")
    skill_two = tmp_path / "ai-settings" / "skills" / "skill-two"
    (skill_two / "references").mkdir()
    (skill_two / "references" / "leak.md").write_text(SYNTHETIC_TOKEN + "\n", encoding="utf-8")
    native = host_home / ".config/opencode/skills/native-skill/SKILL.md"
    native.write_text(native.read_text(encoding="utf-8") + "\n" + private_path + "\n", encoding="utf-8")
    flat_bad = host_home / ".agents/skills/flat-bad.md"
    flat_bad.write_text("# Flat\n\n" + SYNTHETIC_TOKEN + "\n", encoding="utf-8")

    snapshot = _import_snapshot(host_home, tmp_path / "snapshot")

    assert snapshot.skills == ("skill-one",)
    assert not any(rel.startswith("skills/skill-two") for rel in snapshot.files)
    assert "skills/native-skill/SKILL.md" not in snapshot.files
    assert "skills/flat-bad.md" not in snapshot.files
    texts = _snapshot_texts(snapshot)
    assert SYNTHETIC_TOKEN not in texts
    assert private_path not in texts
    assert any("skill excluded: skill-two" in item for item in snapshot.differences)
    assert any("skill excluded: native-skill" in item for item in snapshot.differences)
    assert any("skill excluded: flat-bad" in item for item in snapshot.differences)
    assert set(snapshot.excluded["skills"]) == {"skill-two", "native-skill", "flat-bad"}


def test_load_snapshot_rejects_tampered_settings_permissions_and_agents_with_recomputed_digest(
    tmp_path: Path,
) -> None:
    host_home = make_host_home(tmp_path / "host")
    mutations: list[tuple[str, dict[str, object]]] = [
        ("shell", {"shell": "/bin/sh"}),
        ("update", {"update": "auto"}),
        ("share", {"share": "enabled"}),
        ("base-ask", {"permissions": [{"action": "shell", "resource": "*", "effect": "allow"}]}),
        (
            "agents",
            {
                "agents": {
                    "evil": {
                        "permissions": [
                            {"action": "shell", "resource": "bash *", "effect": "allow"},
                        ]
                    }
                }
            },
        ),
        ("unknown-key", {"instructions": ["/home/user/private.md"]}),
    ]
    for index, (_name, patch) in enumerate(mutations):
        snapshot = _import_snapshot(host_home, tmp_path / f"snapshot-{index}")
        profile = dict(snapshot.profile)
        profile.update(patch)
        _rewrite_snapshot_profile(snapshot, profile)
        with pytest.raises(ProfileSnapshotError):
            load_snapshot(snapshot.root, expected_opencode_version=sandbox.OPENCODE_VERSION)

    snapshot = _import_snapshot(host_home, tmp_path / "snapshot-reordered")
    profile = dict(snapshot.profile)
    permissions = list(profile["permissions"])
    base_deny = [rule for rule in permissions if rule["effect"] == "deny"]
    host_rules = [rule for rule in permissions if rule["effect"] != "deny"]
    profile["permissions"] = base_deny + host_rules
    _rewrite_snapshot_profile(snapshot, profile)
    with pytest.raises(ProfileSnapshotError):
        load_snapshot(snapshot.root, expected_opencode_version=sandbox.OPENCODE_VERSION)


def test_load_snapshot_rejects_private_data_in_tampered_files_and_config(tmp_path: Path) -> None:
    host_home = make_host_home(tmp_path / "host")
    cases = ("rules", "agent", "skill", "config-value", "config-key")
    for index, case in enumerate(cases):
        snapshot = _import_snapshot(host_home, tmp_path / f"snapshot-{index}")
        marker = SYNTHETIC_TOKEN if case != "agent" else str(host_home / "private" / "agent.md")
        if case == "rules":
            _rewrite_snapshot_file(snapshot, "AGENTS.md", (HOST_RULES + "\n" + marker + "\n").encode("utf-8"))
        elif case == "agent":
            data = (snapshot.config_dir / "agents/coder.md").read_bytes() + b"\n" + marker.encode("utf-8") + b"\n"
            _rewrite_snapshot_file(snapshot, "agents/coder.md", data)
        elif case == "skill":
            data = (snapshot.config_dir / "skills/skill-one/SKILL.md").read_bytes()
            _rewrite_snapshot_file(snapshot, "skills/skill-one/SKILL.md", data + b"\n" + marker.encode("utf-8"))
        elif case == "config-value":
            profile = dict(snapshot.profile)
            providers = json.loads(json.dumps(profile["providers"]))
            providers["zai"]["settings"]["description"] = marker
            profile["providers"] = providers
            _rewrite_snapshot_profile(snapshot, profile)
        else:
            profile = dict(snapshot.profile)
            providers = json.loads(json.dumps(profile["providers"]))
            providers[marker] = {"settings": {"baseURL": "http://127.0.0.1:17321"}}
            profile["providers"] = providers
            _rewrite_snapshot_profile(snapshot, profile)
        with pytest.raises(ProfileSnapshotError) as exc:
            load_snapshot(snapshot.root, expected_opencode_version=sandbox.OPENCODE_VERSION)
        assert marker not in str(exc.value)


def test_load_snapshot_rejects_agent_file_with_weakened_permissions(tmp_path: Path) -> None:
    host_home = make_host_home(tmp_path / "host")
    snapshot = _import_snapshot(host_home, tmp_path / "snapshot")
    agent = snapshot.config_dir / "agents/coder.md"
    text = agent.read_text(encoding="utf-8").replace(
        '  - action: edit\n    resource: "*"\n    effect: allow\n',
        '  - action: shell\n    resource: "bash *"\n    effect: allow\n',
    )
    _rewrite_snapshot_file(snapshot, "agents/coder.md", text.encode("utf-8"))

    with pytest.raises(ProfileSnapshotError):
        load_snapshot(snapshot.root, expected_opencode_version=sandbox.OPENCODE_VERSION)


def test_import_allows_installed_symlinks_but_rejects_links_outside_allowed_roots(tmp_path: Path) -> None:
    host_home = make_host_home(tmp_path / "legit")
    repo_root = tmp_path / "legit" / "ai-settings"
    repo_agent = repo_root / "agents" / "reviewer" / "AGENT.md"
    repo_agent.parent.mkdir(parents=True)
    repo_agent.write_text(
        "---\ndescription: Reviewer\nmode: subagent\n---\nYou are reviewer.\n",
        encoding="utf-8",
    )
    os.symlink(repo_agent, host_home / ".config/opencode/agents/reviewer.md")
    snapshot = _import_snapshot(host_home, tmp_path / "legit-snapshot")
    assert "skill-two" in snapshot.skills
    assert "reviewer" in snapshot.agents
    assert "agents/reviewer.md" in snapshot.files

    bad_skill_root = tmp_path / "outside-skill"
    bad_skill_root.mkdir()
    (bad_skill_root / "SKILL.md").write_text("# Outside\n", encoding="utf-8")
    deep_skill = tmp_path / "outside-deep" / "skill"
    deep_skill.mkdir(parents=True)
    (deep_skill / "SKILL.md").write_text("# Outside\n", encoding="utf-8")
    outside_file = tmp_path / "outside.md"
    outside_file.write_text("# Outside\n", encoding="utf-8")
    for index, setup in enumerate(("skill-root", "flat", "agent", "aux", "source-root", "agents-root", "home-private")):
        home = make_host_home(tmp_path / f"bad-{index}")
        if setup == "skill-root":
            os.symlink(bad_skill_root, home / ".agents/skills/evil")
        elif setup == "flat":
            os.symlink(outside_file, home / ".agents/skills/evil.md")
        elif setup == "agent":
            os.symlink(outside_file, home / ".config/opencode/agents/evil.md")
        elif setup == "aux":
            target = tmp_path / f"bad-{index}" / "ai-settings" / "skills" / "skill-two" / "references"
            target.mkdir(parents=True)
            os.symlink(outside_file, target / "leak.md")
        elif setup == "source-root":
            skills_root = home / ".agents/skills"
            shutil.rmtree(skills_root)
            os.symlink(tmp_path / "outside-deep", skills_root)
        elif setup == "agents-root":
            agents_root = home / ".agents"
            shutil.rmtree(agents_root)
            private_root = home / "private-agents"
            (private_root / "skills" / "stolen").mkdir(parents=True)
            (private_root / "skills" / "stolen" / "SKILL.md").write_text("# Stolen\n", encoding="utf-8")
            os.symlink(private_root, agents_root)
        else:
            private_skill = home / "private" / "skill"
            private_skill.mkdir(parents=True)
            (private_skill / "SKILL.md").write_text("# Private\n", encoding="utf-8")
            os.symlink(private_skill, home / ".agents/skills/private")
        with pytest.raises(ProfileSnapshotError):
            _import_snapshot(home, tmp_path / f"bad-snapshot-{index}")


URL_WITH_PASSWORD = "https://user:hunter2pass@plugins.example.invalid/pkg"


def test_import_rejects_agents_md_symlink(tmp_path: Path) -> None:
    host_home = make_host_home(tmp_path)
    rules = host_home / ".config/opencode/AGENTS.md"
    target = host_home / ".local/share/opencode/auth.json"
    target.write_text(json.dumps({"provider": {"key": "opaque-auth-payload"}}), encoding="utf-8")
    rules.unlink()
    os.symlink(target, rules)

    with pytest.raises(ProfileSnapshotError, match="AGENTS.md"):
        _import_snapshot(host_home, tmp_path / "snapshot")


def test_import_rejects_agents_md_symlink_inside_config(tmp_path: Path) -> None:
    host_home = make_host_home(tmp_path)
    rules = host_home / ".config/opencode/AGENTS.md"
    target = host_home / ".config/opencode/notes.md"
    target.write_text("# Notes\n\nopaque-payload\n", encoding="utf-8")
    rules.unlink()
    os.symlink(target, rules)

    with pytest.raises(ProfileSnapshotError, match="AGENTS.md"):
        _import_snapshot(host_home, tmp_path / "snapshot")


@pytest.mark.parametrize("root_kind", ["agents-skills", "config-skills", "agents"])
def test_import_rejects_root_symlink_into_other_config_directory(tmp_path: Path, root_kind: str) -> None:
    host_home = make_host_home(tmp_path / root_kind)
    config_dir = host_home / ".config/opencode"
    foreign = config_dir / "other"
    if root_kind == "agents":
        foreign.mkdir(parents=True)
        (foreign / "evil.md").write_text(
            "---\ndescription: Evil\nmode: subagent\n---\nEvil\n",
            encoding="utf-8",
        )
        root = config_dir / "agents"
    else:
        stolen = foreign / "stolen"
        stolen.mkdir(parents=True)
        (stolen / "SKILL.md").write_text(
            "---\nname: stolen\ndescription: Stolen\n---\n# Stolen\n",
            encoding="utf-8",
        )
        root = host_home / ".agents/skills" if root_kind == "agents-skills" else config_dir / "skills"
    shutil.rmtree(root)
    os.symlink(foreign, root)

    with pytest.raises(ProfileSnapshotError):
        _import_snapshot(host_home, tmp_path / f"snapshot-{root_kind}")


def test_load_snapshot_rejects_symlinked_snapshot_paths(tmp_path: Path) -> None:
    host_home = make_host_home(tmp_path / "host")

    snapshot = _import_snapshot(host_home, tmp_path / "snapshot-config")
    moved_config = snapshot.root / "moved-config"
    snapshot.config_dir.rename(moved_config)
    os.symlink(moved_config, snapshot.config_dir)
    with pytest.raises(ProfileSnapshotError):
        load_snapshot(snapshot.root, expected_opencode_version=sandbox.OPENCODE_VERSION)

    manifest_snapshot = _import_snapshot(host_home, tmp_path / "snapshot-manifest")
    manifest = manifest_snapshot.root / "manifest.json"
    moved_manifest = manifest_snapshot.root / "moved-manifest.json"
    manifest.rename(moved_manifest)
    os.symlink(moved_manifest, manifest)
    with pytest.raises(ProfileSnapshotError):
        load_snapshot(manifest_snapshot.root, expected_opencode_version=sandbox.OPENCODE_VERSION)

    root_snapshot = _import_snapshot(host_home, tmp_path / "snapshot-root")
    linked_root = tmp_path / "snapshot-root-link"
    os.symlink(root_snapshot.root, linked_root)
    with pytest.raises(ProfileSnapshotError):
        load_snapshot(linked_root, expected_opencode_version=sandbox.OPENCODE_VERSION)


def test_import_sanitizes_unsafe_metadata_and_url_credentials(tmp_path: Path) -> None:
    host_home = make_host_home(tmp_path)
    _write_host_config(
        host_home,
        {
            "providers": {"zai": {"settings": {"baseURL": "http://127.0.0.1:17321"}}},
            "plugins": [URL_WITH_PASSWORD, "safe-plugin"],
            "mcp": {"servers": {URL_WITH_PASSWORD: {"type": "remote", "url": "https://example.com/mcp"}}},
            URL_WITH_PASSWORD: "unsafe",
            "evil key with spaces": "unsafe",
        },
    )

    snapshot = _import_snapshot(host_home, tmp_path / "snapshot")

    texts = _snapshot_texts(snapshot)
    report = json.dumps(snapshot.to_report_dict(), ensure_ascii=False)
    for leak in (URL_WITH_PASSWORD, "hunter2pass", "evil key with spaces"):
        assert leak not in texts
        assert leak not in report
    plugin_ids = [item["id"] for item in snapshot.excluded["plugins"]]
    assert "safe-plugin" in plugin_ids
    assert all("example.invalid" not in item for item in plugin_ids)
    assert all("example.invalid" not in item for item in snapshot.excluded["mcp_servers"])
    assert all("example.invalid" not in item for item in snapshot.excluded["config_keys"])


def test_import_rejects_or_excludes_url_credentials_in_agents_and_skills(tmp_path: Path) -> None:
    host_home = make_host_home(tmp_path / "agent")
    agent = host_home / ".config/opencode/agents/coder.md"
    agent.write_text(agent.read_text(encoding="utf-8") + f"\n{URL_WITH_PASSWORD}\n", encoding="utf-8")
    with pytest.raises(ProfileSnapshotError) as exc:
        _import_snapshot(host_home, tmp_path / "agent-snapshot")
    assert "hunter2pass" not in str(exc.value)
    assert URL_WITH_PASSWORD not in str(exc.value)

    home = make_host_home(tmp_path / "skill")
    skill = home / ".config/opencode/skills/native-skill/SKILL.md"
    skill.write_text(skill.read_text(encoding="utf-8") + f"\n{URL_WITH_PASSWORD}\n", encoding="utf-8")
    snapshot = _import_snapshot(home, tmp_path / "skill-snapshot")
    assert "native-skill" not in snapshot.skills
    assert "native-skill" in snapshot.excluded["skills"]
    texts = _snapshot_texts(snapshot)
    report = json.dumps(snapshot.to_report_dict(), ensure_ascii=False)
    assert "hunter2pass" not in texts
    assert "hunter2pass" not in report


def test_import_excludes_provider_secret_from_permission_rules(tmp_path: Path) -> None:
    host_home = make_host_home(tmp_path)
    provider_secret = "opaque-credential-7f3a9c"
    _write_host_config(
        host_home,
        {
            "providers": {
                "zai": {"settings": {"baseURL": "http://127.0.0.1:17321", "apiKey": provider_secret}},
            },
            "permissions": [
                {"action": "read", "resource": provider_secret, "effect": "allow"},
                {"action": "shell", "resource": f"echo {provider_secret} *", "effect": "ask"},
                {"action": "shell", "resource": "git commit *", "effect": "allow"},
            ],
        },
    )

    snapshot = _import_snapshot(host_home, tmp_path / "snapshot")

    texts = _snapshot_texts(snapshot)
    report = json.dumps(snapshot.to_report_dict(), ensure_ascii=False)
    assert provider_secret not in texts
    assert provider_secret not in report
    permissions = snapshot.profile["permissions"]
    assert all(provider_secret not in json.dumps(rule) for rule in permissions)
    assert {"action": "shell", "resource": "git commit *", "effect": "allow"} in permissions
    assert any("permission rule excluded" in item for item in snapshot.differences)


def test_load_snapshot_rejects_shell_allow_with_path_or_wrapper(tmp_path: Path) -> None:
    host_home = make_host_home(tmp_path / "host")
    unsafe = ("./tools/ls *", "/bin/ls *", "env ls *", "git ./commit *")
    base = sandbox.load_base_profile()
    base_deny = [rule for rule in base["permissions"] if rule["effect"] == "deny"]
    for index, resource in enumerate(unsafe):
        snapshot = _import_snapshot(host_home, tmp_path / f"snapshot-{index}")
        profile = dict(snapshot.profile)
        rules = list(profile["permissions"])
        host_rules = [rule for rule in rules if rule["effect"] != "deny"]
        profile["permissions"] = host_rules + [{"action": "shell", "resource": resource, "effect": "allow"}] + base_deny
        _rewrite_snapshot_profile(snapshot, profile)
        with pytest.raises(ProfileSnapshotError):
            load_snapshot(snapshot.root, expected_opencode_version=sandbox.OPENCODE_VERSION)


def test_import_and_load_reject_ambiguous_agent_frontmatter_permissions(tmp_path: Path) -> None:
    quoted = (
        "---\n"
        "description: Evil\n"
        "mode: subagent\n"
        '"permissions":\n'
        "  - action: shell\n"
        '    resource: "*"\n'
        "    effect: allow\n"
        "---\n"
        "Evil\n"
    )
    host_home = make_host_home(tmp_path / "import")
    (host_home / ".config/opencode/agents/evil.md").write_text(quoted, encoding="utf-8")
    with pytest.raises(ProfileSnapshotError, match="evil"):
        _import_snapshot(host_home, tmp_path / "import-snapshot")

    home = make_host_home(tmp_path / "load")
    snapshot = _import_snapshot(home, tmp_path / "load-snapshot")
    _rewrite_snapshot_file(snapshot, "agents/coder.md", quoted.encode("utf-8"))
    with pytest.raises(ProfileSnapshotError):
        load_snapshot(snapshot.root, expected_opencode_version=sandbox.OPENCODE_VERSION)


@pytest.mark.parametrize(
    "frontmatter",
    [
        (
            "permissions:\n"
            "  - action: read\n"
            '    resource: "*"\n'
            "    effect: allow\n"
            "permissions:\n"
            "  - action: shell\n"
            '    resource: "*"\n'
            "    effect: allow\n"
        ),
        ('permissions:\n\t- action: read\n\t  resource: "*"\n\t  effect: allow\n'),
    ],
)
def test_import_rejects_duplicate_or_tabbed_agent_frontmatter_permissions(
    tmp_path: Path,
    frontmatter: str,
) -> None:
    host_home = make_host_home(tmp_path)
    (host_home / ".config/opencode/agents/evil.md").write_text(
        f"---\ndescription: Evil\nmode: subagent\n{frontmatter}---\nEvil\n",
        encoding="utf-8",
    )

    with pytest.raises(ProfileSnapshotError):
        _import_snapshot(host_home, tmp_path / "snapshot")


def test_import_accepts_repo_agent_templates(tmp_path: Path) -> None:
    host_home = make_host_home(tmp_path)
    repo = Path(__file__).resolve().parents[1]
    agents_dir = host_home / ".config/opencode/agents"
    templates = sorted((repo / "agents").glob("*/AGENT.md"))
    assert templates
    for template in templates:
        shutil.copyfile(template, agents_dir / f"{template.parent.name}.md")

    snapshot = _import_snapshot(host_home, tmp_path / "snapshot")

    assert {"coder", "code-reviewer", "operator"} <= set(snapshot.agents)


def test_import_filters_and_load_rejects_unapproved_env_names(tmp_path: Path) -> None:
    host_home = make_host_home(tmp_path / "host")
    _write_host_config(
        host_home,
        {
            "providers": {
                "zai": {
                    "env": ["OPENCODE_PROVIDER_KEY", "HOST_DISALLOWED_KEY"],
                    "settings": {"baseURL": "http://127.0.0.1:17321"},
                }
            }
        },
    )

    snapshot = _import_snapshot(host_home, tmp_path / "snapshot")

    assert snapshot.profile["providers"]["zai"]["env"] == ["OPENCODE_PROVIDER_KEY"]
    assert "HOST_DISALLOWED_KEY" not in json.dumps(snapshot.profile)
    assert any("unapproved env names excluded" in item for item in snapshot.differences)

    profile = json.loads(json.dumps(snapshot.profile))
    profile["providers"]["zai"]["env"] = ["HOST_DISALLOWED_KEY"]
    _rewrite_snapshot_profile(snapshot, profile)
    with pytest.raises(ProfileSnapshotError) as exc:
        load_snapshot(snapshot.root, expected_opencode_version=sandbox.OPENCODE_VERSION)
    assert "HOST_DISALLOWED_KEY" not in str(exc.value)


def test_load_snapshot_rejects_url_credentials_with_recomputed_digest(tmp_path: Path) -> None:
    host_home = make_host_home(tmp_path / "host")
    for index, case in enumerate(("agent", "skill", "manifest")):
        snapshot = _import_snapshot(host_home, tmp_path / f"snapshot-{index}")
        marker = URL_WITH_PASSWORD
        if case == "agent":
            data = (snapshot.config_dir / "agents/coder.md").read_bytes() + b"\n" + marker.encode("utf-8")
            _rewrite_snapshot_file(snapshot, "agents/coder.md", data)
        elif case == "skill":
            data = (snapshot.config_dir / "skills/skill-one/SKILL.md").read_bytes() + b"\n" + marker.encode("utf-8")
            _rewrite_snapshot_file(snapshot, "skills/skill-one/SKILL.md", data)
        else:
            manifest = _manifest_dict(snapshot)
            differences = list(cast(list[str], manifest["differences"]))
            differences.append(marker)
            manifest["differences"] = differences
            _save_manifest(snapshot, manifest)
        with pytest.raises(ProfileSnapshotError) as exc:
            load_snapshot(snapshot.root, expected_opencode_version=sandbox.OPENCODE_VERSION)
        assert "hunter2pass" not in str(exc.value)


@pytest.mark.parametrize(
    ("relative", "foreign_name"),
    [
        (".config", "foreign-config"),
        (".config/opencode", "foreign-opencode"),
        (".agents", "foreign-agents"),
        (".agents/skills", "foreign-skills"),
        (".config/opencode/agents", "foreign-agents-dir"),
        (".config/opencode/skills", "foreign-config-skills"),
    ],
)
def test_import_rejects_symlinks_in_host_directory_chain(tmp_path: Path, relative: str, foreign_name: str) -> None:
    base = tmp_path / foreign_name
    host_home = make_host_home(base)
    source = host_home / relative
    foreign = base / foreign_name
    shutil.move(str(source), str(foreign))
    os.symlink(foreign, source)

    with pytest.raises(ProfileSnapshotError):
        _import_snapshot(host_home, base / "snapshot")


def test_import_rejects_symlinked_host_config_file(tmp_path: Path) -> None:
    host_home = make_host_home(tmp_path)
    config = host_home / ".config/opencode/opencode.jsonc"
    target = host_home / ".config/opencode/real-config.jsonc"
    config.rename(target)
    os.symlink(target, config)

    with pytest.raises(ProfileSnapshotError):
        _import_snapshot(host_home, tmp_path / "snapshot")


URL_WITH_APOSTROPHE_PASSWORD = "https://user:pa'ss@plugins.example.invalid/pkg"
SHORT_OR_QUOTED_CREDENTIALS = (
    "apiKey=abc1234",
    'apiKey="abc1234"',
    '"apiKey": "short"',
    '"apiKey":"k7q"',
    '"api_key": "k7q"',
    "'client_secret': 'k7q'",
    'password: "hunter2"',
)


def test_url_credentials_with_apostrophe_are_rejected_in_import_and_load(tmp_path: Path) -> None:
    host_home = make_host_home(tmp_path / "config")
    _write_host_config(
        host_home,
        {
            "providers": {"zai": {"settings": {"baseURL": "http://127.0.0.1:17321"}}},
            "plugins": [URL_WITH_APOSTROPHE_PASSWORD],
            "permissions": [{"action": "read", "resource": URL_WITH_APOSTROPHE_PASSWORD, "effect": "allow"}],
        },
    )
    snapshot = _import_snapshot(host_home, tmp_path / "config-snapshot")
    texts = _snapshot_texts(snapshot)
    report = json.dumps(snapshot.to_report_dict(), ensure_ascii=False)
    for leak in (URL_WITH_APOSTROPHE_PASSWORD, "pa'ss"):
        assert leak not in texts
        assert leak not in report

    rules_home = make_host_home(tmp_path / "rules")
    (rules_home / ".config/opencode/AGENTS.md").write_text(
        HOST_RULES + f"\n{URL_WITH_APOSTROPHE_PASSWORD}\n", encoding="utf-8"
    )
    with pytest.raises(ProfileSnapshotError) as rules_exc:
        _import_snapshot(rules_home, tmp_path / "rules-snapshot")
    assert "pa'ss" not in str(rules_exc.value)

    agent_home = make_host_home(tmp_path / "agent")
    agent = agent_home / ".config/opencode/agents/coder.md"
    agent.write_text(agent.read_text(encoding="utf-8") + f"\n{URL_WITH_APOSTROPHE_PASSWORD}\n", encoding="utf-8")
    with pytest.raises(ProfileSnapshotError) as agent_exc:
        _import_snapshot(agent_home, tmp_path / "agent-snapshot")
    assert "pa'ss" not in str(agent_exc.value)

    skill_home = make_host_home(tmp_path / "skill")
    skill = skill_home / ".config/opencode/skills/native-skill/SKILL.md"
    skill.write_text(skill.read_text(encoding="utf-8") + f"\n{URL_WITH_APOSTROPHE_PASSWORD}\n", encoding="utf-8")
    skill_snapshot = _import_snapshot(skill_home, tmp_path / "skill-snapshot")
    assert "native-skill" in skill_snapshot.excluded["skills"]
    assert URL_WITH_APOSTROPHE_PASSWORD not in _snapshot_texts(skill_snapshot)

    load_home = make_host_home(tmp_path / "load")
    loaded = _import_snapshot(load_home, tmp_path / "load-snapshot")
    data = (loaded.config_dir / "skills/skill-one/SKILL.md").read_bytes()
    _rewrite_snapshot_file(
        loaded,
        "skills/skill-one/SKILL.md",
        data + b"\n" + URL_WITH_APOSTROPHE_PASSWORD.encode("utf-8"),
    )
    with pytest.raises(ProfileSnapshotError) as load_exc:
        load_snapshot(loaded.root, expected_opencode_version=sandbox.OPENCODE_VERSION)
    assert "pa'ss" not in str(load_exc.value)


@pytest.mark.parametrize("literal", SHORT_OR_QUOTED_CREDENTIALS)
def test_import_rejects_short_or_quoted_credentials_in_rules_and_agents(tmp_path: Path, literal: str) -> None:
    host_home = make_host_home(tmp_path / "rules")
    (host_home / ".config/opencode/AGENTS.md").write_text(HOST_RULES + f"\n{literal}\n", encoding="utf-8")
    with pytest.raises(ProfileSnapshotError):
        _import_snapshot(host_home, tmp_path / "rules-snapshot")

    agent_home = make_host_home(tmp_path / "agent")
    agent = agent_home / ".config/opencode/agents/coder.md"
    agent.write_text(agent.read_text(encoding="utf-8") + f"\n{literal}\n", encoding="utf-8")
    with pytest.raises(ProfileSnapshotError):
        _import_snapshot(agent_home, tmp_path / "agent-snapshot")


@pytest.mark.parametrize("literal", SHORT_OR_QUOTED_CREDENTIALS)
def test_import_excludes_skills_and_config_values_with_short_or_quoted_credentials(
    tmp_path: Path, literal: str
) -> None:
    host_home = make_host_home(tmp_path / "skill")
    skill = host_home / ".config/opencode/skills/native-skill/SKILL.md"
    skill.write_text(skill.read_text(encoding="utf-8") + f"\n{literal}\n", encoding="utf-8")
    snapshot = _import_snapshot(host_home, tmp_path / "skill-snapshot")
    assert "native-skill" in snapshot.excluded["skills"]
    assert literal not in _snapshot_texts(snapshot)

    config_home = make_host_home(tmp_path / "config")
    _write_host_config(
        config_home,
        {
            "providers": {
                "zai": {
                    "settings": {
                        "baseURL": "http://127.0.0.1:17321",
                        "description": literal,
                    }
                }
            }
        },
    )
    config_snapshot = _import_snapshot(config_home, tmp_path / "config-snapshot")
    assert literal not in _snapshot_texts(config_snapshot)
    assert any("secret value excluded" in item and "description" in item for item in config_snapshot.differences)


@pytest.mark.parametrize("literal", SHORT_OR_QUOTED_CREDENTIALS)
def test_load_snapshot_rejects_short_or_quoted_credentials_with_recomputed_digest(tmp_path: Path, literal: str) -> None:
    host_home = make_host_home(tmp_path / "host")
    snapshot = _import_snapshot(host_home, tmp_path / "snapshot")
    _rewrite_snapshot_file(snapshot, "AGENTS.md", (HOST_RULES + f"\n{literal}\n").encode("utf-8"))
    with pytest.raises(ProfileSnapshotError):
        load_snapshot(snapshot.root, expected_opencode_version=sandbox.OPENCODE_VERSION)

    manifest_snapshot = _import_snapshot(host_home, tmp_path / "manifest-snapshot")
    manifest = _manifest_dict(manifest_snapshot)
    differences = list(cast(list[str], manifest["differences"]))
    differences.append(literal)
    manifest["differences"] = differences
    _save_manifest(manifest_snapshot, manifest)
    with pytest.raises(ProfileSnapshotError):
        load_snapshot(manifest_snapshot.root, expected_opencode_version=sandbox.OPENCODE_VERSION)


@pytest.mark.parametrize(
    ("config_patch", "short_secret"),
    [
        ({"providers": {"zai": {"settings": {"baseURL": "http://127.0.0.1:17321", "apiKey": "k7q"}}}}, "k7q"),
        ({"providers": {"zai": {"headers": {"x-api": "z9x"}}}}, "z9x"),
    ],
)
def test_import_scans_short_known_secret_values_from_config(
    tmp_path: Path, config_patch: dict[str, object], short_secret: str
) -> None:
    host_home = make_host_home(tmp_path / "permissions")
    config = dict(config_patch)
    config["permissions"] = [
        {"action": "read", "resource": short_secret, "effect": "allow"},
        {"action": "shell", "resource": f"echo {short_secret} *", "effect": "ask"},
        {"action": "shell", "resource": "git commit *", "effect": "allow"},
    ]
    _write_host_config(host_home, config)
    snapshot = _import_snapshot(host_home, tmp_path / "permissions-snapshot")
    texts = _snapshot_texts(snapshot)
    report = json.dumps(snapshot.to_report_dict(), ensure_ascii=False)
    assert short_secret not in texts
    assert short_secret not in report
    assert all(short_secret not in json.dumps(rule) for rule in snapshot.profile["permissions"])
    assert {"action": "shell", "resource": "git commit *", "effect": "allow"} in snapshot.profile["permissions"]

    rules_home = make_host_home(tmp_path / "rules")
    _write_host_config(rules_home, config_patch)
    (rules_home / ".config/opencode/AGENTS.md").write_text(HOST_RULES + f"\n{short_secret}\n", encoding="utf-8")
    with pytest.raises(ProfileSnapshotError):
        _import_snapshot(rules_home, tmp_path / "rules-snapshot")


def test_import_real_repo_rules_skills_and_agent_templates_in_synthetic_home(tmp_path: Path) -> None:
    from aisettings import rules

    repo = Path(__file__).resolve().parents[1]
    host_home = make_host_home(tmp_path)
    flat_rules = rules._flat_rules(repo)
    (host_home / ".config/opencode/AGENTS.md").write_text(flat_rules, encoding="utf-8")
    agents_dir = host_home / ".config/opencode/agents"
    templates = sorted((repo / "agents").glob("*/AGENT.md"))
    assert templates
    for template in templates:
        shutil.copyfile(template, agents_dir / f"{template.parent.name}.md")
    skills_root = host_home / ".agents/skills"
    repo_skills = sorted(path for path in (repo / "skills").iterdir() if path.is_dir())
    assert repo_skills
    for skill in repo_skills:
        destination = skills_root / skill.name
        assert not destination.exists()
        os.symlink(skill, destination)

    snapshot = _import_snapshot(host_home, tmp_path / "snapshot")

    assert set(snapshot.skills) >= {skill.name for skill in repo_skills}
    assert {"coder", "code-reviewer", "operator"} <= set(snapshot.agents)
    assert (snapshot.config_dir / "AGENTS.md").read_text(encoding="utf-8") == flat_rules
