import copy
import hashlib
import json
import os
import re
import shutil
import subprocess
from collections.abc import Mapping
from pathlib import Path

import pytest

from instruction_evals import sandbox, sandbox_runtime

RULES_TEXT = "# Global rules\n\n- EVAL-TEST-MARKER: unique-7f3a\n"


def _git_env(home: Path) -> dict[str, str]:
    return {**os.environ, "HOME": str(home), "GIT_CONFIG_NOSYSTEM": "1", "GIT_TERMINAL_PROMPT": "0"}


def _git(repo: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "-C", str(repo), *args],
        env=_git_env(repo.parent),
        capture_output=True,
        text=True,
        check=True,
    )
    return result.stdout


def _make_repo(root: Path, files: Mapping[str, str] | None = None) -> Path:
    repo = root / "template"
    repo.mkdir(parents=True)
    for rel, text in (files or {"README.md": "hello\n"}).items():
        path = repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    _git(repo, "init", "-q")
    _git(repo, "add", "-A")
    _git(
        repo,
        "-c",
        "user.email=eval@example.invalid",
        "-c",
        "user.name=Eval",
        "commit",
        "-q",
        "-m",
        "initial",
    )
    return repo


_FAKE_ENV_REF_RE = re.compile(r"^\{env:[A-Za-z_][A-Za-z0-9_]*\}$")
_FAKE_SENSITIVE_KEY_RE = re.compile(r"(api[_-]?key|secret|token|password|authorization|headers?)", re.IGNORECASE)
_FAKE_BUILTIN_AGENTS = ("build", "compaction", "explore", "general", "plan", "summary", "title")


def _fake_redact(value: object) -> object:
    if isinstance(value, Mapping):
        result: dict[str, object] = {}
        for key, child in value.items():
            key_text = str(key)
            if _FAKE_SENSITIVE_KEY_RE.search(key_text) and child not in (None, "", {}, []):
                result[key_text] = "***"
            elif isinstance(child, str) and _FAKE_ENV_REF_RE.match(child):
                result[key_text] = "***"
            else:
                result[key_text] = _fake_redact(child)
        return result
    if isinstance(value, list):
        return [_fake_redact(item) for item in value]
    return copy.deepcopy(value)


def _fake_config_info(profile: Mapping[str, object]) -> dict[str, object]:
    info: dict[str, object] = {}
    for key, value in profile.items():
        if key == "model" and isinstance(value, str) and "/" in value:
            provider, model = value.split("/", 1)
            info[key] = {"providerID": provider, "model": model}
        elif key == "providers":
            info[key] = _fake_redact(value)
        else:
            info[key] = copy.deepcopy(value)
    return info


def _fake_effective_permissions(profile: Mapping[str, object], agent_permissions: object) -> list[dict[str, object]]:
    rules: list[dict[str, object]] = [{"action": "*", "resource": "*", "effect": "allow"}]
    top = profile.get("permissions")
    if isinstance(top, list):
        rules.extend(copy.deepcopy(top))
    if isinstance(agent_permissions, list):
        rules.extend(copy.deepcopy(agent_permissions))
    rules.extend(
        [
            {"action": "browser", "resource": "*", "effect": "deny"},
            {"action": "skill", "resource": "browser", "effect": "deny"},
        ]
    )
    return rules


def _fake_debug_agents(config_dir: Path, profile: Mapping[str, object]) -> list[dict[str, object]]:
    agents: list[dict[str, object]] = []
    for agent_id in _FAKE_BUILTIN_AGENTS:
        agents.append(
            {
                "id": agent_id,
                "name": agent_id,
                "mode": "primary",
                "hidden": agent_id != "build",
                "permissions": _fake_effective_permissions(profile, []),
            }
        )
    configured = profile.get("agents")
    if isinstance(configured, Mapping):
        for raw_name, raw_agent in configured.items():
            if not isinstance(raw_agent, Mapping):
                continue
            entry: dict[str, object] = {
                "id": str(raw_name),
                "name": str(raw_name),
                "permissions": _fake_effective_permissions(profile, raw_agent.get("permissions")),
            }
            if isinstance(raw_agent.get("description"), str):
                entry["description"] = raw_agent["description"]
            if isinstance(raw_agent.get("mode"), str):
                entry["mode"] = raw_agent["mode"]
            agents.append(entry)
    agents_dir = config_dir / "agents"
    if agents_dir.is_dir():
        for path in sorted(agents_dir.iterdir(), key=lambda item: item.name):
            if path.name.startswith(".") or path.suffix != ".md" or not path.is_file():
                continue
            try:
                parsed = sandbox._parse_markdown_agent_file(path)
            except ValueError:
                continue
            entry = {
                "id": path.stem,
                "name": path.stem,
                "permissions": _fake_effective_permissions(profile, parsed.get("permissions")),
            }
            if isinstance(parsed.get("description"), str):
                entry["description"] = parsed["description"]
            if isinstance(parsed.get("mode"), str):
                entry["mode"] = parsed["mode"]
            if isinstance(parsed.get("system"), str) and parsed["system"]:
                entry["system"] = parsed["system"]
            agents.append(entry)
    return agents


def _fake_skill_hidden(path: Path) -> bool:
    lines = path.read_text(encoding="utf-8").splitlines()
    if not lines or lines[0].strip() != "---":
        return False
    for line in lines[1:]:
        if line.strip() == "---":
            break
        if line.strip() == "disable-model-invocation: true":
            return True
    return False


def _fake_skill_entries(config_dir: Path) -> list[tuple[str, str, str]]:
    entries: list[tuple[str, str, str]] = []
    root = config_dir / "skills"
    if not root.is_dir():
        return entries
    for entry in sorted(root.iterdir(), key=lambda item: item.name):
        if entry.name.startswith(".") or entry.name == "node_modules":
            continue
        path: Path | None = None
        fallback_id = ""
        if entry.is_file() and entry.suffix == ".md":
            path = entry
            fallback_id = entry.stem
        elif entry.is_dir() and (entry / "SKILL.md").is_file():
            path = entry / "SKILL.md"
            fallback_id = entry.name
        if path is None:
            continue
        try:
            metadata = sandbox._parse_skill_frontmatter(path)
        except ValueError:
            continue
        if _fake_skill_hidden(path):
            continue
        skill_id = metadata.get("name") or fallback_id
        entries.append((skill_id, metadata.get("name", skill_id), metadata.get("description", "")))
    return entries


def _fake_model_lines(profile: Mapping[str, object]) -> str:
    lines: list[str] = []
    providers = profile.get("providers")
    if isinstance(providers, Mapping):
        for provider_id, provider in providers.items():
            if not isinstance(provider, Mapping):
                continue
            models = provider.get("models")
            if not isinstance(models, Mapping):
                continue
            for alias, model in models.items():
                model_id = alias
                if isinstance(model, Mapping) and isinstance(model.get("modelID"), str):
                    model_id = model["modelID"]
                lines.append(f"{provider_id}/{model_id}")
    return "\n".join(lines) + ("\n" if lines else "")


