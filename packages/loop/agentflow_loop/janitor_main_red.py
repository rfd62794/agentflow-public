"""The `main_red` janitor kind (Main_Red_Fast_Lane directive, item 5):
report-first, off by default under `[janitor.kinds] main_red = true`.

Each pass reads the newest sha-keyed evidence for every workspace repo's
default branch through main_red.detect and writes
`<state_dir>/janitor/main_red/report.{json,md}` - a red reading is a fact
the `main-red:` doctor row and Robert can act on. A red repo also earns one
cooldowned alert mail to the install overseer (disk_guard._mail_once's
stamped send_mail seam, [janitor.main_red] mail_cooldown_min).

With `[janitor.main_red] apply = true` - and only then - a red repo files
ONE priority fix directive through the queue write path: the file lands as
Draft (store.create_file, the spawn verb's own writer) then moves to Queued
through service.set_status with expected_status, assigned devin, Priority
high, carrying the `fixes-main-red:` line. Caps: one filing per pass,
`max_open_fixes` open fixes per repo, `cooldown_min` between filings. A
refused write records `moved` and is never retried. A dry-run pass writes
nothing and sends nothing.
"""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

from agentflow_loop import main_red, main_red_flag

KIND = "main_red"
_LIVE = {"Draft", "Queued", "Approved", "In progress", "Review"}


def _state_root(settings) -> Path | None:
    state_dir = getattr(settings, "state_dir", None)
    return Path(state_dir) / "janitor" / KIND if state_dir else None


def _load_json(path) -> dict | None:
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def _save_json(path, data) -> None:
    try:
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        Path(path).write_text(json.dumps(data, indent=1, sort_keys=True) + "\n",
                              encoding="utf-8")
    except OSError:
        pass


def _load_report(settings) -> dict | None:
    root = _state_root(settings)
    return _load_json(root / "report.json") if root else None


def _age_minutes(now, ts) -> float | None:
    try:
        then = datetime.fromisoformat(str(ts))
        return (now.replace(tzinfo=None) - then.replace(tzinfo=None)).total_seconds() / 60
    except (TypeError, ValueError, AttributeError):
        return None


def _base_head(seams, repo_root, base: str) -> str:
    """<remote>/<base>'s resolved sha, "" when nothing can answer."""
    git = getattr(seams, "git", None)
    if git is None:
        return ""
    from agentflow_loop import verify_reports
    remote = verify_reports._remote(repo_root, Path(repo_root).name)
    code, out = git(repo_root, "rev-parse", "--verify", "-q", f"{remote}/{base}")
    return out.strip().splitlines()[0] if code == 0 and out.strip() else ""


def _open_fixes(repo_root) -> list[str]:
    """docs/directives rows carrying a well-formed `fixes-main-red:` flag on a
    live status - a fix already filed, whatever wrote it."""
    from directive_queue_mcp import queue_block as qb
    hits = []
    try:
        files = sorted((Path(repo_root) / "docs" / "directives").glob("*.md"))
    except OSError:
        return []
    for path in files:
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if not main_red_flag.flagged(text):
            continue
        state = qb.parse(text)
        if state is not None and (state.status or "") in _LIVE:
            hits.append(path.name)
    return hits


def _fix_name(status: dict, now) -> str:
    sha = str(status.get("sha") or "unknown")[:7]
    return f"Main_Red_Fix_{now:%Y%m%d}_{sha}_Directive.md"


