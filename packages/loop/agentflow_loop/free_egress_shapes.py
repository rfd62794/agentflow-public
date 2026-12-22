"""The egress-only token shapes free_shadow_scrub.egress adds on top of
scrub.scrub_text - centralised here so the provider boundary
(free_egress -> client.ask) and the shadow replay's input scrub read one
list, never two.

SHAPES is a tuple of (compiled regex, re.sub replacement) pairs applied in
order. The second-round review named four shapes scrub_text still missed:
bare `basic <b64>` credentials (an Authorization header's basic token away
from the header word), email addresses (PII, masked to [email]), curl
`-u`/`--user` arguments (the credential is the flag's value, not a
key=value pair), and standalone hex/base64 blobs (private keys, session
tokens with no marker prefix).

The blob rules are deliberately conservative: a run of >=64 hex chars is a
secret shape (git SHAs stop at 40, so those stay), and base64-ish blobs
need >=40 chars with a digit, a letter and at least one non-hex character -
a pure-hex run is the hex rule's job, and a long prose word never reaches
40. Boundary lookarounds on both keep them off glued text and paths.
"""

from __future__ import annotations

import re

_MASK = "[redacted]"

#: `basic <b64>` with or without a preceding `Authorization:` - scrub_text's
#: header rule only fires when a credential-hinted name ends the line part;
#: a bare `basic dXN...` in a log tail is the same credential.
_BASIC_RE = re.compile(r"(?i)\bbasic[ \t]+[A-Za-z0-9+/=]{12,}")

#: Email addresses are PII leaving the machine - masked to [email], not
#: [redacted], so a scrubbed prompt still reads as "an address was here".
#: Linear by construction: the lookbehind starts a match only at the head of
#: a local-part run, and the local part, each label and the label count are
#: all length-bounded, so a 50k-char `a.a.a.` run cannot go quadratic.
_EMAIL_RE = re.compile(
    r"(?<![\w.%+-])[A-Za-z0-9._%+-]{1,64}@"
    r"[A-Za-z0-9-]{1,63}(?:\.[A-Za-z0-9-]{1,63}){0,7}\.[A-Za-z]{2,24}\b")

#: `curl -u user:pass` / `curl --user user:pass` (quoted or bare) - the
#: credential is the flag's argument, so the replacement keeps the flag and
#: drops the argument. The `curl ` prefix is required: `-u x:y` elsewhere is
#: not a curl credential; `(?![-\w])` keeps `--user-agent` out. The gap between
#: `curl` and the flag is bounded (300 chars) so repeated `curl ` cannot scan
#: to end-of-line from every start (quadratic).
_CURL_USER_RE = re.compile(
    r"(?i)(\bcurl\b[^\r\n]{0,300}?[ \t](?:--user|-u)(?![-\w])[ \t]*=?[ \t]*)"
    r"(\"[^\"\r\n]*\"|'[^'\r\n]*'|[^\s'\"]+)")

#: A standalone run of >=64 hex chars: a SHA-256-length-or-longer blob is a
#: key/token shape, while the 40-char git SHA and any glued word stay. The
#: lookarounds bound the run to non-word characters so `x<64hex>` is one
#: token the rule does not claim.
_HEX_RE = re.compile(r"(?<![\w])[0-9a-fA-F]{64,}(?![\w])")

#: A standalone base64-ish run >=40 chars: the covers for JWT fragments
#: without dots, opaque API tokens and key material with no marker prefix.
#: The exclusion set on the boundaries (`\w` plus : . / \ + = _ -) keeps
#: assignment values to the generic rule and file paths and URLs out
#: entirely. The mask itself is the callable below: the run must carry a
#: letter and a non-hex character of its own, or a 40-char git SHA would go
#: (the char after the run satisfies an unbounded lookahead - it is not a
#: property of the token).
_B64_RUN_RE = re.compile(
    r"(?<![\w:./\\+=_-])[A-Za-z0-9+=_-]{40,}(?![\w:./\\+=_-])")


def _b64_sub(m: re.Match) -> str:
    tok = m.group(0)
    if not (re.search(r"[A-Za-z]", tok) and re.search(r"[^0-9a-fA-F]", tok)):
        return tok
    # Kebab/snake slugs and branch names are identifiers, not secrets.
    if sum(c in "-_" for c in tok) > 0.3 * len(tok):
        return tok
    has_digit = re.search(r"\d", tok) is not None
    mixed = (re.search(r"[A-Z]", tok) and re.search(r"[a-z]", tok)
             and re.search(r"[+/=]", tok))
    return _MASK if has_digit or mixed else tok


#: (regex, replacement) pairs, applied in order by free_shadow_scrub.egress.
#: A replacement may be a string or a callable taking the match.
SHAPES = (
    (_BASIC_RE, _MASK),
    (_EMAIL_RE, "[email]"),
    (_CURL_USER_RE, r"\g<1>[redacted]"),
    (_HEX_RE, _MASK),
    (_B64_RUN_RE, _b64_sub),
)
