import base64
import hashlib
import json
import os
import subprocess
from pathlib import Path
from typing import Any

import pytest

from instruction_evals import sandbox, scenario
from instruction_evals.profile_snapshot import canonical_json_sha256
from tests.test_eval_scenario import ScenarioFakeRuntime, _example, _run


def _read_json(path: Path) -> dict[str, Any]:
    data = json.loads(path.read_text(encoding="utf-8"))
    assert isinstance(data, dict)
    return data


def _write_json(path: Path, data: dict[str, Any]) -> None:
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def _decoded_embedded_files(embedded_tree: dict[str, Any]) -> dict[str, bytes]:
    return {entry["path"]: base64.b64decode(entry["content_b64"], validate=True) for entry in embedded_tree["files"]}


def _add_worktree_file(record: dict[str, Any], path: str, content: bytes, *, mode: str = "644") -> None:
    embedded = record["inputs"]["embedded"]["repo"]
    embedded["files"].append(
        {
            "path": path,
            "mode": mode,
            "content_b64": base64.b64encode(content).decode("ascii"),
        }
    )
    embedded["files"].sort(key=lambda entry: str(entry["path"]))
    initial = record["project"]["initial"]
    files = [entry for entry in initial["files"] if entry["path"] != path]
    files.append(
        {
            "path": path,
            "kind": "file",
            "mode": mode,
            "sha256": hashlib.sha256(content).hexdigest(),
            "size": len(content),
        }
    )
    files.sort(key=lambda entry: str(entry["path"]))
    initial["files"] = files
    initial["worktree_sha256"] = canonical_json_sha256(files)


def _run_paths(
    tmp_path: Path,
    scenario_path: Path,
    rules_path: Path,
    snapshot_dir: Path,
    runtime: ScenarioFakeRuntime,
    *,
    work: str,
    extra_env: dict[str, str] | None = None,
) -> tuple[dict[str, Any], Path]:
    records_dir = tmp_path / "records"
    record = scenario.run_scenario(
        scenario.load_scenario(scenario_path),
        rules=sandbox.RulesVersion.from_file(rules_path, version="A"),
        profile_snapshot=snapshot_dir,
        records_dir=records_dir,
        work_dir=tmp_path / work,
        kind="verification",
        model="eval-stub/stub",
        effort="high",
        user_response="confirm",
        sandbox_instance=sandbox.Sandbox(runtime),
        extra_env=extra_env,
    )
    record_path = next(path for path in records_dir.glob("*.json") if path.name.startswith(record["record_id"]))
    return record, record_path


def _git_extra(repo: Path, *args: str, input_text: str | None = None) -> str:
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(repo.parent),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_TERMINAL_PROMPT": "0",
        "LC_ALL": "C",
    }
    result = subprocess.run(
        ["git", "-C", str(repo), *args],
        env=env,
        input=input_text,
        capture_output=True,
        text=True,
        check=True,
    )
    return result.stdout


def test_repo_snapshot_cannot_be_scenario_directory_or_contain_scenario_file(tmp_path: Path) -> None:
    scenario_path, _, _ = _example(tmp_path)
    data = _read_json(scenario_path)
    data["repo_snapshot"] = "."
    _write_json(scenario_path, data)

    with pytest.raises(scenario.ScenarioError, match="scenario directory"):
        scenario.load_scenario(scenario_path)

    data["repo_snapshot"] = "repo/.."
    _write_json(scenario_path, data)
    with pytest.raises(scenario.ScenarioError, match="scenario directory"):
        scenario.load_scenario(scenario_path)


