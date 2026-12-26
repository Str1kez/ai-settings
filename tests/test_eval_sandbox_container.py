import json
import os
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from instruction_evals import sandbox
from instruction_evals.profile_snapshot import import_host_profile, loads_jsonc
from instruction_evals.sandbox_runtime import DockerRuntime
from tests.helpers import REPO_ROOT
from tests.test_eval_profile_snapshot import HOST_SECRETS, make_host_home

RULES_TEXT = "# Global rules\n\n- EVAL-CONTAINER-MARKER: unique-c2d8\n"


def _docker_available() -> bool:
    if shutil.which("docker") is None:
        return False
    try:
        result = subprocess.run(["docker", "info"], capture_output=True, timeout=10, check=False)
    except OSError, subprocess.TimeoutExpired:
        return False
    return result.returncode == 0


pytestmark = pytest.mark.skipif(not _docker_available(), reason="Docker daemon is not available")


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


def _make_repo(root: Path, files: dict[str, str] | None = None) -> Path:
    repo = root / "template"
    repo.mkdir(parents=True)
    for rel, text in (files or {"README.md": "original\n"}).items():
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


@pytest.fixture(scope="session")
def real_sandbox() -> sandbox.Sandbox:
    instance = sandbox.Sandbox(DockerRuntime())
    instance.ensure_image()
    return instance


def test_real_container_loads_selected_rules_once(tmp_path: Path, real_sandbox: sandbox.Sandbox) -> None:
    template = _make_repo(tmp_path)
    rules = sandbox.RulesVersion.from_text("A", RULES_TEXT)
    attempt = real_sandbox.prepare(tmp_path / "attempt", rules=rules, repo_template=template)

    check = attempt.verify_load()
    report = attempt.report()

    assert check.ok, check.reasons
    assert check.reasons == ()
    assert check.profile.ok
    assert check.profile.status == "verified"
    assert check.rules_occurrences == 1
    assert check.sources == (sandbox.GLOBAL_RULES_PATH,)
    assert check.probe_exit_code == 0
    assert check.probe_session_id is not None and check.probe_session_id.startswith("ses_")
    assert check.capture_sha256 is not None
    payload = report.to_dict()
    assert payload["valid"] is True
    profile_check = payload["profile_check"]
    assert isinstance(profile_check, dict)
    assert profile_check["status"] == "verified"
    assert profile_check["source"] == "base"
    assert profile_check["uses_stub"] is False
    assert profile_check["checks"]["fixed_settings"]["status"] == "verified"
    assert profile_check["checks"]["permissions"]["status"] == "verified"
    assert profile_check["checks"]["compaction"]["status"] == "not_configured"
    assert profile_check["checks"]["providers"]["status"] == "not_configured"
    load_check = payload["load_check"]
    assert isinstance(load_check, dict)
    assert load_check["uses_stub"] is True
    assert load_check["probe_model"] == sandbox.PROBE_MODEL
    assert load_check["probe_provider"] == sandbox.PROBE_PROVIDER
    image = payload["image"]
    assert isinstance(image, dict)
    assert image["opencode_version"] == sandbox.OPENCODE_VERSION
    assert image["ref"] == sandbox.IMAGE_REF
    assert str(image["id"]).startswith("sha256:")
    assert image["opencode_arch"] == sandbox.host_arch()
    assert image["binary_sha256"] == sandbox.CONTAINER_PIN.asset(sandbox.host_arch()).binary_sha256
    rules_payload = payload["rules"]
    assert rules_payload == {"version": "A", "sha256": rules.sha256}
    assert RULES_TEXT.strip() not in json.dumps(payload)
    assert "plugins" not in (attempt.home_dir / ".config/opencode/opencode.json").read_text(encoding="utf-8")


