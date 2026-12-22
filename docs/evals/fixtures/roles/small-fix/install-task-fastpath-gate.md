# Small fix: install-task must not refuse because of the fastpath checks it is about to satisfy

## Why this exists

`agentflow install-task collective` prints `doctor has failures; fix them first` and exits 1
on a fresh install, because `doctor.checks()` reports the fastpath rows as failures: the
"AgentFlow Collective" scheduled task is not registered (it is the very task being
installed) and the peer installs' fast paths are unreachable until setup finishes. The gate in
`install_task.main()` already exempts doctor rows whose message starts with `memory` for the
same reason (a service that lives elsewhere or is being installed right now).

## Scope

`packages/loop/agentflow_loop/install_task.py`, `main()` only: extend the existing exemption
so rows whose message starts with `fastpath` are skipped by the gate exactly as `memory` rows
are. Every other doctor failure must still block the install.

## What NOT to do

- Do not change `doctor.checks()`, `doctor.severity()` or any doctor rule.
- Do not remove the gate or weaken it for any other message prefix.

## Verification

```
uv run pytest -q packages/loop/tests_loop/test_doctor.py
```
Expected: 0 failed. Tests must show a fastpath failure no longer blocks `install_task.main`,
and that an unrelated failure still does.
