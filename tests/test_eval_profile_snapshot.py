import json
import os
from pathlib import Path

import pytest

from instruction_evals import sandbox
from instruction_evals.profile_snapshot import (
    ALLOWED_SECRET_ENV,
    ProfileSnapshot,
    ProfileSnapshotError,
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
    external_skill = root / "external-skill-two"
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


def _import_snapshot(host_home: Path, destination: Path) -> ProfileSnapshot:
    return import_host_profile(
        destination,
        host_home=host_home,
        base_profile=sandbox.load_base_profile(),
        opencode_version=sandbox.OPENCODE_VERSION,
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