def _directive_text(repo, base, status, actor, now) -> str:
    from directive_queue_mcp import queue_block as qb, store
    failing = [str(f) for f in (status.get("failing") or [])]
    shown = ", ".join(failing[:8]) or "(see the janitor report)"
    block = qb.render(qb.QueueState(
        status="Draft", assigned_to="devin", kind="build", priority="high",
        log=(f"{store.now_stamp()} · {actor} · none → Draft — filed by the "
             f"{KIND} janitor kind",)))
    return (
        f"# Fix red main: {repo} @ {str(status.get('sha') or '')[:12]}\n\n"
        "**Assignee:** devin. **Size:** S.\n\n"
        "## Why this exists\n\n"
        f"The `{KIND}` janitor kind read {status.get('source') or '?'} evidence "
        f"({status.get('since') or '?'}) marking {repo}'s default branch "
        f"({base}) red at {status.get('sha') or '?'}.\n\n"
        f"Failing: {shown}\n\n"
        "## Scope\n\n"
        "Make the default branch's own suite read 0 failed, 0 errors, "
        "0 skipped on the head's own tree. The failing tests named above are "
        "the scope; nothing else moves.\n\n"
        f"fixes-main-red: {failing[0] if failing else 'all'}\n\n{block}\n")


def _create_file(path, repo_root, text, status, actor) -> None:
    from directive_queue_mcp import store
    store.create_file(path, repo_root, text, status, actor)


def _set_status(repo, filename, status, expected_status, *, note=None,
                actor=None):
    from directive_queue_mcp import service
    return service.set_status(repo, filename, status, expected_status,
                              note=note, actor=actor)


def _actor(seams) -> str:
    actor = getattr(seams, "actor", None)
    if actor:
        return str(actor)
    try:
        from directive_queue_mcp import service
        return service.cli_actor() or f"{KIND}-janitor"
    except Exception:                                                    # noqa: BLE001
        return f"{KIND}-janitor"


def _file_fix(settings, seams, repo, repo_root, base, status, now) -> str:
    """The one write: Draft file then Queued with expected_status.
    'filed <name>' | 'moved: <reason>' | 'exists' | 'error: <what>'."""
    filename = _fix_name(status, now)
    actor = _actor(seams)
    create = getattr(seams, "queue_create", None) or _create_file
    set_status = getattr(seams, "queue_set_status", None) or _set_status
    try:
        create(repo_root / "docs" / "directives" / filename, repo_root,
               _directive_text(repo, base, status, actor, now), "Draft", actor)
    except FileExistsError:
        return "suppressed: fix file exists"
    except Exception as exc:                                             # noqa: BLE001
        return f"error: {filename} not written ({type(exc).__name__})"
    try:
        res = set_status(repo, filename, "Queued", "Draft",
                         note=f"filed by the {KIND} janitor kind", actor=actor)
    except Exception as exc:                                             # noqa: BLE001
        res = {"error": str(exc)}
    if isinstance(res, dict) and "error" in res:
        return f"moved: {res['error']}"
    return f"filed {filename}"


def _last_filed(settings) -> str:
    root = _state_root(settings)
    return str((_load_json(root / "state.json") or {}).get("last_filed_at") or "") \
        if root else ""


def _stamp_filed(settings, now) -> None:
    root = _state_root(settings)
    if root:
        _save_json(root / "state.json", {"last_filed_at": now.isoformat()})


def _alert(settings, seams, now, repo, base, status, cfg) -> None:
    """One alert mail per repo per mail_cooldown_min - inert without the
    send_mail seam, never on a dry run (the caller's gate)."""
    from agentflow_loop import disk_guard
    disk_guard._mail_once(
        settings, f"{KIND}-{repo}",
        f"main red: {repo}/{base} @ {str(status.get('sha') or '')[:7]} "
        f"failing {', '.join(status.get('failing') or [])[:160] or 'see report'}",
        f"{KIND}-{repo}", now, seams,
        cooldown_min=cfg["mail_cooldown_min"], state_name="main_red_mail.json")


def _act(settings, seams, now, repo, repo_root, base, status, cfg,
         dry_run) -> str:
    """The report's action cell for a red repo: what happened or would."""
    open_fixes = _open_fixes(repo_root)
    if len(open_fixes) >= cfg["max_open_fixes"]:
        return f"suppressed: open fix ({', '.join(open_fixes[:2])})"
    age = _age_minutes(now, _last_filed(settings))
    if age is not None and age < cfg["cooldown_min"]:
        return f"suppressed: cooldown ({int(cfg['cooldown_min'] - age)}m left)"
    if not cfg["apply"]:
        return "reported only (apply = false)"
    if dry_run:
        return "would file fix (dry run)"
    action = _file_fix(settings, seams, repo, repo_root, base, status, now)
    if action.startswith("filed"):
        _stamp_filed(settings, now)
    return action