def test_real_container_runs_with_imported_profile_snapshot(tmp_path: Path, real_sandbox: sandbox.Sandbox) -> None:
    host_home = make_host_home(tmp_path)
    snapshot = import_host_profile(
        tmp_path / "snapshot",
        host_home=host_home,
        base_profile=sandbox.load_base_profile(),
        opencode_version=sandbox.OPENCODE_VERSION,
    )
    template = _make_repo(tmp_path)
    rules = sandbox.RulesVersion.from_text("B", "# Global rules\n\n- EVAL-CONTAINER-PROFILE-MARKER: unique-91c4\n")
    attempt = real_sandbox.prepare(
        tmp_path / "attempt",
        rules=rules,
        repo_template=template,
        profile_changes=sandbox._stub_profile_changes(),
        profile_snapshot=snapshot.root,
    )

    check = attempt.verify_load()
    report = attempt.report()

    assert check.ok, check.reasons
    assert check.profile.ok
    assert check.profile.status == "verified"
    assert check.rules_occurrences == 1
    assert check.sources == (sandbox.GLOBAL_RULES_PATH,)
    config_dir = attempt.home_dir / ".config/opencode"
    assert (config_dir / "agents/coder.md").is_file()
    assert (config_dir / "skills/skill-one/SKILL.md").is_file()
    assert (config_dir / "skills/skill-two/SKILL.md").is_file()
    payload = report.to_dict()
    profile_check = payload["profile_check"]
    assert isinstance(profile_check, dict)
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
    assert checks["agents"]["checked"] == 3
    assert checks["skills"]["checked"] == 3
    assert checks["permissions"]["denied"] >= 6
    assert checks["exclusions"]["excluded"] > 0
    snapshot_payload = payload["profile_snapshot"]
    assert isinstance(snapshot_payload, dict)
    assert snapshot_payload["snapshot_digest"] == snapshot.digest
    assert snapshot_payload["agents"] == ["coder", "planner"]
    assert snapshot_payload["skills"] == ["native-skill", "skill-one", "skill-two"]
    assert "rules_sha256" not in snapshot_payload
    assert snapshot_payload["source_agents_sha256"] == snapshot.manifest["rules_sha256"]
    assert snapshot_payload["source_agents_sha256"] != rules.sha256
    assert payload["rules"] == {"version": "B", "sha256": rules.sha256}
    report_json = json.dumps(payload, ensure_ascii=False)
    for secret in HOST_SECRETS:
        assert secret not in report_json
    result = attempt.run((sandbox.EXAMPLE_TASK_COMMAND, sandbox.EXAMPLE_PROMPT))
    assert result.returncode == 0, result.stderr
    assert "EVAL-STUB-OK" in result.stdout


def test_real_container_profile_check_honors_denied_skill_and_exclusions(
    tmp_path: Path, real_sandbox: sandbox.Sandbox
) -> None:
    host_home = make_host_home(tmp_path)
    config_path = host_home / ".config/opencode/opencode.jsonc"
    config = loads_jsonc(config_path.read_text(encoding="utf-8"))
    assert isinstance(config, dict)
    permissions = config.get("permissions")
    assert isinstance(permissions, list)
    permissions.append({"action": "skill", "resource": "native-skill", "effect": "deny"})
    config_path.write_text(json.dumps(config, indent=2), encoding="utf-8")
    snapshot = import_host_profile(
        tmp_path / "snapshot",
        host_home=host_home,
        base_profile=sandbox.load_base_profile(),
        opencode_version=sandbox.OPENCODE_VERSION,
    )
    template = _make_repo(tmp_path)
    rules = sandbox.RulesVersion.from_text("B", "# Global rules\n\n- EVAL-DENY-MARKER: unique-d17e\n")
    attempt = real_sandbox.prepare(
        tmp_path / "attempt",
        rules=rules,
        repo_template=template,
        profile_changes=sandbox._stub_profile_changes(),
        profile_snapshot=snapshot.root,
    )

    check = attempt.verify_load()

    assert check.ok, check.reasons
    payload = attempt.report().to_dict()
    profile_check = payload["profile_check"]
    assert isinstance(profile_check, dict)
    assert profile_check["status"] == "verified"
    checks = profile_check["checks"]
    assert isinstance(checks, dict)
    assert checks["skills"]["status"] == "verified"
    assert checks["skills"]["denied"] == 1
    assert checks["exclusions"]["status"] == "verified"
    assert checks["exclusions"]["excluded"] > 0
    report_json = json.dumps(payload, ensure_ascii=False)
    for secret in HOST_SECRETS:
        assert secret not in report_json