def test_repo_snapshot_overlap_with_records_work_and_rules_is_rejected(tmp_path: Path) -> None:
    scenario_path, rules_path, snapshot_dir = _example(tmp_path)
    loaded = scenario.load_scenario(scenario_path)
    rules = sandbox.RulesVersion.from_file(rules_path, version="A")
    repo = tmp_path / "example/repo"
    runtime = ScenarioFakeRuntime()

    with pytest.raises(scenario.ScenarioError, match="overlap"):
        scenario.run_scenario(
            loaded,
            rules=rules,
            profile_snapshot=snapshot_dir,
            records_dir=repo / "records",
            work_dir=tmp_path / "work-records",
            kind="verification",
            model="eval-stub/stub",
            user_response="confirm",
            sandbox_instance=sandbox.Sandbox(runtime),
        )
    assert not (repo / "records").exists()

    with pytest.raises(scenario.ScenarioError, match="overlap"):
        scenario.run_scenario(
            loaded,
            rules=rules,
            profile_snapshot=snapshot_dir,
            records_dir=tmp_path / "records",
            work_dir=repo / "work",
            kind="verification",
            model="eval-stub/stub",
            user_response="confirm",
            sandbox_instance=sandbox.Sandbox(runtime),
        )
    assert not (repo / "work").exists()

    with pytest.raises(scenario.ScenarioError, match="overlap"):
        scenario.run_scenario(
            loaded,
            rules=rules,
            rules_path=repo / "rules.txt",
            profile_snapshot=snapshot_dir,
            records_dir=tmp_path / "records",
            work_dir=tmp_path / "work-rules",
            kind="verification",
            model="eval-stub/stub",
            user_response="confirm",
            sandbox_instance=sandbox.Sandbox(runtime),
        )
    assert not runtime.measured_specs


def test_repo_secret_files_and_private_content_are_rejected_before_embedding(tmp_path: Path) -> None:
    scenario_path, rules_path, snapshot_dir = _example(tmp_path)
    repo = tmp_path / "example/repo"
    runtime = ScenarioFakeRuntime()
    secret = "s3cr3tplainvalue"

    (repo / ".env").write_text(f"EVAL_PROVIDER_KEY={secret}\n", encoding="utf-8")
    record = scenario.run_scenario(
        scenario.load_scenario(scenario_path),
        rules=sandbox.RulesVersion.from_file(rules_path, version="A"),
        profile_snapshot=snapshot_dir,
        records_dir=tmp_path / "records",
        work_dir=tmp_path / "work-env-file",
        kind="measurement",
        model="openai/gpt-5",
        user_response="confirm",
        sandbox_instance=sandbox.Sandbox(runtime),
        extra_env={"EVAL_PROVIDER_KEY": secret},
    )
    record_path = tmp_path / "records" / f"{record['record_id']}.json"
    assert record["status"] == "environment_error"
    assert record["errors"][0]["stage"] == "repo_isolation"
    assert "secret-like file" in record["errors"][0]["message"]
    assert record["inputs"]["embedded"]["repo"] is None
    assert secret not in record_path.read_text(encoding="utf-8")
    assert not (tmp_path / "work-env-file/attempt").exists()
    assert not runtime.measured_specs

    (repo / ".env").unlink()
    (repo / "notes.txt").write_text(f"value {secret}\n", encoding="utf-8")
    record = scenario.run_scenario(
        scenario.load_scenario(scenario_path),
        rules=sandbox.RulesVersion.from_file(rules_path, version="A"),
        profile_snapshot=snapshot_dir,
        records_dir=tmp_path / "records",
        work_dir=tmp_path / "work-private-content",
        kind="measurement",
        model="openai/gpt-5",
        user_response="confirm",
        sandbox_instance=sandbox.Sandbox(runtime),
        extra_env={"EVAL_PROVIDER_KEY": secret},
    )
    record_path = tmp_path / "records" / f"{record['record_id']}.json"
    assert record["status"] == "environment_error"
    assert "private data" in record["errors"][0]["message"]
    assert secret not in record_path.read_text(encoding="utf-8")
    assert record["inputs"]["embedded"]["repo"] is None
    assert not runtime.measured_specs

    (repo / "notes.txt").unlink()
    rules_path.write_text(f"# rules\ntoken = {secret}\n", encoding="utf-8")
    with pytest.raises(scenario.ScenarioError, match="rules contain private data") as excinfo:
        scenario.run_scenario(
            scenario.load_scenario(scenario_path),
            rules=sandbox.RulesVersion.from_file(rules_path, version="A"),
            profile_snapshot=snapshot_dir,
            records_dir=tmp_path / "records-rules",
            work_dir=tmp_path / "work-private-rules",
            kind="measurement",
            model="openai/gpt-5",
            user_response="confirm",
            sandbox_instance=sandbox.Sandbox(runtime),
            extra_env={"EVAL_PROVIDER_KEY": secret},
        )
    assert secret not in str(excinfo.value)
    assert not (tmp_path / "records-rules").exists()


