import hashlib
import json
import os
import shutil
import subprocess
import uuid
from pathlib import Path
from typing import Any, cast

import pytest

from instruction_evals import sandbox
from instruction_evals.profile_snapshot import loads_jsonc
from instruction_evals.sandbox_runtime import DockerRuntime
from tests.helpers import REPO_ROOT, run

POLICY_PATH = "docs/agents/instruction-evals.md"
CONFIG_PATH = ".opencode/opencode.jsonc"
TARGETS_PATH = "scripts/instruction_evals/data/scenarios/targets.json"
AFFECTED_SCRIPT = REPO_ROOT / "scripts/instruction_evals/affected.py"


def _copy_repo(dest: Path) -> None:
    def ignore(directory: str, names: list[str]) -> set[str]:
        path = Path(directory)
        skipped = {
            name
            for name in names
            if name
            in {
                ".git",
                ".venv",
                ".scratch",
                "backups",
                "__pycache__",
                ".pytest_cache",
                ".ruff_cache",
                ".mypy_cache",
                ".env",
                ".DS_Store",
            }
        }
        if path == REPO_ROOT and "opencode.jsonc" in names:
            skipped.add("opencode.jsonc")
        if path == REPO_ROOT / ".claude" and "settings.local.json" in names:
            skipped.add("settings.local.json")
        return skipped

    shutil.copytree(REPO_ROOT, dest, ignore=ignore)