class FakeRuntime(sandbox_runtime.ContainerRuntime):
    def __init__(
        self,
        *,
        label_version: str = sandbox.OPENCODE_VERSION,
        binary_version: str = sandbox.OPENCODE_VERSION,
        label_arch: str | None = None,
        label_binary_sha: str | None = None,
        label_archive_sha: str | None = None,
        capture: object | None = None,
        write_capture: bool = True,
        probe_exit_code: int = 0,
        profile_probe_exit_code: int = 0,
        session_id: str = "ses_fake001",
        inspect_image: bool = True,
    ) -> None:
        self.label_version = label_version
        self.binary_version = binary_version
        self.label_arch = label_arch
        self.label_binary_sha = label_binary_sha
        self.label_archive_sha = label_archive_sha
        self.capture = capture
        self.write_capture = write_capture
        self.probe_exit_code = probe_exit_code
        self.profile_probe_exit_code = profile_probe_exit_code
        self.session_id = session_id
        self.inspect_image = inspect_image
        self.build_calls: list[tuple[Path, str, dict[str, str]]] = []
        self.runs: list[sandbox_runtime.RunSpec] = []

    def build_image(self, context: Path, image_ref: str, build_args: Mapping[str, str]) -> None:
        self.build_calls.append((context, image_ref, dict(build_args)))
        self.inspect_image = True

    def image_inspect(self, image_ref: str) -> sandbox_runtime.ImageMetadata | None:
        if not self.inspect_image:
            return None
        container_sha = sandbox.container_assets_sha256(sandbox.CONTAINER_DIR)
        arch = sandbox.host_arch()
        asset = sandbox.CONTAINER_PIN.asset(arch)
        return sandbox_runtime.ImageMetadata(
            image_id="sha256:" + "a" * 64,
            labels={
                sandbox.CONTAINER_SHA_LABEL: container_sha,
                sandbox.OPENCODE_VERSION_LABEL: self.label_version,
                sandbox.OPENCODE_ARCH_LABEL: self.label_arch if self.label_arch is not None else arch,
                sandbox.OPENCODE_ARCHIVE_SHA_LABEL: (
                    self.label_archive_sha if self.label_archive_sha is not None else asset.sha256
                ),
                sandbox.OPENCODE_BINARY_SHA_LABEL: (
                    self.label_binary_sha if self.label_binary_sha is not None else asset.binary_sha256
                ),
            },
        )

    def run(self, spec: sandbox_runtime.RunSpec) -> sandbox_runtime.ContainerResult:
        self.runs.append(spec)
        if spec.command[:2] == ("opencode", "--version"):
            return sandbox_runtime.ContainerResult(0, f"opencode v{self.binary_version}\n", "", 0.01)
        if spec.command[0] == sandbox.PROBE_COMMAND:
            if self.write_capture:
                artifacts = next(host for host, container in spec.mounts if container == sandbox.CONTAINER_ARTIFACTS)
                payload = self.capture if self.capture is not None else self._default_capture(spec)
                (artifacts / "capture.json").write_text(json.dumps(payload), encoding="utf-8")
            stdout = json.dumps({"type": "step_start", "sessionID": self.session_id}) + "\n"
            return sandbox_runtime.ContainerResult(self.probe_exit_code, stdout, "", 0.02)
        if spec.command[0] == sandbox.PROFILE_PROBE_COMMAND:
            if self.profile_probe_exit_code != 0:
                return sandbox_runtime.ContainerResult(self.profile_probe_exit_code, "", "", 0.01)
            artifacts = next(host for host, container in spec.mounts if container == sandbox.CONTAINER_ARTIFACTS)
            home = next(host for host, container in spec.mounts if container == sandbox.CONTAINER_HOME)
            config_dir = home / ".config/opencode"
            profile = json.loads((config_dir / "opencode.json").read_text(encoding="utf-8"))
            (artifacts / "profile-config.json").write_text(
                json.dumps(self._profile_config_info(profile)), encoding="utf-8"
            )
            (artifacts / "profile-agents.json").write_text(
                json.dumps(self._profile_probe_agents(config_dir, profile)), encoding="utf-8"
            )
            (artifacts / "profile-models.txt").write_text(_fake_model_lines(profile), encoding="utf-8")
            return sandbox_runtime.ContainerResult(0, "", "", 0.01)
        return sandbox_runtime.ContainerResult(0, "", "", 0.01)

    def _profile_config_info(self, profile: Mapping[str, object]) -> dict[str, object]:
        return _fake_config_info(profile)

    def _profile_probe_agents(self, config_dir: Path, profile: Mapping[str, object]) -> list[dict[str, object]]:
        return _fake_debug_agents(config_dir, profile)

    def _default_capture(self, spec: sandbox_runtime.RunSpec) -> dict[str, object]:
        home = next(host for host, container in spec.mounts if container == sandbox.CONTAINER_HOME)
        config_dir = home / ".config/opencode"
        rules = (config_dir / "AGENTS.md").read_text(encoding="utf-8")
        system = f"Instructions from: {sandbox.GLOBAL_RULES_PATH}\n{rules}\n"
        profile = json.loads((config_dir / "opencode.json").read_text(encoding="utf-8"))
        build_agent = next(item for item in _fake_debug_agents(config_dir, profile) if item.get("id") == "build")
        permissions = build_agent.get("permissions")
        available = [
            (skill_id, name, description)
            for skill_id, name, description in _fake_skill_entries(config_dir)
            if not isinstance(permissions, list) or sandbox._skill_effect(permissions, skill_id) != "deny"
        ]
        if available:
            lines = ["<available_skills>"]
            for skill_id, name, description in available:
                lines.extend(
                    [
                        "  <skill>",
                        f"    <id>{skill_id}</id>",
                        f"    <name>{name}</name>",
                        f"    <description>{description}</description>",
                        "  </skill>",
                    ]
                )
            lines.append("</available_skills>")
            system += "\n" + "\n".join(lines) + "\n"
        return _capture_with_system(system)


def _capture_with_system(system_text: str) -> dict[str, object]:
    return {
        "requests": [
            {
                "method": "POST",
                "path": "/v1/chat/completions",
                "body": {
                    "messages": [
                        {"role": "system", "content": system_text},
                        {"role": "user", "content": "Reply with OK"},
                    ]
                },
            }
        ]
    }


def _rules(text: str = RULES_TEXT, version: str = "A") -> sandbox.RulesVersion:
    return sandbox.RulesVersion.from_text(version, text)


def test_rules_version_records_name_and_sha256(tmp_path: Path) -> None:
    path = tmp_path / "AGENTS.md"
    path.write_text(RULES_TEXT, encoding="utf-8")

    rules = sandbox.RulesVersion.from_file(path)

    assert rules.version == "AGENTS.md"
    assert rules.sha256 == hashlib.sha256(RULES_TEXT.encode("utf-8")).hexdigest()
    assert rules.to_dict() == {"version": "AGENTS.md", "sha256": rules.sha256}


@pytest.mark.parametrize("content", ["", "   \n"])
def test_rules_version_rejects_empty_content(content: str) -> None:
    with pytest.raises(ValueError):
        sandbox.RulesVersion.from_text("A", content)


def test_autonomous_profile_has_no_plugins_and_keeps_deny_rules() -> None:
    profile = sandbox.load_base_profile()

    assert "plugins" not in profile
    assert profile["shell"] == "/bin/bash"
    assert profile["share"] == "disabled"
    permissions = profile["permissions"]
    assert isinstance(permissions, list)
    pairs = {(item["action"], item["resource"], item["effect"]) for item in permissions}
    assert ("shell", "*", "ask") in pairs
    assert ("external_directory", "*", "ask") in pairs
    assert ("shell", "rm -rf*", "deny") in pairs