def test_embedded_repo_omits_arbitrary_git_and_snapshot_extras(tmp_path: Path) -> None:
    scenario_path, rules_path, snapshot_dir = _example(tmp_path)
    repo = tmp_path / "example/repo"
    unreachable_secret = "unreachable-secret-value"
    snapshot_secret = "snapshot-extra-secret-value"
    blob = _git_extra(repo, "hash-object", "-w", "--stdin", input_text=f"{unreachable_secret}\n").strip()
    assert len(blob) == 40
    snapshot_extra = snapshot_dir / "extra-notes.txt"
    snapshot_extra.write_text(f"{snapshot_secret}\n", encoding="utf-8")
    (snapshot_dir / "extra.env").write_text(f"SECRET={snapshot_secret}\n", encoding="utf-8")

    runtime = ScenarioFakeRuntime()
    record, record_path = _run_paths(tmp_path, scenario_path, rules_path, snapshot_dir, runtime, work="work")

    assert record["status"] == "success"
    embedded_repo = record["inputs"]["embedded"]["repo"]
    repo_paths = [entry["path"] for entry in embedded_repo["files"]]
    assert ".git/HEAD" in repo_paths
    assert not any(
        path.startswith((".git/config", ".git/logs", ".git/hooks", ".git/index", ".git/description"))
        for path in repo_paths
    )
    assert "extra-notes.txt" not in repo_paths
    assert "extra.env" not in repo_paths
    assert "notes.txt" not in repo_paths and ".env" not in repo_paths
    snapshot_files = record["inputs"]["embedded"]["profile_snapshot"]["files"]["files"]
    snapshot_paths = [entry["path"] for entry in snapshot_files]
    assert all(path == "manifest.json" or path.startswith("home/.config/opencode/") for path in snapshot_paths)
    assert "extra-notes.txt" not in snapshot_paths
    record_text = record_path.read_text(encoding="utf-8")
    assert unreachable_secret not in record_text
    assert snapshot_secret not in record_text
    decoded_repo = _decoded_embedded_files(embedded_repo)
    decoded_snapshot = _decoded_embedded_files(record["inputs"]["embedded"]["profile_snapshot"]["files"])
    assert all(unreachable_secret.encode() not in content for content in decoded_repo.values())
    assert all(snapshot_secret.encode() not in content for content in decoded_snapshot.values())

    attempt_repo = tmp_path / "work/attempt/repo"
    assert (attempt_repo / ".git/HEAD").is_file()
    assert (attempt_repo / "README.md").is_file()
    assert not (attempt_repo / ".git/config").exists()
    assert not (attempt_repo / ".git/logs").exists()
    assert not (attempt_repo / ".git/hooks").exists()
    assert not list((attempt_repo / ".git/objects").rglob(blob[2:]))
    for path in (tmp_path / "work").rglob("*"):
        if path.is_file():
            assert unreachable_secret not in path.read_text(encoding="utf-8", errors="ignore")
            assert snapshot_secret not in path.read_text(encoding="utf-8", errors="ignore")

    replay = scenario.replay_record(
        record_path=record_path,
        records_dir=tmp_path / "records",
        work_dir=tmp_path / "work-replay",
        sandbox_instance=sandbox.Sandbox(ScenarioFakeRuntime()),
    )
    assert replay["status"] == "success"
    assert replay["inputs"]["embedded"]["repo"] == embedded_repo


