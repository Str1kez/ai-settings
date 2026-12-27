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

3. Build safe profile snapshots A (base revision) and B (working tree) in
   temporary HOME directories, without installing to your real HOME, and compare
   them on identical inputs: same scenarios, model/effort, kind, and repeats
   3-5. The snapshot contains the installed global rules, agents and skills, so
   a skill or agent change needs snapshot B built from the changed tree. Build
   both trees, flat rules and snapshots with `sync.py` and
   `sandbox snapshot` as shown in the full reproducible script for instruction,
   skill and agent changes in
   `scripts/instruction_evals/REPORT.md` (section «Локальная проверка изменений
   трёх типов»). Never pass the real host profile or secrets into a scenario.

   Run the A-only batch on snapshot A, then the A+B batch with
   `--baseline-report` and snapshot B; the second run reuses A and runs only B.
   After building `$TMP/snapshot-a`, `$TMP/snapshot-b`, `$TMP/rules_A.md`,
   `$TMP/rules_B.md` and the batch configs (full script in `REPORT.md`) run:

   ```sh
   PYTHONPATH=scripts .venv/bin/python -m instruction_evals.batch run \
     --config "$TMP/batch-a.json" --report-out "$TMP/batch-a-report.json"
   PYTHONPATH=scripts .venv/bin/python -m instruction_evals.batch run \
     --config "$TMP/batch-ab.json" --report-out "$TMP/batch-ab-report.json" \
     --baseline-report "$TMP/batch-a-report.json"
   ```

   `kind: "verification"` runs on the local stub `eval-stub/stub`; it checks
   loading and plumbing only. A stub run, a skipped attempt or a failed attempt
   is not a measurement and never proves the change: gaps stay in the report
   and block a positive verdict. Real measurement runs use
   `kind: "measurement"` with a selected model and saved blind-review results
   (`scripts/instruction_evals/BLIND.md`), and require an explicit user-approved
   budget. In the batch config secrets are the `secret_env` list, for example
   `["OPENCODE_PROVIDER_KEY"]`; `--secret-env` is a flag of `scenario`, not
   `batch`. Without approved budget or existing saved measurements, do not start
   paid runs: stop before merge and report the missing budget/measurements.

4. Build the comparison report from the saved A+B batch report and declare each
   changed snapshot target with the repeatable `--changed-target` option:

   - `rules` — global instructions (`AGENTS.md` in the snapshot);
   - `skill:<name>` — a skill under `skills/<name>/`;
   - `agent:<name>` — an agent template under `agents/<name>/`.

   ```sh
   PYTHONPATH=scripts .venv/bin/python -m instruction_evals.report build \
     --batch-report "$TMP/batch-ab-report.json" \
     --changed-target skill:python-standards \
     --out "$TMP/comparison-report.json"
   ```

   The report accepts different snapshot digests between A and B only when the
   embedded manifests in `inputs.embedded.profile_snapshot` prove that every
   differing file belongs to the declared targets. `opencode.json`, other
   skills and agents, model/effort, permissions, environment metadata, and the
   rules hash for skill or agent targets must stay identical. A declared target
   with no real difference in the snapshots is not accepted (`incomparable`,
   `changed_targets[].allowed: false`). The report lists declared targets and
   proven files in `comparability.changed_targets`. Without `--changed-target`
   the default comparison still requires equal snapshot digests.

   Add `--blind <result.json>` for every saved blind review and
   `--outcomes <outcomes.json>` when changed rules have confirmed outcomes.
   `verdict` must be `no_regression`; `incomplete`, `incomparable` or
   `regression` blocks merge until the cause is fixed and the check rerun. Do
   not replace failed attempts with successful repeats.

## Pull request

Include the rules/scenario versions (hashes), selected scenarios and why they
were selected, allowed changed targets, per-scenario results and deviations,
data gaps and limitations. A skipped or incomplete run, a stub instead of a
measurement, missing budget/measurements or a confirmed unintentional
regression stops the merge and states the reason. Verification on the stub
proves loading and plumbing only; it does not prove that a live model follows
the policy. Profile snapshot comparison covers global rules A/B with
`--changed-target rules`; a skill or agent change needs snapshots A/B built at
the two revisions and the matching `--changed-target`. Without a proven target
the report marks the run `incomparable` and the merge stays stopped.
