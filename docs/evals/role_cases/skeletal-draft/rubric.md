# Rubric: skeletal-draft

Five binary checks, all mechanical (eval_role_cases.py); a draft passes when every
check is True. Each case supplies the parameters in its `rubric` field.

| # | Check | Passes when |
|---|-------|-------------|
| 1 | `length` | word count inside `[min_words, max_words]` - a skeletal fix directive is short but complete |
| 2 | `required` | every `terms` string appears (case-insensitive): the death signature and the fix words the case pins |
| 3 | `banned` | no `terms` string appears: protected repo names, `secrets.env`, anything a queue-visible file must not name |
| 4 | `patterns` | every `must` regex matches and no `never` regex matches: a numbered/bulleted step list is required, a credential-shaped line is fatal |
| 5 | `first_line` | the first non-blank line matches `regex` (`^# ` heading): the draft opens with a clean title |

The emit shape is `free_ramp_emit.SKELETAL_PROMPT`: one-line cause, fix steps,
clean title, advisory until a human queues it.
