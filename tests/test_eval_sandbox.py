import hashlib
import json
import os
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
        return sandbox_runtime.ContainerResult(0, "", "", 0.01)

    def _default_capture(self, spec: sandbox_runtime.RunSpec) -> dict[str, object]:
        home = next(host for host, container in spec.mounts if container == sandbox.CONTAINER_HOME)
        rules = (home / ".config/opencode/AGENTS.md").read_text(encoding="utf-8")
        return _capture_with_system(f"Instructions from: {sandbox.GLOBAL_RULES_PATH}\n{rules}\n")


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
