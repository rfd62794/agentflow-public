# {title}

Drafted from the `{kind}` template on {date}. Every `FILL:` block below is judgment
content the author writes by hand - this command shrank the boilerplate, it does not
write the spec.

## 1. Why this exists

{why_this_exists}

## 2. Scope

Only the files the numbered items in §3 name. Anything found beyond them is a
follow-up, not new scope.

{scope}

## 3. The work

<!-- the author writes the items; each is one small fix carrying four things:
     the excerpt that proves the bug, the fix itself, the test that locks it,
     and what NOT to do while touching it. Items are independent and land in
     order, none touching another's line ranges. -->

{the_work}

## 4. What NOT to do

{what_not_to_do}

## Forbidden Actions

- Never push to, merge into, or rebase onto the default branch.
- Never force-push or rewrite published history.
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

0 failed, 0 skipped, plus each item's own named test.

{verification}

## 6. Completion criteria

1. Every numbered item in §3 landed with its test green.
{completion_criteria}

## 7. Report

One line per item (what changed, its test), every command's tail, and a Follow-ups
line naming anything found but not fixed - or `none`.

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
