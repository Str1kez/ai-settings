"""init-project.sh --claude-models / --opencode-models: personal agents with
concrete models inside the project, kept out of its git history.

The templates come from a fixture repo, so the tests don't depend on which
templates the real repo holds."""

import json
import re
import shutil
from pathlib import Path
from typing import Any

import pytest
import yaml

from tests.helpers import (
    copy_scripts,
    git,
    git_track,
    isolated_git_env,
    run_unchecked,
    write,
)

CLAUDE_FLAG = "frontier=opus,standard=sonnet"
OPENCODE_FLAG = "frontier=anthropic/opus,standard=openai/gpt"
MISSING_MODEL_EXIT = 3
FOREIGN = "---\ndescription: mine\n---\nMy own agent.\n"


def _template(name: str, level: str, effort: str | None, body: str = "Do the job.") -> str:
    effort_line = f"effort: {effort}\n" if effort else ""
    return (
        f"---\nname: {name}\ndescription: Use for {name} work.\n"
        f"model: {level}\n{effort_line}tools: [Read, Grep]\n---\n\n{body}\n"
    )


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    """An ai-settings repo with a frontier and a standard template."""
    repo = tmp_path / "repo"
    copy_scripts(repo)
    write(repo / "agents/reviewer/AGENT.md", _template("reviewer", "frontier", "high"))
    write(repo / "agents/worker/AGENT.md", _template("worker", "standard", None))
    git_track(repo, "agents")
    return repo


@pytest.fixture
def home(tmp_path: Path) -> Path:
    home = tmp_path / "home"
    home.mkdir()
    return home


@pytest.fixture
def project(tmp_path: Path, home: Path) -> Path:
    """A project in a subdirectory of a git repo."""
    top = tmp_path / "top"
    project = top / "services/api"
    project.mkdir(parents=True)
    git(top, home, "init", "-q")
    return project


def _init(repo: Path, home: Path, project: Path, *flags: str) -> tuple[int, str]:
    result = run_unchecked(
        [repo / "scripts/init-project.sh", *flags, project],
        home,
        **isolated_git_env(home),
    )
    return result.returncode, result.stderr


def _split(path: Path) -> tuple[dict[str, Any], str, str]:
    """YAML fields, body and the raw frontmatter of a markdown agent."""
    text = path.read_text(encoding="utf-8")
    match = re.match(r"---\n(.*?)\n---\n(.*)\Z", text, re.DOTALL)
    assert match, f"{path}: no frontmatter"
    return yaml.safe_load(match.group(1)), match.group(2), match.group(1)


CLAUDE_DIR = ".claude/agents"
OPENCODE_DIR = ".opencode/agents"
OPENCODE_CONFIG = ".opencode/opencode.jsonc"


def _add_fast_agent(repo: Path) -> None:
    write(repo / "agents/runner/AGENT.md", _template("runner", "fast", "low"))
    git_track(repo, "agents")


def _opencode_config(project: Path) -> dict[str, Any]:
    text = (project / OPENCODE_CONFIG).read_text(encoding="utf-8")
    assert text.startswith("// managed-by: ai-settings\n")
    value: dict[str, Any] = json.loads(text.split("\n", 1)[1])
    return value


def test_claude_models_become_marked_project_agents_with_the_level_recorded(
    repo: Path, home: Path, project: Path
) -> None:
    code, _ = _init(repo, home, project, "--claude-models", CLAUDE_FLAG)

    fields, body, raw = _split(project / CLAUDE_DIR / "reviewer.md")
    assert code == 0
    assert fields["model"] == "opus"
    assert fields["effort"] == "high"
    assert fields["name"] == "reviewer"
    assert "# managed-by: ai-settings" in raw
    assert "# model-level: frontier" in raw
    assert body.strip() == "Do the job."
    worker, _, worker_raw = _split(project / CLAUDE_DIR / "worker.md")
    assert worker["model"] == "sonnet"
    assert "effort" not in worker
    assert "# model-level: standard" in worker_raw
    assert not (project / OPENCODE_DIR).exists()


