"""The auto-approve sweep: high-band Queued rows, plus Queued rows the named
approval rules fire on, approve themselves.

Band_Auto_Approve_Directive (Robert's 2026-10-02 delegation grant,
"Delegate-Approved extends to all work"): a Queued row stamped a priority
band this install's ``[queue] auto_approve_bands`` names (default ``high``;
an empty value disables the band selector on that install) still waited for
a person to click approve. Auto_Approve_Rules_Directive (2026-10-23) adds a
second candidate selector beside it: the named rules in
``approval_rules.RULES`` an install enables through ``[queue]
auto_approve_rules`` (absent or empty = the rule selector does nothing;
unknown names drop with a doctor ``config:`` warning). Either selector
disabled reads as no candidates; both still share the thin sweep between the
queue's own `priority.band()`/`approval_rules` and `service.approve` —
deliberately dumb: pick the matching Queued rows, call approve, report
whatever it answers.

Every refusal the service already knows how to make stays a refusal —
protected repos are skipped before the call (the service refuses too; the
sweep does not even try), delegate rights still need the install's
``[queue] delegate = true``, the Review-pile cap refuses without ``force``
and the lint gate without ``lint_override``, and neither is ever passed
here. The actor is `service.current_actor()` — the same queue actor the
beat runs under — never a literal name. A service error is recorded in the
return dict and the sweep moves on; it is never retried inside the same
tick. `normal`/`low` rows that match no rule are untouched: they still
promote and approve the way they do today.

Rule approvals carry their own audit trail: the status note names the rule
(`auto-approve: rule <name>`) and one `{ts, repo, file, rule, actor}` record
lands on the `dispatch_logs/auto_approve` ledger, which is also where the
``[queue] auto_approve_per_day`` cap (default 4, local calendar day) counts
what it has already spent. MAX_PER_TICK is shared across both selectors.
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path

from directive_queue_mcp import config as queue_config
from directive_queue_mcp import priority as priority_mod

from agentflow_loop import approval_rules, ledgers

#: At most this many approve calls in one tick, shared across the band and
#: rule selectors. Anything beyond waits — the next tick is minutes away
#: and a mis-banding bug must not be able to approve the whole pile in one pass.
MAX_PER_TICK = 2

#: The rule approvals' ledger (registered in ledgers.py next to
#: death_events): one {repo, file, rule, actor} record per landed approval,
#: and the per-day cap's spent side.
RULE_LEDGER = "dispatch_logs/auto_approve"


def _label(d) -> str:
    return (getattr(d, "queue_label", "") or "").strip()


def _protected(settings) -> frozenset[str]:
    """The repos the sweep never even offers to the service: the queue's own
    PROTECTED_REPOS (env + install config + the floor) plus the install's
    protected list the tick already filters its scan by."""
    return frozenset(getattr(settings, "protected", ()) or ()) | set(
        queue_config.PROTECTED_REPOS)


def _report(approved: list, refused: list, bands_n=None, rules_n=0) -> str | None:
    """The beat's report line. With no rule selector the line is the band
    sweep's own `auto-approved N, refused M: <first error>` byte-for-byte;
    with rules enabled it becomes `auto-approved N (bands a, rules b),
    refused M: ...`. None when the sweep attempted nothing."""
    if not approved and not refused:
        return None
    if bands_n is None:
        line = f"auto-approved {len(approved)}, refused {len(refused)}"
    else:
        line = (f"auto-approved {len(approved)} (bands {bands_n}, "
                f"rules {rules_n}), refused {len(refused)}")
    if refused:
        line += f": {refused[0]}"
    return line


def _status_map(directives) -> dict:
    """(repo, queue_name) -> queue_label across the scan, for Parent and
    Depends-on resolution."""
    from directive_queue_mcp import scanner
    out = {}
    for d in directives:
        repo, path = getattr(d, "repo", None), getattr(d, "path", None)
        if not repo or path is None:
            continue
        out[(str(repo), scanner.queue_name(path))] = _label(d)
    return out


def _parent_status(d, status_of) -> str | None:
    """The queue status of the directive `d.parent` names in d's own repo, or
    None when it names nothing found."""
    parent = getattr(d, "parent", None)
    if not parent:
        return None
    repo = str(getattr(d, "repo", ""))
    return (status_of.get((repo, str(parent)))
            or status_of.get((repo, Path(str(parent)).name)))


def _deps_met(d, status_of) -> bool:
    """Every `Depends on` token resolves to a Done row - the rule selector's
    half of "no Depends on unmet" (service.approve's own gate stays the last
    word either way). A token that resolves nowhere counts unmet."""
    for dep in getattr(d, "depends_on", ()) or ():
        dep = str(dep).strip()
        if not dep:
            continue
        if ":" in dep:
            repo, file = dep.split(":", 1)
        else:
            repo, file = str(getattr(d, "repo", "")), dep
        status = (status_of.get((repo, file))
                  or status_of.get((repo, Path(file).name)))
        if status != "Done":
            return False
    return True


def _rule_approvals_today(state_dir, now) -> int:
    """Rule approvals already logged on `now`'s local calendar day - the
    auto_approve_per_day cap's spent half. An unconfigured state_dir reads 0;
    a corrupt ledger fails closed as already-at-cap rather than spend
    approvals it cannot account for."""
    if not state_dir:
        return 0
    try:
        records, _bad = ledgers.read(state_dir, RULE_LEDGER)
    except Exception:                                            # noqa: BLE001
        return 1 << 30
    count = 0
    for rec in records:
        try:
            ts = datetime.fromisoformat(str(rec.get("ts", "")))
        except (TypeError, ValueError):
            continue
        if ts.date() == now.date():
            count += 1
    return count


def _approve_call(service, repo, path, actor, note, out):
    """One service.approve with the sweep's discipline: an answer or a raised
    error lands in `refused`, never propagates, never retries."""
    try:
        result = service.approve(repo, path.name, actor=actor, note=note)
    except Exception as exc:                                     # noqa: BLE001
        result = {"error": f"{type(exc).__name__}: {exc}"}
    if "error" in result:
        out["refused"].append(f"{repo}/{path.name}: {result['error']}")
    else:
        out["approved"].append(f"{repo}/{path.name}")
    return result


def auto_approve(settings, directives, now, *, service=None, pile_over_cap=None) -> dict:
    """Approve Queued rows whose `priority.band()` is in this install's
    ``[queue] auto_approve_bands``, then Queued rows an enabled approval rule
    fires on — sorted by `dispatch_key` so the most leveraged go first, at
    most MAX_PER_TICK service calls shared across both selectors, never
    `force`, never `lint_override`.

    `service` is the queue's service module (deps.service on the tick's own
    seam); None lazy-imports the real one. `pile_over_cap` is band()'s starve
    callable (Queue_Generator_Balancing): a starved row bands low here too, so the
    sweep never approves what the tick's own sort has starved. Returns
    {"approved": [...], "refused": [...], "report": <line or None>} — a
    service `error` answer lands in `refused`, and the sweep moves on.
    """
    out = {"approved": [], "refused": [], "report": None}
    directives = list(directives or [])
    bands = queue_config.queue_auto_approve_bands()
    enabled = approval_rules.enabled(queue_config.queue_auto_approve_rules())
    if not bands and not enabled:
        return out                                        # disabled on this install
    band_candidates = []
    if bands:
        for d in directives:
            if _label(d) != "Queued":
                continue
            try:
                band_name, reason = priority_mod.band(d, pile_over_cap=pile_over_cap)
            except Exception:                                   # noqa: BLE001
                continue                 # a row that cannot be banded waits for a human
            if band_name in bands:
                band_candidates.append((d, band_name, reason))
    status_of = _status_map(directives) if enabled else {}
    rule_rows = [d for d in directives
                 if _label(d) == "Queued" and _deps_met(d, status_of)] \
        if enabled else []
    if not band_candidates and not rule_rows:
        return out
    band_candidates.sort(key=lambda t: priority_mod.dispatch_key(
        t[0], directives, now, pile_over_cap=pile_over_cap))
    rule_rows.sort(key=lambda d: priority_mod.dispatch_key(
        d, directives, now, pile_over_cap=pile_over_cap))
    if service is None:
        from directive_queue_mcp import service as service_mod
        service = service_mod
    actor = service.current_actor()
    protected = _protected(settings)
    attempts = 0
    tried: set = set()
    bands_n = rules_n = None
    for d, band_name, reason in band_candidates:
        if attempts >= MAX_PER_TICK:
            break
        repo, path = getattr(d, "repo", None), getattr(d, "path", None)
        if not repo or path is None:
            continue
        if repo in protected:
            continue                     # skip before the service is even asked
        attempts += 1
        tried.add(id(d))
        result = _approve_call(service, repo, path, actor,
                               f"auto-approve: band {band_name} ({reason})", out)
        if "error" not in result:
            bands_n = (bands_n or 0) + 1
    if enabled and attempts < MAX_PER_TICK:
        rules_n = 0
        bands_n = bands_n or 0
        state_dir = getattr(settings, "state_dir", None)
        per_day = queue_config.queue_auto_approve_per_day()
        used_today = _rule_approvals_today(state_dir, now)
        for d in rule_rows:
            if attempts >= MAX_PER_TICK or used_today + rules_n >= per_day:
                break
            if id(d) in tried:
                continue                  # the band pass already asked for this row
            repo, path = getattr(d, "repo", None), getattr(d, "path", None)
            if not repo or path is None:
                continue
            if repo in protected:
                continue                  # same protected skip the band path carries
            try:
                text = path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue                  # an unreadable row waits for a human
            rule = next((name for name in enabled
                         if approval_rules.fires(
                             name, d, text, _parent_status(d, status_of))),
                        None)
            if rule is None:
                continue                  # a non-match is never offered to the service
            attempts += 1
            tried.add(id(d))
            result = _approve_call(service, repo, path, actor,
                                   f"auto-approve: rule {rule}", out)
            if "error" not in result:
                rules_n += 1
                if state_dir:
                    ledgers.append(
                        state_dir, RULE_LEDGER,
                        {"repo": repo, "file": path.name, "rule": rule,
                         "actor": actor},
                        now=now,
                        secrets_file=getattr(settings, "secrets_file", None))
    out["report"] = _report(out["approved"], out["refused"],
                            bands_n=bands_n if enabled else None,
                            rules_n=rules_n or 0)
    return out
