"""The Deterministic Steward: every D duty as code, judgment as tickets.

Deterministic_Steward_Core_Directive (Robert, 2026-11-18): the top of the
harness goes deterministic. This module is the steward pass - one program,
run on a schedule, doing the deterministic work itself and emitting
structured judgment tickets (steward_tickets) for everything that needs a
model or Robert:

- merge-when-green: the existing merge_ready/safe_merge evaluation run as
  `safe_merge.merge(repo, apply=..., limit=1)` - one merge per pass, never
  a protected repo, never bypassing the gate; a templated peer mail lands
  on each merge;
- conflict-free resync: a PR GitHub reports CONFLICTING whose merge-tree
  conflict set is empty-of-real-conflicts gets base merged into it
  mechanically (steward_resync - plumbing only, ff-only push); a real
  conflict set becomes a ticket;
- tickets: emitted for merge conflicts (subagent route), stall findings
  (devin), and the Robert-only classes; every emitted ticket drops a wake
  reason (wake.write_wake) so the overseer wakes ON tickets instead of
  polling - the wake gate's own force-every-minutes floor stays the safety
  sweep;
- D duties: stall_checks' findings become tickets; queue_bookkeeping,
  auto_approve and beat_digest are composed as flag-gated duties rather
  than duplicated; the pass's own liveness record is steward.json - the
  report the schedule writes whether or not it acted.

Config (`[steward]`, permissive): `enabled` (default true - `false` makes
the steward inert), `repos` (allowlist of workspace repo names for the
merge/resync sweeps; absent = the harness's own repo when the workspace
holds its checkout, an explicit empty list = neither runs), `budget_s`
(600), then the queue_bookkeeping pattern per duty: `<duty>_enabled`
(default true) + `<duty>_dry_run`. Merge and resync run live by default:
Robert, 2026-12-13, "Don't leave lanes switched off" - the deterministic
steward is how merge-when-green stops needing a Claude or Devin turn
(docs/STEP_TIERS.md). A duty set `dry_run = true` evaluates and logs
"would merge X" / "would resync X" without acting.

Hard gates held here and by the machines it calls: dispatched runs never
merge (merge_identity.refuse_if_dispatched -> the merge duty degrades to a
dry evaluation), never force-push (resync pushes are plain ff refspecs),
builder != verifier (the steward only merges heads the verify gate proved),
every ticket's default option is the conservative hold.
"""

from __future__ import annotations

import json
import os
import time
from datetime import datetime, timezone
from pathlib import Path

from agentflow_loop import steward_seams, steward_tickets
from agentflow_loop.config import REPO_ROOT

REPORT_NAME = "steward.json"

#: The one merge a pass may land - the directive's hard cap.
MERGE_LIMIT_PER_PASS = 1

#: The templated mail a steward merge sends to the branch's directive owner.
MERGED_MAIL = ("#{n} {branch} merged into {base} by the steward's "
               "merge-when-green pass: {detail}")

#: The mail the conflict ticket offers as its mail-the-owner option.
CONFLICT_MAIL = ("#{n} {branch} conflicts with {base} - {files}. "
                 "The steward's resync cannot resolve real conflicts; "
                 "resync {base} into the branch to continue.")

DEFAULTS = {
    "enabled": True,
    "budget_s": 600.0,
    "merge_enabled": True,
    "merge_dry_run": False,
    "resync_enabled": True,
    "resync_dry_run": False,
    "tickets_enabled": True,
    "stall_duty": True,
    "queue_duties": False,
    "digest_duty": False,
    "mail_triage": False,
}


def _cfg(settings) -> dict:
    """[steward] merged over DEFAULTS: an absent key keeps the default, a
    present bool key is the install's choice (the queue_bookkeeping pattern -
    a duty you never named stays at its safe default)."""
    block = getattr(settings, "steward", None) or {}
    out = dict(DEFAULTS)
    for key in out:
        value = block.get(key)
        if isinstance(DEFAULTS[key], bool):
            if key in block:
                out[key] = bool(value)
        elif isinstance(value, (int, float)) and value > 0:
            out[key] = value
    return out


