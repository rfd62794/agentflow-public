# Testing

## Background helpers and leaks

Tests never start real background helpers. An autouse guard
(`directive_queue_mcp.testing_guard`, loaded through every package's
conftest) replaces the detached-launch entry points —
`resource_sampler.spawn`, `exitwatch.spawn`, `devin_cli_mcp.launch`
helper argvs, the chrome watchdog's kill/relaunch and the console-hider
spawn — with stubs that record the call and return what the real function
would have returned. Each stubbed launch keeps the exact argv production
built; the `helper_launches` fixture exposes them to tests
(`helper_launches.for_helper("resource_sampler")`), so a test can assert a
sampler was launched with these args without a process ever existing.
A caller-supplied `popen=` (and a `launch_detached` argv that is not a
helper) passes straight through to the real function, so seam-style tests
are unchanged.

- `@pytest.mark.real_helpers` opts a single test back into the real
  functions. Use it only for a test that must see a real process.
- `AGENTFLOW_TEST_LEAKS=warn|fail` selects the leak-detector mode
  (`testing_leaks`). Unset, empty or anything else means `warn`: a leaked
  child process — a descendant of the pytest process, started during the
  test, whose command line names the test's `tmp_path` — is reported with
  pid and command line, terminated (then killed after 3 s) and counted,
  while the test still passes. `fail` additionally errors the test in
  teardown; a session-sweep leak fails the run's exit status. A process
  merely referencing the path but not provably a pytest descendant is
  reported `foreign` and never signalled; an unreadable process list is
  `unknown`, never clean and never a failure.

Every run ends with one summary line:

```
helper guard: 3 background launches stubbed (resource_sampler=3), 0 leaked children (0 reaped, 0 foreign), 0 unknown, mode=warn
```

Fields: stubbed launches by helper name, leaked children found (reaped /
foreign), tests whose process list could not be read, and the active mode.
Under `pytest -n` each worker ships its counters to the controller and the
line prints once.