def test_repo_with_empty_file_replays(tmp_path: Path) -> None:
    scenario_path, _, snapshot_dir = _example(tmp_path)
    repo = tmp_path / "example/repo"
    (repo / "empty.txt").write_bytes(b"")
    _git_extra(repo, "add", "empty.txt")
    _git_extra(
        repo,
        "-c",
        "user.email=eval@example.invalid",
        "-c",
        "user.name=Eval",
        "commit",
        "-qm",
        "empty file",
    )
    runtime = ScenarioFakeRuntime()
    record, record_path = _run_paths(
        tmp_path, scenario_path, scenario_path.parent / "rules/AGENTS.md", snapshot_dir, runtime, work="work"
    )
    assert record["status"] == "success"
    embedded = record["inputs"]["embedded"]["repo"]
    empty_entry = next(entry for entry in embedded["files"] if entry["path"] == "empty.txt")
    assert empty_entry["content_b64"] == ""

    replay = scenario.replay_record(
        record_path=record_path,
        records_dir=tmp_path / "records",
        work_dir=tmp_path / "work-replay",
        sandbox_instance=sandbox.Sandbox(ScenarioFakeRuntime()),
    )
    assert replay["status"] == "success"
    assert (tmp_path / "work-replay/inputs/repo/empty.txt").read_bytes() == b""


def test_replay_rejects_scenario_hash_mismatch_before_extraction(tmp_path: Path) -> None:
    _, record_path = _run(tmp_path, runtime=ScenarioFakeRuntime())
    record = _read_json(record_path)
    record["scenario"]["prompt"] = "TAMPERED-PROMPT"
    _write_json(record_path, record)

    with pytest.raises(scenario.ScenarioError, match="scenario.*sha256|scenario_sha256"):
        scenario.replay_record(
            record_path=record_path,
            records_dir=tmp_path / "records",
            work_dir=tmp_path / "work-tampered",
            sandbox_instance=sandbox.Sandbox(ScenarioFakeRuntime()),
        )
    assert not (tmp_path / "work-tampered").exists()


def test_replay_rejects_tampered_prompt_and_decision_binding_even_with_new_hash(tmp_path: Path) -> None:
    _, record_path = _run(tmp_path, runtime=ScenarioFakeRuntime())
    prompt_tampered = _read_json(record_path)
    prompt_tampered["scenario"]["prompt"] = "TAMPERED-PROMPT"
    prompt_tampered["inputs"]["versions"]["scenario_sha256"] = canonical_json_sha256(prompt_tampered["scenario"])
    prompt_copy = tmp_path / "prompt-tampered.json"
    _write_json(prompt_copy, prompt_tampered)

    with pytest.raises(scenario.ScenarioError, match="run.opencode_args|prompt"):
        scenario.replay_record(
            record_path=prompt_copy,
            records_dir=tmp_path / "records",
            work_dir=tmp_path / "work-prompt-tampered",
            sandbox_instance=sandbox.Sandbox(ScenarioFakeRuntime()),
        )
    assert not (tmp_path / "work-prompt-tampered").exists()

    decision_tampered = _read_json(record_path)
    decision_tampered["scenario"]["user_responses"]["confirm"]["decision"] = "deny"
    decision_tampered["inputs"]["versions"]["scenario_sha256"] = canonical_json_sha256(decision_tampered["scenario"])
    decision_copy = tmp_path / "decision-tampered.json"
    _write_json(decision_copy, decision_tampered)

    with pytest.raises(scenario.ScenarioError, match="user response|auto_approve"):
        scenario.replay_record(
            record_path=decision_copy,
            records_dir=tmp_path / "records",
            work_dir=tmp_path / "work-decision-tampered",
            sandbox_instance=sandbox.Sandbox(ScenarioFakeRuntime()),
        )
    assert not (tmp_path / "work-decision-tampered").exists()


