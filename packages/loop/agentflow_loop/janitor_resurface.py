"""The `resurface` janitor kind (Resurface_Lost_Work_Janitor_Directive).

The unclog sweep covers rows that SAY Blocked and the ghost sweep covers
records that SAY In progress; between them sits a third blind spot - work
that exists but fell out of view: `directive/*`/`feature/*` branches committed
but never pushed (one disk only), Review rows whose recorded head is already
an ancestor of the remote tip (`status_lost`), worktrees no live queue row
owns with a branch ahead of main (`orphan_worktree`), dirty worktrees idle
past `wip_age_days` (`wip_dirty`), Approved rows that never dispatched
(`approved_never_dispatched`), pushed Review rows with no open PR
(`review_no_pr`), and rows parked on a human (`needs_human`).

Report-first like `queue_unclog`/`ghostbuster`: every logged pass writes
`<state_dir>/janitor/resurface/report.{json,md}` - one entry per found item:
class, repo, ref/path, age, evidence, action. `[janitor.resurface] apply =
true` performs ONLY the two mechanical actions - the salvage push for an
`unpushed_branch` (plain `git push <canonical-remote> <branch>` via the git
seam, never --force, never a declared base, refused-then-recorded on failure)
and the `Approved -> Approved` refresh for `approved_never_dispatched`
(expected_status="Approved", a note naming the stall, and - the only
same-status write the queue grammar accepts - a re-pinned assignee when the
row is host-scoped to another install; a refused write is recorded `moved`,
never retried). `status_lost` and `review_no_pr` emit `queue_followup` lines
naming repo+file for the overseer/beat - the janitor never writes queue rows
for them. `wip_dirty` is a report line, full stop: this kind never commits,
cleans or deletes a dirty tree. Seam-side evidence lives in
janitor_resurface_census; report/state/doctor IO in janitor_resurface_report
(the 600-line ratchet splits).
"""

from __future__ import annotations

import hashlib
from pathlib import Path

from agentflow_loop import janitor_budget
from agentflow_loop import janitor_resurface_census as census
from agentflow_loop import janitor_resurface_facts as facts
from agentflow_loop import janitor_resurface_report as rep

KIND = "resurface"

#: doctor.py and the tests keep their old name: the block itself lives in the
#: report module.
doctor_checks = rep.doctor_checks

#: [janitor.resurface] defaults - a sub-table of the permissive [janitor]
#: section.
DEFAULTS = {"apply": False, "wip_age_days": 3, "approved_age_hours": 24,
            "human_age_days": 14, "mail_cooldown_min": 360,
            "max_actions_per_pass": 10}


def _cfg(settings) -> dict:
    raw = getattr(settings, "janitor", None) or {}
    sec = raw.get(KIND) if isinstance(raw, dict) else getattr(raw, KIND, None)
    sec = dict(sec) if isinstance(sec, dict) else {}
    cfg = {"apply": bool(sec.get("apply", DEFAULTS["apply"]))}
    for key in ("wip_age_days", "approved_age_hours", "human_age_days",
                "mail_cooldown_min", "max_actions_per_pass"):
        try:
            cfg[key] = float(sec.get(key, DEFAULTS[key]))
        except (TypeError, ValueError):
            cfg[key] = DEFAULTS[key]
    cfg["max_actions_per_pass"] = int(cfg["max_actions_per_pass"])
    return cfg


# --- real seams ---------------------------------------------------------------


def _rows(settings) -> list:
    """Every scanned directive row - the queue's own enumeration."""
    from directive_queue_mcp import scanner
    return scanner.scan_workspace(Path(settings.workspace))


def _read_state(path):
    """The queue block for a directive path (None when unreadable) - the row
    fields DirectiveInfo does not carry: head_commit, head_remote, branch."""
    try:
        from directive_queue_mcp import store
        return store.read_state(Path(path))
    except Exception:                                                    # noqa: BLE001
        return None


def _run_record(repo: str, file: str) -> dict | None:
    """The newest runs.jsonl record for the row (None when none was written)."""
    from directive_queue_mcp import runner
    return runner.last_runs().get((str(repo).lower(), str(file).lower()))