def test_opencode_models_become_subagents_with_provider_model_and_permissions(
    repo: Path, home: Path, project: Path
) -> None:
    code, _ = _init(repo, home, project, "--opencode-models", OPENCODE_FLAG)

    fields, _, raw = _split(project / OPENCODE_DIR / "reviewer.md")
    assert code == 0
    assert fields["model"] == "anthropic/opus"
    assert fields["mode"] == "subagent"
    assert "effort" not in fields
    assert [(rule["action"], rule["effect"]) for rule in fields["permissions"]] == [
        ("read", "allow"),
        ("grep", "allow"),
        ("edit", "deny"),
        ("shell", "deny"),
    ]
    assert "# model-level: frontier" in raw
    worker, _, _ = _split(project / OPENCODE_DIR / "worker.md")
    assert worker["model"] == "openai/gpt"


def test_every_project_agent_has_exactly_one_exclude_line_after_two_runs(repo: Path, home: Path, project: Path) -> None:
    for _ in range(2):
        code, _ = _init(repo, home, project, "--claude-models", CLAUDE_FLAG, "--opencode-models", OPENCODE_FLAG)
        assert code == 0

    top = project.parent.parent
    exclude = (top / ".git/info/exclude").read_text(encoding="utf-8").splitlines()
    names = ("reviewer", "worker")
    for directory in (CLAUDE_DIR, OPENCODE_DIR):
        for name in names:
            assert exclude.count(f"/services/api/{directory}/{name}.md") == 1
    status = git(top, home, "status", "--porcelain", "--untracked-files=all")
    assert ".claude/agents" not in status
    assert ".opencode/agents" not in status


def test_unknown_level_error_lists_all_three_levels(repo: Path, home: Path, project: Path) -> None:
    code, log = _init(repo, home, project, "--claude-models", "huge=x")

    assert code != 0
    assert "['frontier', 'standard', 'fast']" in log


def test_fast_level_gets_its_own_model_in_both_harnesses(repo: Path, home: Path, project: Path) -> None:
    write(repo / "agents/runner/AGENT.md", _template("runner", "fast", "low"))
    git_track(repo, "agents")

    code, _ = _init(
        repo,
        home,
        project,
        "--claude-models",
        f"{CLAUDE_FLAG},fast=haiku",
        "--opencode-models",
        f"{OPENCODE_FLAG},fast=openai/mini",
    )

    claude, _, claude_raw = _split(project / CLAUDE_DIR / "runner.md")
    opencode, _, _ = _split(project / OPENCODE_DIR / "runner.md")
    assert code == 0
    assert claude["model"] == "haiku"
    assert "# model-level: fast" in claude_raw
    assert opencode["model"] == "openai/mini"


@pytest.mark.parametrize(
    ("flags", "message"),
    [
        (("--claude-models", "frontier=opus,standard=sonnet,huge=x"), "huge"),
        (("--claude-models", "frontier=opus"), "standard"),
        (("--claude-models", "frontier,standard=sonnet"), "frontier"),
        (("--opencode-models", "frontier=anthropic/opus,standard=gpt"), "provider/model"),
        (("--claude-models", CLAUDE_FLAG, "--opencode-models", "frontier=a/b"), "standard"),
    ],
)
def test_bad_model_flags_fail_and_create_no_agents(
    repo: Path, home: Path, project: Path, flags: tuple[str, ...], message: str
) -> None:
    code, log = _init(repo, home, project, *flags)

    assert code != 0
    assert message in log
    assert not (project / ".claude").exists()
    assert not (project / ".opencode").exists()
    assert not (project / "AGENTS.md").exists()


def test_foreign_file_under_an_agent_name_is_left_alone_and_reported(repo: Path, home: Path, project: Path) -> None:
    write(project / CLAUDE_DIR / "worker.md", FOREIGN)

    code, log = _init(repo, home, project, "--claude-models", CLAUDE_FLAG)

    assert code == 0
    assert (project / CLAUDE_DIR / "worker.md").read_text(encoding="utf-8") == FOREIGN
    assert "worker.md" in log and "skip" in log.lower()
    assert (project / CLAUDE_DIR / "reviewer.md").is_file()
    exclude = (project.parent.parent / ".git/info/exclude").read_text(encoding="utf-8")
    assert "worker.md" not in exclude


