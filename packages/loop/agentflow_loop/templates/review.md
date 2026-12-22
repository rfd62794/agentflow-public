# {title}

Drafted from the `{kind}` template on {date}. A review directive dispatches no code
work: it reads `{from_ref}` and reports. Every `FILL:` block below is judgment
content the author writes by hand.

## 1. Why this exists

{why_this_exists}

## 2. Scope

The diff and directive of `{from_ref}` in `{repo}`. Read-only: the findings land in
the Report section, not in the tree.

{scope}

## 3. The work

Review `{from_ref}`: read the directive it answers, read its full diff against the
base, and run its declared verification only when it is cheap and safe. Write each
finding with a severity (blocker / nit / note) and end with one verdict -
merge-ready or needs-work - in the Report. Change nothing.

{the_work}

## 4. What NOT to do

{what_not_to_do}

## Forbidden Actions

- Never push, merge, rebase or commit anything - a review writes no code.
- Never approve or requeue the reviewed directive's queue row.
- Never install packages or otherwise change the environment.
- Never touch a protected repo.
{forbidden_actions}

## Required from User

Approve or reject (`Queued` -> `Approved`); the verdict is advisory and the merge
call stays yours.
{required_from_user}

## 5. Verification

A review run changes no code, so there is no suite to run: the deliverable is the
Report section. When the reviewed branch's own suite was run, paste its tail.

{verification}

## 6. Completion criteria

1. Every finding sits in the Report with a severity, and the verdict
   (merge-ready / needs-work) names the evidence behind it.
{completion_criteria}

## 7. Report

The findings (severity-tagged), the verdict, and a Follow-ups line naming anything
found but out of scope - or `none`.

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