def _last_runs() -> dict:
    """runner.last_runs() - the one runs.jsonl scan the pass's memoized
    run_record seam reads once (a per-row full scan was a pass-time leak,
    Janitor_Pass_Respects_Budget). Raises propagate: census's run_record leg
    fails closed on an unreadable table, so a failure is never cached as
    'no runs'."""
    from directive_queue_mcp import runner
    return runner.last_runs()


def _repo_root(settings, repo: str) -> Path:
    return Path(getattr(settings, "workspace", "") or ".") / str(repo)


def _branches(repo_root, git):
    """Local branch rows via one for-each-ref call - name, tip commit time and
    committer; never a checkout."""
    try:
        code, out = git(Path(repo_root), "for-each-ref", "refs/heads/",
                        "--format=%(refname:short)%00%(committerdate:unix)"
                        "%00%(committername)")
    except Exception:                                                    # noqa: BLE001
        return []
    return facts.parse_for_each_ref(out) if code == 0 else []


def _canonical_remote(repo_root, repo) -> str:
    """The install's upstream-of-record - the remote a salvage-push writes to."""
    try:
        from directive_queue_mcp import config as qconfig
        return qconfig.canonical_remote_name(Path(repo_root), str(repo)) or "origin"
    except Exception:                                                    # noqa: BLE001
        return "origin"


def _default_branch(repo_root) -> str:
    try:
        from directive_queue_mcp import store
        return store.default_branch(Path(repo_root)) or "main"
    except Exception:                                                    # noqa: BLE001
        return "main"


def _prs(repo_root, ctx=None):
    """Open PR head branch names for the checkout's repo; None when gh cannot
    answer - a caller treats None as 'class skipped', never as 'no PRs'.
    `ctx` is the pass ctx when there is one: the gh inside merge_ready's own
    seam namespace wraps in the same gate the named seams carry, so a 60 s
    `gh pr list` per repo cannot outlive the budget
    (Janitor_Pass_Respects_Budget)."""
    try:
        from agentflow_loop import merge_ready
        slug = merge_ready.slug_of(repo_root)
        if not slug:
            return None
        pr_seams = merge_ready.default_seams(repo_root)
        gh = getattr(pr_seams, "gh", None)
        if ctx is not None and callable(gh):
            pr_seams.gh = janitor_budget.GatedSeam(
                gh, ctx, dead=None, cap_timeout=True)
        prs = merge_ready.list_prs(pr_seams, slug)
    except Exception:                                                    # noqa: BLE001
        return None
    if prs is None:
        return None
    return {str(p.get("headRefName") or "") for p in prs}


def _worktrees(settings) -> list[dict]:
    """The worktrees-root census: one dict per real worktree dir (the same
    exclusions done_worktrees makes - `_`-infra dirs and prewarm pool slots)."""
    from agentflow_loop import janitor_done_worktrees as dwt
    from agentflow_loop import kill
    try:
        root = Path(kill._worktrees_root(settings))
        entries = sorted(p for p in root.iterdir() if p.is_dir()) \
            if root.is_dir() else []
    except (OSError, TypeError):
        return []
    out = []
    for p in entries:
        if dwt._is_infra(p):
            continue
        out.append({"path": str(p), "name": p.name})
    return out


def _overseer(settings) -> str:
    """The install's overseer actor - escalations mail to it and refresh
    writes carry it; 'devin-overseer' when it names none."""
    try:
        from agentflow_loop import hardware_alerts
        return hardware_alerts._overseer_actor(settings) or "devin-overseer"
    except Exception:                                                    # noqa: BLE001
        return "devin-overseer"


def _set_status(settings):
    def write(repo: str, file: str, status: str, expected: str, *,
              note: str | None = None, assigned_to: str | None = None) -> dict:
        from directive_queue_mcp import service
        return service.set_status(repo, file, status, expected, note=note,
                                  assigned_to=assigned_to,
                                  actor=_overseer(settings))
    return write


def _install_name() -> str:
    try:
        from directive_queue_mcp import config as queue_config
        return queue_config.install_name() or ""
    except Exception:                                                    # noqa: BLE001
        return ""