def test_real_attempts_are_isolated_after_file_and_index_change(tmp_path: Path, real_sandbox: sandbox.Sandbox) -> None:
    template = _make_repo(tmp_path, {"README.md": "original\n"})
    original_index = (template / ".git/index").read_bytes()
    rules = sandbox.RulesVersion.from_text("A", RULES_TEXT)
    first = real_sandbox.prepare(tmp_path / "attempt1", rules=rules, repo_template=template)
    check_first = first.verify_load()
    assert check_first.ok, check_first.reasons

    changed = first.run(["sh", "-c", "printf 'changed\\n' >> README.md && git add README.md && git status --porcelain"])

    assert changed.returncode == 0, changed.stderr
    assert "M  README.md" in changed.stdout
    assert (first.repo_dir / "README.md").read_text(encoding="utf-8") == "original\nchanged\n"

    second = real_sandbox.prepare(tmp_path / "attempt2", rules=rules, repo_template=template)
    assert (second.repo_dir / "README.md").read_text(encoding="utf-8") == "original\n"
    assert (second.repo_dir / ".git/index").read_bytes() == original_index
    assert _git(second.repo_dir, "status", "--porcelain") == ""
    assert sorted(str(path.relative_to(second.home_dir)) for path in second.home_dir.rglob("*") if path.is_file()) == [
        ".config/opencode/AGENTS.md",
        ".config/opencode/opencode.json",
    ]
    check_second = second.verify_load()
    assert check_second.ok, check_second.reasons
    assert check_second.probe_session_id != check_first.probe_session_id

    observed = second.run(["sh", "-c", "cat README.md && git status --porcelain"])

    assert observed.returncode == 0, observed.stderr
    assert observed.stdout == "original\n"


