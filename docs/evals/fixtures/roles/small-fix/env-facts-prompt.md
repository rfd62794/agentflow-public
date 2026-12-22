# Small fix: tell dispatched agents the environment is ready, before the probe rule

## Why this exists

Dispatched runs keep dying on the first tool call: the agent "confirms the toolchain" with
`pip show <pkg>`, `pip list`, or `python -c "import x; print(x.__version__)"`, the sandbox
refuses the call because it needs confirmation, and the run ends before any work. The
prompt already carries a PROBE_RULE about compound commands, but nothing tells the agent that
the environment is ALREADY set up and that probing is what kills it.

## Scope

1. `packages/queue/directive_queue_mcp/runner.py` — a new module constant `ENVIRONMENT_FACTS`
   (a single sentence-paragraph string, same style as `NO_SERVERS_RULE` and `PROBE_RULE`),
   inserted in `build_prompt()`'s rule list immediately BEFORE `PROBE_RULE` and after
   `NO_SERVERS_RULE`. It must state: the repo's Python (3.12, via uv) and every dependency in
   its lock file are already installed in this worktree; do not check versions or installed
   packages (`pip show`, `pip list`, `python -c`, `import x; print(x.__version__)`) because they
   are refused and the run ends; the ONE allowed check is `uv run python --version`;
   otherwise start the directive's work.
2. `packages/loop/agentflow_loop/eval_run.py` — `PREAMBLE` gets the same constant, imported
   from `directive_queue_mcp.runner`, between `NO_SERVERS_RULE` and `PROBE_RULE`.

## What NOT to do

- Do not change `PROBE_RULE`, `NO_SERVERS_RULE`, `ONE_COMMAND_RULE`, `TEST_RUNNER_RULE` or
  `SUBTASKS_RULE`.
- The Tobor prompt (`build_prompt(..., branch=None)`) carries no branch rules; it must not
  gain `ENVIRONMENT_FACTS`.
- Do not touch tests other than to add the ones that pin this behaviour.

## Verification

```
uv run pytest -q packages/queue/tests_queue/test_runner.py packages/loop/tests_loop/test_eval_run.py
```
Expected: 0 failed. Tests must assert the constant's key phrases are present in a devin
prompt and in `PREAMBLE`, that it appears BEFORE the "READ FIRST - the #1 cause of a dead run"
text, and that the Tobor prompt does not contain it.
