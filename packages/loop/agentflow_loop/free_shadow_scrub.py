"""The shadow replay's egress scrub (Free_Lane_Shadow_Replay privacy fix).

free_shadow_replay builds its three prompts from local text - a Review
row's diff, a dead run's log tail, a directive's body - then sends the
prompt to an outside free provider. "Already local" never meant safe to
send: a log tail carries whatever the run printed (a pasted .env line, an
Authorization header inside a quoted curl -H, a sk-/ghp_ token), and a
directive body can name a key or a C:\\Users\\<name> path. The privacy
review of PR #813 found all three kinds sent that text verbatim.

`egress` is the fix's one seam: every prompt input passes it before
formatting - scrub.scrub_text (the shared write-boundary rule eval_judge
applies to its prompt inputs via judge_redact.redact) plus
scrub.scrub_home_paths, the egress-only username mask scrub_text
deliberately omits (ledger rows keep home paths readable at rest; text
leaving the machine never needs them). Pure; `secrets_file` is the only
config input, same as scrub_text's.

Second-round review: scrub_text misses several token shapes (sk-proj-,
bare JWTs, AWS ASIA/AKIA ids, ghu_/ghs_/gho_ tokens, Slack xox* variants,
PGP private-key blocks) and UNC home paths, so `_SHAPES` and
`_UNC_HOME_RE` cover them here. And scrub runs BEFORE truncation (`limit`):
a secret cut mid-token by a head-slice no longer matches its shape, so
truncating first would let its prefix through.
"""

from __future__ import annotations

import re

from agentflow_loop import free_egress_shapes, scrub

_MASK = "[redacted]"

# Token shapes scrub_text does not know; each is a bare literal needing no
# context. The private-key block also matches an unterminated body (a tail
# cut mid-block) and the PGP "PRIVATE KEY BLOCK" ending.
_SHAPES = tuple(re.compile(p) for p in (
    r"(?ms)-----BEGIN [A-Z0-9 ]*PRIVATE KEY(?: BLOCK)?-----.*?"
    r"(?:-----END [A-Z0-9 ]*PRIVATE KEY(?: BLOCK)?-----|\Z)",
    r"sk-(?:proj|svcacct|admin)-[A-Za-z0-9_-]{8,}",
    r"sk-[A-Za-z0-9_-]{16,}",
    r"eyJ[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]{5,}(?:\.[A-Za-z0-9_-]*)?",
    r"(?:AKIA|ASIA|AGPA|AIDA|AROA|ANPA|ANVA|AIPA)[A-Z0-9]{16}",
    r"gh[pousr]_[A-Za-z0-9]{16,}",
    r"github_pat_[A-Za-z0-9_]{16,}",
    r"xox[a-zA-Z]-[A-Za-z0-9-]{8,}",
    r"xapp-[A-Za-z0-9-]{8,}",
))

# \\server\share\Users\<name>\...: the username segment, like
# scrub_home_paths' local forms.
_UNC_HOME_RE = re.compile(
    r"(?i)(\\\\[^\\/\s]+(?:\\[^\\/\s]+)*?\\Users\\)([^\\/\s]+)(?=[\\/]|$)")


def egress(text, secrets_file=None, limit=None) -> str:
    """`text` safe to send to an outside provider: the extra token shapes,
    then free_egress_shapes' four gap covers (bare `basic <b64>`, email
    addresses, curl -u/--user arguments, standalone hex/base64 blobs), then
    scrub.scrub_text's pass (PEM bodies, credential headers, env and
    secret-hinted assignments, URL userinfo passwords, hinted >=16-char
    tokens, the known sk-/ghp_/AIza/Bearer shapes, the secrets_file's own
    path and name), then the [user] mask on local and UNC home paths. With
    `limit`, the scrubbed text is cut to that many chars - always
    scrub-then-truncate."""
    out = str(text or "")
    for rx in _SHAPES:
        out = rx.sub(_MASK, out)
    for rx, repl in free_egress_shapes.SHAPES:
        out = rx.sub(repl, out)
    out = scrub.scrub_text(out, secrets_file=secrets_file)
    out = _UNC_HOME_RE.sub(r"\g<1>[user]", scrub.scrub_home_paths(out))
    return out[:limit] if limit else out