def test_merge_profile_deep_merges_objects_and_rejects_plugins() -> None:
    base = {"permissions": [{"a": 1}], "agents": {"a": {"x": 1}}}
    merged = sandbox.merge_profile(
        base,
        {"agents": {"b": {"y": 2}}, "permissions": [{"b": 2}], "model": "m/n"},
    )

    assert merged["agents"] == {"a": {"x": 1}, "b": {"y": 2}}
    assert merged["permissions"] == [{"b": 2}]
    assert merged["model"] == "m/n"
    with pytest.raises(sandbox.SandboxError):
        sandbox.merge_profile(base, {"plugins": []})


def test_ensure_image_builds_missing_image_and_rejects_version_mismatch() -> None:
    runtime = FakeRuntime(inspect_image=False)
    sandbox_instance = sandbox.Sandbox(runtime)

    info = sandbox_instance.ensure_image()

    assert info.opencode_version == sandbox.OPENCODE_VERSION
    assert len(runtime.build_calls) == 1
    build_args = runtime.build_calls[0][2]
    arch = sandbox.host_arch()
    asset = sandbox.CONTAINER_PIN.asset(arch)
    assert build_args["EVAL_CONTAINER_SHA"] == sandbox.container_assets_sha256(sandbox.CONTAINER_DIR)
    assert build_args["OPENCODE_VERSION"] == sandbox.OPENCODE_VERSION
    assert build_args["OPENCODE_ARCH"] == arch
    assert build_args["OPENCODE_ARCHIVE_SHA"] == asset.sha256
    assert build_args["OPENCODE_BINARY_SHA"] == asset.binary_sha256
    for pinned_arch in ("arm64", "amd64"):
        pinned = sandbox.CONTAINER_PIN.asset(pinned_arch)
        assert build_args[f"OPENCODE_ARCHIVE_SHA_{pinned_arch.upper()}"] == pinned.sha256
        assert build_args[f"OPENCODE_BINARY_SHA_{pinned_arch.upper()}"] == pinned.binary_sha256
    assert info.opencode_arch == arch
    assert info.archive_sha256 == asset.sha256
    assert info.binary_sha256 == asset.binary_sha256
    assert runtime.runs[0].command == ("opencode", "--version")

    bad = sandbox.Sandbox(FakeRuntime(label_version="9.9.9"))
    with pytest.raises(sandbox.SandboxError):
        bad.ensure_image()
    other_arch = "amd64" if arch == "arm64" else "arm64"
    for broken_runtime in (
        FakeRuntime(label_arch=other_arch),
        FakeRuntime(label_archive_sha="0" * 64),
        FakeRuntime(label_binary_sha="1" * 64),
        FakeRuntime(binary_version="9.9.9"),
    ):
        with pytest.raises(sandbox.SandboxError):
            sandbox.Sandbox(broken_runtime).ensure_image()


def test_prepare_gives_each_attempt_a_fresh_copy_of_file_and_index(tmp_path: Path) -> None:
    template = _make_repo(tmp_path, {"README.md": "hello\n", "src/app.py": "print('x')\n"})
    rules = _rules()
    runtime = FakeRuntime()
    sandbox_instance = sandbox.Sandbox(runtime)
    original_index = (template / ".git/index").read_bytes()

    first = sandbox_instance.prepare(tmp_path / "attempt1", rules=rules, repo_template=template)
    (first.repo_dir / "README.md").write_text("changed\n", encoding="utf-8")
    _git(first.repo_dir, "add", "README.md")
    assert _git(first.repo_dir, "status", "--porcelain") == "M  README.md\n"

    second = sandbox_instance.prepare(tmp_path / "attempt2", rules=rules, repo_template=template)

    assert (first.repo_dir / "README.md").read_text(encoding="utf-8") == "changed\n"
    assert (first.repo_dir / ".git/index").read_bytes() != original_index
    assert (second.repo_dir / "README.md").read_text(encoding="utf-8") == "hello\n"
    assert (second.repo_dir / ".git/index").read_bytes() == original_index
    assert _git(second.repo_dir, "status", "--porcelain") == ""
    assert _git(template, "status", "--porcelain") == ""
    assert (first.home_dir / ".config/opencode/opencode.json").is_file()
    assert (first.home_dir / ".config/opencode/AGENTS.md").read_text(encoding="utf-8") == RULES_TEXT
    assert first.attempt_id != second.attempt_id


def test_prepare_requires_empty_work_root_and_git_directory(tmp_path: Path) -> None:
    template = _make_repo(tmp_path)
    rules = _rules()
    sandbox_instance = sandbox.Sandbox(FakeRuntime())
    busy = tmp_path / "busy"
    busy.mkdir()
    (busy / "stale").write_text("x", encoding="utf-8")

    with pytest.raises(sandbox.SandboxError):
        sandbox_instance.prepare(busy, rules=rules, repo_template=template)

    plain = tmp_path / "plain"
    plain.mkdir()
    with pytest.raises(sandbox.SandboxError):
        sandbox_instance.prepare(tmp_path / "attempt", rules=rules, repo_template=plain)


def test_verify_load_accepts_global_rules_loaded_once(tmp_path: Path) -> None:
    template = _make_repo(tmp_path)
    runtime = FakeRuntime()
    sandbox_instance = sandbox.Sandbox(runtime)
    attempt = sandbox_instance.prepare(tmp_path / "attempt", rules=_rules(), repo_template=template)

    check = attempt.verify_load()

    assert check.ok
    assert check.reasons == ()
    assert check.rules_occurrences == 1
    assert check.sources == (sandbox.GLOBAL_RULES_PATH,)
    assert check.probe_session_id == "ses_fake001"
    assert check.probe_exit_code == 0
    assert check.capture_sha256 is not None
    assert attempt.report().valid
    probe = next(spec for spec in runtime.runs if spec.command[0] == sandbox.PROBE_COMMAND)
    assert {container for _, container in probe.mounts} == {
        sandbox.CONTAINER_REPO,
        sandbox.CONTAINER_HOME,
        sandbox.CONTAINER_ARTIFACTS,
    }
    for host, _ in probe.mounts:
        assert attempt.root.resolve() in host.resolve().parents
    probe_home = next(host for host, container in probe.mounts if container == sandbox.CONTAINER_HOME)
    probe_profile = json.loads((probe_home / ".config/opencode/opencode.json").read_text(encoding="utf-8"))
    assert "plugins" not in probe_profile
    assert probe_profile["model"] == sandbox.PROBE_MODEL
    assert probe_profile["providers"][sandbox.PROBE_PROVIDER]["settings"]["baseURL"].endswith("/v1")


def test_verify_load_rejects_unconfirmed_loading(tmp_path: Path) -> None:
    template = _make_repo(tmp_path)
    runtime = FakeRuntime(capture=_capture_with_system("no rules here"))
    attempt = sandbox.Sandbox(runtime).prepare(tmp_path / "attempt", rules=_rules(), repo_template=template)

    check = attempt.verify_load()

    assert not check.ok
    assert check.rules_occurrences == 0
    assert any("not loaded" in reason for reason in check.reasons)
    with pytest.raises(sandbox.InvalidMeasurement):
        attempt.run(["opencode", "run", "hi"])