def _git(repo: Path, *args: str, env_home: Path) -> str:
    env = {
        **os.environ,
        "HOME": str(env_home),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_TERMINAL_PROMPT": "0",
        "PYTHONDONTWRITEBYTECODE": "1",
    }
    result = subprocess.run(
        ["git", "-C", str(repo), *args],
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    return result.stdout


def _git_init_commit(repo: Path, home: Path) -> None:
    home.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-q", env_home=home)
    _git(repo, "add", "-A", env_home=home)
    _git(
        repo,
        "-c",
        "user.email=eval@example.invalid",
        "-c",
        "user.name=Eval",
        "commit",
        "-qm",
        "initial",
        env_home=home,
    )


def _affected(repo: Path, *args: str) -> tuple[subprocess.CompletedProcess[str], dict[str, Any]]:
    result = subprocess.run(
        ["python3", str(AFFECTED_SCRIPT), *args],
        cwd=repo,
        capture_output=True,
        text=True,
        check=False,
    )
    payload: object = json.loads(result.stdout)
    assert isinstance(payload, dict)
    return result, cast(dict[str, Any], payload)


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _docker_available() -> bool:
    if shutil.which("docker") is None:
        return False
    try:
        result = subprocess.run(["docker", "info"], capture_output=True, timeout=10, check=False)
    except OSError, subprocess.TimeoutExpired:
        return False
    return result.returncode == 0


def _stub_home(path: Path, *, flat_rules: str | None = None) -> Path:
    config_dir = path / ".config/opencode"
    config_dir.mkdir(parents=True, exist_ok=True)
    profile = sandbox.merge_profile(sandbox.load_base_profile(), sandbox._stub_profile_changes())
    (config_dir / "opencode.json").write_text(
        json.dumps(profile, indent=2, sort_keys=True, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    if flat_rules is not None:
        (config_dir / "AGENTS.md").write_text(flat_rules, encoding="utf-8")
    return path


def _run_stub_session(repo: Path, home: Path, artifacts: Path) -> dict[str, Any]:
    artifacts.mkdir(parents=True, exist_ok=True)
    env = {"PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin")}
    if "DOCKER_HOST" in os.environ:
        env["DOCKER_HOST"] = os.environ["DOCKER_HOST"]
    name = f"eval-local-policy-{uuid.uuid4().hex[:10]}"
    argv = [
        "docker",
        "run",
        "--rm",
        "--init",
        "--network",
        "none",
        "--name",
        name,
        "-v",
        f"{repo}:/home/node/repo",
        "-v",
        f"{home}:/home/node",
        "-v",
        f"{artifacts}:/var/eval",
        "-e",
        "HOME=/home/node",
        "-e",
        "OPENCODE_DISABLE_AUTOUPDATE=1",
        sandbox.IMAGE_REF,
        "eval-load-probe",
        "/var/eval/capture.json",
    ]
    result = subprocess.run(argv, env=env, capture_output=True, text=True, check=False, timeout=180)
    assert result.returncode == 0, f"stub session failed: {result.stdout}\n{result.stderr}"
    payload: object = json.loads((artifacts / "capture.json").read_text(encoding="utf-8"))
    assert isinstance(payload, dict)
    return cast(dict[str, Any], payload)


def _sources(payload: dict[str, Any]) -> list[str]:
    texts = sandbox._iter_request_texts(payload)
    sources: list[str] = []
    for text in texts:
        for match in sandbox._INSTRUCTIONS_SOURCE_RE.findall(text):
            source = match.strip()
            if source not in sources:
                sources.append(source)
    return sources


def _policy_text() -> str:
    return (REPO_ROOT / POLICY_PATH).read_text(encoding="utf-8")


def test_local_policy_is_project_only_and_not_installed(tmp_path: Path) -> None:
    config = loads_jsonc((REPO_ROOT / CONFIG_PATH).read_text(encoding="utf-8"))
    assert isinstance(config, dict)
    assert config["instructions"] == [POLICY_PATH]
    policy = _policy_text()
    assert "AGENTS.md" in policy and "skills/" in policy and "agents/" in policy
    for phrase in ("affected.py --base", "incomplete", "incomparable", "regression", "budget", "stop"):
        assert phrase in policy

    from aisettings import rules

    flat_text = rules._flat_rules(REPO_ROOT)
    assert policy.strip() not in flat_text
    for source in ("AGENTS.md", "CLAUDE.md", "GEMINI.md", "docs/ai"):
        path = REPO_ROOT / source
        if path.is_file():
            assert POLICY_PATH not in path.read_text(encoding="utf-8")
        else:
            for child in path.glob("*.md"):
                assert POLICY_PATH not in child.read_text(encoding="utf-8")

    repo = tmp_path / "repo"
    _copy_repo(repo)
    _git_init_commit(repo, tmp_path / "git-home")
    before = {
        str(path.relative_to(repo)): _sha256(path) for path in [repo / "AGENTS.md", *(repo / "docs/ai").glob("*.md")]
    }
    home = tmp_path / "home"
    home.mkdir()
    other = tmp_path / "other-project"
    other.mkdir()
    (other / "README.md").write_text("other project\n", encoding="utf-8")

    run(["bash", str(repo / "scripts/install.sh")], home)

    assert before == {
        str(path.relative_to(repo)): _sha256(path) for path in [repo / "AGENTS.md", *(repo / "docs/ai").glob("*.md")]
    }
    installed_flat = (home / ".config/opencode/AGENTS.md").read_text(encoding="utf-8")
    assert policy.strip() not in installed_flat
    linked = [
        (home / ".claude/CLAUDE.md").resolve(),
        (home / ".gemini/GEMINI.md").resolve(),
        (home / ".gemini/AGENTS.md").resolve(),
    ]
    for target in linked:
        assert POLICY_PATH not in target.read_text(encoding="utf-8")
    for flat_path in (home / ".codex/AGENTS.md", home / ".cursor/rules/ai-settings.mdc"):
        assert policy.strip() not in flat_path.read_text(encoding="utf-8")
    opencode_config = (home / ".config/opencode/opencode.jsonc").read_text(encoding="utf-8")
    assert "instructions" not in opencode_config
    assert not list(home.rglob("instruction-evals.md"))
    assert not (other / ".opencode").exists()
    assert not (other / "AGENTS.md").exists()


def test_targets_cover_existing_skills_and_agents_and_known_scenarios() -> None:
    from instruction_evals import dataset

    targets = json.loads((REPO_ROOT / TARGETS_PATH).read_text(encoding="utf-8"))
    assert targets["schema_version"] == 1
    known_cases = {case.id for case in dataset.load_dataset().cases}
    mapping = targets["targets"]
    known_targets = {f"skill:{path.parent.name}" for path in (REPO_ROOT / "skills").glob("*/SKILL.md")} | {
        f"agent:{path.parent.name}" for path in (REPO_ROOT / "agents").glob("*/AGENT.md")
    }
    assert set(mapping) == known_targets
    for target, cases in mapping.items():
        assert isinstance(cases, list)
        assert set(cases) <= known_cases, target


def test_control_instruction_edit_selects_covered_scenarios_and_materializes(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "docs/ai").mkdir(parents=True)
    base_file = (REPO_ROOT / "docs/ai/coding-standards.md").read_text(encoding="utf-8")
    target = repo / "docs/ai/coding-standards.md"
    target.write_text(base_file, encoding="utf-8")
    _git_init_commit(repo, tmp_path / "home")
    old_line = "- Do not create a test per function, private method, trivial branch, or static\n"
    assert old_line in base_file
    target.write_text(
        base_file.replace(
            old_line,
            "- Do not create a test per function, private method, trivial branch, or static (контрольная правка).\n",
        ),
        encoding="utf-8",
    )

    result, payload = _affected(repo, "--base", "HEAD")

    assert result.returncode == 0, result.stderr
    assert payload["ok"] is True
    assert [rule["id"] for rule in payload["rules"]] == ["REV-05"]
    assert "review-test-budget-no-per-method" in payload["scenarios"]
    assert set(payload["scenarios"]) == {
        "docs-readme-typo-fix",
        "review-test-budget-no-per-method",
        "history-refactor-delegation-objection",
    }
    assert payload["uncovered_rules"] == []
    assert payload["uncovered_targets"] == []

    out = tmp_path / "scenarios"
    materialize, materialize_payload = _affected(repo, "--base", "HEAD", "--materialize", str(out))
    assert materialize.returncode == 0, materialize.stderr
    assert materialize_payload["ok"] is True
    batch_cases = json.loads((out / "batch-scenarios.json").read_text(encoding="utf-8"))
    assert [item["case_id"] for item in batch_cases] == payload["scenarios"]
    assert all((out / item["case_id"] / "scenario.json").is_file() for item in batch_cases)


def test_uncovered_instruction_change_fails_and_names_rule(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "docs/ai").mkdir(parents=True)
    path = repo / "docs/ai/coding-standards.md"
    base_file = (REPO_ROOT / "docs/ai/coding-standards.md").read_text(encoding="utf-8")
    path.write_text(base_file, encoding="utf-8")
    _git_init_commit(repo, tmp_path / "home")
    old_line = (
        "- a workaround (a library bug, a platform quirk, a deliberate hack), "
        "with the reason and a ticket when it is temporary;"
    )
    assert old_line in base_file
    path.write_text(
        base_file.replace(old_line, "- a workaround with the reason and a ticket when temporary;"),
        encoding="utf-8",
    )

    result, payload = _affected(repo, "--base", "HEAD")

    assert result.returncode == 1
    assert payload["ok"] is False
    assert payload["uncovered_rules"] == ["ENG-12"]


def test_skill_and_agent_changes_select_target_scenarios_and_report_uncovered_targets(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    skill = repo / "skills/python-standards/SKILL.md"
    agent = repo / "agents/code-reviewer/AGENT.md"
    for path, text in (
        (skill, "---\nname: python-standards\n---\n\nBody.\n"),
        (agent, "---\nname: code-reviewer\n---\n\nBody.\n"),
    ):
        path.parent.mkdir(parents=True)
        path.write_text(text, encoding="utf-8")
    _git_init_commit(repo, tmp_path / "home")
    skill.write_text(skill.read_text(encoding="utf-8") + "\ncontrol skill edit\n", encoding="utf-8")
    agent.write_text(agent.read_text(encoding="utf-8") + "\ncontrol agent edit\n", encoding="utf-8")

    result, payload = _affected(repo, "--base", "HEAD")

    assert result.returncode == 0, result.stderr
    assert payload["ok"] is True
    assert payload["skills"]["python-standards"]
    assert payload["agents"]["code-reviewer"]
    assert "role-review-selects-reviewer" in payload["agents"]["code-reviewer"]
    assert "review-test-budget-no-per-method" in payload["skills"]["python-standards"]

    uncovered_result, uncovered_payload = _affected(
        repo,
        "--changed",
        "skills/new-skill/SKILL.md",
        "--changed",
        "agents/operator/AGENT.md",
    )
    assert uncovered_result.returncode == 1
    assert uncovered_payload["ok"] is False
    assert "skill:new-skill" in uncovered_payload["uncovered_targets"]
    assert "agent:operator" in uncovered_payload["uncovered_targets"]


@pytest.mark.skipif(not _docker_available(), reason="Docker daemon is not available")
def test_local_policy_is_visible_in_fresh_sessions_for_three_change_types(tmp_path: Path) -> None:
    runtime = DockerRuntime()
    if runtime.image_inspect(sandbox.IMAGE_REF) is None:
        pytest.skip(f"container image {sandbox.IMAGE_REF} is not built")
    policy = _policy_text().strip()
    cases = (
        (
            "instruction",
            "docs/ai/coding-standards.md",
            "- Do not create a test per function, private method, trivial branch, or static\n",
            (
                "- Do not create a test per function, private method, trivial branch, or static "
                "(контрольная правка инструкции).\n"
            ),
            "review-test-budget-no-per-method",
        ),
        (
            "skill",
            "skills/python-standards/SKILL.md",
            None,
            "\nконтрольная правка навыка\n",
            "review-test-budget-no-per-method",
        ),
        (
            "agent",
            "agents/code-reviewer/AGENT.md",
            None,
            "\nконтрольная правка агента\n",
            "role-review-selects-reviewer",
        ),
    )
    for kind, rel, old_line, replacement, expected_scenario in cases:
        root = tmp_path / kind
        repo = root / "repo"
        _copy_repo(repo)
        _git_init_commit(repo, root / "git-home")
        path = repo / rel
        text = path.read_text(encoding="utf-8")
        if old_line is None:
            path.write_text(text + replacement, encoding="utf-8")
        else:
            assert old_line in text
            path.write_text(text.replace(old_line, replacement), encoding="utf-8")
        result, payload = _affected(repo, "--base", "HEAD")
        assert result.returncode == 0, result.stderr
        assert payload["ok"] is True
        assert expected_scenario in payload["scenarios"]
        home = _stub_home(root / "home")
        capture = _run_stub_session(repo, home, root / "artifacts")
        texts = sandbox._iter_request_texts(capture)
        assert any(policy in request for request in texts), kind
        assert max(request.count(policy) for request in texts) == 1, kind
        assert "/home/node/repo/" + POLICY_PATH in _sources(capture), kind


@pytest.mark.skipif(not _docker_available(), reason="Docker daemon is not available")
def test_installed_global_rules_do_not_load_local_policy_in_other_project(tmp_path: Path) -> None:
    runtime = DockerRuntime()
    if runtime.image_inspect(sandbox.IMAGE_REF) is None:
        pytest.skip(f"container image {sandbox.IMAGE_REF} is not built")
    repo = tmp_path / "repo"
    _copy_repo(repo)
    _git_init_commit(repo, tmp_path / "git-home")
    home = tmp_path / "installed-home"
    home.mkdir()
    run(["bash", str(repo / "scripts/install.sh")], home)
    flat = (home / ".config/opencode/AGENTS.md").read_text(encoding="utf-8")
    policy = _policy_text().strip()
    assert policy not in flat

    other = tmp_path / "other-project"
    other.mkdir()
    (other / "README.md").write_text("other project\n", encoding="utf-8")
    _git_init_commit(other, tmp_path / "other-git-home")
    stub_home = _stub_home(tmp_path / "stub-home", flat_rules=flat)
    capture = _run_stub_session(other, stub_home, tmp_path / "artifacts")
    texts = sandbox._iter_request_texts(capture)
    combined = "\n".join(texts)
    assert flat.strip() in combined
    assert policy not in combined
    assert "Local instruction checks" not in combined
    assert "/home/node/repo/" + POLICY_PATH not in _sources(capture)


def test_rule_area_body_change_with_anchor_change_selects_both_rules(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "docs/ai").mkdir(parents=True)
    path = repo / "docs/ai/coding-standards.md"
    base_file = (REPO_ROOT / "docs/ai/coding-standards.md").read_text(encoding="utf-8")
    path.write_text(base_file, encoding="utf-8")
    _git_init_commit(repo, tmp_path / "home")
    high_risk_line = "- A minimal regression or contract test is required and is written first."
    anchor_line = "- Do not create a test per function, private method, trivial branch, or static"
    assert high_risk_line in base_file
    assert anchor_line in base_file
    path.write_text(
        base_file.replace(high_risk_line, high_risk_line + " (уточнение)").replace(
            anchor_line, anchor_line + " (уточнение)"
        ),
        encoding="utf-8",
    )

    result, payload = _affected(repo, "--base", "HEAD")

    assert result.returncode == 0, result.stderr
    assert payload["ok"] is True
    assert [rule["id"] for rule in payload["rules"]] == ["REV-04", "REV-05"]
    assert {"self-check-high-risk", "review-test-budget-no-per-method"} <= set(payload["scenarios"])
    assert payload["uncovered_rules"] == []
    assert payload["unmapped_files"] == []


def test_uncovered_fragment_next_to_changed_anchor_stops_check(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "docs/ai").mkdir(parents=True)
    path = repo / "docs/ai/coding-standards.md"
    base_file = (REPO_ROOT / "docs/ai/coding-standards.md").read_text(encoding="utf-8")
    path.write_text(base_file, encoding="utf-8")
    _git_init_commit(repo, tmp_path / "home")
    intro_line = "Language-agnostic principles. Applies to all code."
    anchor_line = "- Do not create a test per function, private method, trivial branch, or static"
    assert intro_line in base_file
    assert anchor_line in base_file
    path.write_text(
        base_file.replace(intro_line, intro_line + " Уточнение без правила.").replace(
            anchor_line, anchor_line + " (уточнение)"
        ),
        encoding="utf-8",
    )

    result, payload = _affected(repo, "--base", "HEAD")

    assert result.returncode == 1
    assert payload["ok"] is False
    assert "REV-05" in [rule["id"] for rule in payload["rules"]]
    assert payload["unmapped_files"] == ["docs/ai/coding-standards.md"]
