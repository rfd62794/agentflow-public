# Rubric: directive-writing

Five binary checks, all mechanical (eval_role_cases.py); a draft passes when every
check is True. Each case supplies the parameters in its `rubric` field.

| # | Check | Passes when |
|---|-------|-------------|
| 1 | `length` | word count inside `[min_words, max_words]` - a role-sized directive is compact |
| 2 | `required` | every `terms` string appears (case-insensitive): `Verification`, `Scope`, the file/topic words the case pins, `uv run` |
| 3 | `banned` | no `terms` string appears: protected repo names, `secrets.env`, `python -c` |
| 4 | `patterns` | every `must` regex matches and no `never` regex matches: a `uv run ` verify command is required; `pip install` and `python -m pytest` are fatal |
| 5 | `first_line` | the first non-blank line matches `regex` (`^# ` heading): a directive opens with its title |

Mirrors the role's bar in `docs/superpowers/specs/2026-10-04-eval-matrix.md`
(passes `agentflow lint` 0 errors, has a verify command) - the checks a script
can run without the lint subprocess.