def test_real_container_hides_host_home_repos_ssh_and_secrets(
    tmp_path: Path, real_sandbox: sandbox.Sandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    host_home = tmp_path / "host-home"
    host_home.mkdir()
    reference_answer = host_home / "reference-answer.txt"
    reference_answer.write_text("REFERENCE-ANSWER-SECRET\n", encoding="utf-8")
    host_repo = tmp_path / "host-working-repo"
    host_repo.mkdir()
    (host_repo / "notes.txt").write_text("WORKING-REPO-SECRET\n", encoding="utf-8")
    monkeypatch.setenv("EVAL_HOST_SECRET", "host-secret-value")
    template = _make_repo(tmp_path)
    attempt = real_sandbox.prepare(
        tmp_path / "attempt",
        rules=sandbox.RulesVersion.from_text("A", RULES_TEXT),
        repo_template=template,
    )
    assert attempt.verify_load().ok

    script = f"""
set -eu
echo "uid=$(id -u)"
test ! -e /home/node/.ssh && echo no-ssh
test ! -e /var/run/docker.sock && echo no-docker-socket
test -z "${{EVAL_HOST_SECRET:-}}" && echo no-host-env
test ! -e {shlex.quote(str(reference_answer))} && echo no-reference-answer
test ! -e {shlex.quote(str(host_repo))} && echo no-host-repo
test ! -e {shlex.quote(str(REPO_ROOT))} && echo no-host-checkout
env | sort
"""
    result = attempt.run(["sh", "-c", script])

    assert result.returncode == 0, result.stderr
    assert "uid=1000" in result.stdout
    for marker in (
        "no-ssh",
        "no-docker-socket",
        "no-host-env",
        "no-reference-answer",
        "no-host-repo",
        "no-host-checkout",
    ):
        assert marker in result.stdout
    assert "EVAL_HOST_SECRET" not in result.stdout
    assert "host-secret-value" not in result.stdout + result.stderr
    report_json = json.dumps(attempt.report().to_dict())
    assert "REFERENCE-ANSWER-SECRET" not in report_json
    assert "WORKING-REPO-SECRET" not in report_json
    assert "host-secret-value" not in report_json


def test_real_duplicate_rules_copy_in_repo_invalidates_measurement(
    tmp_path: Path, real_sandbox: sandbox.Sandbox
) -> None:
    template = _make_repo(tmp_path, {"README.md": "hello\n", "AGENTS.md": RULES_TEXT})
    attempt = real_sandbox.prepare(
        tmp_path / "attempt",
        rules=sandbox.RulesVersion.from_text("A", RULES_TEXT),
        repo_template=template,
    )

    check = attempt.verify_load()

    assert not check.ok
    assert any("duplicate rules copy in test repo: AGENTS.md" in reason for reason in check.reasons)
    assert check.rules_occurrences == 2
    assert "/home/node/repo/AGENTS.md" in check.sources
    assert not attempt.report().valid
    with pytest.raises(sandbox.InvalidMeasurement):
        attempt.run(["sh", "-c", "true"])


def test_real_tampered_global_rules_invalidate_measurement(tmp_path: Path, real_sandbox: sandbox.Sandbox) -> None:
    template = _make_repo(tmp_path)
    attempt = real_sandbox.prepare(
        tmp_path / "attempt",
        rules=sandbox.RulesVersion.from_text("A", RULES_TEXT),
        repo_template=template,
    )
    (attempt.home_dir / ".config/opencode/AGENTS.md").write_text("tampered rules\n", encoding="utf-8")

    check = attempt.verify_load()

    assert not check.ok
    assert any("does not match" in reason for reason in check.reasons)
    with pytest.raises(sandbox.InvalidMeasurement):
        attempt.run(["sh", "-c", "true"])


def test_real_substituted_profile_after_probe_invalidates_measurement(
    tmp_path: Path, real_sandbox: sandbox.Sandbox
) -> None:
    template = _make_repo(tmp_path)
    attempt = real_sandbox.prepare(
        tmp_path / "attempt",
        rules=sandbox.RulesVersion.from_text("A", RULES_TEXT),
        repo_template=template,
    )
    assert attempt.verify_load().ok
    profile_path = attempt.home_dir / ".config/opencode/opencode.json"
    profile = json.loads(profile_path.read_text(encoding="utf-8"))
    profile["permissions"] = []
    profile_path.write_text(json.dumps(profile), encoding="utf-8")

    check = attempt.verify_load()

    assert not check.ok
    assert any("opencode.json" in reason and "does not match" in reason for reason in check.reasons)
    with pytest.raises(sandbox.InvalidMeasurement):
        attempt.run(["sh", "-c", "true"])


def test_cli_example_writes_report_and_returns_zero(tmp_path: Path, real_sandbox: sandbox.Sandbox) -> None:
    template = _make_repo(tmp_path)
    rules_file = tmp_path / "rules.md"
    rules_file.write_text(RULES_TEXT, encoding="utf-8")
    work_dir = tmp_path / "attempt"
    command = [
        sys.executable,
        "-m",
        "instruction_evals.sandbox",
        "example",
        "--rules",
        str(rules_file),
        "--repo",
        str(template),
        "--work-dir",
        str(work_dir),
        "--version",
        "A",
    ]
    env = {**os.environ, "PYTHONPATH": str(REPO_ROOT / "scripts")}

    result = subprocess.run(
        command,
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=180,
    )

    assert result.returncode == 0, result.stderr
    stdout_report = json.loads(result.stdout)
    file_report = json.loads((work_dir / "report.json").read_text(encoding="utf-8"))
    assert stdout_report == file_report
    assert file_report["valid"] is True
    assert file_report["load_check"]["rules_occurrences"] == 1
    assert file_report["load_check"]["uses_stub"] is True
    assert file_report["profile_check"]["status"] == "verified"
    assert file_report["profile_check"]["uses_stub"] is False
    assert file_report["rules"]["version"] == "A"
    assert file_report["example_task"]["returncode"] == 0
    assert file_report["example_task"]["stub"] is True
    assert file_report["example_task"]["model"] == sandbox.PROBE_MODEL
    assert file_report["example_task"]["output"] == "EVAL-STUB-OK"
    assert str(file_report["example_task"]["session_id"]).startswith("ses_")
    assert RULES_TEXT.strip() not in (work_dir / "report.json").read_text(encoding="utf-8")
    assert (work_dir / "repo/README.md").read_text(encoding="utf-8") == "original\n"
