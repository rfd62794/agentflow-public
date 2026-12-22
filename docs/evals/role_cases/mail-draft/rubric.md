# Rubric: mail-draft

Five binary checks, all mechanical (eval_role_cases.py); a draft passes when every
check is True. Each case supplies the parameters in its `rubric` field.

| # | Check | Passes when |
|---|-------|-------------|
| 1 | `length` | word count inside `[min_words, max_words]` - the draft is tighter than the source but not gutted |
| 2 | `required` | every `terms` string appears (case-insensitive): the facts a rewrite must keep - dates, figures, names the case pins |
| 3 | `banned` | no `terms` string appears: boilerplate ("I hope this email finds you well"), AI disclaimers, marketing filler |
| 4 | `patterns` | every `must` regex matches and no `never` regex matches (search, case-insensitive): no sales patter, no invented structure |
| 5 | `first_line` | the first non-blank line matches `regex`: a draft opens with the greeting or `Subject:`, not throat-clearing |

Checks mirror the role's bar in `docs/superpowers/specs/2026-10-04-eval-matrix.md`
(accepted without rewrite, no refusal on benign text). The ledger join
(`note_sent`) still decides real verdicts; this rubric only sizes the frozen
cases.
