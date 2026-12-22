# {title}

Drafted from the `{kind}` template on {date}. Every `FILL:` block below is judgment
content the author writes by hand - this command shrank the boilerplate, it does not
write the spec.

## 1. Why this exists

{why_this_exists}

## 2. Scope

The stalled branch `{from_ref}` in repo `{repo}`, its diff against the base, its
directive file and its run record. Read-only over everything else.

{scope}

## 3. The work

Assess `{from_ref}`: read its diff against the base, run its suite in the worktree,
and check whether its directive's completion criteria are actually met. Recommend
exactly one outcome and name the evidence behind it:

- **merge** - the work is done and green; name the commits and the suite tail.
- **requeue** - the work is real but unfinished or dead; name what must change so the
  next run survives.
- **discard** - the branch is wrong, superseded or unsalvageable; name why.

{the_work}

## 4. What NOT to do

{what_not_to_do}

## Forbidden Actions

- Never push to, merge into, or rebase onto the default branch.
- Never merge, delete or force-push `{from_ref}` itself - this run recommends the
  outcome; the act is Robert's.
- Never install packages or otherwise change the environment.
- Never touch a protected repo.
{forbidden_actions}

## Required from User

Approve or reject (`Queued` -> `Approved`); the merge/requeue/discard call itself
stays yours - this directive only recommends.
{required_from_user}

## 5. Verification

```text
uv run pytest -q -rfEs
```

(run inside `{from_ref}`'s worktree, against the branch as it stands)

{verification}

## 6. Completion criteria

1. One recommendation for `{from_ref}` - merge, requeue or discard - backed by the
   diff, the suite tail and the directive's own criteria.
{completion_criteria}

## 7. Report

The verdict, the evidence behind it (diff summary, suite tail, criteria state), and
a Follow-ups line naming anything found but not fixed - or `none`.

## Sandbox needs

- Exec(uv run pytest)

<!-- queue:start -->
## Queue

| Field | Value |
|---|---|
| Status | Draft |
| Assigned to | {assigned_to} |
| Branch | - |
| Base branch | - |
| Model | {model} |

**Status log**
- {date} · {actor} · none → Draft — rendered from the {kind} template (--from {from_ref})
<!-- queue:end -->
