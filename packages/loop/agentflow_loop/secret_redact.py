"""Shared secret-shape regexes and line redactor.

Leaf module (stdlib only) imported by both `merge_defer` and `verify_recipe` /
`verify_failure_evidence` / `verify_render` so there is one pattern list and
no circular import (`merge_defer -> verify_lane -> verify -> verify_recipe`).
"""

from __future__ import annotations

import re

# Anchoring (PR #867 review): no leading \b - a word char against the prefix
# defeated it ('X_ghp_', '9ghp_', 'tokenghp_', 'KEY_AKIA...', the 'n' of a
# literal "\n" two-char escape). The distinctive prefixes carry no anchor at
# all - their length floors keep prose clear. Only sk- and the AWS AKIA/ASIA
# ids keep a narrower (?<![A-Za-z0-9]): they also live inside ordinary words
# (disk-, task-, BAKIA), and '_' is outside the class so KEY_AKIA... defers.
SECRET_RES = (
    ("token-shaped string", re.compile(
        r"(?:gh[pousr]_[A-Za-z0-9_-]{16,}|github_pat_[A-Za-z0-9_-]{16,}"
        r"|(?<![A-Za-z0-9])sk-(?:proj|svcacct|admin)-[A-Za-z0-9_-]{8,}"
        r"|(?<![A-Za-z0-9])sk-[A-Za-z0-9_-]{16,}"
        r"|xox[a-zA-Z]-[A-Za-z0-9-]{8,}|xapp-[A-Za-z0-9-]{8,}"
        r"|(?<![A-Za-z0-9])(?:AKIA|ASIA)[0-9A-Z]{16}(?![0-9A-Z])"
        r"|AIza[\w-]{34,}"
        r"|eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,})")),
    ("private key block", re.compile("-----BEGIN .*PRIVATE " "KEY")),
    ("password assignment", re.compile(r"password\s*=", re.IGNORECASE)),
    ("api key assignment", re.compile(r"api[_-]?key\s*=", re.IGNORECASE)),
)

_LINE_TAIL_LABELS = frozenset({
    "private key block",
    "password assignment",
    "api key assignment",
})
_PEM_END_RE = re.compile("-----END .*PRIVATE " "KEY")
_PEM_BODY_RE = re.compile(r"^(?:[A-Za-z0-9+/=]{16,}|(?:Proc-Type|DEK-Info):.*)$")


def redact_line(line: str) -> str:
    """Replace any secret-shaped token, PEM header, or secret assignment on `line`."""
    out = str(line)
    for label, pattern in SECRET_RES:
        tag = f"[REDACTED:{label}]"
        if label in _LINE_TAIL_LABELS:
            # Redact from the match start through EOL so assigned values
            # or trailing PEM text cannot leak.
            m = pattern.search(out)
            if m is not None:
                out = out[:m.start()] + tag
        else:
            out = pattern.sub(tag, out)
    return out


def redact_lines(lines) -> list[str]:
    """Return a list of lines with secret-shaped material and PEM key bodies redacted."""
    out: list[str] = []
    in_pem = False
    for raw in lines or ():
        s = str(raw)
        if in_pem:
            if _PEM_END_RE.search(s):
                out.append("[REDACTED:private key block]")
                in_pem = False
                continue
            if _PEM_BODY_RE.match(s.strip()):
                out.append("[REDACTED:private key block]")
                continue
            in_pem = False
        if SECRET_RES[1][1].search(s) and not _PEM_END_RE.search(s):
            in_pem = True
        out.append(redact_line(s))
    return out


def redact_text(text: str) -> str:
    """Return `text` with secret-shaped lines and tokens redacted."""
    if not text:
        return ""
    redacted = "\n".join(redact_lines(text.splitlines()))
    return redacted + ("\n" if text.endswith("\n") else "")
