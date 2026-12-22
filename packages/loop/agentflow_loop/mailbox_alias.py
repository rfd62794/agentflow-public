"""Renamed agents keep their mail: docs/identity/mailbox.aliases maps a retired
name to its current one, so a send to the old name lands at the new and a read
as the new still matches mail addressed to the old. One rule per line (`#`
comments allowed):

    old-name -> current-name [expires YYYY-MM-DD]

A rule whose old name is still declared in any *.actors file is ignored (a live
name is never shadowed); the routed kinds `all`, `agent:<id>` and `work:<id>`
are reserved and may not appear on either side of a rule; a malformed line, a
self-alias or a cycle poisons the whole file - safe_load falls back to no
aliases, the error logged (never silent).
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from datetime import date
from pathlib import Path

log = logging.getLogger(__name__)

FILENAME = "mailbox.aliases"
MAX_HOPS = 5
_LINE = re.compile(r"^([a-z0-9][a-z0-9-]{0,39})\s+->\s+([a-z0-9][a-z0-9-]{0,39})"
                   r"(?:\s+expires\s+(\S+))?\s*$")


class AliasError(ValueError):
    pass


@dataclass(frozen=True)
class Alias:
    old: str
    current: str
    expires: date | None = None


def load(repo) -> dict[str, Alias]:
    """{old: Alias} from <repo>/docs/identity/mailbox.aliases ({} when absent).
    AliasError on a malformed line, a reserved name (all/agent:/work:), a
    self-alias, duplicate or cycle."""
    try:
        text = (Path(repo) / "docs" / "identity" / FILENAME).read_text(encoding="utf-8")
    except OSError:
        return {}
    aliases: dict[str, Alias] = {}
    for lineno, raw in enumerate(text.splitlines(), 1):
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        for n in [p.split()[0] for p in line.split("->") if p.split()]:
            if n == "all" or n.startswith(("agent:", "work:")):
                raise AliasError(f"{FILENAME}:{lineno}: {n} is reserved - all, "
                                 "agent:<id> and work:<id> may not be aliased")
        m = _LINE.match(line)
        if not m:
            raise AliasError(f"{FILENAME}:{lineno}: malformed line {raw.strip()!r}")
        old, current, raw_exp = m.groups()
        try:
            expires = date.fromisoformat(raw_exp) if raw_exp else None
        except ValueError:
            raise AliasError(f"{FILENAME}:{lineno}: bad expires {raw_exp!r}") from None
        if old == current:
            raise AliasError(f"{FILENAME}:{lineno}: self alias {old}")
        if old in aliases:
            raise AliasError(f"{FILENAME}:{lineno}: duplicate alias {old}")
        aliases[old] = Alias(old, current, expires)
    for start in aliases:                                   # any cycle poisons the file
        seen, at = {start}, start
        while at in aliases:
            at = aliases[at].current
            if at in seen:
                raise AliasError(f"alias cycle through {at}: {start} -> {at}")
            seen.add(at)
    from agentflow_loop import mailbox_names                # late: names imports this
    declared = mailbox_names.declared_names(repo)
    for old in [o for o in aliases if o in declared]:
        log.warning("mailbox alias %s ignored: still a declared name", old)
        del aliases[old]
    return aliases


def safe_load(repo) -> dict[str, Alias]:
    """load() that never raises: a broken file means no aliases, the error logged."""
    try:
        return load(repo)
    except AliasError as exc:
        log.warning("mailbox aliases unusable: %s", exc)
        return {}


def resolve(name: str, aliases: dict[str, Alias], today=None) -> tuple[str, str]:
    """(final name, "old -> ... -> final" note), following at most MAX_HOPS hops;
    (name, "") when nothing applies. AliasError on an expired or over-long chain."""
    if not isinstance(today, date):
        try:
            today = date.fromisoformat(str(today))
        except ValueError:
            today = date.today()
    hops, at = [], name
    while at in aliases:
        a = aliases[at]
        if a.expires is not None and a.expires < today:
            raise AliasError(f"alias {a.old} -> {a.current} expired {a.expires}")
        hops.append(at)
        if len(hops) > MAX_HOPS:
            raise AliasError(f"alias chain over {MAX_HOPS} hops at {a.old}")
        at = a.current
    return (at, " -> ".join([*hops, at])) if hops else (name, "")
