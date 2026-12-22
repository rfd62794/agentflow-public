# {title}

Drafted from the `{kind}` template on {date}. Every `FILL:` block below is judgment
content the author writes by hand - this command shrank the boilerplate, it does not
write the spec.

## 1. Why this exists

{why_this_exists}

## 2. Scope

The tests the `{from_ref}` run in `{repo}` reported as skipped, and only the modules
those tests cover.

{scope}

## 3. The work

A run on `{from_ref}` finished with skips where there should be none. For each
skipped test: either make it a real test that runs and passes, or give it a skip
marker naming the reason it cannot run here. No skip stays unexplained, and no test
is deleted to make the count green.

{the_work}

## 4. What NOT to do

{what_not_to_do}

## Forbidden Actions

- Never push to, merge into, or rebase onto the default branch.
- Never force-push or rewrite published history.
- Never delete or neutralize a test to hide a skip.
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

0 failed, and 0 skipped except the markers this work justified in writing.

{verification}

## 6. Completion criteria

1. Every test the `{from_ref}` run skipped now either runs and passes or carries a
   named reason, and the suite reports the count plainly.
{completion_criteria}

## 7. Report

Each formerly-skipped test and what happened to it (fixed, or the marker's reason),
the suite tail, and a Follow-ups line - or `none`.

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