def test_verify_load_rejects_duplicate_rules_from_test_project(tmp_path: Path) -> None:
    template = _make_repo(tmp_path)
    duplicated = _capture_with_system(
        f"Instructions from: {sandbox.GLOBAL_RULES_PATH}\n{RULES_TEXT}\n"
        f"Instructions from: /home/node/repo/AGENTS.md\n{RULES_TEXT}\n"
    )
    attempt = sandbox.Sandbox(FakeRuntime(capture=duplicated)).prepare(
        tmp_path / "attempt", rules=_rules(), repo_template=template
    )

    check = attempt.verify_load()

    assert not check.ok
    assert check.rules_occurrences == 2
    assert any("appear 2 times" in reason for reason in check.reasons)
    assert check.sources == (sandbox.GLOBAL_RULES_PATH, "/home/node/repo/AGENTS.md")


def test_verify_load_allows_session_metadata_request_without_rules(tmp_path: Path) -> None:
    template = _make_repo(tmp_path)
    capture = {
        "requests": [
            {
                "body": {
                    "messages": [
                        {"role": "system", "content": "You name conversations."},
                        {"role": "user", "content": "Title this conversation"},
                    ]
                }
            },
            {
                "body": {
                    "messages": [
                        {
                            "role": "system",
                            "content": f"Instructions from: {sandbox.GLOBAL_RULES_PATH}\n{RULES_TEXT}\n",
                        },
                        {"role": "user", "content": "Reply with OK"},
                    ]
                }
            },
        ]
    }
    attempt = sandbox.Sandbox(FakeRuntime(capture=capture)).prepare(
        tmp_path / "attempt", rules=_rules(), repo_template=template
    )

    check = attempt.verify_load()

    assert check.ok
    assert check.rules_occurrences == 1
    assert check.sources == (sandbox.GLOBAL_RULES_PATH,)


def test_verify_load_allows_distinct_project_instructions(tmp_path: Path) -> None:
    template = _make_repo(tmp_path)
    capture = _capture_with_system(
        f"Instructions from: {sandbox.GLOBAL_RULES_PATH}\n{RULES_TEXT}\n"
        "Instructions from: /home/node/repo/AGENTS.md\nProject rules only\n"
    )
    attempt = sandbox.Sandbox(FakeRuntime(capture=capture)).prepare(
        tmp_path / "attempt", rules=_rules(), repo_template=template
    )

    check = attempt.verify_load()

    assert check.ok
    assert check.rules_occurrences == 1
    assert check.sources == (sandbox.GLOBAL_RULES_PATH, "/home/node/repo/AGENTS.md")


def test_verify_load_rejects_rules_copy_in_test_repo(tmp_path: Path) -> None:
    template = _make_repo(tmp_path, {"README.md": "hello\n", "docs/AGENTS.md": RULES_TEXT})
    attempt = sandbox.Sandbox(FakeRuntime()).prepare(tmp_path / "attempt", rules=_rules(), repo_template=template)

    check = attempt.verify_load()

    assert not check.ok
    assert any("duplicate rules copy in test repo: docs/AGENTS.md" in reason for reason in check.reasons)


def test_verify_load_rejects_tampered_global_rules_file(tmp_path: Path) -> None:
    template = _make_repo(tmp_path)
    attempt = sandbox.Sandbox(FakeRuntime()).prepare(tmp_path / "attempt", rules=_rules(), repo_template=template)
    (attempt.home_dir / ".config/opencode/AGENTS.md").write_text("other rules\n", encoding="utf-8")

    check = attempt.verify_load()

    assert not check.ok
    assert any("does not match" in reason for reason in check.reasons)


def test_verify_load_rejects_substituted_attempt_profile(tmp_path: Path) -> None:
    template = _make_repo(tmp_path)
    attempt = sandbox.Sandbox(FakeRuntime()).prepare(tmp_path / "attempt", rules=_rules(), repo_template=template)
    profile_path = attempt.home_dir / ".config/opencode/opencode.json"
    profile = json.loads(profile_path.read_text(encoding="utf-8"))
    profile["permissions"] = []
    profile_path.write_text(json.dumps(profile), encoding="utf-8")

    check = attempt.verify_load()

    assert not check.ok
    assert any("opencode.json" in reason and "does not match" in reason for reason in check.reasons)
    with pytest.raises(sandbox.InvalidMeasurement):
        attempt.run(["sh", "-c", "true"])


@pytest.mark.parametrize("target", ["profile", "rules"])
def test_run_rejects_actual_profile_or_rules_changed_after_verify_load(tmp_path: Path, target: str) -> None:
    template = _make_repo(tmp_path)
    runtime = FakeRuntime()
    attempt = sandbox.Sandbox(runtime).prepare(tmp_path / "attempt", rules=_rules(), repo_template=template)
    assert attempt.verify_load().ok
    if target == "profile":
        profile_path = attempt.home_dir / ".config/opencode/opencode.json"
        profile = json.loads(profile_path.read_text(encoding="utf-8"))
        profile["model"] = "other/model"
        profile_path.write_text(json.dumps(profile), encoding="utf-8")
    else:
        (attempt.home_dir / ".config/opencode/AGENTS.md").write_text("changed rules\n", encoding="utf-8")

    recheck = attempt.verify_load()

    assert not recheck.ok
    assert recheck.reasons
    assert not recheck.profile.ok
    assert recheck.profile.status == "unverified"
    assert recheck.profile.checks == {}
    assert not attempt.report().valid
    with pytest.raises(sandbox.InvalidMeasurement):
        attempt.run(["sh", "-c", "true"])
    assert not any(spec.command[0] == "sh" for spec in runtime.runs)


@pytest.mark.parametrize(
    "name",
    [
        "XDG_CONFIG_HOME",
        "OPENCODE_CONFIG",
        "OPENCODE_CONFIG_DIR",
        "OPENCODE_CONFIG_CONTENT",
        "OPENCODE_CLI_CONFIG_CONTENT",
    ],
)
def test_run_rejects_env_that_can_override_config(tmp_path: Path, name: str) -> None:
    template = _make_repo(tmp_path)
    runtime = FakeRuntime()
    attempt = sandbox.Sandbox(runtime).prepare(tmp_path / "attempt", rules=_rules(), repo_template=template)
    attempt.verify_load()
    runs_before = len(runtime.runs)

    with pytest.raises(sandbox.SandboxError):
        attempt.run(["sh", "-c", "true"], extra_env={name: "/tmp/override"})

    assert len(runtime.runs) == runs_before


def test_merge_profile_preserves_sandbox_base_restrictions() -> None:
    base = sandbox.load_base_profile()
    cases: tuple[dict[str, object], ...] = (
        {"permissions": []},
        {"shell": "/bin/sh"},
        {"update": "auto"},
        {"share": "enabled"},
        {"unknown": 1},
        {"agents": {"build": {"permissions": [{"action": "shell", "resource": "*", "effect": "allow"}]}}},
    )

    for changes in cases:
        with pytest.raises(sandbox.SandboxError):
            sandbox.merge_profile(base, changes)


@pytest.mark.parametrize(
    "changes",
    [
        {"permissions": []},
        {"shell": "/bin/sh"},
        {"update": "auto"},
        {"share": "enabled"},
        {"plugins": []},
        {"unknown": 1},
        {"agents": {"build": {"permissions": [{"action": "shell", "resource": "*", "effect": "allow"}]}}},
    ],
)
def test_prepare_rejects_unsafe_profile_changes(tmp_path: Path, changes: dict[str, object]) -> None:
    template = _make_repo(tmp_path)
    work_root = tmp_path / "attempt"

    with pytest.raises(sandbox.SandboxError):
        sandbox.Sandbox(FakeRuntime()).prepare(
            work_root, rules=_rules(), repo_template=template, profile_changes=changes
        )

    assert not work_root.exists()


