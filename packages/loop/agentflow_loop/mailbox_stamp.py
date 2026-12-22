"""The one rule about a stored signature: it only ever covers the stamp it signed.

A sender signs over its own `at`; the hub keeps that `at` only when client_at()
accepts it (timezone-aware ISO, no more than 10 minutes ahead). Every other case the
hub stamps its own clock - and a sig kept over a stamp nobody signed can never
verify: it reads False forever, the forgery the 2026-10-10 mailbox deep-dive measured
on ids 685862/686134/686157. When the stored `at` is the hub's, the sig/sigkey fields
are dropped instead, and the record reads honest "unsigned".
"""

from __future__ import annotations


def keep_signature(at_given: bool, sig: str, sigkey: str) -> tuple[str, str]:
    """(sig, sigkey) when the record will store the sender's own `at` - the stamp the
    signature was made over - else ("", "") so it reads unsigned, not False."""
    return (sig, sigkey) if at_given else ("", "")
