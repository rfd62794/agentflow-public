# Verify requests: one suite, run by the install with the RAM

The merge gate (docs/COLLABORATION.md §3a) requires a green verify tail pinned
to the head commit — the **full suite** unless the lane's own tier gate
(`verify_tier.py`) classified the diff eligible for a scoped run and disclosed
it (`tier=targeted` / `tier=docs` / `tier=skip` on the safe-merge line, on the
result record — which also carries `declared_class` and `effective_tier` — in
the verdict mail and in the Evidence record's `suite`). Only one install can
hold one suite at a time. This file documents how that suite is requested and
who runs it.

## Before anything: the free pre-check

Before a review, a resync or a suite on a PR, run `agentflow pr-precheck origin/<branch>` (register
PC-01). It costs no model call: git plumbing plus about 10 s of structural tests on an export of the
merged tree. It names a conflicting or stale base, a changed source file over the 600-line ratchet,
and the repeat structural failures (an unregistered ledger, a registered verb missing from `--help`, a
docs page naming a verb that does not exist, an unhidden subprocess), each with its fix. Exit 1 means
fix those first: no other check on that PR is worth paying for until it passes. It gates nothing by
itself and is never merge evidence. It fails closed: a tree it cannot read or export (on Windows,
a path git cannot create) is an error, never an OK.

The review pre-check runs it too (register PC-02), before the directive's check command: an
oversized file or a named structural test failure blocks the review there, so neither the full
suite nor a model reviewer is paid for a branch that breaks a written rule. Its other findings
(base distance, conflicts, a collection error, a read failure) become facts on the review; the
merge path handles resyncs. `[review] pr_precheck = false` turns this off. The structural set
includes `test_docs_links.py` (relative markdown links and backticked repo paths in the canonical
docs exist) and `test_lane_personas.py` (persona bindings), so reviewers need not check those.

## Before you run: look up, then run quietly

An agent (installed or not) asks the ledger first: `agentflow verify-lookup <repo> <sha>` prints one
`GREEN|RED|INCONCLUSIVE|MISS` line for the head, as merged onto the base of that run (`tree=`, `at=`);
`--base-sha` splits failures into known-red and new (`?` when the ledger's id lists are partial); exit 0
green, 3 red/inconclusive, 2 miss. Skip/docs checks ran no tests and never answer it. A GREEN at the
needed tier, on a base that has not moved in a way that matters, means do not run it again. When a run is
needed, `agentflow quiet -- <command>` keeps the output in a log and prints one `RUN` line. A lookup
never stands in for merge evidence. Why and the full ladder: `docs/plans/2026-12-06-agent-test-burn.md`.

## The request flow

```
agentflow verify request <repo> <branch>@<sha> [--pr N] [--tier auto|full|targeted|test-only|docs|skip|scaffold|patch|feature]
```

- Writes one `request` record to the shared ledger and prints the request id
  (`vr-<ulid>`). The `<sha>` is a pin: the lane refuses to run once the branch
  head has moved — a request answers "is THIS commit safe", not "is the branch".
- `--tier` (default `auto`) asks for a scoped run; a scoped tier is a **floor**,
  never a grant (the lane runs the diff's own eligibility only when it meets
  it, else full), and `full` / `--force-full` stamps `tier_mode = force-full`.
  The request records `tier_mode` beside `tier` (see "Tier router and the
  fast lane" below). It may
  carry a tier name or a declared change class (`skip`, `docs`, `test-only`,
  `patch`, `feature`, `scaffold`, `full` — the same names a directive's
  `| Change class |` queue row takes; an unknown name resolves to `full`).
  The lane recomputes eligibility from the diff itself (`verify_tier.tier_for`
  — a small single-package diff may run only that package's `tests_<pkg>`; a
  tests-only diff runs just the touched test dirs; a docs-only diff runs the
  scoped directive lint, or no suite at all when it is provably zero-behavior)
  and runs the stricter of {declared floor, eligible} — a `targeted` request on
  an ineligible diff runs full. `scaffold` (a byte-compile sweep) applies only
  to a diff the gate itself puts at `skip`; on a docs, test or code diff it
  is incomparable (no lint, no pytest) and resolves to `full`. Classification
  diffs run with `--no-renames`, so a renamed held path (`git mv RULES.md …`)
  still reaches the protected-path override.
- The shared ledger is `verify/requests.jsonl` on the mailbox relay branch
  (`[mailbox] relay`, default `claude/mailbox-relay`, in `[mailbox] relay_repo`
  else the local checkout's origin — `mailbox_relay.open_relay`). Any install
  that can reach the remote can request or serve; nothing local-only.
- Record kinds fold by request id: `request` | `claim` | `result` | `unclaimed`
  | `requeued` (an expired request's close record - written in the same
  guarded commit as its replacement, so the original can never stay
  claimable beside its copy).
- `min_free_ram_gb` on a request is the RAM the suite needs. A full suite needs
  `max(3 GB, its last measured footprint)`: a measurement (`used_ram_gb` from a
  prior `result` record) can raise the need, never lower it below 3 GB.
  `targeted`/`docs` need their measured footprint, else 2 GB. `--min-free-ram`
  stamps an explicit need instead. A suite runs when
  free RAM >= max(need, this install's floor); the floor is not added on top,
  so gaming's higher floor still holds the lane back.

## Serving (the verify lane)

An install serves requests when its `agentflow.toml` has:

```toml
[verify]
accept_requests = true     # the tick calls verify_lane.run_one for requests
request_timeout = "2h"     # or seconds; requests older than this are expired
request_requeues = 1       # fresh windows an expired-unserved request gets
                           # before it is marked unclaimed for good (0 = expire once)
tick_kill_max = 3          # tick-kills one head may take before it matures to
                           # `died` - a deterministically-overrunning suite must
                           # not burn limit + grace forever (default 3)

[verify.timeouts]          # flat suite ceilings per tier, seconds
# full = 10800             # default 1800; the measured path (1.5x last green,
                           # cap 10800) normally wins over this floor - raise
                           # only on a loaded box whose first runs keep timing
                           # out before a green measurement lands
targeted = 3600            # default 3600
docs = 1800                # default 1800

[verify.starvation]        # the starvation smell's thresholds (advisory only)
# progress_floor_pct = 50  # progress under this at kill time reads "low"
# busy_floor_pct = 60      # box busy under this near kill time reads "idle"
```

Each pass, inside the lane's single-flight holder lock (one suite per install,
requests and Review-scan candidates alike — the exclusion file
`<state_dir>/agentflow-verify-lane.lock` is install-global, so a manual
`agentflow verify-lane` and the tick-hosted lane can never run side by side):

1. Requests older than `request_timeout` with no claim get one requeue by
   default (a fresh `request` record, `requeue_of` the old id, and a
   `requeued` close record on the old id in the same guarded commit — the
   original can never stay claimable beside its copy) — loud in the
   lane log — then an `unclaimed` ledger record when the last window lapses —
   whoever writes it first owns the mail, so a timeout notifies once — and the
   requester gets an `unclaimed` mail.
2. This install's own open claims are re-served first: a claim left standing by
   a tick-kill (or any teardown before outcome) is this lane's work to finish.
   A claim whose `started` marker still stands is a run in flight, never a
   re-serve; a stale marker whose pid is dead still matures to
   `died: no outcome recorded`.
3. The oldest open request whose need fits — `free RAM >= max(need, this
   install's floor)` — passes the heavy START check (`heavy_gate.admit`, which
   holds the lease for the whole run) and is then claimed by compare-and-set
   on the relay push: the remote ref refuses a non-fast-forward, the loser
   re-reads and sees the winner's `claim` line. The need is THIS install's
   measured (repo, tier) footprint when one exists — a peer's bigger machine
   never sizes this box's floor — else the request's stamped
   `min_free_ram_gb` (settable via `agentflow verify request --min-free-ram`).
   The floor is the mode-adjusted `[limits] min_free_ram_gb`; the START
   check's `max([harness] heavy_min_free_ram_gb, the mode floor)` (default
   4.0 GB) is a separate bar, so a small install lowers BOTH keys to serve
   anything. Deferred requests log their need vs free RAM. Requests that do
   not fit stay open for a bigger machine.
4. `verify()` runs pinned: `origin/<branch>` must still be a prefix-match for
   the requested sha after fetch — an abbreviated pin like `branch@abc1234`
   resolves (under git's 7-char floor `request()` refuses it at write time;
   a hand-edited record still fails closed) — else the result is `moved` and
   no suite runs. A head moving mid-run is also `moved`. The suite runs in
   verify()'s throwaway worktree with pytest's basetemp outside the checkout
   (Small_Fixes_7 item 3.10).
5. The `result` record carries counts (passed/failed/error/skipped), duration,
   the tail, the install name, `safe`, `requested_sha`, the `tier` actually run
   and the `files_checked` count the gate saw, plus the measured `used_ram_gb`
   trough that feeds the next request's `min_free_ram_gb`, and `smell` —
   `starved` | `hung` | `none`, the post-mortem annotation a killed run earns
   (see "The starvation smell" below; `died` and `moved` always record
   `none`). A request-served verdict (not `moved`/`died`) is also saved as
   this install's local `<repo>/<branch>@<sha>.json` report — the same
   evidence a scan pass stores.
6. The requester gets one `kind=verdict` mail whose text is
   `{"evidence_ref": "<repo>__<sha>", ...}` — the sha-keyed Evidence record
   (`evidence.py`). With `--pr N`, the tail is also posted as a PR comment
   (`gh pr comment`).

The lane never merges, rebases or pushes the verified repo — it produces
evidence only.

## The tick budget and `tick-killed`

The lane runs inside the pulse tick, but a suite run in flight is exempt from
`[pulse] tick_hard_budget_s` (default 2400 s): each run writes a `started`
marker carrying the run's REAL ceiling (the suite limit verify() will apply
plus `STARTED_GRACE_S` 600 s), and the watchdog's expiry is a kill-SKIP — a
warned, re-armed heartbeat, never a silent pass — while that budget stands.
A lane that overruns its own limit still dies at the tick boundary.

When the watchdog does kill the tick it stamps every `started` marker the
process owns with `tick_killed` before it exits — teardown-by-owner, never a
stored report:

- a Review-scan candidate whose marker is tick-killed drops the marker and is
  re-picked on the next pass — no `died` report poisons the sha;
- a claimed request's marker is removed and the claim stands; the serving
  install re-serves it (its own open claims) on the next pass.

Each kill is counted (a `.tick-kills.json` sibling of the marker, so the
count survives the marker's own rewrite cycle, plus a `count` on the stamp
itself). After `[verify] tick_kill_max` kills (default 3) the head matures
to `died` instead of retrying — a suite that deterministically overruns its
own limit stops burning limit + grace forever. A completed outcome resets
the counter.

A genuinely silent death — process gone, marker past `limit_s +
STARTED_GRACE_S`, no `tick_killed` stamp — still matures to
`died: no outcome recorded`, exactly as before.

## The starvation smell

A suite that ended `timed_out` used to read the same `not_safe` as a real
hang or a real failure — the 2026-11-19 ledger held `not_safe — timed out
after 7200s at ~15% progress` while three full suites contended for the box,
and telling starvation from a hang took manual process archaeology.
`verify_smell.stamp` classifies the run after the suite ends and before the
result writes, out of signals the lane already emits:

- **`starved`** — `progress_pct` under `[verify.starvation]
  progress_floor_pct` (default 50; never reaching a first marker reads low
  too) AND at least one contention signal: the box `busy` reading (the same
  `resources.cpu_load_pct` probe the `workers:` line carries, re-sampled
  near kill time) under `busy_floor_pct` (default 60), or at least one
  OTHER live suite clone sharing the box — lane `started` markers,
  heavy-test slot `.info` holders and `agentflow-verify-*` worktrees,
  deduped by pid with the run's own pid excluded.
- **`hung`** — progress delta ~0 across the tail's `[ NN%]` markers (fewer
  than two markers counts as no measured forward progress) AND a busy box —
  workers spinning with no output, the liveness/tick-kill path's real
  target.
- **`none`** — everything else: a run that progressed past the floor (a
  too-tight limit is not starvation), every unreadable probe, and every
  non-timeout outcome (`died` included — a run that died before the
  classifier ran records `none`, never a guess off a marker alone).

The verdict stays `not_safe` — the smell annotates, it never passes, merges
or kills. It lands as `smell` on the `result` record, the stored report and
the Evidence record's `suite` dict; a `starved` tail also gains one line —
`starved: retried solo may pass`. A request-served starved timeout earns ONE
urgent front-of-line requeue stamped `starved_requeue`, counted against the
same `request_requeues` budget an expiry requeue draws on — never a free
pass — and a second starved timeout stores the final result instead.

`agentflow doctor` reads the same signals live as advisory `verify-smell:`
rows — only under the contention signature: two or more suite clones sharing
the box while `busy` reads under the floor (naming the contender
worktrees/markers), or a `started` marker sitting past its own limit while
peers run. Read-only — it never gates, kills or reorders anything.

## Adaptive limits

`[verify.adaptive]` (default off — `enabled = false` is byte-identical to
the old behavior: same runner, same hard ceiling, same report shape) makes
the suite ceiling progress-aware. Fixed limits used to kill a steadily
advancing suite and a wedged one alike (Tower A 2026-11-21: three full
runs died at the 18000 s cap around 86-88% progress), and every kill
recorded `not_safe` — indistinguishable from a defect the suite found.

**The runner.** With `enabled = true` the run seam streams the suite's
output while it executes and watches two signals: pytest's `[ NN%]`
progress markers, and — for a runner that emits none — any output line as
the activity signal. Three stops exist, each appending its own marker to
the captured output:

- `timeout` — the hard ceiling, unchanged (`<timed out>`);
- `stalled` — the progress signal flat for `stall_s` (default 1800 s;
  `0` disables) — a wedged suite dies at 30 minutes of silence instead of
  burning the whole window (`<stalled>`);
- `projected_over_limit` — with `project_action = "abort"`, the
  `elapsed / pct` projection says the suite cannot finish inside
  `limit x project_slack` (default 1.25), once the run has both
  `project_min_pct` progress (default 10) and `project_min_s` elapsed
  (default 900 s) (`<projected
  over limit>`). The default `project_action = "warn"` never kills
  early — it stamps a `<projection warn: ...>` line into the report so
  the run keeps its full ceiling and the record carries the projection.

A suite that keeps advancing is never killed before the hard ceiling.

**The outcome.** Every early stop — ceiling, stall, projection — records
`outcome = "inconclusive"` (`safe` still false; `kill_reason` names the
stop, `projected_total_s` the projection when one was computed). The
reason ends with `the suite never judged the branch`, and downstream
readers treat it as infrastructure, never a defect: merge-ready holds the
PR (`verify inconclusive (<reason>)`), merge's defer gate says the report
is inconclusive rather than "not safe", the review step never sends it
back, and the cache never stores it. The lane parks the killed
(repo, branch, sha) in the existing backoff ledger for
`inconclusive_backoff_s` (default 24 h) with the reason and tier on the
record — one durable park, never a tight retry loop; a moved head is a
different key and runs normally. A stored inconclusive report does not
settle the row; after the park window a request scan may re-file the sha
for a faster install.

**The scale.** The measured limit reads the last `history_runs` (default
7) green result records for the (repo, tier): `1.5 x p90(durations)`
scaled by the share of the box the suite can expect now
(`100 - cpu_load` against the median CPU share past verify-suite runs
actually consumed, from the resource-runs ledger), clamped to
`[tier default, limit_cap_s]` (default 21600 s — the cap every adaptive
limit still answers to). With no green record a run under the plain
default may reseed its own ceiling from cold-start progress after
`cold_start_s` (default 300 s): the ceiling grows toward 1.5x the suite's
own projected total, never above the cap, never below the default. An
unreadable load or ledger falls back to today's limit. Before a
full-tier start the lane also asks whether the projected run can fit
under the cap at the expected share — a head that must lose by
construction is left for a faster installation and the pass logs why
(`capacity - projected Ns over cap Ns`), rather than starting a run it
cannot finish.

`agentflow doctor` carries one status row, `verify: adaptive limits`,
showing enabled state, the inconclusive outcomes the park ledger recorded
in the last 24 h grouped by reason, and the effective limit each tier
would run under now.

## Tier router and the fast lane

Verify_Lane_Width P1 (with its fast lane shipped early by owner order).

**The closed classifier.** Only these paths can ever be docs-shaped (and so
`docs` / `skip`): `docs/directives/**`, `docs/notes/**`, root `README.md`,
`CHANGELOG.md`, `STATUS.md`, and only `.md` / `.txt` files there, matched
exact-case (`fnmatch.fnmatchcase`). A `.md` / `.txt` under `packages/`,
`.devin/` or `.claude/`, and `docs/repo_manager_prompt.md`, is runtime text
and never docs-shaped. `tier_for` checks held and machinery paths before the
docs shape, `classify` returns full whenever `merge_ready.hold_reason(files)`
is truthy, and both classification diffs run `--no-renames`. `[verify.router]
docs_globs` may only narrow the allowlist; a wider glob is ignored with a log
line. Accepted exposure: a docs-tier run of a changed directive proves it
lints, not that every test that reads directives passes; the nightly full
backstop catches the rest. `merge_defer` is unchanged.

**`tier_mode`.** `request()` writes `tier_mode` (`auto` | `docs` | `targeted`
| `force-full`, default `auto` for a `full` stamp) beside `tier`, which stays
`full` for an `auto` request so a lane without the router behaves as before.
In a repo whose router mode is `auto`: `auto` runs exactly the tier the
classifier earns, `force-full` runs full, `docs` / `targeted` keep the floor
rule. A legacy record (no `tier_mode`) stamped `full` reads as `auto` only
when the diff is docs-only by the narrowed shape, else as full.

**The router** (`verify_router.py`, `verify_router_ops.py`) derives the tier
before the RAM fit and the heavy admission, cached per (repo, base sha, head
sha) in-process and in `<state_dir>/verify-router.json`.

- `[verify.router] mode = "shadow"` (the default, also per repo under
  `[verify.router.repos.<R>]`): one `router-shadow: <id> requested=<tier>
  derived=<tier> held=<yes|no> runtime-md=<yes|no>` lane line per request,
  the same fields in `verify-router.json`; the lane runs exactly the requested
  tier and sizes it exactly as before. Direct `agentflow verify` logs the
  same line (id `direct-<sha12>`) and runs as before.
- `mode = "auto"`: the fit, the class and the admission use the derived tier;
  `_run_request` re-derives as the authority; direct `agentflow verify` runs
  the docs/skip tier for a docs-only diff unless `--force-full` or `--suite`.
  An auto-derived `targeted` / `test-only` runs full unless the repo sets
  `targeted = "auto"` AND `backstop = true` AND has a `[verify.recipes.<R>]`.
  Scan-filed and explicitly requested targeted runs are today's behavior.
- `mode = "off"`: no routing at all.
- `agentflow verify lanes [--json] [--audit]` (read-only) prints the router
  mode and fast-lane state; `--audit` summarizes the shadow records:
  disagreements and VIOLATIONS (derived `docs`/`skip` on a diff touching a
  HOLD path or runtime `.md`/`.txt`). Flip a repo to `auto` by hand only after
  5 workdays of shadow data with zero violations. This change flips no repo.
- `verify_router.is_fast(req)` exports the router-derived class for the cloud
  lane's serve filter (whichever lands second adds the one-line refusal).

**The fast lane** (`verify_fast_lane.py`, `agentflow verify-lane --fast`,
its own lock `agentflow-verify-fast.lock`, spawned by `lane_spawn.spawn_fast`
independently of the heavy worker). It serves requests the router will run at
`docs` / `skip` (or `targeted` where the repo's router config allows it) with
no `heavy_gate.admit` lease and no heavy-test slot; in `verify._verify` a
fast-class suite takes a fast slot (`agentflow-fast-test[.N].lock`, `slots`
default 2) instead. Because it serves the shared request ledger, the install's
own `[verify] accept_requests` gate applies to it exactly as to the heavy lane.
While it is enabled, heavy workers leave fast-class requests open for it; with
`[verify.fast_lane] enabled = false` (the default) a heavy worker serves them
exactly as before. It runs only when `enabled = true` AND every brake on main
is clear: `heavy_gate.ram_ok`, free RAM covering `SCOPED_MIN_RAM_GB` above the
mode floor, the live thermal zones below `hardware_profile`'s
`thermal_warn_c` (an unreadable sensor holds on a laptop-family device), AC
power on a laptop-family / `require_ac_for_full` device, no
`games.game_active` hit and power mode not `gaming` / `paused`. Main has no
user-idle (keyboard/mouse) reader, so the interactive brake is those two
probes only. A held brake logs `fast lane: held - <reason>` and claims
nothing. Each result record carries `cold_s` (seconds outside the suite:
clone, env prep, merge); `warm_clone` is a reserved key, built only if the
measured median exceeds 120 s.

## The merge gate and draft-PR evidence

`agentflow merge` needs a stored report AND a non-author verdict. For a PR
whose directive never became a queue Review row (a draft), the shared ledger
supplies both: a `request` + `result` pair where the serving install is not
the requester is the non-author property the gate wants — the report and a
`source: "ledger"` verdict are synthesized at read time (never written).
The peer-comment safe-line parser also accepts the scoped-tier report line
(`safe-merge: verified <sha> - tier=docs ...`) and records that tier as the
evidence's `run_tier` (a plain `suite` line is `full`); local-verify evidence
carries its Evidence record's `suite.run_tier`, and a ledger result its
`effective_tier`/`tier`. A row with a declared `| Change class |` merges only
when that recorded tier meets the class floor — an absent or unknown tier
defers.

Review-scan candidates carry no request record: the lane classifies each
candidate's diff the same way and picks the suite itself (this is what drains
the Review pile), then applies the same RAM fit check requests get against the
candidate's (repo, tier) footprint before running. Insufficient headroom defers
the candidate to the next pass — unclaimed, unmarked, no other candidate tried
— and the pass logs `scan-deferred: ram`.

## Signed in-toto test-result statements (trial, opt-in)

`[verify] intoto_statements = true` (default `false`: nothing written, nothing
changes) makes `save_report` also write
`<state_dir>/verify/<repo>/<branch>@<sha>.intoto.json` beside the report: an
in-toto Statement v1 (`_type` `https://in-toto.io/Statement/v1`) carrying the
test-result predicate v0.1 (`predicateType`
`https://in-toto.io/attestation/test-result/v0.1` - the predicate is v0.1
inside a v1 Statement), wrapped in a DSSE v1 envelope (`payloadType`
`application/vnd.in-toto+json`, signature over
`PAE("DSSEv1", payloadType, payload)` with the install's Ed25519 key from
`agentflow identity init`, `keyid` = the key's identity fingerprint). Module:
`agentflow_loop/verify_intoto.py`; stdlib JSON/base64 plus the existing
identity keys, no new dependency.

| Stored report | Statement |
|---|---|
| `repo`, `branch` | `subject[0].name` = `<repo>@<branch>` |
| `sha` | `subject[0].digest.gitCommit` |
| `outcome` `safe`, 0 skipped / `safe` with skips / `not_safe` | `result` `PASSED` / `WARNED` / `FAILED` |
| any other outcome (conflict, queue-timeout, verify-error, inconclusive, resource-kill, already_merged), or a `head_mismatch` run | no statement - the suite gave no verdict on this head |
| `base` | `configuration` `merge-base` descriptor, `digest.gitCommit` |
| `tier`, `counts`, `skip_reason` | `configuration` `tier` descriptor (`content`), `counts`/`skip_reason` as its annotations |
| `effective_tier`, `declared_class` | `configuration` descriptors of those names (`content`), when set |
| `new_failures` | `failedTests` |
| - | `passedTests`, `warnedTests` stay empty (AgentFlow keeps counts, not names); `url` is omitted |

Not carried: `line`, `reasons`, `conflicts`, `integrity`, `files_checked`,
`file`, `sha_source`, `smell`, `safe` (implied by `result`) and `checked_at`
(DSSE has no timestamp; the file's mtime is the only time).

A failure to build, sign or write is logged once per process and never
changes the report or the run's outcome. No signing key means no file and one
note naming `agentflow identity init` - a key is never created here.
`verify_intoto.check(path, repo)` is True only when the envelope's PAE
signature verifies against a key `identity.signers(repo)` currently lists (a
revoked or retired key, a tampered payload, or a malformed file is False). It
is report-only: the merge gate does not read statements.

## Platform flags: Linux safe, Windows safe or both

Robert, 2026-12-12: "we need the harness to have a way to work tests as Windows
only to be able to move through work faster. And we need to be able to flag PRS
as Linux safe Windows safe or both." It backs his standing rule that a green
Linux full run whose only skips are `windows_only` tests may merge, with any
Windows breakage fixed later on a real Windows device.

**Windows-only tests.** Mark a test that needs a Windows primitive (Win32 API,
junctions, PowerShell, `creationflags`, scheduled tasks) with
`@pytest.mark.windows_only(reason="...")`. On Windows it runs; elsewhere it
skips with a `windows-only: <reason>` reason (`directive_queue_mcp.platform_skips`),
and `verify` takes those skips out of the 0-skipped floor (`honest_counts`). A
plain `skipif(sys.platform != "win32")` or a runtime `pytest.skip` still counts
as an unexplained skip - use the mark.

**PR flags.** A flag says which platform's green run is enough to merge a PR:

| Flag | Meaning | Merges on |
|---|---|---|
| `linux` | Linux safe: Linux-only change (shell scripts, cloud images, infra) | a green Linux run only |
| `windows` | Windows safe: lives in code the Linux suite can't exercise | a green Windows run only |
| `both` | platform-neutral | either platform's green run |

Set it with a line in the PR body - `Platform-safe: linux`, `windows` or `both` -
or with the labels `platform:linux-safe` / `platform:windows-safe` (both labels
mean `both`). A body line wins over labels. An unflagged PR merges as before,
on any green run.

`agentflow merge`, `agentflow merge-ready` and the `cloud-watch` merge lane check
the flag against the run's platform. A `windows` PR whose evidence is a Linux run is **held**, not failed,
so a Windows install can merge it later; a `linux` PR verified on Windows is held
the same way. The evidence's platform is: a `ledger-cloud` result is always
Linux; a stored lane verdict and a fresh verify both ran on this install, so they
take this install's platform. When the install would have to run the suite
itself and its own platform can't satisfy the flag, the PR is held before the
suite starts, so no run is spent. When the evidence is from the wrong platform
but this install's own run can satisfy the flag (a Linux cloud result for a
Windows-safe PR, on a Windows install), the evidence is set aside and the suite
runs here. The merge log records the hold as `refused`
with a `held: ...` detail, and the safe-merge comment names the platform the run
used.

Only lines outside code fences count, and a flag line is read on its own line
(`**Platform-safe**: windows`, `Platform safe: `linux`.` and `windows (Win32
calls)` all read; `Linux only, not Windows` reads as `linux`). When there are
several, the last one that names a flag wins.

`agentflow pr-platform <owner/repo> <pr>` shows a PR's flag and the flag its
diff suggests (Windows-only paths such as `*.ps1` or `*_winrm.py`, an added
Windows-API token, an added `windows_only` test -> `windows`; `*.sh`,
Dockerfiles, `infra/`, Ansible, Terraform -> `linux`; otherwise `both`).
`--set <flag>` rewrites the first flag line in place (or appends one), keeping
the rest of the body and its line endings; `--apply-suggestion` writes the suggestion
when the PR has no flag. It uses `gh api` only and needs no `agentflow.toml`.
The suggestion is advice for the author or reviewer; it never holds a PR on its
own.

## The PR scan (PRs with no queue row)

On an `accept_requests` install, each lane pass first runs `verify_lane_pr_scan`
(inside the lane lock): it lists the open PRs of each `[verify_lane] pr_scan_repos`
repo (default `["AgentFlow"]`; a malformed or empty value falls back to it) on the
canonical remote and, for every non-draft, same-repo PR with no queue
row on its branch, no stored report and no ledger request for its head sha,
asks the real tier gate (`verify_tier.classify`) about the diff. Only a `skip`,
`docs` or `targeted` verdict files a normal `request` record (`--pr N`, requester
`agentflow-lane-scan`); the request is then claimed, RAM-fit, heavy-gated and
run exactly like a hand-filed one, and the verdict posts as a PR comment with the
tier disclosed. A `full`-tier PR is never auto-requested (file it explicitly). Neither is a PR touching a `merge_ready` HOLD path
(`AGENTS.md`, `CLAUDE.md`, `RULES.md`, `docs/COLLABORATION.md`, `.github/*`, dependency or web-UI
files), even when the diff classifies as `docs`.
Bounded: 3 requests and 6 new classifications per pass, one gh listing per repo
per 5 minutes, a per-sha tier memo in `<state_dir>/verify/<repo>/pr-scan.json`.
Any gh/git/ledger error files nothing. `[verify_lane] pr_scan = false` turns it off.
`pr_scan_repos` is independent of `[harness] harness_repos` (which only ranks harness
rows below external work in the queue ordering), so retargeting one never changes the other.

## The heavy-start gate

One heavy start at a time per install. Before a suite is claimed or a
candidate run begins, `heavy_gate.admit` checks (a) free RAM at or above
`max([harness] heavy_min_free_ram_gb, the mode floor)` (default 4.0 GB) and
(b) the `state_dir` lease — two files, `heavy-lease.json` for a verify suite
and `heavy-lease-devin.json` for a Devin launch. A verify lease is live
while its pid is, but it blocks a Devin launch only while the suite is
still starting — `[harness] heavy_verify_warm_s` (default 120 s); past that
the free-RAM floor alone decides, because a running suite's RAM is already
inside the reading the floor enforces (`heavy_verify_warm_s <= 0` restores
the whole-run block). A Devin lease still blocks any start for
`heavy_settle_s` (default 90 s, settle-only: the dispatcher's pid is
ignored), and verify-versus-verify exclusion is unchanged. On 2026-11-14 a
serial AgentFlow suite held the lease for ~70 minutes while four approved
PokeAgent Devin launches — remote execution, near-zero local footprint —
waited behind it: the lease's real job is the start window, not the run.
Each start takes a distinct
lease identity (`kind:install:pid:token`) under an O_EXCL guard file — a live
lease excludes a second start of the same kind, a cold verify lease excludes
a Devin launch, and a live Devin settle excludes a verify start — and a
pass releases only the exact lease it took — a pass that admitted nothing
releases nothing. A hold reason says how long the holder has run:
`verify start in progress` inside the warm window, `verify running 71 min`
past it. The 4.0 GB figure is the START check only: the suite-fit
headroom above stays `free RAM − the mode floor` (`[limits] min_free_ram_gb`),
so a suite's measured need is not stacked on top of 4 GB (4.5 GB free with a
2.0 GB mode floor fits a 2.5 GB suite). A wait logs once per
state change and is never a failure: a held request stays open unclaimed, a
scan candidate just waits for the next pass. The lane-spawn also refuses to
start a worker under the floor — the worker's own admit remains authoritative.
The lane orders external-project rows before harness rows (`[harness]
harness_repos`, default `AgentFlow`); a harness Review row is skipped unless
its `Priority` is `urgent` or a person approved it.

## `agentflow verify-lane` and `agentflow doctor`

- `agentflow verify-lane` manually does one lane pass (requests first when
  `accept_requests` is set, then the Review-branch scan).
- `agentflow doctor` reports
  `verify requests: <n> open, oldest <age>, this install accepts=<bool> headroom=<GB>`,
  and shows `verify-smell:` warning rows only while the live contention
  signature holds (see "The starvation smell").

## Parallel calibration

A manifest that mentions pytest-xdist proves the flag is loadable — it does
not prove the suite gives the same answers under `-n`, or that parallel is
faster. Both are measured per repo, once, behind every guard a suite run
already carries.

On a lane idle pass (or on demand), `xdist_calibrate_run` runs a **bounded
sample** of the repo's suite twice in a throwaway worktree — serial, then
`-p xdist -n N` with `N = min(worker_decision, 4)` — and compares per-test
outcomes (`PASSED`/`FAILED`/`ERROR`/`SKIPPED` per test id, from `-rA`) and
wall time. Parallel is enabled only when the outcomes are **identical** AND
parallel is faster by at least `xdist_min_speedup` on a serial run of at
least 20 s. Anything else — a diff, a timeout, a crash, not-enough speedup —
writes an `enabled: false` record with the reason.

What calibration proves: that this repo's sample produces identical per-test
outcomes under `-n` and ran meaningfully faster. What it does **not** prove:
the whole suite is order-safe — it uses a bounded sample (whole files up to
`xdist_calibrate_max_tests`, capped at 200 file arguments), so order
dependence outside the sample is invisible to it, and a green record is a
measured claim about the sample, not a theorem.

The record lives at `<state_dir>/verify/<repo>/xdist-calibration.json`:
`{"enabled", "reason", "n", "tests", "serial_s", "parallel_s",
"sample_files", "diff" (first 10 differing ids), "at", "head", "pending",
"recommendation"}`. A bare `{"pending": true}` marker means "calibrate me" —
`verify_xdist` drops it the first time it sees a repo with no record, and
the lane's idle pass runs at most one pending calibration each pass, first
repo alphabetically. A decided record that collected **20%+ more or fewer
tests** than the last verified run is re-pended automatically (the lane feeds
a report's counts to `note_run_total` only from a green, fresh, single-command
**full-tier** run; a targeted or docs slice, a red or erroring run, a timed-out
or governor-killed partial run, a cache hit and a multi-step recipe are
ignored, or they would read as drift).

A pending repo whose calibration cannot run here — no `pyproject.toml` or
`pytest.ini`, the worktree or `uv sync` failed, nothing collected, or a
sample run left no per-test output (governor kill) — stays
pending but is stamped `tried_at`, and the idle pass skips it for 24 h
(`RETRY_COOLDOWN_S`), so one stuck repo neither blocks the repos after it nor
re-runs `uv sync` under the heavy lease every pass. The decision is left
unchanged (an unproven repo keeps its default flags); `agentflow verify
calibrate` ignores the cooldown and exits 1 on these, on a timeout, on a
runner crash and on a run with no per-test output (killed or crashed) - all
but the manifest case: a repo with no Python manifest is simply not a pytest
repo, so it exits 0.

`verify_xdist.parallel_flags` consults the record: an `enabled: false`
record means serial with `xdist calibration off (<reason>)`; an enabled one
caps the flag at `min(workers, record.n)`. A `pytest-xdist not declared`
record is **outgrown** once the repo declares xdist (the recommended PR
landed): `parallel_flags` replaces it with a pending marker, `calibrate`
treats it as stale, and the `xdist-absent` finder stops proposing it.

Re-calibrate on demand:

    agentflow verify calibrate --repo <dir> [--force]

`--force` re-runs even when the record is fresh. Non-JSON output prints the
status plus serial/parallel seconds; `--json` prints the record. Exit 0 when
a record was written or nothing was needed, 1 on a runner error.

Plain keys in the existing `[verify]` section (no new section):

- `calibrate_xdist` (default `true`) — master switch; `false` skips runs and
  record writes entirely.
- `xdist_calibrate_max_tests` (default `300`) — the sample size target.
- `xdist_min_speedup` (default `1.25`) — the required parallel/serial
  speedup.

Every guard a suite run has, calibration has: power mode and workers resolve
through `worker_decision` (fewer than 2 workers means no calibration), and
the run goes through `heavy_gate.admit` and `heavy_test_slot` like a real
suite — a refused admission or a slot timeout is "held, try next pass",
never a record change and never an exception. Calibration runs in its own
throwaway worktree and never edits the repo or `agentflow.toml`. A repo
whose manifests do not declare pytest-xdist gets an `enabled: false` record
with `reason = "pytest-xdist not declared"`, which the backlog turns into
one `xdist-absent` finding recommending a normal PR to add it to the repo's
dev dependency group — AgentFlow never adds it itself.

## Existing `[verify]` keys (unchanged)

- `workers` — pytest `-n` count (`auto` = one worker per free GB, capped at
  cores; `gaming`/`low`/`paused` modes force 1). The default suite appends
  ` -p xdist -n N` only when the repo's manifests declare pytest-xdist —
  on a host with `PYTEST_DISABLE_PLUGIN_AUTOLOAD=1` a bare `-n` exits 4 —
  otherwise it runs serial and the `workers:` line says so
  (`serial: pytest-xdist not declared in <repo>'s manifests`).
- `reserve_cores` — logical cores verify never uses, so interactive work is not
  starved (default 25% of the cores, minimum 2, never more than cores-1; `0`
  turns it off). It caps `auto` and an explicit `workers` alike. On a 28-core
  box the default reserve is 7, so at most 21 workers. verify also samples the
  live CPU load and keeps `floor(cores * (1 - busy)) - reserve` workers at most
  (floor 1; an unreadable load adds no cap), so a busy machine gets fewer
  workers. The final count is the minimum of the core, load, free-RAM and
  `workers` caps, and the report's `workers:` line shows `reserve=7, busy=63%`.
- `recipes.<repo>` — named setup/build/test steps replacing a flat check.
  Recipe commands run as written, except that a `{workers}` placeholder
  (normally `-n {workers}`, e.g. `test = ["uv run pytest -q -n {workers}"]`) is
  filled once per run with the same smart count the flat suite gets, and that
  count and its reason are recorded in the report. A hard-coded `-n 28` bypasses
  all of the above; use the placeholder. A recipe that runs pytest with no
  `-n` or `{workers}` is serial by design — the commands run exactly as
  written — and the `workers:` line says so (`serial recipe: no -n {workers}
  in the test command`); write `-n {workers}` to parallelize. Unloadable
  settings resolve it to 1.
- `cache` — the merged-tree result cache under `<state_dir>/verify-cache/`
  (`enabled` default true, `max_age_hours` 72, `trust_peers` true): a verdict
  for the same merged tree + command + env is reused (`cached from <install>`
  on the report), `--no-cache`/`--refresh-cache` skip reads, and only
  `failed == 0` + `skipped == 0` records from a known install ever hit.

## The cloud peer (P1 serving + P2 acceptance + auto-stamp)

A linux install may serve the shared ledger as a **cloud peer** so full-suite
verifies of allowlisted repos stop queueing behind the Tower's heavy-test
slot. Everything is dark by default: `[verify.cloud]` absent, `serve = false`,
`accept = false`, and `auto = false` change nothing anywhere, and a malformed
value reads as off.

```toml
[verify.cloud]
serve = false                # CLOUD install only: it may serve cloud_ok requests.
accept = false               # TOWER only: it may accept a cloud result as evidence (P2).
auto = false                 # FILER only: auto-stamp cloud_ok when eligible at filing.
repos = []                   # DEFAULT-DENY allowlist; empty serves/stamps nothing.
peers = []                   # install names whose claims the Tower sweeps (and whose
                             # results P2 may accept); each must also be a collective peer.
pure_globs = []              # changed-path classes eligible for linux-only green (P2).
deny_globs = ["docs/verify/*", "conftest.py", "*/conftest.py"]
sample_rate = 0.0            # audit fraction (0.0 fast-track default; explicit >0 samples).
burn_in_days = 0             # 0 = active immediately (#867673); >0 enforces burn-in + 0.10 floor.
slow_wait_min = 30           # Tower slot wait before a cloud_ok request is cloud-due (P4).
orphan_after_min = 45        # a cloud claim with no result after this is orphaned (P1).
require_sig = false          # signed cloud results (P3). NOT cryptographically verified yet:
                             # accept() only checks sig+sigkey are non-empty (advisory).
```

- **Serving.** `agentflow verify request <repo> <branch>@<sha> --cloud-ok`
  stamps `cloud_ok` on the request record (`request()` refuses the flag for
  a repo outside the filer's own `[verify.cloud] repos`; without the flag
  the record is byte-identical to before). A linux install with
  `serve = true` then filters open requests through `serves()`: it serves
  only `tier=full` + `cloud_ok` + allowlisted + non-protected requests, and
  everything else stays open for a Windows install. `serve` also requires
  an explicit `[verify_lane] repos` on the install - the lane's allow-list
  default is ALL repos, which a cloud peer must never inherit. `serve` on a
  non-linux install is a misconfiguration: one lane-log line and requests
  are served as they always were.
- **The cloud install's toml** also pins `[verify_lane] repos = [...]` to the
  allowlisted set and sets `[verify_lane] review = false` and
  `pr_scan = false` - a cloud peer serves ledger requests only, never
  Review-scan candidates. `docs/templates/cloud.agentflow.toml` carries a
  commented example.
- **The remote stop flag** is `verify/cloud-stop.jsonl`, an append-only
  tombstone log on the same relay branch as the ledger (`Branch` has no
  delete, so the latest line wins). `agentflow verify cloud stop` appends
  `{"stopped": true, ...}`, `resume` appends `{"stopped": false, ...}` -
  it survives a container restart, which a `<state_dir>` file cannot.
  `_serve_request` reads it at the start of every serving pass: the latest
  line true, an unparsable latest line, or an unreadable relay all mean the
  cloud serves nothing; an absent file is not stopped. Honest limits:
  (a) the flag stops a runaway or confused peer, not a hostile one - anyone
  with relay push access can append `stopped: false`; (b) Tower-side
  acceptance is stopped separately and locally by `<state_dir>/verify-cloud.off`
  and `accept = false`, neither of which the container can touch; (c) firing
  the routine is stopped in claude.ai by disabling the routine.
- **Orphans.** A cloud claim's `started` marker vanishes with the container,
  so the died-sweep can never mature it: the Tower's lane pass runs
  `sweep_orphans`, which closes a `[verify.cloud] peers` claim older than
  `orphan_after_min` with one `cloud-lost` result (first-wins - a late cloud
  result loses the fold) and requeues it once to the Tower
  (`cloud_ok: false`, `requeue_of`, `requeues + 1`, both records in one
  guarded `close_claimed` commit). A second cloud loss is closed but not
  requeued; the requester is mailed.
- `agentflow verify cloud status` is read-only: serve/accept, the flag's
  latest line, the allowlist, open `cloud_ok` requests with age, and peer
  claims with age and orphan status.
- **Acceptance (`ledger-cloud`, P2).** On the Tower (`[verify.cloud] accept = true`),
  `merge_defer._ledger_evidence` and `agentflow merge`'s evidence lookup evaluate
  Linux cloud results through `verify_cloud_evidence.accept`:
  - **Provenance & JUnit:** cloud runs add `--junitxml` outside the verify tree
    and stamp `platform`, `install_kind`, `base_sha`, `skip_list_sha` (sha256 of
    `docs/verify/linux_platform_skips.txt` read at `base_sha`), `skipped_ids_sha`,
    and `junit_counts`.
  - **Hard conjunction:** `res.install == claim.install` in both
    `[verify.cloud] peers` and `[collective] peers`; builder != verifier (refuses
    `claude/*`, `assignee: claude-cloud*`, and peer-matching builder/author; PR
    author must be in `trusted_logins`); allowlisted non-protected repo;
    `tier=full`; exact 40-hex `res.sha == head`; skip list at `base_sha` matches
    Tower base tip and `skip_list_sha`; `base_sha` equals the current base (the
    merge asks the remote); no non-Linux red verdict for the same repo and sha on
    the ledger or in this install's records, and both readable;
    `failed == 0`, `error == 0`, `passed > 0`,
    `skipped` count and `skipped_ids_sha` match the approved list and JUnit XML,
    with exact skip-floor reason; non-empty `files` matching `pure_globs`, none
    matching `deny_globs`, no Windows-API tokens in added diff lines, no gate
    files touched, and no changed `.py` path in the bounded static AST
    transitive import closure of any skipped test file (dynamic imports and
    subprocess-launched code remain a residual risk checked post-merge).
  - **Report-only (never the review):** an accepted cloud result synthesizes a
    `tier: "ledger-cloud"` report with `merged_tree` absent (so
    `safe_merge._after_merge` still runs the full post-merge Windows re-verify)
    and **`verdict = None`** — cloud evidence replaces the suite only; a real
    review verdict remains mandatory.
  - **Audit & circuit breaker:** `<state_dir>/verify-cloud-audit.key` (0600,
    first use) keys HMAC sampling (`sampled`). Absent audit state is created on
    first use; corrupt/unreadable audit state refuses without recreating. When
    `burn_in_days > 0`, effective rate is 1.0 during burn-in and requires >= 20
    agreements + >= 0.10 sampling afterwards; `burn_in_days = 0` (#867673
    fast-track) activates acceptance immediately while retaining the key,
    sampling, compare hook, post-merge Windows re-verify, and breaker. Any audit
    divergence or red post-merge re-verify writes `<state_dir>/verify-cloud.off`
    and mails overseers.
- **Auto-stamp (`[verify.cloud] auto = false`).** When `auto = true`,
  `verify_ledger.request` automatically stamps `cloud_ok: true` ONLY when
  `tier == "full"`, `repo` passes `check_cloud_ok`, and changed paths at filing
  time pass the same `pure_globs` / `deny_globs` / no-Windows-API-tokens
  classifier (if paths cannot be determined at filing time, it does not stamp).
  With `auto = true` and `accept = false` (shipping default), stamping is
  informational: Windows installs still serve `cloud_ok` requests as ordinary
  first-claim-wins requests, so nothing is starved.
- **Result cache OS split.** `verify_cache.env_hash` mixes `sys.platform` into
  the cache key so Linux and Windows runs never collide; this invalidates
  existing Tower cache keys once (one cold full run per repo after merge).
- **Signatures are not verified (yet).** `accept()` does NOT verify signatures
  cryptographically: with `require_sig = true` it only refuses a result whose
  `sig`/`sigkey` is empty, so a forged non-empty pair is accepted. Until real
  verification lands, G0/cloud results are advisory evidence. Defaults are
  unchanged (`accept = false`, `require_sig = false`, `auto = false`).
- **Threat model, plainly.** The suite runs PR code inside the container,
  and that container also holds the relay push credential it needs to append
  its result - **the PR under test can forge its own green** (a test or
  conftest in the diff can append a `result` first, and the fold is
  first-wins). A cloud result is therefore an untrusted claim; what makes
  acceptance safe is trusted authors + narrow path class + audit/burn-in +
  post-merge Windows re-verify + circuit breaker.

## The verify VM on demand

The GCP verify VM (`agentflow-verify-1`, the cloud peer whose serve claims `cloud_ok`
requests) runs only while it serves verify work (owner, 2026-12-13; `RULES.md`, "Idle by
default, cheapest first", F-19). A stdlib watcher on the VM (`tools/cloud/vm_idle_shutdown.py`,
systemd timer) powers it off 20 minutes after the last gate, never during one; a gate is a live
lane `started` marker or a live `run --` wrapper, never the serve's idle polling. A live marker
past its own `limit_s` plus the overdue sweep's grace and a margin is stuck, and a 6-hour
busy-without-progress backstop is the ceiling. The watcher publishes its decision as the
guest attribute `agentflow/idle`. On the requester side `uv run agentflow verify cloud
vm-ensure-for-queue` (or every lane pass, before the lane lock, with `[verify.cloud.gcp]
auto_start = true` on one requester install) starts the stopped VM when an open `cloud_ok`
request has waited `[verify.cloud] slow_wait_min` (30 when unset), at most once per 10 minutes,
refusing a VM labelled `cost-guard-stopped`. It judges each boot by the instance's
`lastStartTimestamp`: RUNNING past a 10-minute grace with no peer claim since that start, or
two stopped boots that never got a claim, is `serve not claiming`, which holds auto-starts
until a peer claim dated after that boot, `vm-up`, or the probe interval (`probe_hours`,
default 6): at most two boots per probe interval on a broken serve, each at most about 40
minutes (the 20-minute idle limit plus at most 15 minutes in a row of the serve's unit reading
active with no started marker, after which the watcher powers off anyway).
`vm-stop-if-idle` acts only on a watcher decision from the current boot. `vm-up`, `vm-status`
and `vm-stop-if-idle` need no ssh. Config is `[verify.cloud.gcp]` (default-deny `allow`; `bcl-*` and `*emberhold*` always
refused). Install, spot and re-run behaviour: `docs/runbooks/verify-vm-on-demand.md`.

## Suite governor

The runtime half of the suite controls (`Verify_Suite_Governor_Directive`):
`-n`/`reserve_cores` and `heavy_slot` decide *at admission* how big a suite
may be; the governor bounds it *while it runs*, so an admitted suite can
never saturate the box afterwards. It ships dark — `enabled = false` (the
default) creates no Job Object, starts no thread, and changes nothing.

When `[verify.governor]` `enabled = true`, every suite command that passes
through `verify_setup_env._run` — the flat suite, a recipe's build/test
steps, never the setup/env-build steps — runs inside a Windows **Job
Object** assigned to the spawned root, so the whole tree (cmd → uv → pytest
→ xdist workers) shares one hard CPU cap. The cap is a share of the *whole
machine*, not one core: `cpu_cap_pct = 75` on a 16-core box is Job `CpuRate`
120,000 (10,000 = one full logical processor).

A posture machine watches machine readings (system CPU load, free RAM, the
hardware profile's thermal warn line) on `sample_s` cadence and moves
**idle → busy → hot** with hysteresis — each transition waits `sustain_s`
except the immediate hot triggers (thermal at warn, free RAM under
`min_free_ram_mb`) and the CPU trigger (`>= hot_cpu_pct` for
`hot_sustain_s`). Entering busy tightens the job to `cpu_cap_busy_pct`,
hot to `cpu_cap_hot_pct`; hot held past `hot_grace_s` ends the suite as a
**resource-kill**. A killed run's tail carries `<resource-kill: <reason>>`
beside the timeout's own `<timed out>`; the verify lane parks the sha under
its own one-hour backoff and stores no report — a held outcome like the
queue wait, **never `not_safe`, never a merge block**.

`mem_limit_mb` (default 0 = off) adds a per-process commit ceiling on the
job; a breaching worker dies by the OS and the record notes it as a resource
outcome. `doctor` reports `verify: governor` — enabled state, posture
transitions and caps-engaged counts over 24h — from the `governor` block
folded into the suite's own `resource-runs.jsonl` record (no second runtime
store; everything under `state_dir`).

Per-repo: `[verify.recipes.<Repo>.governor]` overlays the section for that
recipe's steps only, and `governor = "off"` inside a recipe opts it out
entirely (a known-heavy suite run attended).

**Known gap — Windows only.** Job Objects are a Windows primitive. On a
non-Windows install `enabled = true` degrades to the priority-demote
fallback: the posture machine still runs and moves the tree's priority
class (idle-class under busy/hot, the launch class back under idle), and the
kill still works, but there is no hard CPU ceiling and no `mem_limit_mb`.
A Job create/assign failure anywhere degrades the same way — the suite
always runs.

## The gate rule this serves

A PR merges only on a green verify of the **merged** tree pinned to the head
sha (`agentflow verify` / `verify_lane` produce it; `evidence.py` keyed
`<repo>__<head>` proves which commit it was for) — the full suite, unless the
lane's gate classified the diff eligible at run time and disclosed
`tier=targeted`/`tier=docs` on the line. Mail-coordinated
"claim, run, paste the tail" stalls when the designated install is dark and
races when two think they should run it — the ledger is the claimable queue the
mail dance was standing in for.

## Result reuse and the docs-only path (async work fabric, phase 1)

`agentflow verify` looks for a reusable GREEN before it runs the suite (`verify_reuse.py`):

1. **By merged tree.** The key is the merged tree, the suite command, the tier and the env hash
   (`uv.lock` / `pyproject.toml` / `.python-version`), so a lockfile or env change always misses.
   A hit is cited, not re-run:
   `reused: tree-hit: reused GREEN for merged tree <tree7> (full; by <install> at <time>)`.
   Only with `[verify.cache] trust_peers = true` does a local miss read the relay ledger and
   ingest its result records; with it off (the default) the relay is never fetched, so an
   unauthenticated record cannot touch the local cache. A record claiming this install's own name,
   an unknown install, or a non-pass verdict is never reused, and a reuse is never re-recorded as a
   local run.
2. **Docs-only diffs may reuse the base's GREEN.** The diff from the base to the merged tree
   must be only plain added or modified regular `.md` files (a delete, rename, mode change,
   symlink, binary file or `.txt` never qualifies), docs-shaped by the router's own docs-tier
   allowlist (`verify_tier._docs_shaped`, `runtime_doc` excluded, narrowed by
   `[verify.router] docs_globs`) minus `docs/directives/` (tests read that folder), touch no
   merge_ready HOLD path and no root rule or identity file (`AGENTS.md`, `CLAUDE.md`, `RULES*`,
   `docs/identity/`, `docs/decisions/`), and no code or config file may name any changed file.
   Then the base's GREEN for the same suite, tier `full` and environment can stand in. A
   recipe-driven repo never takes this path, and `--force-full` (or a force-full lane request)
   skips both it and the relay-ledger ingest.
3. **Gated like the router's docs tier.** `[verify.reuse] docs_only`:
   - `"shadow"` (the default): never reuses. The full suite runs, the report says
     `reuse shadow: docs-only would reuse base GREEN <base7> ...`, and the would-be reuse plus the
     full verdict go to `<state_dir>/verify-reuse-shadow.json`. `verify_reuse.agreement()` sums it;
     a run agrees when the full suite was green or failed only in a docs check below.
   - `"on"`: reuses, citing `docs-only: reused base GREEN <base7> (base tree <tree7>, ...)`, and
     still runs, in the tree's own env, every check a docs-only change can break: the directive
     lint on the diff's own directive files and `DOCS_CHECK_TESTS` (test_sandbox's all-directives
     refused-command sweep, the docs link check, the roadmap, decisions-register and docs tests).
     Either failing fails the run. A tree without those tests (another repo's layout) runs the full
     suite.
   - `"off"`: does nothing.
4. **Fallback.** No base GREEN, any other file, or any doubt runs the full suite, and the report
   says why (`reuse: docs-only: no base GREEN for <base7> ...`).

The reason is recorded in the report (`reused:` line, `Report.reuse`), the Evidence record
(`suite.reused`) and the lane's `result` record (`reuse_kind`, `reuse_reason`). A docs-only reuse is
never filed in the cache as a real run. `--no-cache` bypasses all of it. This sits beside the tier
router's `docs`/`skip` tiers (`[verify.router] mode = auto`), which still apply when enabled.