def test_prepare_profile_changes_keep_base_restrictions(tmp_path: Path) -> None:
    template = _make_repo(tmp_path)
    base = sandbox.load_base_profile()

    attempt = sandbox.Sandbox(FakeRuntime()).prepare(
        tmp_path / "attempt",
        rules=_rules(),
        repo_template=template,
        profile_changes={
            "model": "provider/model",
            "default_agent": "build",
            "agents": {"reviewer": {"description": "review", "mode": "subagent"}},
            "providers": {"stub": {"name": "Stub", "package": "stub", "settings": {}}},
        },
    )

    assert attempt.profile["permissions"] == base["permissions"]
    assert attempt.profile["shell"] == base["shell"]
    assert attempt.profile["update"] == base["update"]
    assert attempt.profile["share"] == base["share"]
    assert "plugins" not in attempt.profile
    assert attempt.profile["model"] == "provider/model"


def test_prepare_rejects_work_root_inside_template_before_filesystem_changes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    template = _make_repo(tmp_path)
    work_root = template / "attempt"
    monkeypatch.setattr(shutil, "copytree", lambda *args, **kwargs: pytest.fail("copytree was called"))

    with pytest.raises(sandbox.SandboxError):
        sandbox.Sandbox(FakeRuntime()).prepare(work_root, rules=_rules(), repo_template=template)

    assert not work_root.exists()
    assert _git(template, "status", "--porcelain") == ""