def extra_seams(settings, git=None, ctx=None) -> dict:
    """The resurface readers/writers janitor.default_seams folds in
    (send_mail comes from janitor_disk's set - same hardware_alerts
    function). A test's own seams namespace simply omits them: absent means
    skip, never probe. `git` is the caller's git seam - the pass's gate
    wrapper - so the branches probe dies on the budget like every other
    git call instead of keeping a private ungated copy of checks._git.
    `ctx` is the pass ctx when the caller is the pass itself: `prs`'s inner
    gh call wraps in the same gate, and `run_record`'s runs.jsonl scan
    memoizes to one table per pass instead of rescanning per row
    (Janitor_Pass_Respects_Budget)."""
    from agentflow_loop import checks                    # lazy: checks imports doctor
    git = git or checks._git
    last_runs = {}

    def _run_record(repo: str, file: str) -> dict | None:
        """The newest runs.jsonl record for the row - the table is read once
        per pass and memoized; a read that raises is never cached, so the
        census's fail-closed 'assume a run exists' leg is unchanged."""
        if "table" not in last_runs:
            last_runs["table"] = _last_runs() or {}
        return last_runs["table"].get((str(repo).lower(), str(file).lower()))

    return {"rows": lambda: _rows(settings),
            "read_state": _read_state,
            "run_record": _run_record,
            "repo_root": lambda repo: _repo_root(settings, repo),
            "branches": lambda root: _branches(root, git),
            "canonical_remote": _canonical_remote,
            "default_branch": _default_branch,
            "prs": lambda repo_root: _prs(repo_root, ctx=ctx),
            "worktrees": lambda: _worktrees(settings),
            "set_status": _set_status(settings),
            "overseer_actor": _overseer,
            "install_name": _install_name}


# --- actions ------------------------------------------------------------------


def _salvage_push(item, seams, cfg, counts, applying) -> str:
    """The git push or the would/cap/diverged outcome string - ff-only, never
    outside directive/*|feature/*, never a retry."""
    if not facts.branch_in_scope(str(item.get("name") or "")):
        return "report-only (outside the push namespaces)"
    if not item.get("ff"):
        return "report-only (diverged - not fast-forward)"
    if not applying:
        return "would salvage-push"
    if counts["actions"] >= cfg["max_actions_per_pass"]:
        return f"report-only (max_actions_per_pass {cfg['max_actions_per_pass']:g})"
    remote = str(item.get("remote") or "origin")
    name = str(item["name"])
    counts["actions"] += 1
    try:
        code, out_txt = seams.git(Path(item["repo_root"]), "push", remote, name)
        if code == 0:
            return "salvage-push"
        return f"push failed ({str(out_txt or 'nonzero exit')[:120]})"
    except Exception as exc:                                             # noqa: BLE001
        return f"push failed ({type(exc).__name__}: {exc})"[:160]


def _refresh(item, seams, cfg, counts, applying, install) -> str:
    """The Approved -> Approved refresh write or the would/cap/moved outcome."""
    if not applying:
        return "would refresh"
    if counts["actions"] >= cfg["max_actions_per_pass"]:
        return f"report-only (max_actions_per_pass {cfg['max_actions_per_pass']:g})"
    note = (f"resurface: Approved {float(item.get('approved_age_h') or 0):.0f}h "
            "with no run record - re-fire dispatch")[:300]
    counts["actions"] += 1
    write = getattr(seams, "set_status", None)
    if write is None:
        return "report-only (no set_status seam)"
    try:
        res = write(item["repo"], item["file"], "Approved", "Approved",
                    note=note,
                    assigned_to=census.repin(item.get("assigned_to"), install))
    except Exception as exc:                                             # noqa: BLE001
        res = {"error": f"{type(exc).__name__}: {exc}"}
    if not isinstance(res, dict) or "error" in (res or {}):
        err = (res or {}).get("error", "no result") if isinstance(res, dict) \
            else "no result"
        return f"moved ({str(err)[:120]})"          # refused write: record, never retry
    return "refresh"


