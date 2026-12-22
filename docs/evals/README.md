# Evals

The spec, with every source it draws on, is
`docs/superpowers/specs/2026-09-24-eval-framework.md`. This page covers how to use the evals.
Everything runs locally; there is no hosted CI and no hosted eval service.

| Command | Spends | What it does |
|---|---|---|
| `agentflow eval report [--by agent\|install\|model\|type\|repo]` | nothing | A scorecard built from every directive's queue log: how often a run reached Review and was accepted, each with a Wilson 95% interval, plus time taken and failure causes |
| `agentflow eval failures [--cause refused]` | nothing | The failure bank: failed attempts, newest first. Real failures are where new tasks come from |
| `agentflow eval harvest --repo <checkout> --merge <sha>` | nothing (runs tests) | Builds a task from a merged directive and proves it. Its tests must fail before the change and pass after it, 5 runs out of 5 |
| `agentflow eval tasks` | nothing | Lists the tasks in `docs/evals/tasks/` |
| `agentflow eval run --config devin:swe-1.5[:type[:persona]] --task <id> --k 3 --max-credits N` | **credits** | Runs k trials per task, each in a one-commit checkout, and grades them with the hidden check. Type/persona compose exactly as a dispatch's `Agent type`/`Persona` rows do — the eval measures what production runs. Tasks whose contract scores `gap` are skipped with a reason (`--include-contract-gaps` overrides) |
| `agentflow eval harvest --recheck [--fill-contracts]` | nothing | Re-scores every task's contract against its hidden tests and writes the verdict to `task.toml`'s `contract` field. `--fill-contracts` also appends a `## Contract` section to a gap directive |
| `agentflow eval results` | nothing | Per configuration: pass@1 [95% CI], pass@k, pass^k, credits per resolved trial, minutes |
| `agentflow eval gate --baseline A --candidate B` | nothing | Paired regression check. Exits 1 if the pass rate really dropped, or if a task that always passed now fails |
| `agentflow eval sweep --stage A\|B\|C\|D` | **real spend** | Walks the economics matrix one stage at a time (A free, B paid Devin, C Claude, D reviewer suite), resumable via `evals.jsonl`/`sweep_state.json`. **Not a dry run by default** — it launches real trials through `eval run`/`eval run --reviewer-suite`. Pass `--dry-run` to print the plan (configs, projected trials, the `[economics] stage_b_ceiling_usd` ceiling) and launch nothing |

## A task

`docs/evals/tasks/<id>/` holds these files. The fields follow SWE-bench's:

- `task.toml`: repo, `base_commit`, source, language, family, `human_minutes`, suite, `k`,
  `contract` (`pinned` | `gap` | `gap-filled` — whether directive.md specifies the
  interface the hidden tests enforce; `gap` tasks are skipped by `eval run`).
- `directive.md`: exactly what the run is given.
- `check.toml` and `test.patch`: **the hidden grader**. Only the grader sees these files;
  the run never does.
- `reference.patch`: the merged solution, which serves as the oracle.

After harvesting, fill in `family` (for example python-feature, bugfix, docs) and
`human_minutes` by hand. Both are used for clustering and for time horizons.

## How a trial stays honest

- **No access to the answer.** The run gets a checkout fetched `--depth 1`: one commit, no
  history, no remote. It cannot find the merged answer.
- **Outcome-only grading.** Grading resets the test files, applies the hidden tests, and runs
  them. Rewriting the tests during the run gains nothing.
- **Spend limit, paid models only.** A *paid* Devin configuration cannot start without a
  bound: either `--max-credits`, or the eval allowance — `[eval] share` (default `0.10`,
  D1 in the spec) of the `[budget]` Devin daily ceilings (`max_runs_per_day`,
  `max_minutes_per_day`, `max_credits_per_day`). The runner stops starting trials once a
  bound is reached, and each trial's wall clock is capped at the minutes the allowance
  has left. A model the catalog marks free (`swe-2-*`: swe-2-high/medium/max) is exempt
  by definition — its trials never consume the allowance and need no bound, so the
  free lane cannot be double-charged. `share = 1.0` or `share = "none"` lifts the
  eval-specific cap entirely; an absent key behaves as `0.10`, and an unparseable
  value falls back to `0.10` with a doctor warning. **Careful with `1.0`/`"none"`:**
  uncapped evals compete with build directives for the same Devin daily quota — the
  paid lane hit 100% on 2026-10-05.

## Suites

A new task goes into `capability`. Once the production configuration resolves it on every
trial (pass^3 = 1), change `suite` to `regression`. The gate is run against the regression
suite.