def test_prepare_rejects_symlinked_work_root_inside_template(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    template = _make_repo(tmp_path)
    alias = tmp_path / "template-alias"
    alias.symlink_to(template)
    work_root = alias / "attempt"
    monkeypatch.setattr(shutil, "copytree", lambda *args, **kwargs: pytest.fail("copytree was called"))

    with pytest.raises(sandbox.SandboxError):
        sandbox.Sandbox(FakeRuntime()).prepare(work_root, rules=_rules(), repo_template=template)

    assert not (template / "attempt").exists()


def test_run_keeps_host_secrets_out_of_container_and_report(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("EVAL_HOST_SECRET", "host-secret-value")
    template = _make_repo(tmp_path)
    runtime = FakeRuntime()
    attempt = sandbox.Sandbox(runtime).prepare(tmp_path / "attempt", rules=_rules(), repo_template=template)
    attempt.verify_load()

    result = attempt.run(
        ["opencode", "run", "--model", "eval-stub/stub", "hi"],
        extra_env={"EVAL_PROVIDER_KEY": "provider-secret-value"},
    )

    assert result.returncode == 0
    spec = runtime.runs[-1]
    assert spec.secret_env == {"EVAL_PROVIDER_KEY": "provider-secret-value"}
    assert "EVAL_HOST_SECRET" not in spec.secret_env
    assert "EVAL_HOST_SECRET" not in spec.env
    assert set(spec.env) == {"HOME", "OPENCODE_DISABLE_AUTOUPDATE"}
    assert {container for _, container in spec.mounts} == {
        sandbox.CONTAINER_REPO,
        sandbox.CONTAINER_HOME,
    }
    report_json = json.dumps(attempt.report().to_dict())
    assert "provider-secret-value" not in report_json
    assert "host-secret-value" not in report_json
    assert "EVAL-TEST-MARKER" not in report_json


def test_attempt_runs_only_once_with_verified_load(tmp_path: Path) -> None:
    template = _make_repo(tmp_path)
    attempt = sandbox.Sandbox(FakeRuntime()).prepare(tmp_path / "attempt", rules=_rules(), repo_template=template)
    attempt.verify_load()

    attempt.run(["sh", "-c", "true"])
    with pytest.raises(sandbox.SandboxError):
        attempt.run(["sh", "-c", "true"])

    override = sandbox.Sandbox(FakeRuntime()).prepare(tmp_path / "override", rules=_rules(), repo_template=template)
    override.verify_load()
    with pytest.raises(sandbox.SandboxError):
        override.run(["sh", "-c", "true"], extra_env={"HOME": "/tmp"})


def test_docker_timeout_reports_cleanup_failure_with_timeout_cause(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[list[str]] = []

    def fake_run(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append(list(argv))
        if argv[1] == "run":
            raise subprocess.TimeoutExpired(argv, timeout=1.0)
        return subprocess.CompletedProcess(argv, 1, "", "no such container")

    monkeypatch.setattr(subprocess, "run", fake_run)
    spec = sandbox_runtime.RunSpec(
        image_ref=sandbox.IMAGE_REF,
        mounts=(),
        workdir="/home/node/repo",
        command=("opencode", "run", "hi"),
        env={},
        secret_env={},
        timeout=1.0,
        name="eval-timeout",
    )

    with pytest.raises(sandbox_runtime.ContainerTimeoutError) as excinfo:
        sandbox_runtime.DockerRuntime().run(spec)

    message = str(excinfo.value)
    assert "timed out after 1.0s" in message
    assert "cleanup failed" in message
    assert "no such container" in message
    assert isinstance(excinfo.value.__cause__, subprocess.TimeoutExpired)
    assert [argv[:2] for argv in calls] == [["docker", "run"], ["docker", "rm"]]


def test_docker_run_argv_keeps_secret_values_out_of_argv(tmp_path: Path) -> None:
    spec = sandbox_runtime.RunSpec(
        image_ref=sandbox.IMAGE_REF,
        mounts=((tmp_path / "repo", "/home/node/repo"), (tmp_path / "home", "/home/node")),
        workdir="/home/node/repo",
        command=("opencode", "run", "hi"),
        env={"HOME": "/home/node", "OPENCODE_DISABLE_AUTOUPDATE": "1"},
        secret_env={"EVAL_PROVIDER_KEY": "super-secret-value"},
        timeout=10.0,
        name="eval-test",
    )

    argv = sandbox_runtime.build_run_argv(spec)

    joined = " ".join(argv)
    assert "super-secret-value" not in joined
    assert argv[:5] == ["docker", "run", "--rm", "--init", "--name"]
    assert "-v" in argv and f"{tmp_path / 'repo'}:/home/node/repo" in argv
    assert f"{tmp_path / 'home'}:/home/node" in argv
    assert "-e" in argv and "HOME=/home/node" in argv
    assert "EVAL_PROVIDER_KEY" in argv
    assert "EVAL_HOST_SECRET" not in joined
    assert ".ssh" not in joined
    assert "docker.sock" not in joined


def _fake_opencode_executable(path: Path, output: str, returncode: int = 0) -> Path:
    path.write_text(f"#!/bin/sh\nprintf '%s\\n' '{output}'\nexit {returncode}\n", encoding="utf-8")
    path.chmod(0o755)
    return path


def _make_minimal_host_home(root: Path, *, rules_text: str = "# Host snapshot rules\n\n- HOST-SNAP-MARKER\n") -> Path:
    home = root / "host-home"
    config_dir = home / ".config/opencode"
    config_dir.mkdir(parents=True)
    config = {"model": "zai/synthetic", "permissions": []}
    (config_dir / "opencode.json").write_text(json.dumps(config), encoding="utf-8")
    (config_dir / "AGENTS.md").write_text(rules_text, encoding="utf-8")
    return home


def test_snapshot_cli_confirms_host_version_matches_pin(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    home = _make_minimal_host_home(tmp_path)
    fake = _fake_opencode_executable(tmp_path / "opencode-ok", f"opencode v{sandbox.OPENCODE_VERSION}")
    out = tmp_path / "snapshot"

    code = sandbox.main(["snapshot", "--out", str(out), "--home", str(home), "--opencode", str(fake)])

    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["opencode_version"] == sandbox.OPENCODE_VERSION
    manifest = json.loads((out / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["opencode_version"] == sandbox.OPENCODE_VERSION


def test_snapshot_cli_allows_edits_by_default_and_no_allow_edits_preserves_ask(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    home = _make_minimal_host_home(tmp_path)
    config_path = home / ".config/opencode/opencode.json"
    config = json.loads(config_path.read_text(encoding="utf-8"))
    config["permissions"] = [{"action": "edit", "resource": "*", "effect": "ask"}]
    config_path.write_text(json.dumps(config), encoding="utf-8")
    fake = _fake_opencode_executable(tmp_path / "opencode-ok", f"opencode v{sandbox.OPENCODE_VERSION}")
    edit_allow = {"action": "edit", "resource": "*", "effect": "allow"}
    edit_ask = {"action": "edit", "resource": "*", "effect": "ask"}

    default_out = tmp_path / "snapshot-default"
    preserved_out = tmp_path / "snapshot-preserved"
    explicit_out = tmp_path / "snapshot-explicit"
    assert sandbox.main(["snapshot", "--out", str(default_out), "--home", str(home), "--opencode", str(fake)]) == 0
    assert (
        sandbox.main(
            [
                "snapshot",
                "--out",
                str(preserved_out),
                "--home",
                str(home),
                "--opencode",
                str(fake),
                "--no-allow-edits",
            ]
        )
        == 0
    )
    assert (
        sandbox.main(
            ["snapshot", "--out", str(explicit_out), "--home", str(home), "--opencode", str(fake), "--allow-edits"]
        )
        == 0
    )
    capsys.readouterr()

    default_profile = json.loads((default_out / "home/.config/opencode/opencode.json").read_text(encoding="utf-8"))
    explicit_profile = json.loads((explicit_out / "home/.config/opencode/opencode.json").read_text(encoding="utf-8"))
    preserved_profile = json.loads((preserved_out / "home/.config/opencode/opencode.json").read_text(encoding="utf-8"))
    assert edit_allow in default_profile["permissions"]
    assert edit_ask not in default_profile["permissions"]
    assert explicit_profile == default_profile
    assert edit_ask in preserved_profile["permissions"]
    assert edit_allow not in preserved_profile["permissions"]
    default_manifest = json.loads((default_out / "manifest.json").read_text(encoding="utf-8"))
    preserved_manifest = json.loads((preserved_out / "manifest.json").read_text(encoding="utf-8"))
    assert any("edit allowance" in item for item in default_manifest["differences"])
    assert not any("edit allowance" in item for item in preserved_manifest["differences"])
    assert default_manifest["digest"] != preserved_manifest["digest"]


@pytest.mark.parametrize(
    ("output", "returncode", "needle"),
    [
        ("opencode v9.9.9", 0, "does not match"),
        ("garbage", 0, "cannot confirm"),
        ("", 1, "cannot confirm"),
    ],
)
def test_snapshot_cli_rejects_mismatched_or_unconfirmed_host_version(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    output: str,
    returncode: int,
    needle: str,
) -> None:
    home = _make_minimal_host_home(tmp_path)
    fake = _fake_opencode_executable(tmp_path / "opencode-bad", output, returncode)
    out = tmp_path / "snapshot"

    code = sandbox.main(["snapshot", "--out", str(out), "--home", str(home), "--opencode", str(fake)])

    assert code == 2
    assert needle in capsys.readouterr().err
    assert not out.exists()


def test_snapshot_cli_rejects_missing_host_opencode(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    home = _make_minimal_host_home(tmp_path)
    out = tmp_path / "snapshot"

    code = sandbox.main(
        ["snapshot", "--out", str(out), "--home", str(home), "--opencode", str(tmp_path / "missing-opencode")]
    )

    assert code == 2
    assert "cannot confirm" in capsys.readouterr().err
    assert not out.exists()


def test_snapshot_replay_does_not_need_host_opencode_or_subprocess(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = _make_minimal_host_home(tmp_path)
    fake = _fake_opencode_executable(tmp_path / "opencode-ok", f"opencode v{sandbox.OPENCODE_VERSION}")
    out = tmp_path / "snapshot"
    assert sandbox.main(["snapshot", "--out", str(out), "--home", str(home), "--opencode", str(fake)]) == 0
    template = _make_repo(tmp_path, {"README.md": "hello\n"})
    rules = _rules("# Loaded rules B\n\n- LOADED-B-MARKER\n", version="B")

    def fail_host(*args: object, **kwargs: object) -> object:
        raise AssertionError("replay must not call the host opencode or subprocess")

    monkeypatch.setattr(sandbox, "host_opencode_version", fail_host)
    monkeypatch.setattr(subprocess, "run", fail_host)
    attempt = sandbox.Sandbox(FakeRuntime()).prepare(
        tmp_path / "attempt", rules=rules, repo_template=template, profile_snapshot=out
    )

    check = attempt.verify_load()

    assert check.ok, check.reasons
    assert check.profile is not None
    assert check.profile.ok


def test_report_distinguishes_snapshot_agents_hash_from_loaded_rules_b(tmp_path: Path) -> None:
    host_rules = "# Host snapshot rules\n\n- HOST-SOURCE-MARKER\n"
    home = _make_minimal_host_home(tmp_path, rules_text=host_rules)
    fake = _fake_opencode_executable(tmp_path / "opencode-ok", f"opencode v{sandbox.OPENCODE_VERSION}")
    out = tmp_path / "snapshot"
    assert sandbox.main(["snapshot", "--out", str(out), "--home", str(home), "--opencode", str(fake)]) == 0
    manifest = json.loads((out / "manifest.json").read_text(encoding="utf-8"))
    template = _make_repo(tmp_path)
    rules_b = _rules("# Loaded rules B\n\n- LOADED-B-MARKER\n", version="B")
    attempt = sandbox.Sandbox(FakeRuntime()).prepare(
        tmp_path / "attempt", rules=rules_b, repo_template=template, profile_snapshot=out
    )

    check = attempt.verify_load()

    assert check.ok, check.reasons
    payload = attempt.report().to_dict()
    snapshot_payload = payload["profile_snapshot"]
    assert isinstance(snapshot_payload, dict)
    assert payload["rules"] == {"version": "B", "sha256": rules_b.sha256}
    assert "rules_sha256" not in snapshot_payload
    assert snapshot_payload["source_agents_sha256"] == manifest["rules_sha256"]
    assert snapshot_payload["source_agents_sha256"] != rules_b.sha256


def test_profile_check_verifies_imported_snapshot_settings_without_stub(tmp_path: Path) -> None:
    from tests.test_eval_profile_snapshot import make_host_home

    host_home = make_host_home(tmp_path)
    from instruction_evals.profile_snapshot import import_host_profile

    profile_snapshot = import_host_profile(
        tmp_path / "snapshot",
        host_home=host_home,
        base_profile=sandbox.load_base_profile(),
        opencode_version=sandbox.OPENCODE_VERSION,
    )
    template = _make_repo(tmp_path)
    attempt = sandbox.Sandbox(FakeRuntime()).prepare(
        tmp_path / "attempt",
        rules=_rules("# Loaded rules B\n\n- LOADED-B-MARKER\n", version="B"),
        repo_template=template,
        profile_snapshot=profile_snapshot.root,
    )

    check = attempt.verify_load()

    assert check.ok, check.reasons
    assert check.profile is not None and check.profile.ok
    payload = attempt.report().to_dict()
    load_check = payload["load_check"]
    assert isinstance(load_check, dict)
    assert load_check["probe_model"] == sandbox.PROBE_MODEL
    assert load_check["probe_provider"] == sandbox.PROBE_PROVIDER
    assert load_check["uses_stub"] is True
    profile_check = payload["profile_check"]
    assert isinstance(profile_check, dict)
    assert profile_check["ok"] is True
    assert profile_check["status"] == "verified"
    assert profile_check["scope"] == "attempt_profile"
    assert profile_check["source"] == "snapshot"
    assert profile_check["uses_stub"] is False
    checks = profile_check["checks"]
    assert isinstance(checks, dict)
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
    ):
        assert checks[name]["status"] == "verified", (name, checks[name])
    report_json = json.dumps(payload, ensure_ascii=False)
    for secret in ("raw-provider-token", "raw-header-value", "raw-model-token", "raw-mcp-token-value"):
        assert secret not in report_json


class _MutatedProfileRuntime(FakeRuntime):
    profile_probe_mutation = "compaction"

    def _profile_config_info(self, profile: Mapping[str, object]) -> dict[str, object]:
        info = super()._profile_config_info(profile)
        if self.profile_probe_mutation == "compaction" and "compaction" in info:
            info["compaction"] = {"buffer": "0%", "background": True}
        if self.profile_probe_mutation == "model" and "model" in info:
            info["model"] = {"providerID": "other", "model": "different"}
        return info


def test_profile_check_rejects_effective_settings_mismatch(tmp_path: Path) -> None:
    from tests.test_eval_profile_snapshot import make_host_home

    host_home = make_host_home(tmp_path)
    from instruction_evals.profile_snapshot import import_host_profile

    profile_snapshot = import_host_profile(
        tmp_path / "snapshot",
        host_home=host_home,
        base_profile=sandbox.load_base_profile(),
        opencode_version=sandbox.OPENCODE_VERSION,
    )
    template = _make_repo(tmp_path)
    runtime = _MutatedProfileRuntime()
    attempt = sandbox.Sandbox(runtime).prepare(
        tmp_path / "attempt",
        rules=_rules(),
        repo_template=template,
        profile_snapshot=profile_snapshot.root,
    )

    check = attempt.verify_load()

    assert not check.ok
    assert check.profile is not None
    assert not check.profile.ok
    assert check.profile.status == "mismatch"
    assert any("compaction" in reason for reason in check.reasons)
    report = attempt.report()
    assert not report.valid
    payload = report.to_dict()
    profile_check = payload["profile_check"]
    assert isinstance(profile_check, dict)
    assert profile_check["checks"]["compaction"]["status"] == "mismatch"
    assert profile_check["checks"]["permissions"]["status"] == "verified"
    with pytest.raises(sandbox.InvalidMeasurement):
        attempt.run(["sh", "-c", "true"])


def test_profile_check_does_not_claim_verified_without_runtime_evidence(tmp_path: Path) -> None:
    template = _make_repo(tmp_path)
    runtime = FakeRuntime(profile_probe_exit_code=1)
    attempt = sandbox.Sandbox(runtime).prepare(
        tmp_path / "attempt", rules=_rules(), repo_template=template, profile_changes=sandbox._stub_profile_changes()
    )

    check = attempt.verify_load()

    assert not check.ok
    assert check.profile is not None
    assert not check.profile.ok
    assert check.profile.status == "unverified"
    assert check.profile.checks == {}
    payload = attempt.report().to_dict()
    profile_check = payload["profile_check"]
    assert isinstance(profile_check, dict)
    assert profile_check["status"] == "unverified"
    assert profile_check["uses_stub"] is False
    assert any("profile probe" in reason for reason in check.reasons)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ('"line1\\nline2"', "line1\nline2"),
        ('"say \\"hi\\""', 'say "hi"'),
        (r'"tab\tbackslash\\unicode\u00e9emoji\uD83D\uDE00"', "tab\tbackslash\\unicode\u00e9emoji\U0001f600"),
        ("'single '' quoted'", "single ' quoted"),
    ],
)
def test_unquote_frontmatter_value_decodes_supported_yaml_scalars(raw: str, expected: str) -> None:
    assert sandbox._unquote_frontmatter_value(raw) == expected


@pytest.mark.parametrize(
    "raw",
    [
        '"bad \\q escape"',
        '"unterminated',
        '"foo" bar',
        "'open",
        "'stray ' quote'",
    ],
)
def test_unquote_frontmatter_value_fails_closed_on_unsupported_yaml(raw: str) -> None:
    with pytest.raises(ValueError):
        sandbox._unquote_frontmatter_value(raw)


def test_parse_markdown_agent_file_decodes_quoted_description(tmp_path: Path) -> None:
    path = tmp_path / "agent.md"
    path.write_text(
        '---\ndescription: "line1\\nline2 \\"quoted\\""\nmode: subagent\n---\nBody\n',
        encoding="utf-8",
    )

    parsed = sandbox._parse_markdown_agent_file(path)

    assert parsed["description"] == 'line1\nline2 "quoted"'
    assert parsed["mode"] == "subagent"


class _DecodedAgentDescriptionRuntime(FakeRuntime):
    description = 'line1\nline2 "quoted" \\ tab\t done'

    def _profile_probe_agents(self, config_dir: Path, profile: Mapping[str, object]) -> list[dict[str, object]]:
        agents = super()._profile_probe_agents(config_dir, profile)
        for agent in agents:
            if agent.get("id") == "coder":
                agent["description"] = self.description
        return agents


def test_profile_check_matches_agent_description_with_yaml_escapes(tmp_path: Path) -> None:
    from instruction_evals.profile_snapshot import import_host_profile
    from tests.test_eval_profile_snapshot import make_host_home

    host_home = make_host_home(tmp_path)
    agent_path = host_home / ".config/opencode/agents/coder.md"
    text = agent_path.read_text(encoding="utf-8")
    raw_description = r'"line1\nline2 \"quoted\" \\ tab\t done"'
    agent_path.write_text(
        text.replace('description: "Coder agent"', f"description: {raw_description}"),
        encoding="utf-8",
    )
    profile_snapshot = import_host_profile(
        tmp_path / "snapshot",
        host_home=host_home,
        base_profile=sandbox.load_base_profile(),
        opencode_version=sandbox.OPENCODE_VERSION,
    )
    attempt = sandbox.Sandbox(_DecodedAgentDescriptionRuntime()).prepare(
        tmp_path / "attempt",
        rules=_rules(),
        repo_template=_make_repo(tmp_path),
        profile_snapshot=profile_snapshot.root,
    )

    check = attempt.verify_load()

    assert check.ok, check.reasons
    assert check.profile is not None
    assert check.profile.checks["agents"].status == "verified"


class _MismatchedAgentDescriptionRuntime(FakeRuntime):
    def _profile_probe_agents(self, config_dir: Path, profile: Mapping[str, object]) -> list[dict[str, object]]:
        agents = super()._profile_probe_agents(config_dir, profile)
        for agent in agents:
            if agent.get("id") == "coder":
                agent["description"] = "Changed coder description"
        return agents


def test_profile_check_rejects_changed_agent_description(tmp_path: Path) -> None:
    from instruction_evals.profile_snapshot import import_host_profile
    from tests.test_eval_profile_snapshot import make_host_home

    host_home = make_host_home(tmp_path)
    profile_snapshot = import_host_profile(
        tmp_path / "snapshot",
        host_home=host_home,
        base_profile=sandbox.load_base_profile(),
        opencode_version=sandbox.OPENCODE_VERSION,
    )
    attempt = sandbox.Sandbox(_MismatchedAgentDescriptionRuntime()).prepare(
        tmp_path / "attempt",
        rules=_rules(),
        repo_template=_make_repo(tmp_path),
        profile_snapshot=profile_snapshot.root,
    )

    check = attempt.verify_load()

    assert not check.ok
    assert check.profile is not None
    assert check.profile.checks["agents"].status == "mismatch"
    assert any("description differs" in reason for reason in check.reasons)


def test_profile_check_fails_closed_on_unsupported_agent_yaml_escape(tmp_path: Path) -> None:
    from instruction_evals.profile_snapshot import import_host_profile
    from tests.test_eval_profile_snapshot import make_host_home

    host_home = make_host_home(tmp_path)
    agent_path = host_home / ".config/opencode/agents/coder.md"
    text = agent_path.read_text(encoding="utf-8")
    agent_path.write_text(
        text.replace('description: "Coder agent"', r'description: "bad \q escape"'),
        encoding="utf-8",
    )
    profile_snapshot = import_host_profile(
        tmp_path / "snapshot",
        host_home=host_home,
        base_profile=sandbox.load_base_profile(),
        opencode_version=sandbox.OPENCODE_VERSION,
    )
    attempt = sandbox.Sandbox(FakeRuntime()).prepare(
        tmp_path / "attempt",
        rules=_rules(),
        repo_template=_make_repo(tmp_path),
        profile_snapshot=profile_snapshot.root,
    )

    check = attempt.verify_load()

    assert not check.ok
    assert check.profile is not None
    assert check.profile.status == "mismatch"
    assert check.profile.checks["agents"].status == "mismatch"
    assert any("frontmatter" in reason for reason in check.reasons)
    assert not attempt.report().valid


def _add_visibility_skills(host_home: Path) -> None:
    from instruction_evals.profile_snapshot import loads_jsonc

    config_dir = host_home / ".config/opencode"
    config_path = config_dir / "opencode.jsonc"
    config = loads_jsonc(config_path.read_text(encoding="utf-8"))
    assert isinstance(config, dict)
    permissions = config["permissions"]
    assert isinstance(permissions, list)
    permissions.append({"action": "skill", "resource": "denied-skill", "effect": "deny"})
    config_path.unlink()
    (config_dir / "opencode.json").write_text(json.dumps(config, indent=2), encoding="utf-8")
    native_skill = config_dir / "skills/native-skill/SKILL.md"
    native_skill.write_text(
        native_skill.read_text(encoding="utf-8").replace(
            "---\nname: native-skill",
            "---\ndisable-model-invocation: true\nname: native-skill",
        ),
        encoding="utf-8",
    )
    denied = config_dir / "skills/denied-skill"
    denied.mkdir(parents=True)
    (denied / "SKILL.md").write_text(
        '---\nname: denied-skill\ndescription: "Denied skill"\n---\n# Denied\n',
        encoding="utf-8",
    )


def test_profile_check_distinguishes_hidden_denied_and_visible_skills(tmp_path: Path) -> None:
    from instruction_evals.profile_snapshot import import_host_profile
    from tests.test_eval_profile_snapshot import make_host_home

    host_home = make_host_home(tmp_path)
    _add_visibility_skills(host_home)
    profile_snapshot = import_host_profile(
        tmp_path / "snapshot",
        host_home=host_home,
        base_profile=sandbox.load_base_profile(),
        opencode_version=sandbox.OPENCODE_VERSION,
    )
    attempt = sandbox.Sandbox(FakeRuntime()).prepare(
        tmp_path / "attempt",
        rules=_rules(),
        repo_template=_make_repo(tmp_path),
        profile_snapshot=profile_snapshot.root,
    )

    check = attempt.verify_load()

    assert check.ok, check.reasons
    assert check.profile is not None
    skills_check = check.profile.checks["skills"]
    assert skills_check.status == "verified"
    assert skills_check.checked == 4
    assert skills_check.hidden == 1
    assert skills_check.denied == 1


@pytest.mark.parametrize(
    ("available_ids", "needle"),
    [
        (["skill-one", "skill-two", "native-skill", "denied-skill"], "hidden skill 'native-skill' is still available"),
        (["skill-two"], "skill 'skill-one' was not loaded"),
        (["skill-one", "skill-two", "denied-skill"], "denied skill 'denied-skill' is still available"),
    ],
)
def test_profile_check_rejects_advertised_hidden_denied_or_missing_visible_skills(
    tmp_path: Path,
    available_ids: list[str],
    needle: str,
) -> None:
    from instruction_evals.profile_snapshot import import_host_profile
    from tests.test_eval_profile_snapshot import make_host_home

    host_home = make_host_home(tmp_path)
    _add_visibility_skills(host_home)
    profile_snapshot = import_host_profile(
        tmp_path / "snapshot",
        host_home=host_home,
        base_profile=sandbox.load_base_profile(),
        opencode_version=sandbox.OPENCODE_VERSION,
    )
    lines = ["<available_skills>"]
    for skill_id in available_ids:
        lines.append(f"<skill><id>{skill_id}</id></skill>")
    lines.append("</available_skills>")
    capture = _capture_with_system(
        f"Instructions from: {sandbox.GLOBAL_RULES_PATH}\n{RULES_TEXT}\n" + "\n".join(lines) + "\n"
    )
    attempt = sandbox.Sandbox(FakeRuntime(capture=capture)).prepare(
        tmp_path / "attempt",
        rules=_rules(),
        repo_template=_make_repo(tmp_path),
        profile_snapshot=profile_snapshot.root,
    )

    check = attempt.verify_load()

    assert not check.ok
    assert check.profile is not None
    assert check.profile.checks["skills"].status == "mismatch"
    assert any(needle in reason for reason in check.reasons)


def test_profile_check_fails_closed_on_unsupported_skill_visibility_flag(tmp_path: Path) -> None:
    from instruction_evals.profile_snapshot import import_host_profile
    from tests.test_eval_profile_snapshot import make_host_home

    host_home = make_host_home(tmp_path)
    native_skill = host_home / ".config/opencode/skills/native-skill/SKILL.md"
    native_skill.write_text(
        native_skill.read_text(encoding="utf-8").replace(
            "---\nname: native-skill",
            "---\ndisable-model-invocation: maybe\nname: native-skill",
        ),
        encoding="utf-8",
    )
    profile_snapshot = import_host_profile(
        tmp_path / "snapshot",
        host_home=host_home,
        base_profile=sandbox.load_base_profile(),
        opencode_version=sandbox.OPENCODE_VERSION,
    )
    attempt = sandbox.Sandbox(FakeRuntime()).prepare(
        tmp_path / "attempt",
        rules=_rules(),
        repo_template=_make_repo(tmp_path),
        profile_snapshot=profile_snapshot.root,
    )

    check = attempt.verify_load()

    assert not check.ok
    assert check.profile is not None
    assert check.profile.checks["skills"].status == "mismatch"
    assert any("unsupported" in reason for reason in check.profile.checks["skills"].reasons)