def test_agent_already_tracked_by_git_gets_a_warning_with_the_untrack_command(
    repo: Path, home: Path, project: Path
) -> None:
    _init(repo, home, project, "--claude-models", CLAUDE_FLAG)
    git(project, home, "add", "-f", f"{CLAUDE_DIR}/reviewer.md")

    code, log = _init(repo, home, project, "--claude-models", CLAUDE_FLAG)

    assert code == 0
    assert f"git rm --cached {CLAUDE_DIR}/reviewer.md" in log


def test_outside_git_agents_are_created_with_a_warning_to_rerun_after_git_init(
    repo: Path, home: Path, tmp_path: Path
) -> None:
    plain = tmp_path / "plain"
    plain.mkdir()

    code, log = _init(repo, home, plain, "--claude-models", CLAUDE_FLAG)

    assert code == 0
    assert (plain / CLAUDE_DIR / "reviewer.md").is_file()
    assert "git init" in log


def test_without_flags_no_agents_are_created_and_the_run_succeeds(repo: Path, home: Path, project: Path) -> None:
    code, log = _init(repo, home, project)

    assert code == 0
    assert not (project / ".claude").exists()
    assert not (project / ".opencode").exists()
    assert "--claude-models" in log


def test_template_gone_from_the_repo_takes_its_project_agent_along_but_keeps_its_exclude_line(
    repo: Path, home: Path, project: Path
) -> None:
    write(project / CLAUDE_DIR / "mine.md", FOREIGN)
    _init(repo, home, project, "--claude-models", CLAUDE_FLAG)
    shutil.rmtree(repo / "agents/worker")

    code, _ = _init(repo, home, project, "--claude-models", CLAUDE_FLAG)

    assert code == 0
    assert sorted(p.name for p in (project / CLAUDE_DIR).iterdir()) == ["mine.md", "reviewer.md"]
    exclude = (project.parent.parent / ".git/info/exclude").read_text(encoding="utf-8").splitlines()
    assert "/services/api/.claude/agents/worker.md" in exclude


def test_changed_template_reaches_the_project_on_rerun(repo: Path, home: Path, project: Path) -> None:
    _init(repo, home, project, "--claude-models", CLAUDE_FLAG)
    write(repo / "agents/worker/AGENT.md", _template("worker", "frontier", "low", body="New prompt."))

    code, _ = _init(repo, home, project, "--claude-models", CLAUDE_FLAG)

    fields, body, raw = _split(project / CLAUDE_DIR / "worker.md")
    assert code == 0
    assert fields["model"] == "opus"
    assert fields["effort"] == "low"
    assert "# model-level: frontier" in raw
    assert body.strip() == "New prompt."


def test_rerun_without_flags_keeps_the_models_and_takes_the_new_template_body(
    repo: Path, home: Path, project: Path
) -> None:
    _init(repo, home, project, "--claude-models", CLAUDE_FLAG)
    write(repo / "agents/worker/AGENT.md", _template("worker", "standard", None, body="Fresh prompt."))

    code, _ = _init(repo, home, project)

    fields, body, _ = _split(project / CLAUDE_DIR / "worker.md")
    assert code == 0
    assert fields["model"] == "sonnet"
    assert body.strip() == "Fresh prompt."
    assert _split(project / CLAUDE_DIR / "reviewer.md")[0]["model"] == "opus"
    assert not (project / OPENCODE_DIR).exists()


def test_rerun_without_flags_keeps_opencode_models(repo: Path, home: Path, project: Path) -> None:
    _init(repo, home, project, "--opencode-models", OPENCODE_FLAG)

    code, _ = _init(repo, home, project)

    assert code == 0
    assert _split(project / OPENCODE_DIR / "worker.md")[0]["model"] == "openai/gpt"
    assert not (project / CLAUDE_DIR).exists()


