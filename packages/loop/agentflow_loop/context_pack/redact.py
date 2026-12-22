"""The shared redactor (spec 8): pure `scan`/`redact`, reused by proposal
writes, handoff writes and the final serve step - defence in depth, a clean
store is re-scanned before it leaves.

The shapes mirror the repo's existing credential test,
`directive_lint_checks._is_credential_shaped`, rather than the deliberately
loose `silver._SECRET_RE` (which flags the bare word "token" in prose - this
module must not, spec 2). The same two carve-outs apply: a `*_KEY` save-slot
identifier passes `_benign_storage_value`, and a digit-free dotted name is a
keyword argument in prose about code, not a credential. A `Hit` names the
pattern and the span, never the value; `redact` swaps each span for
`silver.REDACTED`."""

from __future__ import annotations

import re
from dataclasses import dataclass

from agentflow_loop import silver
from agentflow_loop.directive_lint_rules import _benign_storage_value


@dataclass(frozen=True)
class Hit:
    """Where a secret-shaped span sits and which shape matched it. The value
    itself is never carried, logged or returned."""
    pattern: str
    start: int
    end: int


# The known-prefix family, same shapes and length floors as the lint check:
# a bare `ghp_`/`sk-` in prose is not a credential, only prefix + 20 (or the
# documented 16/34) token characters is. The PR-813 round-3 additions carry
# a `(?<![\w-])` lookbehind so a prefix hiding inside a longer word -
# `ask-proj-...`, `sloughs_...`, `keyJson...` - never fires, and ASIA's
# `(?![0-9A-Z])` tail asks for the whole 20-char key, not a longer prose
# run (ASIA2026CONF...). None needs a name:/= hint - the shape alone is
# distinctive enough (a bare eyJ.-.- JWT, an ASIA temp key).
_PREFIX_PATTERNS = (
    ("ghp-token", re.compile(r"ghp_[a-zA-Z0-9_-]{20,}")),
    ("gho-token", re.compile(r"gho_[a-zA-Z0-9_-]{20,}")),
    # ghu_/ghs_/ghr_/ght_ - user/server/refresh/other GitHub token classes;
    # ghp_/gho_ above already claim their own spans.
    ("gh-token", re.compile(r"(?<![\w-])gh[urst]_[a-zA-Z0-9_-]{20,}")),
    ("github-pat", re.compile(r"github_pat_[a-zA-Z0-9_-]{20,}")),
    ("sk-ant-token", re.compile(r"sk-ant-[a-zA-Z0-9_-]{20,}")),
    # sk-proj-/sk-svcacct-/sk-admin-: the hyphen inside the key defeats the
    # alnum-only sk- rule below.
    ("sk-openai-token", re.compile(
        r"(?<![\w-])sk-(?:proj|svcacct|admin)-[a-zA-Z0-9_-]{20,}")),
    ("sk-token", re.compile(r"sk-[a-zA-Z0-9]{20,}")),
    # Slack's xoxa/xoxr/xoxs classes beside the xoxb/xoxp already covered;
    # token bodies carry hyphens between segments (xoxb-1234-5678-...).
    ("xox-token", re.compile(r"xox[abprs]-[a-zA-Z0-9-]{20,}")),
    ("aws-access-key", re.compile(r"AKIA[a-zA-Z0-9]{16,}")),
    ("aws-temp-key", re.compile(r"(?<![0-9A-Za-z])ASIA[0-9A-Z]{16}(?![0-9A-Z])")),
    ("google-api-key", re.compile(r"AIza[\w-]{34,}")),
    # A bare JWT: eyJ + three >=10-char base64url segments - the structure
    # itself is the credential.
    ("jwt", re.compile(
        r"(?<![\w-])eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}"
        r"\.[A-Za-z0-9_-]{10,}")),
)

# NAME = value with a 16+-char value; the variable name is keyword-terminal so
# a regex name like `_SECRET_RE =` does not read as a secret assignment. The
# value is group 2 - a hit spans the value, keeping the (harmless) name.
_ASSIGNMENT_RE = re.compile(
    r"\b([A-Za-z0-9_]*(?:KEY|TOKEN|SECRET|PASSWORD|APIKEY"
    r"|AUTH_TOKEN))\s*[:=]\s*"
    r"((?![\<\{\$])[^\s\<\{\$\*]{16,})(?![\>\}\$\*])",
    re.IGNORECASE)

_DOTTED_NAME_RE = re.compile(r"[A-Za-z_][A-Za-z_.]*[`'\",)]*")

_BEARER_RE = re.compile(
    r"Bearer\s+((?![\<\{\$\*])[^\s\<\{\$\*]{16,})(?![\>\}\$\*])",
    re.IGNORECASE)


def _assignment_hits(text: str) -> list[Hit]:
    out = []
    for match in _ASSIGNMENT_RE.finditer(text):
        name, raw = match.group(1), match.group(2)
        value = raw.strip("'`\";,)]}")
        # `*_KEY = 'snake_name'` save-slot identifiers pass only when the value
        # is itself benign - the same heuristic the lint check applies.
        if name.upper().endswith("KEY") and _benign_storage_value(value):
            continue
        # `read_secret=doctor.read_secret`: a digit-free dotted name is a
        # keyword argument in prose, not a credential.
        if _DOTTED_NAME_RE.fullmatch(raw) and "." in raw:
            continue
        out.append(Hit("secret-assignment", *match.span(2)))
    return out


def scan(text: str) -> list[Hit]:
    """Every secret-shaped span in `text`, sorted by position. Pattern name
    and span only - the matched value never leaves this function."""
    hits = [Hit(name, m.start(), m.end())
            for name, pattern in _PREFIX_PATTERNS
            for m in pattern.finditer(text)]
    hits += _assignment_hits(text)
    hits += [Hit("bearer", m.start(1), m.end(1)) for m in _BEARER_RE.finditer(text)]
    hits.sort(key=lambda h: (h.start, h.end))
    return hits


def redact(text: str) -> str:
    """`text` with every scanned span replaced by `[redacted]`. Overlapping
    hits (a token inside an assignment value) collapse onto the first span."""
    hits = scan(text)
    if not hits:
        return text
    out, cursor = [], 0
    for hit in hits:
        if hit.start < cursor:
            continue                          # inside a span already replaced
        out.append(text[cursor:hit.start])
        out.append(silver.REDACTED)
        cursor = hit.end
    out.append(text[cursor:])
    return "".join(out)
