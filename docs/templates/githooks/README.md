# The golden-path pre-push hook

Robert's rule is local CI only, never GitHub Actions. A repo's checks run in a pre-push hook,
and this is the one template every repo uses.

```
agentflow hooks install --repo <checkout> --check "uv run pytest -q"
agentflow hooks show --repo <checkout>
```

`install` does four things:
- copies `pre-push` to `<checkout>/.githooks/pre-push` (commit it with the repo);
- sets `core.hooksPath = .githooks`;
- records the check command as `agentflow.check` in the repo's git config;
- records the docs-only patterns as `agentflow.docsOnly`, when you pass `--docs-only`.

It never replaces a different hook without `--force`, and with `--force` it keeps the old one as
`pre-push.bak`.

What the hook does on each push:

- **The check.** It runs `agentflow.check`. If that isn't set, it runs `scripts/check.ps1`
  (PowerShell) or `scripts/check.sh`. If none of those exist, nothing runs. A failing check
  blocks the push. `git push --no-verify` skips the hook once.
- **The docs-only skip.** When every path in the pushed range is docs, the check is skipped.
  By default that means paths under `docs/` and top-level `*.md` files. That covers the queue's
  bookkeeping commits, notes and READMEs. A new branch is judged by what it adds over the
  branch it forked from. Change the patterns with
  `git config agentflow.docsOnly "docs/ *.md CHANGELOG"`. Each space-separated entry is one of:
  - `dir/`, a directory prefix;
  - `*.ext`, a top-level extension;
  - a single file name.

- **Affected tests only.** With `agentflow.selector` and `agentflow.affectedCheck` both set,
  a code push runs only the tests the change can reach (docs/NARROW_TESTING.md). The hook
  writes every path the pushed branches change since they forked from `origin/HEAD` (else
  `origin/main`) to a file, names it in `AGENTFLOW_CHANGED_FILES`, and runs the selector.
  Exit 0 runs `affectedCheck` with the selector's output lines as arguments, 20 skips, and 10
  or anything else runs the full check. So does an unknown fork point or a half-set config.
  AgentFlow's selector is `agentflow_loop.affected_tests`:
  `git config agentflow.selector 'uv run python -m agentflow_loop.affected_tests --files-from "$AGENTFLOW_CHANGED_FILES"'`
  and `git config agentflow.affectedCheck "uv run pytest -q -p no:cacheprovider"`.
  Merges still run the full suite: the verify lane never reads these settings.

Why: RFDGameStudio's suite takes 5 minutes, so two queue writes serialised for over 4 minutes
each (laptop relay #40, 2026-09-24). RFDGameStudio's own hook added the docs-only skip in its
PR #29. This template is the same idea, made generic. The harness side of that fix (a queue
write pushes only on a claim, and the rest batch to the flow beat) is AgentFlow #147.

## The live-checkout guard

`reference-transaction` is a second template, installed beside `pre-push` by `agentflow hooks
install` and on its own by:

```
agentflow hooks guard --repo <checkout>
```

It keeps the checkout it is installed in on `main` or `master`: a `git checkout`/`git switch`
that would put the primary worktree on another branch is refused, with a hint to use a worktree instead.
It fires only in the primary worktree (linked worktrees live on their own branches), lets
`git worktree add` through while the new worktree's `initializing` lock is fresh (younger
than ten minutes), treats an older one as dead-worktree wreckage, and ignores detached
HEADs (rebase, bisect) - those carry a sha, not a branch ref.

The override is `AGENTFLOW_ALLOW_LIVE_BRANCH=1` on the command that must get through. Never set
it unless Robert says so - the guard exists because written rules did not hold.

`agentflow doctor` reports a checkout off `main`/`master`, a missing guard, and
stale `initializing` worktree locks (the `live_checkout_checks` rows).

**What belongs in the check.** The pre-push check should only ask whether *this change* is
sound: lint, types, tests. Assertions about repo state, such as "this branch is up to date with
origin/main" or "the working tree is clean", belong on main or in a scheduled job. On a directive
branch they fail the moment main moves, and the queue writes to main every few minutes.
RFDGameStudio learned this the hard way: such a test failed every hook run on a directive branch,
cost three pushes and one Devin run, and was fixed in Studio PR #32 by skipping it off main.