def test_flags_on_rerun_override_the_models_found_in_files(repo: Path, home: Path, project: Path) -> None:
    _init(repo, home, project, "--claude-models", CLAUDE_FLAG)

    code, _ = _init(repo, home, project, "--claude-models", "frontier=fable")

    assert code == 0
    assert _split(project / CLAUDE_DIR / "reviewer.md")[0]["model"] == "fable"
    assert _split(project / CLAUDE_DIR / "worker.md")[0]["model"] == "sonnet"


def test_template_that_changed_level_takes_the_model_of_its_new_level_on_rerun(
    repo: Path, home: Path, project: Path
) -> None:
    _init(repo, home, project, "--claude-models", CLAUDE_FLAG)
    write(repo / "agents/worker/AGENT.md", _template("worker", "frontier", None))

    code, _ = _init(repo, home, project)

    fields, _, raw = _split(project / CLAUDE_DIR / "worker.md")
    assert code == 0
    assert fields["model"] == "opus"
    assert "# model-level: frontier" in raw


def test_level_without_a_model_fails_naming_harness_and_level_and_writes_nothing(
    repo: Path, home: Path, project: Path
) -> None:
    _init(repo, home, project, "--claude-models", CLAUDE_FLAG)
    (project / CLAUDE_DIR / "reviewer.md").unlink()
    write(repo / "agents/worker/AGENT.md", _template("worker", "standard", None, body="Fresh prompt."))

    code, log = _init(repo, home, project)

    assert code == MISSING_MODEL_EXIT
    assert "missing-model: claude frontier" in log
    assert not (project / CLAUDE_DIR / "reviewer.md").exists()
    assert _split(project / CLAUDE_DIR / "worker.md")[1].strip() == "Do the job."


def test_missing_levels_of_every_harness_are_reported_together(repo: Path, home: Path, project: Path) -> None:
    _init(repo, home, project, "--claude-models", CLAUDE_FLAG, "--opencode-models", OPENCODE_FLAG)
    for directory in (CLAUDE_DIR, OPENCODE_DIR):
        (project / directory / "reviewer.md").unlink()

    code, log = _init(repo, home, project)

    assert code == MISSING_MODEL_EXIT
    assert "missing-model: claude frontier" in log
    assert "missing-model: opencode frontier" in log


def test_flag_fills_the_level_the_files_cannot_name(repo: Path, home: Path, project: Path) -> None:
    _init(repo, home, project, "--claude-models", CLAUDE_FLAG)
    (project / CLAUDE_DIR / "reviewer.md").unlink()

    code, _ = _init(repo, home, project, "--claude-models", "frontier=fable")

    assert code == 0
    assert _split(project / CLAUDE_DIR / "reviewer.md")[0]["model"] == "fable"


def test_two_files_naming_different_models_for_one_level_fail_naming_the_files(
    repo: Path, home: Path, project: Path
) -> None:
    _init(repo, home, project, "--claude-models", CLAUDE_FLAG)
    worker = project / CLAUDE_DIR / "worker.md"
    worker.write_text(
        worker.read_text(encoding="utf-8").replace("# model-level: standard", "# model-level: frontier"),
        encoding="utf-8",
    )

    code, log = _init(repo, home, project)

    assert code != 0
    assert code != MISSING_MODEL_EXIT
    assert "reviewer.md" in log and "worker.md" in log
    assert "frontier" in log


def test_file_that_lost_its_marker_is_foreign_on_rerun(repo: Path, home: Path, project: Path) -> None:
    _init(repo, home, project, "--claude-models", CLAUDE_FLAG)
    reviewer = project / CLAUDE_DIR / "reviewer.md"
    unmarked = reviewer.read_text(encoding="utf-8").replace("# managed-by: ai-settings\n", "")
    reviewer.write_text(unmarked, encoding="utf-8")
    write(repo / "agents/reviewer/AGENT.md", _template("reviewer", "frontier", "high", body="New prompt."))

    code, log = _init(repo, home, project, "--claude-models", CLAUDE_FLAG)
    shutil.rmtree(repo / "agents/reviewer")
    code_after_removal, _ = _init(repo, home, project, "--claude-models", CLAUDE_FLAG)

    assert code == 0 and code_after_removal == 0
    assert reviewer.read_text(encoding="utf-8") == unmarked
    assert "reviewer.md" in log


