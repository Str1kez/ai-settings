# Local instruction checks

Use only in ai-settings. Applies when a change touches global instructions
(`AGENTS.md`, `CLAUDE.md`, `GEMINI.md`, `docs/ai/**`), a skill
(`skills/<name>/**`), or an agent template (`agents/<name>/**`). This file is
loaded from `.opencode/opencode.jsonc`; `scripts/install.sh` does not install
it and other projects do not load it.

## Before merge

1. Select affected scenarios and show gaps from the repository root:

   ```sh
   python3 scripts/instruction_evals/affected.py --base <base-ref>
   ```

   Exit code 1 (`"ok": false`) means coverage is missing. Add a scenario to
   `scripts/instruction_evals/data/scenarios/dataset.json` linked to the
   affected `rule_ids`, or add the skill/agent target to
   `scripts/instruction_evals/data/scenarios/targets.json`, run
   `PYTHONPATH=scripts .venv/bin/python -m instruction_evals.dataset validate`,
   and rerun. Never skip a change because coverage is absent.

2. Materialize only the selected scenarios into a temporary directory:

   ```sh
   TMP=$(mktemp -d)
   python3 scripts/instruction_evals/affected.py --base <base-ref> --materialize "$TMP/scenarios"
   ```

   This writes `$TMP/scenarios/batch-scenarios.json` with exactly the selected
   cases.

3. Build A (base revision) and B (working tree) flat rules and compare them on
   identical inputs: same scenarios, model/effort, profile snapshot, agent and
   repeats 3-5. Set `SNAPSHOT` to a verified sanitized snapshot from
   `scripts/instruction_evals/README.md` (or the saved baseline snapshot); never
   pass the real host profile or secrets into a scenario.

   ```sh
   BASE=<base-ref>
   mkdir -p "$TMP/base"
   git archive "$BASE" | tar -x -C "$TMP/base"
   HOME="$TMP/home-a" python3 "$TMP/base/scripts/sync.py" rules
   HOME="$TMP/home-b" python3 scripts/sync.py rules
   cp "$TMP/home-a/.config/opencode/AGENTS.md" "$TMP/rules_A.md"
   cp "$TMP/home-b/.config/opencode/AGENTS.md" "$TMP/rules_B.md"

   python3 - "$TMP" "$SNAPSHOT" <<'PY'
   import json, pathlib, sys
   tmp = pathlib.Path(sys.argv[1])
   cases = json.loads((tmp / "scenarios/batch-scenarios.json").read_text(encoding="utf-8"))
   config = {
       "schema_version": 1,
       "id": "local-change-check",
       "scenarios": cases,
       "rules": {
           "A": {"path": "rules_A.md", "version": "A"},
           "B": {"path": "rules_B.md", "version": "B"},
       },
       "pilot": [case["case_id"] for case in cases],
       "repeats": 3,
       "profile_snapshot": sys.argv[2],
       "records_dir": "records",
       "work_dir": "work",
       "kind": "verification",
       "model": "eval-stub/stub",
       "effort": "high",
       "timeout": 120,
       "secret_env": [],
   }
   (tmp / "batch.json").write_text(json.dumps(config, indent=2) + "\n", encoding="utf-8")
   PY

   PYTHONPATH=scripts .venv/bin/python -m instruction_evals.batch plan --config "$TMP/batch.json"
   PYTHONPATH=scripts .venv/bin/python -m instruction_evals.batch run \
     --config "$TMP/batch.json" --report-out "$TMP/batch-report.json"
   ```

   The `verification` profile runs on the local stub only. Real model runs use
   `kind: "measurement"` with `--secret-env OPENCODE_PROVIDER_KEY` and saved
   blind-review results (`scripts/instruction_evals/BLIND.md`), and require an
   explicit user-approved budget. Without approved budget or existing saved
   measurements, do not start paid runs: stop before merge and report the
   missing budget/measurements.

4. Build the comparison report from the saved files:

   ```sh
   PYTHONPATH=scripts .venv/bin/python -m instruction_evals.report build \
     --batch-report "$TMP/batch-report.json" --out "$TMP/comparison-report.json"
   ```

   Add `--blind <result.json>` for every saved blind review and
   `--outcomes <outcomes.json>` when changed rules have confirmed outcomes.
   `verdict` must be `no_regression`; `incomplete`, `incomparable` or
   `regression` blocks merge until the cause is fixed and the check rerun. Do
   not replace failed attempts with successful repeats.

## Pull request

Include the rules/scenario versions (hashes), selected scenarios and why they
were selected, per-scenario results and deviations, data gaps and limitations.
A skipped or incomplete run, missing budget/measurements or a confirmed
unintentional regression stops the merge and states the reason. Verification
on the stub proves loading and plumbing only; it does not prove that a live
model follows the policy. Profile snapshot comparison covers global rules A/B;
a change to skill or agent files changes the snapshot digest, so the report
marks it `incomparable` and the merge stays stopped until a comparable check is
added and run.