def _repos(settings, block) -> list[str]:
    """The `[steward] repos` allowlist - an explicit empty list means the
    merge/resync sweeps touch nothing. Absent, it is the harness's own repo
    when the workspace holds that checkout (never every workspace repo).
    Protected repos are filtered centrally in run(), for this list and an
    explicit --repo alike."""
    if "repos" not in block:
        own = REPO_ROOT.name
        return [own] if (steward_seams.repo_root(settings, own) / ".git").exists() else []
    raw = block.get("repos", ())
    if isinstance(raw, str):
        raw = [raw]
    out = []
    for name in raw or ():
        name = str(name).strip()
        if name and name not in out:
            out.append(name)
    return out


def _iso(now) -> str:
    return now.isoformat(timespec="seconds")


def _write_report(settings, report: dict) -> None:
    """steward.json - the pass's liveness/reporting record (tmp + replace)."""
    try:
        path = Path(settings.state_dir) / REPORT_NAME
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(json.dumps(report, indent=1, sort_keys=True) + "\n",
                       encoding="utf-8")
        os.replace(tmp, path)
    except OSError:
        pass


# --- the duties -----------------------------------------------------------


def _merge_duty(settings, cfg, repos, live, seams, out, log) -> None:
    """Scheduled merge-when-green: the safe_merge evaluation per repo, one
    merge per pass. Held/deferred outcomes are recorded for the report; the
    merge machinery's own needs-robert comments carry them to Robert - no
    duplicate ticket."""
    merged_so_far = len(out["merged"])
    for repo in repos:
        if merged_so_far >= MERGE_LIMIT_PER_PASS:
            out["skipped"].append(
                f"{repo}: merge eval skipped - {MERGE_LIMIT_PER_PASS} merge "
                "cap reached this pass")
            continue
        repo_root = seams.repo_root(repo)
        try:
            outcomes = seams.merge_eval(repo_root, live, MERGE_LIMIT_PER_PASS)
        except Exception as exc:                                     # noqa: BLE001
            out["errors"].append(f"{repo}: merge eval failed: {exc}")
            continue
        for o in outcomes or ():
            line = f"{repo} #{o.number} {o.action}: {o.title[:60]}".rstrip()
            detail = getattr(o, "detail", "") or ""
            if detail:
                line += f" - {detail[:160]}"
            out["outcomes"].append(line)
            if o.action == "merged":
                merged_so_far += 1
                out["merged"].append(line)
                _mail_on_merge(seams, repo_root, repo, o, out, log,
                               base=_duty_base(repo_root))
            elif o.action == "would merge":
                out["would_merge"].append(line)
                log(f"steward would merge {line}")
            elif o.action in ("held", "deferred"):
                out["held"].append(line)
            elif o.action in ("not safe", "error", "stopped"):
                out["errors"].append(line)


def _duty_base(repo_root) -> str:
    try:
        from agentflow_loop import default_base
        return default_base.resolve_base(repo_root)
    except Exception:                                                # noqa: BLE001
        return "main"


def _mail_on_merge(seams, repo_root, repo, outcome, out, log, *,
                   base="main") -> None:
    """The templated peer mail on each merge: to the branch's directive
    owner, never a broadcast address."""
    from agentflow_loop import pr_conflicts
    branch = ""
    try:
        slug = seams.slug_of(repo_root) or ""
        if slug and outcome.number:
            branch = seams.branch_of(repo_root, slug, outcome.number)
    except Exception:                                                # noqa: BLE001
        branch = ""
    try:
        owner = seams.owner_of(repo_root, branch) if branch else None
    except Exception:                                                # noqa: BLE001
        owner = None
    if not owner:
        out["outcomes"].append(
            f"  merge mail: no directive owner for "
            f"{branch or outcome.title or '?'} - nobody mailed")
        return
    if str(owner).strip().lower() in pr_conflicts.BROADCAST_OWNERS:
        out["outcomes"].append(
            f"  merge mail: broadcast owner {owner!r} - nobody mailed")
        return
    text = MERGED_MAIL.format(n=outcome.number, branch=branch or outcome.title,
                              base=base, detail=outcome.detail[:200])
    try:
        seams.mail(owner, text)
        out["outcomes"].append(f"  merge mail: mailed {owner}")
    except Exception as exc:                                         # noqa: BLE001
        out["errors"].append(f"  merge mail to {owner} failed: {exc}")


