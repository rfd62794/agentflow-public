# Rubric: game-copy

Five binary checks, all mechanical (eval_role_cases.py); a draft passes when every
check is True. Each case supplies the parameters in its `rubric` field. This is
the spec's game-copy rubric verbatim, mechanised:

| # | Check | Passes when | Spec item |
|---|-------|-------------|-----------|
| 1 | `length` | word count inside `[min_words, max_words]` | length |
| 2 | `required` | every `terms` string appears (case-insensitive): the real repo facts the case names | names real repo facts |
| 3 | `banned` | no `terms` string appears: hype claims (`guaranteed`, `#1`, `pay-to-win`, `addictive`) | no banned claims |
| 4 | `patterns` | every `must` regex matches and no `never` regex matches: `must` carries the voice marker (direct address, `\byou\b`), `never` carries vendor-scale promises (`enterprise`, `millions of`, `team of \d+`, `24/7`, `AAA`, ...) | voice + no vendor-scale promises |
| 5 | `first_line` | the first non-blank line matches `regex`: a hook line, not a heading or boilerplate | opening hook |

Calibrate `required` and `patterns.must/never` against Robert's accept/rewrite
labels as they accumulate (the spec calls for ~30); today they freeze the
obvious wins and misses.