def test_opencode_explore_uses_the_fast_model_and_stays_out_of_git(repo: Path, home: Path, project: Path) -> None:
    _add_fast_agent(repo)

    for _ in range(2):
        code, _ = _init(
            repo,
            home,
            project,
            "--opencode-models",
            f"{OPENCODE_FLAG},fast=openai/mini",
        )
        assert code == 0

    config = _opencode_config(project)
    assert config["agents"]["explore"]["model"] == "openai/mini"
    top = project.parent.parent
    exclude = (top / ".git/info/exclude").read_text(encoding="utf-8").splitlines()
    assert exclude.count(f"/services/api/{OPENCODE_CONFIG}") == 1
    status = git(top, home, "status", "--porcelain", "--untracked-files=all")
    assert ".opencode/opencode.jsonc" not in status


def test_opencode_explore_follows_the_fast_model_on_rerun(repo: Path, home: Path, project: Path) -> None:
    _add_fast_agent(repo)
    _init(repo, home, project, "--opencode-models", f"{OPENCODE_FLAG},fast=openai/mini")

    code, _ = _init(repo, home, project, "--opencode-models", "fast=openai/tiny")
    assert code == 0
    assert _opencode_config(project)["agents"]["explore"]["model"] == "openai/tiny"
    assert _split(project / OPENCODE_DIR / "runner.md")[0]["model"] == "openai/tiny"

    code, _ = _init(repo, home, project)
    assert code == 0
    assert _opencode_config(project)["agents"]["explore"]["model"] == "openai/tiny"


def test_foreign_opencode_project_config_is_left_alone_and_reported(repo: Path, home: Path, project: Path) -> None:
    _add_fast_agent(repo)
    foreign = '{"theme": "dark"}\n'
    write(project / OPENCODE_CONFIG, foreign)

    code, log = _init(repo, home, project, "--opencode-models", f"{OPENCODE_FLAG},fast=openai/mini")

    assert code == 0
    assert (project / OPENCODE_CONFIG).read_text(encoding="utf-8") == foreign
    assert OPENCODE_CONFIG in log and "not generated" in log
    exclude = (project.parent.parent / ".git/info/exclude").read_text(encoding="utf-8")
    assert OPENCODE_CONFIG not in exclude


def test_explore_model_set_in_a_root_config_is_respected_and_our_config_is_removed(
    repo: Path, home: Path, project: Path
) -> None:
    _add_fast_agent(repo)
    _init(repo, home, project, "--opencode-models", f"{OPENCODE_FLAG},fast=openai/mini")
    assert (project / OPENCODE_CONFIG).is_file()
    write(
        project / "opencode.jsonc",
        '// mine\n{\n  "agents": {"explore": {"model": "user/model"}}\n}\n',
    )

    code, log = _init(repo, home, project)

    assert code == 0
    assert not (project / OPENCODE_CONFIG).exists()
    assert "agents.explore.model" in log and "opencode.jsonc" in log


@pytest.mark.parametrize(
    "config",
    [
        '{\n  // "agents": {"explore": {"model": "user/model"}}\n  "agents": {"explore": {"description": "search"}}\n}',
        '{"note": "\\"agents\\": {\\"explore\\": {\\"model\\": \\"user/model\\"}}"}',
        '{"agents": [{"explore": {"model": "user/model"}}]}',
    ],
)
def test_non_explore_model_settings_do_not_hold_our_config_back(
    repo: Path, home: Path, project: Path, config: str
) -> None:
    _add_fast_agent(repo)
    write(project / "opencode.json", config)

    code, _ = _init(repo, home, project, "--opencode-models", f"{OPENCODE_FLAG},fast=openai/mini")

    assert code == 0
    assert _opencode_config(project)["agents"]["explore"]["model"] == "openai/mini"