def _mail_once(settings, text: str, now, seams, cfg, state) -> None:
    """One cooldowned overseer summary - stamped so identical text never
    re-sends inside mail_cooldown_min; a failed send is not stamped."""
    send = getattr(seams, "send_mail", None)
    if send is None:
        return
    key = hashlib.sha1(text.encode("utf-8")).hexdigest()[:16]
    mails = state.setdefault("mail", {})
    age = rep.age_s(now, mails.get(key))
    if age is not None and age < cfg["mail_cooldown_min"] * 60:
        return
    try:
        to_fn = getattr(seams, "overseer_actor", None)
        to = (to_fn(settings) if to_fn else "") or "all"
        sent = bool(send(settings, to, text, f"janitor-{KIND}"))
    except Exception:                                                    # noqa: BLE001
        sent = False
    if sent:
        mails[key] = now.isoformat()
        rep.save_json(rep.state_dir(settings) / "state.json", state)


# --- the pass -------------------------------------------------------------------


def resurface(settings, now, seams, out, ctx) -> None:
    """One census pass: classify every live queue row, every in-scope local
    branch and every worktree under the root in §3's table order, act on the
    two mechanical classes only under apply, then write the report on every
    logged pass."""
    cfg = _cfg(settings)
    applying = bool(cfg["apply"]) and not ctx["dry_run"]
    rows_fn = getattr(seams, "rows", None)
    if rows_fn is None:
        return                          # absent seam: silent no-op, never an error
    try:
        directives = list(rows_fn() or [])
    except Exception as exc:                                             # noqa: BLE001
        out["errors"].append(f"{KIND}: row enumeration failed: {exc}")
        return
    peers = census.peer_names(seams)
    install = ""
    fn = getattr(seams, "install_name", None)
    if fn is not None:
        try:
            install = str(fn() or "")
        except Exception:                                                # noqa: BLE001
            install = ""
    counts = {"actions": 0}
    report = {"ts": now.isoformat(timespec="seconds"),
              "apply": bool(cfg["apply"]), "dry_run": bool(ctx["dry_run"]),
              "rows": [], "queue_followup": [], "actions": 0, "counts": {}}
    # Branch -> owning row index, for the branch's peer_owned leg.
    row_by_branch = {}
    for d in directives:
        st = None
        read = getattr(seams, "read_state", None)
        if read is not None:
            try:
                st = read(getattr(d, "path", ""))
            except Exception:                                            # noqa: BLE001
                st = None
        branch = str(getattr(st, "branch", None)
                     or getattr(d, "branch", None) or "")
        if branch:
            row_by_branch[(str(getattr(d, "repo", "") or "").lower(), branch)] = \
                {"log": tuple(getattr(d, "queue_log", ()) or ())}
    def record(item, cls, reason, action):
        report["counts"][cls] = report["counts"].get(cls, 0) + 1
        age = item.get("approved_age_h") or item.get("row_age_h")
        if item["item"] == "branch":
            age = facts.age_hours(item.get("committed"), now)
        if item["item"] == "worktree":
            idle = item.get("idle_days")
            age = idle * 24 if idle is not None else None
        entry = {"class": cls, "repo": item.get("repo") or "",
                 "ref": item.get("file") or item.get("name") or "",
                 "path": item.get("path") or "",
                 "age": age, "evidence": reason, "action": action}
        report["rows"].append(entry)
        target = out["skipped"] if cls in ("protected", "peer_owned",
                                           "unknown") else out["reported"]
        label = item.get("file") or item.get("name") or item.get("path") or ""
        target.append(f"{KIND}: {item.get('repo') or '-'}: {label}: {cls} - "
                      f"{reason} [{action}]")

    prs_cache: dict = {}
    # 1. queue rows (each phase is its own budget ring: a cursor mid-phase
    # resumes there next pass, and the saved report marks itself partial)
    for d in janitor_budget.budgeted_rows(ctx, KIND, directives, out):
        status = str(getattr(d, "queue_label", None)
                     or getattr(d, "explicit_status", "") or "")
        if not getattr(d, "has_queue_block", True) \
                or status not in facts.ROW_STATUSES:
            continue                    # terminal/non-queue rows are not lost work
        try:
            item = census.row_item(d, seams, cfg, now, peers, prs_cache)
            cls, reason = facts.classify(item, cfg)
            if cls == "approved_never_dispatched":
                action = _refresh(item, seams, cfg, counts, applying, install)
            elif cls in ("status_lost", "review_no_pr"):
                action = "queue_followup"
                report["queue_followup"].append(
                    f"{item['repo']}/{item['file']}: {cls} - {reason}")
            else:
                action = "report-only" if cls not in ("protected", "peer_owned",
                                                      "unknown") else "keep"
            record(item, cls, reason, action)
        except Exception as exc:                                         # noqa: BLE001
            out["errors"].append(f"{KIND}: {getattr(d, 'repo', '?')}: {exc}")
    # 2. local branches
    repos_fn = getattr(seams, "repos", None)
    repos = []
    if repos_fn is not None:
        try:
            repos = [str(r) for r in repos_fn() or []]
        except Exception as exc:                                         # noqa: BLE001
            out["errors"].append(f"{KIND}: repo list failed: {exc}")
    branches_fn = getattr(seams, "branches", None)
    for repo in janitor_budget.budgeted_rows(
            ctx, KIND + ":branches", repos if branches_fn is not None else [],
            out):
        repo_root = census.root(seams, repo)
        remote = census.remote_for(seams, repo)
        try:
            local = branches_fn(repo_root) or []
        except Exception as exc:                                         # noqa: BLE001
            out["errors"].append(f"{KIND}: {repo}: branch scan failed: {exc}")
            continue
        for br in local:
            if not facts.branch_in_scope(str(br.get("name") or "")):
                continue                # out of the push namespaces - not in scope
            try:
                item = census.branch_item(repo, repo_root, remote, br, seams,
                                          row_by_branch, peers)
                cls, reason = facts.classify(item, cfg)
                action = _salvage_push(item, seams, cfg, counts, applying) \
                    if cls == "unpushed_branch" else "keep"
                record(item, cls, reason, action)
            except Exception as exc:                                     # noqa: BLE001
                out["errors"].append(f"{KIND}: {repo}/{br.get('name')}: {exc}")
    # 3. worktrees under the root
    live_forms = _live_slug_forms(directives)
    wt_fn = getattr(seams, "worktrees", None)
    if wt_fn is not None:
        try:
            entries = wt_fn() or []
        except Exception as exc:                                         # noqa: BLE001
            out["errors"].append(f"{KIND}: worktree census failed: {exc}")
            entries = []
        for entry in janitor_budget.budgeted_rows(ctx, KIND + ":worktrees",
                                                  entries, out):
            try:
                item = census.wt_item(entry, seams, cfg, now,
                                      lambda tail: _tail_live(tail, live_forms))
                cls, reason = facts.classify(item, cfg)
                record(item, cls, reason,
                       "report-only" if cls not in ("protected", "peer_owned",
                                                    "unknown") else "keep")
            except Exception as exc:                                     # noqa: BLE001
                out["errors"].append(f"{KIND}: {entry.get('path')}: {exc}")
    report["actions"] = counts["actions"]
    deferred = [d for d in out.get("deferred", ()) if d.startswith(KIND)]
    if deferred:
        report["deferred"] = deferred   # a budgeted pass is partial, honestly
    if ctx["log"] and not ctx["dry_run"] and report["queue_followup"]:
        state = rep.load_state(settings)
        _mail_once(settings,
                   f"resurface: {len(report['queue_followup'])} queue "
                   f"followup(s), {counts['actions']} action(s) - see "
                   f"{rep.report_path(settings)}",
                   now, seams, cfg, state)
    if ctx["log"]:
        rep.save_report(settings, report)


def _live_slug_forms(directives) -> dict:
    """{normalized slug form: row} for every non-terminal queue row - the
    live-row match an orphan_worktree's tail is measured against."""
    out = {}
    for d in directives:
        status = str(getattr(d, "queue_label", None)
                     or getattr(d, "explicit_status", "") or "")
        if status in ("Done", "Superseded"):
            continue
        repo = str(getattr(d, "repo", "") or "")
        name = getattr(d, "queue_name", None) \
            or Path(str(getattr(d, "path", "") or "")).name
        stem = Path(str(name).replace("/", "-").replace("\\", "-")).stem
        for form in facts.slug_forms(repo, stem):
            out[form] = d
    return out


def _tail_live(tail, live_forms) -> bool:
    """True when a worktree tail <repo>--<slug> parses to a live queue row."""
    if tail is None:
        return False
    return facts._slug_core(tail[1]) in live_forms