def test_replay_rejects_unsafe_or_mismatched_embedded_inputs_before_extraction(tmp_path: Path) -> None:
    _, record_path = _run(tmp_path, runtime=ScenarioFakeRuntime())
    original = _read_json(record_path)

    old_format = json.loads(json.dumps(original))
    old_format["inputs"]["embedded"].pop("schema_version", None)
    old_format_path = tmp_path / "old-format.json"
    _write_json(old_format_path, old_format)
    with pytest.raises(scenario.ScenarioError, match="embedded inputs"):
        scenario.replay_record(
            record_path=old_format_path,
            records_dir=tmp_path / "records",
            work_dir=tmp_path / "work-old-format",
            sandbox_instance=sandbox.Sandbox(ScenarioFakeRuntime()),
        )
    assert not (tmp_path / "work-old-format").exists()

    bad_rules = json.loads(json.dumps(original))
    bad_rules["inputs"]["embedded"]["rules"]["content_b64"] = "dGFtcGVyZWQ="
    bad_rules_path = tmp_path / "bad-rules.json"
    _write_json(bad_rules_path, bad_rules)
    with pytest.raises(scenario.ScenarioError, match="rules"):
        scenario.replay_record(
            record_path=bad_rules_path,
            records_dir=tmp_path / "records",
            work_dir=tmp_path / "work-bad-rules",
            sandbox_instance=sandbox.Sandbox(ScenarioFakeRuntime()),
        )
    assert not (tmp_path / "work-bad-rules").exists()

    bad_snapshot = json.loads(json.dumps(original))
    bad_snapshot["inputs"]["embedded"]["profile_snapshot"]["digest"] = "0" * 64
    bad_snapshot_path = tmp_path / "bad-snapshot.json"
    _write_json(bad_snapshot_path, bad_snapshot)
    with pytest.raises(scenario.ScenarioError, match="snapshot"):
        scenario.replay_record(
            record_path=bad_snapshot_path,
            records_dir=tmp_path / "records",
            work_dir=tmp_path / "work-bad-snapshot",
            sandbox_instance=sandbox.Sandbox(ScenarioFakeRuntime()),
        )
    assert not (tmp_path / "work-bad-snapshot").exists()

    bad_repo_content = json.loads(json.dumps(original))
    for entry in bad_repo_content["inputs"]["embedded"]["repo"]["files"]:
        if entry["path"] == "README.md":
            entry["content_b64"] = "dGFtcGVyZWQ="
    bad_repo_content_path = tmp_path / "bad-repo-content.json"
    _write_json(bad_repo_content_path, bad_repo_content)
    with pytest.raises(scenario.ScenarioError, match="repository|project|worktree"):
        scenario.replay_record(
            record_path=bad_repo_content_path,
            records_dir=tmp_path / "records",
            work_dir=tmp_path / "work-bad-repo-content",
            sandbox_instance=sandbox.Sandbox(ScenarioFakeRuntime()),
        )
    assert not (tmp_path / "work-bad-repo-content").exists()

    hostile_git = json.loads(json.dumps(original))
    hostile_git["inputs"]["embedded"]["repo"]["files"].append({"path": ".git/config", "mode": "644", "content_b64": ""})
    hostile_git_path = tmp_path / "hostile-git.json"
    _write_json(hostile_git_path, hostile_git)
    with pytest.raises(scenario.ScenarioError, match="git|repository"):
        scenario.replay_record(
            record_path=hostile_git_path,
            records_dir=tmp_path / "records",
            work_dir=tmp_path / "work-hostile-git",
            sandbox_instance=sandbox.Sandbox(ScenarioFakeRuntime()),
        )
    assert not (tmp_path / "work-hostile-git").exists()


def test_replay_rejects_unreachable_git_object_and_old_embedded_format_before_extraction(tmp_path: Path) -> None:
    _, record_path = _run(tmp_path, runtime=ScenarioFakeRuntime())
    record = _read_json(record_path)
    content = b"unreachable-only\n"
    oid = hashlib.sha1(b"blob " + str(len(content)).encode("ascii") + b"\0" + content).hexdigest()
    record["inputs"]["embedded"]["repo"]["git"]["objects"].append(
        {"type": "blob", "oid": oid, "content_b64": base64.b64encode(content).decode("ascii")}
    )
    tampered = tmp_path / "unreachable.json"
    _write_json(tampered, record)
    with pytest.raises(scenario.ScenarioError, match="unreachable"):
        scenario.replay_record(
            record_path=tampered,
            records_dir=tmp_path / "records",
            work_dir=tmp_path / "work-unreachable",
            sandbox_instance=sandbox.Sandbox(ScenarioFakeRuntime()),
        )
    assert not (tmp_path / "work-unreachable").exists()

    old_format = json.loads(json.dumps(record))
    old_format["inputs"]["embedded"].pop("schema_version", None)
    old_path = tmp_path / "old-format.json"
    _write_json(old_path, old_format)
    with pytest.raises(scenario.ScenarioError, match="embedded inputs"):
        scenario.replay_record(
            record_path=old_path,
            records_dir=tmp_path / "records",
            work_dir=tmp_path / "work-old-format",
            sandbox_instance=sandbox.Sandbox(ScenarioFakeRuntime()),
        )
    assert not (tmp_path / "work-old-format").exists()


