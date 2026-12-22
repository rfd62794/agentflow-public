# {title}

Drafted from the `{kind}` template on {date}. Every `FILL:` block below is judgment
content the author writes by hand - this command shrank the boilerplate, it does not
write the spec.

## 1. Why this exists

{why_this_exists}

## 2. Scope

Branch `{from_ref}` in repo `{repo}`: bring it level with its base branch's current
tip. Nothing else moves.

{scope}

## 3. The work

Bring `{from_ref}` up to its base: fetch, then take the least invasive path that
works - rebase onto the base tip, merge the base in, or re-cut the branch from the
tip and re-apply the directive's work. Resolve only real conflicts. Run the repo's
own suite and push the branch. Say in the report which path you took and why.

{the_work}

## 4. What NOT to do

{what_not_to_do}

## Forbidden Actions

- Never push to, merge into, or rebase onto the default branch; the work stays on
  `{from_ref}`.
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

{verification}

## 6. Completion criteria

1. `{from_ref}` sits on the base branch's current tip with its own work intact, the
   suite passes, and the branch is pushed.
{completion_criteria}

## 7. Report

Which resync path was taken (rebase / merge / re-cut), conflicts resolved, the
suite tail, and anything found but not fixed - or `none`.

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
