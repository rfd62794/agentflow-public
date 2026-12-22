# RULES.md — shared working rules for every agent

For Claude (laptop and Tower), Devin (interactive and dispatched), and Tobor, working
across Robert's repos. Repo `AGENTS.md` files own repo-specific detail; this file is the
short list that prevents agents from stepping on each other. Read it first.

## Who may do what

| Action | Who |
|---|---|
| Write code, commit, push a branch | any agent |
| Approve a queued directive | Robert; an interactive Claude session may approve `devin` directives |
| Dispatch an approved directive | the queue's dispatcher, on approval |
| Merge to `main`/`master` | Robert; a Claude may merge AgentFlow PRs once the full suite is green, then syncs the mirror copy. Interactive Devin and the delegated overseer merge only via `agentflow merge <repo> <pr> --apply`, deferring on any doubt; a dispatched run never merges. |
| Mark a directive **Done** | Robert; after a verified merge on a non-protected repo it may also be set through `done_if_merged` |
| Touch a repo in `[repos] protected` | nobody — protection is opt-in per install; when configured, hands off |

## Avoiding conflicts

- **Fetch before you judge.** First act in any session: `git fetch`. The directive queue
  reads working-tree files — a stale checkout misreports the whole workspace and has
  already produced a phantom "failed dispatch". Report `main...origin/main` skew before
  trusting what you see.
- **One owner per checkout.** Never `checkout`/`pull`/`switch` a working tree another
  agent is actively using — uncommitted work belongs to its owner. Parallel work happens
  in `git worktree`s, each on its own branch.
- **Worktrees and branches are cheap; use them.** Dispatched work happens on
  `directive/<slug>` in `.worktrees/`. Interactive work gets a named branch. Nobody
  commits straight to `main` except queue bookkeeping and docs.
- **Check `STATUS.md` In flight before starting.** Add a row when you start; remove it
  when you merge. Two agents in the same files without it is how conflicts happen.
- **Untracked files follow the checkout, not the branch.** A file you leave untracked in
  someone's working tree rides along every branch switch and can block a pull. Commit it,
  delete it, or put it in your own worktree.
- **Running processes hold `.venv`.** On Windows, `uv sync`/`uv run` in a checkout whose
  venv has live processes (chat serve, MCP servers) can half-delete it. Check for running
  `python*` from that venv before a resync; restart the owning task afterward.

## Build a tool for every problem (standing rule, Robert 2026-12-13)

Robert: "Anytime a problem is found, a tool should be built." This is a standing rule for every agent.

- **What counts.** A failure, a manual workaround, a repeated lookup, or a check done by hand.
- **When.** On the **first** occurrence, not the second.
- **What gets built.** Something in the AgentFlow harness that detects the problem and, where it can, prevents or fixes it. That can be an `agentflow` command or check, a `doctor` finding, a gate step, or an adapter. If the problem lives in another repo, the tool goes in that repo's own tooling.
- **How it lands.** Through the normal flow: a branch and a PR with tests, or a Draft directive when the tool is bigger than one PR. Name it in the beat report or the PR as "tool for: <problem>".
- **Fix and tool together.** Fix the problem in front of you, and file or build the tool in the same session. A workaround with no tool behind it is unfinished work.
- **Limits.** This rule never lifts a reserved path: dependencies, permission rules, CI, the web UI and protected repos still go to Robert.

## The shared queue

- Directive status lives only in each file's `<!-- queue:start -->` block. Write it
  through the `directive-queue` MCP (`set_directive_status`), never by hand.
- A dispatched run that hits a refused command stops and reports `Blocked` — do not work
  around the allow-list.
