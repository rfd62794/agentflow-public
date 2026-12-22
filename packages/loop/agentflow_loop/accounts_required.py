"""Which accounts this install must verify - declared, never inferred.

`[accounts] required = ["devin"]` names the account checks `check_all` runs;
absent means both, today's behaviour. The list is the install's own statement
of what it runs on: a Devin-only install is not gated on a Claude login it does
not have, while an install that forgot to log in to an account it still
declares still fails the gate.
"""

from __future__ import annotations

from agentflow_core.domain.config import ConfigError

KNOWN = ("claude", "devin")


def required(settings) -> tuple[str, ...]:
    """The declared set: settings.accounts_required when set, else both."""
    return tuple(getattr(settings, "accounts_required", None) or KNOWN)


def filter_checks(settings, checks: list) -> list:
    """Drop check results whose .tool this install did not declare."""
    want = set(required(settings))
    return [c for c in checks if c.tool in want]


def parse_required(raw: dict) -> tuple[str, ...]:
    """[accounts] required: a non-empty list drawn from KNOWN - anything else is
    a ConfigError naming the bad value. Absent -> both (today's behaviour)."""
    acc = raw.get("accounts", {})
    value = acc.get("required") if isinstance(acc, dict) else None
    if value is None:
        return KNOWN
    if not isinstance(value, (list, tuple)) or not value:
        raise ConfigError(f"accounts.required must be a non-empty list of {list(KNOWN)}, "
                          f"got {value!r}")
    bad = [v for v in value if v not in KNOWN]
    if bad:
        raise ConfigError(f"accounts.required: {bad[0]!r} is not an account {list(KNOWN)}")
    return tuple(value)
