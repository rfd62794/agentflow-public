"""scrub(text): mask the classes a fixture or report must never carry
(Mailbox_Evals_Directive). Idempotent - a placeholder never re-matches a rule.
A message that mentions money drops wholesale: no finance text is kept at all.
"""

from __future__ import annotations

import re

_SEALED_BLOCK = re.compile(r"-----BEGIN [^-]*-----.*?-----END [^-]*-----", re.S)
_SEALED = re.compile(r"\bsealed:\s*\S+", re.I)
_IDFIELD = re.compile(r"""(?<!\w)(["']?)(sig|sigkey|mid)(\1\s*[:=]\s*)["']?[^\s"',}]+["']?""", re.I)
_EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
_IPV4 = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b")
_IPV6 = re.compile(r"\b(?:[0-9a-fA-F]{0,4}:){2,7}[0-9a-fA-F]{0,4}\b")
_TOKEN = re.compile(r"\b[A-Za-z0-9_-]{32,}\b")
_FINANCE = re.compile(r"\$\s?\d|\bsalary\b|\binvoice\b|\bbank(?:ing)?\b"
                      r"|\btax(?:es)?\b|account\s*(?:number|no\.?|#)", re.I)


def _ip(m) -> str:
    """Tailscale's 100.64/10 range names the tailnet itself, not a secret."""
    return "<tailnet>" if m.group(0).startswith("100.") else "<ip>"


def scrub(text) -> str:
    """`text` with secrets masked; "" when it mentions dollar amounts, salary,
    invoice, bank, tax or account numbers. scrub(scrub(x)) == scrub(x)."""
    text = str(text or "")
    if _FINANCE.search(text):
        return ""
    text = _SEALED_BLOCK.sub("<sealed>", text)
    text = _SEALED.sub("<sealed>", text)
    text = _IDFIELD.sub(lambda m: f"{m.group(1)}{m.group(2)}{m.group(3)}<id>", text)
    text = _EMAIL.sub("<email>", text)
    text = _IPV4.sub(_ip, text)
    text = _IPV6.sub("<ip>", text)
    return _TOKEN.sub("<token>", text)