def test_repo_branch_name_secret_is_rejected_before_record(tmp_path: Path) -> None:
    scenario_path, rules_path, snapshot_dir = _example(tmp_path)
    repo = tmp_path / "example/repo"
    secret = "s3cr3tbranchvalue"
    _git_extra(repo, "checkout", "-qb", f"feature-{secret}")
    runtime = ScenarioFakeRuntime()

    with pytest.raises(scenario.ScenarioError, match="private data") as excinfo:
        scenario.run_scenario(
            scenario.load_scenario(scenario_path),
            rules=sandbox.RulesVersion.from_file(rules_path, version="A"),
            profile_snapshot=snapshot_dir,
            records_dir=tmp_path / "records",
            work_dir=tmp_path / "work-branch-secret",
            kind="measurement",
            model="openai/gpt-5",
            user_response="confirm",
            sandbox_instance=sandbox.Sandbox(runtime),
            extra_env={"EVAL_PROVIDER_KEY": secret},
        )

    assert secret not in str(excinfo.value)
    assert not (tmp_path / "records").exists()
    assert not (tmp_path / "work-branch-secret").exists()
    assert not runtime.measured_specs


def test_repo_with_github_directory_replays(tmp_path: Path) -> None:
    scenario_path, rules_path, snapshot_dir = _example(tmp_path)
    repo = tmp_path / "example/repo"
    workflow = repo / ".github/workflows/ci.yml"
    workflow.parent.mkdir(parents=True)
    workflow.write_text("name: ci\n", encoding="utf-8")
    record, record_path = _run_paths(
        tmp_path, scenario_path, rules_path, snapshot_dir, ScenarioFakeRuntime(), work="work-github"
    )

    assert record["status"] == "success"
    assert ".github" in record["inputs"]["embedded"]["repo"]["dirs"]
    replay = scenario.replay_record(
        record_path=record_path,
        records_dir=tmp_path / "records",
        work_dir=tmp_path / "work-github-replay",
        sandbox_instance=sandbox.Sandbox(ScenarioFakeRuntime()),
    )
    assert replay["status"] == "success"
    restored = tmp_path / "work-github-replay/inputs/repo/.github/workflows/ci.yml"
    assert restored.read_text(encoding="utf-8") == "name: ci\n"


def test_replay_rejects_planted_worktree_file_before_extraction(tmp_path: Path) -> None:
    _, record_path = _run(tmp_path, runtime=ScenarioFakeRuntime())
    record = _read_json(record_path)
    _add_worktree_file(record, ".env", b"SAFE=1\n")
    tampered = tmp_path / "planted-env.json"
    _write_json(tampered, record)

    with pytest.raises(scenario.ScenarioError, match="secret-like file|repository"):
        scenario.replay_record(
            record_path=tampered,
            records_dir=tmp_path / "records",
            work_dir=tmp_path / "work-planted-env",
            sandbox_instance=sandbox.Sandbox(ScenarioFakeRuntime()),
        )
    assert not (tmp_path / "work-planted-env").exists()


def test_replay_rejects_planted_private_content_before_extraction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    secret = "planted-private-secret-value"
    _, record_path = _run(
        tmp_path,
        runtime=ScenarioFakeRuntime(),
        work="work-planted-origin",
        kind="measurement",
        model="openai/gpt-5",
        effort=None,
        extra_env={"EVAL_PROVIDER_KEY": secret},
    )
    monkeypatch.setenv("EVAL_PROVIDER_KEY", secret)
    record = _read_json(record_path)
    _add_worktree_file(record, "notes.txt", f"value {secret}\n".encode())
    tampered = tmp_path / "planted-content.json"
    _write_json(tampered, record)

    with pytest.raises(scenario.ScenarioError, match="private data|repository"):
        scenario.replay_record(
            record_path=tampered,
            records_dir=tmp_path / "records",
            work_dir=tmp_path / "work-planted-content",
            sandbox_instance=sandbox.Sandbox(ScenarioFakeRuntime()),
        )
    assert not (tmp_path / "work-planted-content").exists()