def _render_md(report: dict) -> str:
    lines = [f"# main_red janitor report - {report['at']}", "",
             f"apply: {report['apply']} · cooldown {report['cooldown_min']}m · "
             f"max_open_fixes {report['max_open_fixes']}", "",
             "| repo | branch | status | sha | failing | action |",
             "|---|---|---|---|---|---|"]
    for r in report["repos"]:
        lines.append(
            f"| {r['repo']} | {r['branch']} | {r['status']} | "
            f"{str(r.get('sha') or '')[:7] or '-'} | "
            f"{', '.join(r.get('failing') or [])[:60] or '-'} | "
            f"{r.get('action') or '-'} |")
    return "\n".join(lines) + "\n"


def _write_report(settings, report: dict) -> None:
    root = _state_root(settings)
    if root is None:
        return
    try:
        root.mkdir(parents=True, exist_ok=True)
        (root / "report.json").write_text(json.dumps(report, indent=1),
                                          encoding="utf-8")
        (root / "report.md").write_text(_render_md(report), encoding="utf-8")
    except OSError:
        pass


def doctor_line(settings) -> tuple[bool, str]:
    """The `main-red:` doctor row - the kind's last report, never a fresh
    scan. A red row is a fail; a missing report is ok ("could not look")."""
    data = _load_report(settings)
    if data is None:
        return True, "main-red: no report yet"
    repos = data.get("repos") or []
    red = [r for r in repos if r.get("status") == "red"]
    if not red:
        return True, (f"main-red: {len(repos)} repo(s) checked "
                      f"{data.get('at', '?')}, none red")
    names = ", ".join(str(r.get("repo")) for r in red)
    return False, (f"main-red: {names} - default branch red "
                   f"({data.get('at', '?')})")


def main_red_kind(settings, now, seams, out, ctx) -> None:
    """One pass over every workspace repo's default branch: detect, report,
    alert once, and - only under apply - file one priority fix."""
    from agentflow_loop import default_base, janitor_budget
    state_dir = getattr(settings, "state_dir", None)
    if state_dir is None:
        out["errors"].append("main_red: no state_dir configured")
        return
    cfg = main_red.cfg(settings)
    dry_run = ctx["dry_run"]
    workspace = Path(getattr(settings, "workspace", "") or ".")
    rows = []
    filed = 0
    repos = sorted(str(r) for r in (seams.repos() or []))
    for repo in janitor_budget.budgeted_rows(ctx, KIND, repos, out):
        if seams.is_protected(repo):
            continue
        repo_root = workspace / repo
        try:
            base = default_base.resolve_base(repo_root)
        except Exception:                                                # noqa: BLE001
            base = "main"
        status = main_red.detect(state_dir, repo, base,
                                 head_sha=_base_head(seams, repo_root, base) or None,
                                 settings=settings, now=now)
        row = {"repo": repo, "branch": base, **status, "action": "none"}
        if status["status"] == "red":
            if ctx["log"] and not dry_run:
                _alert(settings, seams, now, repo, base, status, cfg)
            if filed == 0:
                row["action"] = _act(settings, seams, now, repo, repo_root,
                                     base, status, cfg, dry_run)
                filed += row["action"].startswith("filed")
            else:
                row["action"] = "suppressed: one filing per pass"
            out["reported"].append(
                f"main_red: {repo}/{base} @ {str(status.get('sha') or '')[:7]} "
                f"red ({len(status.get('failing') or [])} failing) - "
                f"{row['action']}")
        rows.append(row)
    if ctx["log"]:
        _write_report(settings,
                      {"kind": KIND, "at": now.isoformat(), "apply": cfg["apply"],
                       "cooldown_min": cfg["cooldown_min"],
                       "max_open_fixes": cfg["max_open_fixes"], "repos": rows})