- **Directive authors:** the dispatch sandbox's allowlist is narrow (local read/write
  git ops plus `fetch`/`remote`/`rev-list` as of `898a3dc`). If a directive's code must
  run anything beyond that, declare it in a `## Sandbox needs` section: a bullet list
  of rules in `devin_rules.json` vocabulary (`Exec(<prefix>)` or `mcp__<server>__<tool>`).
  At dispatch the queue validates the list — malformed, bare-interpreter/package-manager
  and deny-matching entries refuse the run before launch — merges the rest into that
  run's per-dispatch devin config, and reports them as `sandbox_grants` in the approve
  result so approval is informed. The grant dies with the run; `devin_rules.json`
  itself is never touched by it. Grants are literal command prefixes — `Exec(uv run
  pytest *)` does NOT glob to cover `uv run pytest -q`; the `*` matches nothing.
  Declare the exact commands the run will type (Model_Inventory run 3 died on this,
  2026-09-23). **File deletions are also refused** — a run cannot `git rm` or delete
  files at all (Copier_Golden_Paths run emptied three files' contents because it
  could not remove them, 2026-09-23). If a directive needs deletions, either do them
  host-side after merge, or have the run empty/rename and flag it in its Report.
  **The rejection budget is exactly two strikes per run** (`resume cap reached (2/2)`)
  — a directive whose first commands aren't allowlisted can die before it ever reaches
  the real work, and every death looks the same generic "rejected a tool call...
  non-interactive mode" regardless of which two commands actually triggered it
  (probing refused commands while exploring killed three runs on 2026-09-21; the same
  pattern killed five ExampleMCP `Example_PipelineBuildout` attempts on
  2026-09-22, each dying at a different, unrelated narration point — it's whichever
  action happened to be the *second* rejected one that session, not one specific
  command). `## Sandbox needs` is the fix: declare the run's actual needs up front so
  it never has to probe. Until a directive declares its needs, if it already names the
  one allowlisted command that unblocks everything (e.g. `npm ci` before `npm test` in
  a fresh worktree with no committed `node_modules/`), say "run this exact command
  first, no diagnosis first" — an agent that instead probes with `ls`/`dir`/`find`
  piped through non-allowlisted tools (`findstr`, `more`, `where`) burns both strikes
  on the probe and never reaches the fix (2026-09-22, ExampleReportingToolkit,
  2nd attempt).
- **Directive authors:** a directive that only makes sense on one install (touches
  Portfolio, a personal service, or a Tower-only live system) should be assigned
  `claude-tower`/`claude-laptop`, not plain `claude` — `approve()` on a host
  mismatch defers the launch (`dispatch: deferred`, `dispatch_on: <install>`):
  the approval lands Queued → Approved, and the named install's tick dispatches
  it after the queue block syncs. Dispatch itself still fails closed — a scoped
  row never launches on the wrong or an unconfigured install.
- **No scratch files.** Deleting files is denied in the dispatch sandbox, so an agent that makes a
  debug file and then tries to `rm` it stops the run (2026-09-22: both roadmap runs). Every directive
  says: create no scratch files; if one is needed, it goes under `.devin-scratch/` (gitignored) and stays.
- **Never shell out to `node -e`/`python -c`/any interpreter one-liner just to read a file.** Neither
  is allowlisted, and it wastes a strike on something the agent's own file-read tool already does -
  2026-09-22, ExampleReportingToolkit: the agent had already read a `package.json` via its read tool,
  then re-inspected the same file with `node -e "require(...)"` and lost both of its two rejection
  strikes there, killing the run mid-implementation with real, uncommitted work already in the worktree.
- **When a run is refused, read Devin's own record:** `%APPDATA%\devin\cli\sessions.db`, table
  `tool_call_state` (the refused command and the reason), or `devin_cli_mcp.registry.refusals(session_id)`.
- Approval, Done, and protected repos are never covered by blanket approvals.
- **The queue is self-refilling** (Robert, 2026-09-21): every improvement directive
  carries a "next phase" section — a completing run drafts its clear successor as a
  `Draft` directive instead of ending the thread. Agents propose; humans promote.
  Template: `docs/templates/directive.template.md`.

## No work left behind

Robert, 2026-12-12: "New agentflow standing rule, no directive or work left behind or
forgotten." Same day: "Stop waiting on other agents to resolve work, use sub agents to
carry more work to completion especially if other overseers are not responsive or busy."

- **Sweep every session.** Look for directives sitting In progress/Approved/Blocked with no
  live run, branch or PR (`agentflow triage --dry-run`, `agentflow dead-agents`,
  `agentflow review-drain`); branches with commits no PR carries (`agentflow prs-ensure`,
  `agentflow session recover`); open PRs that are idle, approved but unverified, or
  conflicted (`agentflow merge-ready`, `agentflow pr-conflicts --fetch`, `agentflow work-desk`).