def _resync_duty(settings, cfg, repos, live, seams, out, log, tickets) -> None:
    """Conflict-free resync: CONFLICTING open PRs whose merge-tree set is
    empty-of-real-conflicts get the base merged in mechanically; a real set
    emits a merge_conflict ticket (subagent route). A head with no clean
    evidence record is held - mechanical work happens on a verified head
    only."""
    for repo in repos:
        repo_root = seams.repo_root(repo)
        slug = seams.slug_of(repo_root)
        if not slug:
            out["skipped"].append(f"{repo}: no github slug for the resync read")
            continue
        try:
            prs = seams.list_conflicted(repo_root, slug)
        except Exception as exc:                                     # noqa: BLE001
            out["errors"].append(f"{repo}: conflict list failed: {exc}")
            continue
        if prs is None:
            out["errors"].append(f"{repo}: gh pr list failed - "
                                 "conflict read skipped")
            continue
        if not prs:
            continue
        try:
            remote = seams.remote_for(repo_root)
        except Exception:                                            # noqa: BLE001
            remote = "origin"
        base = _duty_base(repo_root)
        for pr in prs:
            n, branch = pr.get("number"), str(pr.get("headRefName"))
            head = str(pr.get("headRefOid") or "")
            label = f"{repo} #{n} {branch}"
            if pr.get("isDraft"):
                out["skipped"].append(f"{label}: draft - no resync")
                continue
            if not head or not seams.verified_head(repo, head):
                out["held"].append(
                    f"{label}: conflicts but no clean verify record for "
                    f"{head[:10] or 'head'} - held (unverified head)")
                continue
            try:
                res = seams.resync(repo_root, branch, apply=live,
                                   remote=remote, base=base)
            except Exception as exc:                                 # noqa: BLE001
                out["errors"].append(f"{label}: resync failed: {exc}")
                continue
            result = res.get("result")
            if result == "conflicting":
                out["held"].append(f"{label}: {res.get('detail')}")
                _conflict_ticket(tickets, repo, n, branch, head, res, out,
                                 base=base)
            elif result == "resynced":
                out["resynced"].append(f"{label}: {res.get('detail')}")
            elif result == "would-resync":
                out["would_resync"].append(f"{label}: {res.get('detail')}")
                log(f"steward would resync {label}")
            elif result in ("refused", "error"):
                out["errors"].append(f"{label}: {res.get('detail')}")
            else:
                out["outcomes"].append(f"{label}: {result}")


def _conflict_ticket(tickets, repo, n, branch, head, res, out, *,
                     base="main") -> None:
    files = res.get("files") or []
    rec, created = tickets(
        "merge_conflict", repo, f"#{n}:{branch}",
        f"#{n} {branch} has real merge conflicts against {base} - "
        f"{', '.join(files[:6])}. Which way should it resync?",
        evidence=[f"pr:{repo}#{n}", f"head:{head[:12]}",
                  *(f"file:{f}" for f in files[:6])],
        options=[{"label": "mail the branch's directive owner",
                  "action": {"type": "mail_owner",
                             "text": CONFLICT_MAIL.format(
                                 n=n, branch=branch, base=base,
                                 files=", ".join(files[:6]))}},
                 {"label": "hold for a manual resync (the conflicts are "
                           "real, not mechanical)",
                  "action": {"type": "hold"}}],
        urgency="normal")
    if created:
        out["tickets"].append(
            f"{rec['id']}: real conflicts on {repo}#{n} "
            f"({', '.join(files[:4])})")


