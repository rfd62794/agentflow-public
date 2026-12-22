# Small fix: a review-clone ref or account must never be parsed as a git/gh option

## Why this exists

`review_clone.clone(settings, owner_repo, ref, *, account=None)` takes `ref` and `account`
from a mailbox request written by another install's agent. Both land in argv as positionals:
`gh auth token --user <account>` and `git fetch --depth 1 origin <ref>`. A value that starts
with `-` (for example `--upload-pack=...`) is parsed by git or gh as an option, so a request
can change what command runs. The completion criterion for the clone lane says no value from
the request may change which command runs or what it does.

## Scope

`packages/loop/agentflow_loop/review_clone.py`, function `clone()` only:

1. After the protected-repo check and before the `gh auth token` call, refuse any `ref` or
   `account` whose value starts with `-`, returning `{"error": "refusing <label> starting with
   '-': <value!r>"}` where `<label>` is `ref` or `account`.
2. In the `git fetch --depth 1 origin <ref>` call, pass `--` before the ref so a positional
   can never be read as an option.

## What NOT to do

- Do not change any other command, message or return shape in the module.
- Do not touch `_run`, `_fail`, or the staging directory handling.

## Verification

```
uv run pytest -q packages/loop/tests_loop/test_review_clone.py
```
Expected: 0 failed. A new test must show that a ref starting with `-` is refused before any
subprocess runs, and that a normal fetch's argv contains `--` before the ref.