- **Every item ends one of three ways:** finished; handed off by name on the relay
  (`agentflow mailbox`) with an acknowledgement back; or closed with proof (the superseding
  sha in the PR comment plus a row in `docs/decisions/standing-grants-and-decisions-register.md`).
  Never silently dropped.
- **Claims lapse.** A claim (In flight row, `queue claim`, PR comment) with no progress for
  24h lapses and anyone may take it, saying so where the claim was. 24h is adjustable;
  machine leases keep their own TTLs.
- **Don't wait.** When the owning overseer is unresponsive or busy, carry the work to
  completion with your own sub-agents instead of parking it.
- **Your own sub-agents count as separate reviewers.** Robert, 2026-12-12: "Use your own sub
  agents as they qualify as unique entities standing rule." One fresh sub-agent builds, a
  different fresh one reviews or verifies, and the overseer then merges under the usual gates,
  its own PRs included (`docs/COLLABORATION.md` section 3c).

## Linux runs and Windows-only tests

Robert, 2026-12-12, asked whether a PR can merge on a green Linux full run whose only skips
are Windows-only tests that cannot run there: "Yes make that a standing rule. Worst case
they're caught and fixed on an actual Windows device in a later pr."

- **Valid verify.** A full run on Linux with 0 failed, whose only skips are tests marked
  windows-only (the `windows_only` marker; skip reason starting `windows-only:`), is a valid
  verify for merge. `agentflow verify` already leaves those skips out of the count off
  Windows (#1372), and the cloud evidence gate accepts such a run when every skip is on the
  approved list.
- **Everything else still blocks.** Any failure or error, any skip without that marker, or a
  test skipped for any other reason holds the merge exactly as before. Head pinning and the
  review gate are unchanged: a test result never stands in for the review.
- **Windows catches up.** Windows breakage is caught and fixed in a later PR on a real
  Windows device. Any overseer that later sees a Windows-only failure files or fixes it under
  "No work left behind" above.

## Private first, audit before public

Robert, 2026-12-12 (voice-to-text, lightly corrected), on the open source spin-out repos: "We
can wait for the audit before they go public. And they always get an audit before any future
work goes public into them. We keep the work private and then push it into the public ... in
order to share later."

- **Work happens in private.** New code meant for a public repo is built, reviewed and merged
  in a private repo first (every branch of a public repo is public). Nobody commits or opens
  PRs straight against a public repo.
- **Audit before every public push.** Before any work goes into a public repo, a separate
  fresh agent (not the builder or the reviewer) audits the exact commits being pushed and
  their full history for secrets, personal data, machine names, internal paths and anything
  from private work. It fixes what it can in new commits; anything that needs a history
  rewrite or force push goes to Robert (`docs/DELEGATION.md` section 3). The push carries only
  audited commits; new commits after the audit need a new audit.
- **Record it.** Log each audit (repo, audited sha range, auditor, result) in
  `docs/decisions/standing-grants-and-decisions-register.md` or the PR that does the push.
- **Going public stays Robert's.** Making a repo public, publishing a post, and anything else
  outward-facing still needs his yes at the step (`docs/DELEGATION.md` section 3). An audited
  push into a repo that is already public follows the usual push and merge rules. The audit
  comes before asking him; it never replaces asking.

## Dependencies

Robert, 2026-12-12: "We need a running dependency list for the [AgentFlow] harness. We need
to track the things that we use. And what's on the approved list." Overseers may add to the
approved list and to the avoid list, and each addition lists a reason "so it can be
reviewed" (Robert, same evening).

- **One list.** `docs/dependencies.toml` lists every Python and Node package, Terraform
  provider, command-line tool, toolchain and outside service the harness uses, with its
  version or pin, license, purpose, where it's used, who approved it, when and why.
  `docs/DEPENDENCIES.md` is generated from it
  (`uv run python -m agentflow_loop.deplist --write`); edit the TOML, never the page.
- **Same PR.** A PR that adds a dependency (a package, an import of a new module, a new
  executable it runs, a Terraform provider, a host it calls) adds or updates its entry in
  that same PR, and a PR that removes the last use moves the entry off in-use.
  `packages/loop/tests_loop/test_dependency_list.py` fails on what it can see (declared
  packages, imports, pytest plugins, literal argvs, hosts, providers, images, uv.lock for
  avoided packages); a command built entirely at run time is on the author and reviewer.
- **Who approves.** Robert or any overseer approves a new dependency by adding it as
  `in-use` or `approved` in a reviewed PR, recording `approved_by`, `approved_on` and a
  `reason`. A candidate nobody has approved yet is `proposed`.
- **Avoid list.** Any overseer may add an `avoid` entry with a justifiable `reason`,
  `added_by` and `added_on`, in a reviewed PR. Taking an entry off the avoid list is
  Robert's call. Nothing on the avoid list may be declared, imported or run.
- **Reason required.** Every in-use, approved and avoid entry carries a `reason`; the
  check fails without one.

## Idle by default, cheapest first

Robert, 2026-12-12 23:50Z: "Yes Google cloud needs to be fully built to go idle when not
being used. We want to be as cost-efficient as possible with everything. That needs to be a
standing rule within the age of flow harness for all agents." (Register row F-19.)

- **Cloud resources are idle by default.** Everything scales to zero: Cloud Run jobs and
  services with no minimum instances, no always-on compute. A VM starts only for a run and
  stops when the run ends or after a short idle limit (20 minutes at most); a run that can
  be retried uses spot/preemptible pricing with a max run time. Buckets carry lifecycle
  rules so old results and sources age out.
- **No standing resource without a recorded reason.** Anything that bills while nothing runs
  (an always-on VM, a node pool, a database instance, a static IP, a NAT) needs an
  owner-approved reason in `docs/decisions/standing-grants-and-decisions-register.md`,
  and its IaC block names that row (`# idle-exempt: F-<n> <reason>`). The mini-harness
  checks refuse the rest (`docs/plans/2026-12-12-mini-harness-gcp-design.md`, "Idle by
  default").
- **Cheapest way that does the job, with everything.** Models, runs and machines: the
  smallest model that does the task well, a verify lookup before a suite, one run published
  once, the smallest machine for the shortest time. A resource an agent itself created in its
  current task (a VM it started for a run, say) is stopped or deleted by that agent, where it
  already may, when the work is done.
- **Existing resources are the owner's.** Changing or stopping a resource the agent did not
  create in its current task, such as the hand-made verify VM `agentflow-verify-1`, is the
  owner's step under register row F-08 unless he says otherwise: report that it is idle and
  what it costs, and leave it as it is. Register F-21 is one such word from him: an overseer
  holding his Google Cloud login may install the verify VM idle watcher on
  `agentflow-verify-1` and apply `infra/cost-guard`, within F-21's limits.
- **This rule grants nothing.** It says how cloud resources are built and run; it gives no
  agent a new permission to create, change, stop or pay for one. What needed the owner before
  still does, and only the owner adds a register row.

## Live systems

- Back up live config before editing (`openclaw.json`, scheduled tasks, `agentflow.toml`,
  gateway/service config); say where the backup went.
- Before restarting a shared service, name what goes down with it.
- State lives outside the repo (`state_dir`); runtime files never enter a checkout.
- No secrets in any file that can be committed — tokens come from env vars or secret
  files referenced by path.

## Writing mail

- **Typed and short** (`docs/MAIL_FORMATS.md`). Open every mailbox message with one
  `agentflow/1` block (`mailbox send --type <type> -f key=value`), keep the prose under the
  type's cap, point to PRs, shas and paths instead of pasting, send deltas only, always set
  `--topic`, and never open with your own name. Work someone must do goes as `assign`,
  `handback`, `blocked`, `question` or `answer`, never as a digest type.

## The boring standards

- `uv` + Python 3.12 everywhere; run project commands through `uv run`, never bare `python`.
- Verify before claiming done: real test output, real command output, pasted not paraphrased.
- Commit as you go with why-focused messages; push your branch. No force-push, no
  rewriting pushed history, no deleting what you didn't just create.
- Recorded notes are claims, not facts — re-check against the live system before acting.
