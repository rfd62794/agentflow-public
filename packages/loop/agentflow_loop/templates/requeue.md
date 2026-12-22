# {title}

Drafted from the `{kind}` template on {date}. Every `FILL:` block below is judgment
content the author writes by hand - this command shrank the boilerplate, it does not
write the spec.

## 1. Why this exists

{why_this_exists}

## 2. Scope

Whatever `{from_ref}`'s own directive already scoped in `{repo}`. A requeue changes
the run, never the spec.

{scope}

## 3. The work

`{from_ref}`'s previous run died before finishing; the cause is in §1. Do the
directive's work over, in full - route around the cause that killed the last run,
do not simply repeat the same steps. If the same cause blocks you again, stop and
report Blocked naming it rather than working around the sandbox.

{the_work}

## 4. What NOT to do

{what_not_to_do}

## Forbidden Actions

- Never push to, merge into, or rebase onto the default branch.
- Never force-push or rewrite published history.
- Never work around a refused command - report Blocked instead.
- Never install packages or otherwise change the environment.
- Never touch a protected repo.
{forbidden_actions}

## Required from User

Approve or reject (`Queued` -> `Approved`); the run itself needs nothing else.
{required_from_user}

## 5. Verification

```text
uv run pytest -q -rfEs
```

plus whatever the original directive's own Verification section names.

{verification}

## 6. Completion criteria

1. The original directive's work is done to its own completion criteria, and the
   cause that killed the previous run did not recur.
{completion_criteria}

## 7. Report

What the previous run died on, what this run did differently, the work's result with
its verification tail, and a Follow-ups line - or `none`.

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