def _stall_duty(settings, cfg, seams, out, tickets) -> None:
    """stall_checks' findings become devin-route tickets: a stall the
    deterministic machinery cannot fix is a root-cause question."""
    try:
        findings = seams.stall(None)
    except Exception as exc:                                         # noqa: BLE001
        out["errors"].append(f"stall checks failed: {exc}")
        return
    seen = set()
    for line in findings or ():
        key = steward_tickets.ticket_key(line)      # stable: no counters
        if key in seen:
            continue
        seen.add(key)
        rec, created = tickets(
            "stall_finding", "", key,
            f"{line} - what is starving this lane, and what unblocks it?",
            evidence=[line[:200]],
            options=[], urgency="normal")
        if created:
            out["tickets"].append(f"{rec['id']}: {line[:80]}")


def _queue_duties(settings, seams, out, now, log) -> None:
    """The optional in-steward run of the existing queue sweeps -
    queue_bookkeeping (Done/Review/requeue) and auto_approve - composed,
    not duplicated. Off by default: installs whose pulse already runs the
    queue step leave this off and nothing double-drives."""
    try:
        from agentflow_loop import levels
        deps = levels._deps(settings)
        directives = deps.directives()
        last_runs = deps.last_runs()
    except Exception as exc:                                         # noqa: BLE001
        out["errors"].append(f"queue duties unavailable: {exc}")
        return
    duties = out["duties"]
    try:
        from agentflow_loop import queue_bookkeeping
        duties["bookkeeping"] = queue_bookkeeping.sweep(
            settings, deps, directives, last_runs, now, log=log)
    except Exception as exc:                                         # noqa: BLE001
        out["errors"].append(f"bookkeeping sweep failed: {exc}")
    try:
        from agentflow_loop import auto_approve
        duties["auto_approve"] = auto_approve.auto_approve(
            settings, directives, now, service=getattr(deps, "service", None))
    except Exception as exc:                                         # noqa: BLE001
        out["errors"].append(f"auto_approve failed: {exc}")


def _digest_duty(settings, out) -> None:
    try:
        from agentflow_loop import beat_digest
        # No budget passed: digest() takes the default beat_budget.Budget
        # (env-overridable, 180 s total / 130 s per source), so one steward
        # pass can spend up to ~180 s in this duty alone.
        out["duties"]["digest"] = beat_digest.digest(settings)
    except Exception as exc:                                         # noqa: BLE001
        out["errors"].append(f"digest failed: {exc}")


def _mail_triage_duty(settings, out, tickets) -> None:
    """Unread mail routed by mail_route: counts land in the report, and a
    mail that routes to needs-model becomes a devin ticket (deduped on its
    mailbox id)."""
    try:
        from agentflow_loop import mail_route
        from agentflow_loop import wake as wake_mod
        env = dict(os.environ)
        names = wake_mod._default_names(settings, env)
        read = wake_mod._default_mail_read(settings, env)
    except Exception as exc:                                         # noqa: BLE001
        out["errors"].append(f"mail triage setup failed: {exc}")
        return
    counts: dict[str, int] = {}
    actors = set(getattr(settings, "approvers", ()) or ()) | set(names or ())
    for name in names or ():
        try:
            for msg in read(name, 0) or []:
                label, why = mail_route.route(msg, actors)
                counts[label] = counts.get(label, 0) + 1
                if label == mail_route.NEEDS_MODEL:
                    mid = msg.get("id")
                    rec, created = tickets(
                        "mail_needs_model", "",
                        f"{name}/{mid}",
                        f"unroutable mail to {name} ({why}) from "
                        f"{msg.get('from') or '?'} - what does it need?",
                        evidence=[f"mail:{name}#{mid}", f"why:{why}"],
                        options=[])
                    if created:
                        out["tickets"].append(f"{rec['id']}: mail {name}#{mid}")
        except Exception as exc:                                     # noqa: BLE001
            out["errors"].append(f"mail triage {name}: {exc}")
    out["duties"]["mail_triage"] = counts