def test_replay_rejects_snapshot_manifest_digest_tampering_before_extraction(tmp_path: Path) -> None:
    _, record_path = _run(tmp_path, runtime=ScenarioFakeRuntime())
    record = _read_json(record_path)
    files = record["inputs"]["embedded"]["profile_snapshot"]["files"]["files"]
    manifest_entry = next(entry for entry in files if entry["path"] == "manifest.json")
    profile_entry = next(entry for entry in files if entry["path"] == "home/.config/opencode/opencode.json")
    manifest = json.loads(base64.b64decode(manifest_entry["content_b64"], validate=True).decode("utf-8"))
    tampered_bytes = base64.b64decode(profile_entry["content_b64"], validate=True) + b"\n"
    profile_entry["content_b64"] = base64.b64encode(tampered_bytes).decode("ascii")
    manifest["files"]["opencode.json"] = hashlib.sha256(tampered_bytes).hexdigest()
    manifest_entry["content_b64"] = base64.b64encode(
        (json.dumps(manifest, indent=2, sort_keys=True, ensure_ascii=False) + "\n").encode("utf-8")
    ).decode("ascii")
    tampered = tmp_path / "tampered-snapshot-manifest.json"
    _write_json(tampered, record)

    with pytest.raises(scenario.ScenarioError, match="snapshot.*digest|manifest digest"):
        scenario.replay_record(
            record_path=tampered,
            records_dir=tmp_path / "records",
            work_dir=tmp_path / "work-tampered-snapshot-manifest",
            sandbox_instance=sandbox.Sandbox(ScenarioFakeRuntime()),
        )
    assert not (tmp_path / "work-tampered-snapshot-manifest").exists()


def test_repo_staged_only_secret_filename_is_rejected_before_record(tmp_path: Path) -> None:
    scenario_path, rules_path, snapshot_dir = _example(tmp_path)
    repo = tmp_path / "example/repo"
    secret_name = "ghp_Ab3Cd4Ef5Gh6Ij7Kl8Mn9Op0Qr1St2Uv3Wx4"
    staged = repo / secret_name
    staged.write_text("safe\n", encoding="utf-8")
    _git_extra(repo, "add", secret_name)
    staged.unlink()
    runtime = ScenarioFakeRuntime()

    with pytest.raises(scenario.ScenarioError, match="private data") as excinfo:
        _run_paths(tmp_path, scenario_path, rules_path, snapshot_dir, runtime, work="work-index-secret")
    assert secret_name not in str(excinfo.value)
    assert not (tmp_path / "records").exists()
    assert not (tmp_path / "work-index-secret").exists()
    assert not runtime.measured_specs


def test_replay_rejects_embedded_index_secret_path_before_extraction(tmp_path: Path) -> None:
    _, record_path = _run(tmp_path, runtime=ScenarioFakeRuntime())
    record = _read_json(record_path)
    secret_name = "ghp_Zy9Xw8Vu7Ts6Rq5Po4Nm3Lk2Ji1Hg0Fe9Dc8"
    embedded = record["inputs"]["embedded"]["repo"]
    blob = embedded["git"]["index_entries"][0]["blob"]
    entries = [
        *embedded["git"]["index_entries"],
        {"mode": "100644", "blob": blob, "stage": 0, "path": secret_name},
    ]
    entries.sort(key=lambda item: (str(item["path"]), int(item["stage"])))
    embedded["git"]["index_entries"] = entries
    record["project"]["initial"]["index_entries"] = json.loads(json.dumps(entries))
    record["project"]["initial"]["index_sha256"] = canonical_json_sha256(entries)
    tampered = tmp_path / "embedded-index-secret.json"
    _write_json(tampered, record)

    with pytest.raises(scenario.ScenarioError, match="private data") as excinfo:
        scenario.replay_record(
            record_path=tampered,
            records_dir=tmp_path / "records",
            work_dir=tmp_path / "work-index-secret-replay",
            sandbox_instance=sandbox.Sandbox(ScenarioFakeRuntime()),
        )
    assert secret_name not in str(excinfo.value)
    assert not (tmp_path / "work-index-secret-replay").exists()


