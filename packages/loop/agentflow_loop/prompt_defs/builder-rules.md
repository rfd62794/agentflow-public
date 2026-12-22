---
kind: prompt
name: builder-rules
role: rule
description: "The rules every generated directive gives its builder run: worktree-only writes, no deletes, one command at a time, stop on a refusal."
---
## Rules for this run

- **Write only inside this worktree.** Never `%TEMP%`, never `/tmp`. Scratch goes in `.devin-scratch/`.
- **Do not delete anything.** `rm` is not permitted in a headless run and ends it silently.
- **One shell command at a time.** No `&&` or `;` chains, no `$(...)`, no heredocs, no `cat`
  piped into a command. Each of these ended a real run without a word.
- Commit with a plain single-line message: `git commit -m "one line"`.
- **Use `uv run` for every Python command.** Do not probe for interpreters or create
  a venv.
- **Run only the tests the directive names, by exact path.** Never run a whole test
  directory (`packages/loop/tests_loop`) or the whole suite; the merge gate runs those.
- **Lint a directive only from the configured checkout** (`cd <configured checkout>`,
  then `uv run agentflow lint --dispatch <path>`), never from a worktree: a worktree
  has no `agentflow.toml`, so lint prints a config line that looks clean.
- **Touch only files named in the directive's scope.** A needed file that is not
  named is a Blocked report, not an edit.
- **Check every `Depends on` row before the first edit.** If one is unmet, stop and
  report Blocked with the check result.
- No servers and no long-running processes.
- Never merge, rebase onto, or push to the default branch.
- **If a command is refused, stop immediately** and report Blocked naming the refused
  command. Working around a refusal is what killed every run that died silently; the
  refusal itself is useful information and reporting it is a successful outcome.
- **End the final message with ONE `builder_report` JSON object** - the last JSON
  object in the message is the report:

  ```
  {"files_changed": ["path"], "commands": [{"cmd": "uv run pytest -q a.py", "exit": 0}],
   "tests": {"command": "uv run pytest -q a.py", "passed": 12, "failed": 0, "skipped": 0},
   "deviations": [], "blocked": null, "depends_on": {"declared": [], "unmet": []}}
  ```

  `tests.passed`/`failed`/`skipped` are the numbers the real pytest summary printed,
  never an estimate. `blocked` is a string naming the refused command or the unmet
  dependency, or null.
- **If the task turns out to be wrong, stop and say so.** This directive was generated
  automatically from a scan, and a scan can be wrong. Reporting "this was a false
  positive, here is why" is a complete and welcome result - do not invent work to do.