# --- the pass -------------------------------------------------------------


def run(settings, *, now=None, apply: bool = False, repos=None,
        seams=None, log=None) -> dict:
    """One steward pass. `apply` is the live switch a caller passes from
    `--apply`; each duty's `<duty>_dry_run` config still gates its writes -
    a pass with apply=True and merge_dry_run=true only ever logs
    'would merge'. Returns the report dict, which is also written to
    <state_dir>/steward.json."""
    now = now or datetime.now(timezone.utc)
    now = now if now.tzinfo else now.replace(tzinfo=timezone.utc)
    log = log or (lambda line: print(line, flush=True))
    cfg = _cfg(settings)
    block = getattr(settings, "steward", None) or {}
    out = {"at": _iso(now), "enabled": bool(cfg["enabled"]),
           "merged": [], "would_merge": [], "resynced": [], "would_resync": [],
           "held": [], "skipped": [], "tickets": [],
           "tickets_applied": [], "tickets_defaulted": [],
           "outcomes": [], "duties": {}, "errors": []}
    if not out["enabled"]:
        out["note"] = "steward switched off - [steward] enabled = false"
        _write_report(settings, out)
        return out
    t0 = time.monotonic()
    budget_s = float(cfg["budget_s"])
    seams = seams or steward_seams.default_seams(settings)
    requested = [r for r in (repos or _repos(settings, block)) if r]
    # The ONE protected-repos filter: merge, resync and the ticket handlers
    # all see only what survives it, an explicit --repo included.
    names = [r for r in requested if not steward_seams.is_protected(settings, r)]
    for r in requested:
        if r not in names:
            out["skipped"].append(f"{r}: protected: skipped")
    if repos and requested and not names:
        out["note"] = "protected: skipped - the requested repo is protected"
        _write_report(settings, out)
        return out

    dispatched = seams.dispatched()
    if dispatched and apply:
        log("steward: dispatched run - merge/resync degrade to dry "
            f"({dispatched})")
        apply = False

    # Tickets first: apply what answers and deadlines settled since the last
    # pass, so the duties below emit against a clean board.
    def resync_action(ticket, opt):
        a = opt.get("action") or {}
        repo = str(a.get("repo") or ticket.get("repo") or "")
        branch = str(a.get("branch") or "")
        # The ticket file is untrusted input: the repo must be a configured,
        # non-protected one, the branch a safe ref name, the remote the one
        # the steward itself resyncs to, the base the repo's own base.
        allowed = {r.casefold() for r in _repos(settings, block)} |             {r.casefold() for r in names}
        if steward_seams.is_protected(settings, repo):
            return False, f"{repo}: protected: skipped"
        if repo.casefold() not in allowed:
            return False, f"{repo!r} is not a configured [steward] repo"
        if not steward_seams.safe_branch(branch):
            return False, f"unsafe branch name {branch!r}"
        root = seams.repo_root(repo)
        remote = seams.remote_for(root)
        if str(a.get("remote") or remote) != remote:
            return False, f"remote {a.get('remote')!r} is not {remote!r}"
        res = seams.resync(root, branch,
                           apply=apply and not cfg["resync_dry_run"],
                           remote=remote, base=_duty_base(root))
        ok = res.get("result") in ("resynced", "up-to-date", "already-merged")
        return ok, res.get("detail") or res.get("result") or "resync"

    def mail_action(ticket, opt):
        a = opt.get("action") or {}
        to = a.get("to") or ticket.get("claimed_by") or ""
        if a.get("type") == "mail_owner":
            from agentflow_loop import pr_conflicts
            branch = str(ticket.get("ref") or "").split(":", 1)[-1]
            to = seams.owner_of(
                steward_seams.repo_root(settings, ticket.get("repo")),
                branch) or ""
            if not to or str(to).strip().lower() in pr_conflicts.BROADCAST_OWNERS:
                return True, f"no owner for {branch} - mailed nobody"
        if not to:
            return False, "mail action has no recipient"
        seams.mail(to, a.get("text") or ticket.get("question") or "")
        return True, f"mailed {to}"

    actions = {"resync_branch": resync_action, "mail": mail_action,
               "mail_owner": mail_action}
    if cfg["tickets_enabled"]:
        try:
            pending = steward_tickets.apply_pending(
                settings.state_dir, actions, now=now)
            out["tickets_applied"] = pending["applied"]
            out["tickets_defaulted"] = pending["defaulted"]
            out["errors"] += pending["errors"]
        except Exception as exc:                                     # noqa: BLE001
            out["errors"].append(f"ticket apply failed: {exc}")

    emitted: list[str] = []

    def tickets(kind, repo, ref, question, **kw):
        if not cfg["tickets_enabled"]:
            return {"id": "-"}, False
        rec, created = steward_tickets.emit(
            settings.state_dir, kind, repo, ref, question, now=now, **kw)
        if created:
            emitted.append(rec["id"])
        return rec, created

    # The duties - each bounded by the pass budget, each fail-soft.
    def budgeted() -> bool:
        return time.monotonic() - t0 >= budget_s

    if cfg["merge_enabled"] and names:
        live = apply and not cfg["merge_dry_run"]
        try:
            _merge_duty(settings, cfg, names, live, seams, out, log)
        except Exception as exc:                                     # noqa: BLE001
            out["errors"].append(f"merge duty failed: {exc}")
    elif cfg["merge_enabled"]:
        out["skipped"].append("merge duty: no [steward] repos configured")

    if cfg["resync_enabled"] and names and not budgeted():
        live = apply and not cfg["resync_dry_run"]
        try:
            _resync_duty(settings, cfg, names, live, seams, out, log, tickets)
        except Exception as exc:                                     # noqa: BLE001
            out["errors"].append(f"resync duty failed: {exc}")

    if cfg["stall_duty"] and not budgeted():
        _stall_duty(settings, cfg, seams, out, tickets)

    if cfg["queue_duties"] and not budgeted():
        _queue_duties(settings, seams, out, now, log)
    if cfg["digest_duty"] and not budgeted():
        _digest_duty(settings, out)
    if cfg["mail_triage"] and not budgeted():
        _mail_triage_duty(settings, out, tickets)

    # Overseer wake: one wake reason per new ticket - the beat runs on
    # tickets, never a poll; the wake gate's force-every floor stays the
    # 60-min safety sweep.
    if emitted:
        try:
            seams.wake([{"kind": "ticket", "who": "steward", "id": tid}
                        for tid in emitted], now)
            out["woke_overseer"] = emitted
        except Exception as exc:                                     # noqa: BLE001
            out["errors"].append(f"wake write failed: {exc}")

    out["elapsed_s"] = round(time.monotonic() - t0, 1)
    log(f"steward pass: merged={len(out['merged'])} "
        f"would-merge={len(out['would_merge'])} "
        f"resynced={len(out['resynced'])} "
        f"would-resync={len(out['would_resync'])} "
        f"tickets={len(out['tickets'])} "
        f"held={len(out['held'])} errors={len(out['errors'])} "
        f"elapsed={out['elapsed_s']}s")
    _write_report(settings, out)
    return out


def render_report(out: dict) -> str:
    lines = [f"steward pass at {out.get('at')}"]
    if not out.get("enabled"):
        lines.append(f"  {out.get('note', 'disabled')}")
        return "\n".join(lines)
    for key in ("merged", "would_merge", "resynced", "would_resync", "held",
                "skipped", "tickets", "tickets_applied", "tickets_defaulted",
                "outcomes", "errors"):
        for line in out.get(key) or []:
            lines.append(f"  {line}")
    return "\n".join(lines)


def main(args, settings) -> int:
    out = run(settings, apply=bool(getattr(args, "apply", False)),
              repos=[args.repo] if getattr(args, "repo", None) else None)
    if getattr(args, "json", False):
        print(json.dumps(out, indent=1))
    else:
        print(render_report(out))
    return 1 if out.get("errors") else 0