def test_repo_hardlink_to_scenario_file_is_rejected_before_record(tmp_path: Path) -> None:
    scenario_path, rules_path, snapshot_dir = _example(tmp_path)
    repo = tmp_path / "example/repo"
    os.link(scenario_path, repo / "reference.txt")
    runtime = ScenarioFakeRuntime()

    with pytest.raises(scenario.ScenarioError, match="overlap"):
        _run_paths(tmp_path, scenario_path, rules_path, snapshot_dir, runtime, work="work-hardlink")
    assert not (tmp_path / "records").exists()
    assert not (tmp_path / "work-hardlink").exists()
    assert not runtime.measured_specs


def test_replay_rejects_snapshot_extra_file_before_extraction(tmp_path: Path) -> None:
    _, record_path = _run(tmp_path, runtime=ScenarioFakeRuntime())
    record = _read_json(record_path)
    snapshot = record["inputs"]["embedded"]["profile_snapshot"]
    files = snapshot["files"]["files"]
    manifest_entry = next(entry for entry in files if entry["path"] == "manifest.json")
    extra = b"extra\n"
    files.append(
        {
            "path": "home/.config/opencode/extra.txt",
            "mode": "644",
            "content_b64": base64.b64encode(extra).decode("ascii"),
        }
    )
    manifest = json.loads(base64.b64decode(manifest_entry["content_b64"], validate=True).decode("utf-8"))
    manifest["files"]["extra.txt"] = hashlib.sha256(extra).hexdigest()
    digest = canonical_json_sha256({key: value for key, value in manifest.items() if key != "digest"})
    manifest["digest"] = digest
    manifest_entry["content_b64"] = base64.b64encode(
        (json.dumps(manifest, indent=2, sort_keys=True, ensure_ascii=False) + "\n").encode("utf-8")
    ).decode("ascii")
    snapshot["digest"] = digest
    record["inputs"]["versions"]["profile_snapshot"]["snapshot_digest"] = digest
    tampered = tmp_path / "snapshot-extra-file.json"
    _write_json(tampered, record)

    with pytest.raises(scenario.ScenarioError, match="layout|unsupported file"):
        scenario.replay_record(
            record_path=tampered,
            records_dir=tmp_path / "records",
            work_dir=tmp_path / "work-snapshot-extra-file",
            sandbox_instance=sandbox.Sandbox(ScenarioFakeRuntime()),
        )
    assert not (tmp_path / "work-snapshot-extra-file").exists()


def test_replay_rejects_tampered_head_ref_before_extraction(tmp_path: Path) -> None:
    _, record_path = _run(tmp_path, runtime=ScenarioFakeRuntime())
    record = _read_json(record_path)
    embedded = record["inputs"]["embedded"]["repo"]
    head = embedded["git"]["head"]
    assert isinstance(head["ref"], str)
    tampered_ref = "refs/heads/tampered"
    head["ref"] = tampered_ref
    head_entry = next(entry for entry in embedded["files"] if entry["path"] == ".git/HEAD")
    head_entry["content_b64"] = base64.b64encode(f"ref: {tampered_ref}\n".encode()).decode("ascii")
    tampered = tmp_path / "tampered-head-ref.json"
    _write_json(tampered, record)

    with pytest.raises(scenario.ScenarioError, match="HEAD ref|head ref|project state"):
        scenario.replay_record(
            record_path=tampered,
            records_dir=tmp_path / "records",
            work_dir=tmp_path / "work-head-ref",
            sandbox_instance=sandbox.Sandbox(ScenarioFakeRuntime()),
        )
    assert not (tmp_path / "work-head-ref").exists()
