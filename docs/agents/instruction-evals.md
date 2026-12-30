# Local instruction checks

Use only in ai-settings. Applies when a change touches global instructions
(`AGENTS.md`, `CLAUDE.md`, `GEMINI.md`, `docs/ai/**`), a skill
(`skills/<name>/**`), or an agent template (`agents/<name>/**`). This file is
loaded from `.opencode/opencode.jsonc`; `scripts/install.sh` does not install
it and other projects do not load it.

## Required local check

Right after the edit, before any heavy check, run
`python3 scripts/instruction_evals/affected.py --base <base-ref>` as a
standalone command from the repository root (`HEAD` when only the current
uncommitted edit is checked); no command chains, `pwd`, `echo` or redirects.
A refusal for another command does not prove the selector is unavailable; do
not bypass a direct prohibition, and if this check itself is blocked, record
that explicitly and stop before merge.

Run the full reproducible recipe for instruction, skill and agent changes in
[`scripts/instruction_evals/REPORT.md`](../../scripts/instruction_evals/REPORT.md)
(section «Локальная проверка изменений трёх типов»). It builds safe snapshots A
and B in temporary HOME directories without installing to the host, uses the
local stub only, and never needs the real host profile, secrets or paid model
calls. The mandatory conditions are:

- Select affected scenarios from the repository root with
  `python3 scripts/instruction_evals/affected.py --base <base-ref>`.
  Exit code 1 (`"ok": false`) means coverage is missing: add the scenario or
  target to `scripts/instruction_evals/data/scenarios/`, run
  `PYTHONPATH=scripts .venv/bin/python -m instruction_evals.dataset validate`,
  and rerun. Never skip a change because coverage is absent, and materialize
  only the selected scenarios. Bind an existing scenario only when it actually
  checks the changed behavior; otherwise extend its expectations or add a
  scenario.
- Use the real `opencode --version` through `check-pin` and `snapshot` as the
  recipe does; a version mismatch or missing CLI stops the check. Do not pass
  a stub or fake binary in its place.
- Build A from `git archive <base-ref>` and B from tracked working-tree
  changes only; untracked files never enter snapshots. Compare on identical
  inputs: same scenarios, model/effort, kind and repeats 3-5.
- `kind: "verification"` on `eval-stub/stub` checks loading and plumbing only.
  A stub run, skipped attempt or failed attempt is not a measurement. Real
  measurement runs (`kind: "measurement"`) need a selected model, saved
  blind-review results (`scripts/instruction_evals/BLIND.md`) and an explicit
  user-approved budget; secrets are the `secret_env` list in the batch config
  (for example `["OPENCODE_PROVIDER_KEY"]`; `--secret-env` is a flag of
  `scenario`, not `batch`). Without approved budget or existing saved
  measurements, do not start paid runs: stop before merge and report the
  missing budget/measurements.
- Build the comparison report with `--changed-target` (`rules`,
  `skill:<name>` or `agent:<name>`; repeatable) and `--blind` for every saved
  blind review, plus `--outcomes` for changed rules. `verdict` must be
  `no_regression`: `incomplete`, `incomparable` or `regression` stops the
  merge until the cause is fixed and the check rerun. Do not replace failed
  attempts with successful repeats.

## Isolated session without Docker socket

With no Docker socket, an external executor declared in the private
`.scratch/instruction-evals/runner-ready.json` (`base`, `model`,
`approved_budget_usd`, `repeats`; no keys) can run the comparison. After the
standalone check and uncovered fix above, request it from the repository root
with `python3 scripts/instruction_evals/affected.py --base HEAD --materialize .scratch/instruction-evals/request`
into an explicit new clean directory. That command materializes the selected
scenarios with their test repositories and `batch-scenarios.json` without
running Docker; it is not a result: report waiting and stop before merge. The
executor runs the REPORT.md recipe on your selection in verified independent
copies and returns the report to this session; then finish the PR with versions,
results and deviations, stopping when evidence is missing. Without a declared
executor the normal path stays unchanged.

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
