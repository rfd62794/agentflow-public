"""`agentflow beat-report`: the overseer pane's six-line status read.

The `/overseer-loop` skill reports to Robert with this between beats
(Devin_Beat_Skill_Directive, 2026-09-25). It is built from
`oversight.swarm_status` (this install's status document plus each peer's
cached one) and the mailbox client, plus the dead-run and queue-decision reads
the pulse already owns. At most six lines (seven when the conflict map is
cheap to read), e.g.:

    mail: 2 new (devin-overseer: 1, tower: 1)
    sync: origin/main == upstream/main (0/0)
    runs: 3 live (laptop 1, tower 2); 1 dead: agentflow/x.md (run pid 9 is gone)
    queue: 2 Review, 3 Approved waiting, 4 Blocked
    needs Robert: none
    sweep: last 7m ago (applied 3h ago)
    conflicts: #11<>#12 silver.py; #14 vs main test_doctor.py

The conflicts line is the seventh, optional one: it shows only when the board's
cached open-PR list (<state_dir>/open-prs.json) is there to read - never a gh
call mid-beat.

A read that fails prints `<name>: unknown (<short reason>)` instead of raising -
a report that crashes is worse than one that admits a hole. Nothing here writes:
the mail read starts at the saved cursor but never advances it.
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

from agentflow_loop import dead_agents_age
from agentflow_loop.config import REPO_ROOT


def _mail_new(settings) -> list:
    """New mail for this actor since its saved cursor, hub and relay merged - read-only:
    the cursor is the agent's own and a report must never consume it (new_since passes
    it as an explicit `since`, so nothing is adopted or saved). A hub that is down while
    the relay answers is not an error; `unknown` means no road answered."""
    from agentflow_loop import mail_beat
    from directive_queue_mcp import mailbox_client
    block = mailbox_client.config_block()
    s = mailbox_client.settings(block=block)
    if s.problems:
        raise mailbox_client.MailboxError("; ".join(s.problems))
    return mail_beat.new_since(s, block, mailbox_client.load_cursor(s.cursor_name))


def _dead(settings) -> list[tuple[str, str]]:
    """(repo/file, why) for each In-progress directive whose run is gone - the
    pulse's own check, which is read-only and already knows the resume rules."""
    from agentflow_loop import pulse
    from directive_queue_mcp import runner, scanner
    return [(key, why) for key, _rec, why in
            pulse._dead_dispatches(settings, scan=scanner.scan_workspace,
                                   last_runs=runner.last_runs,
                                   pid_alive=runner.pid_alive)]


def _decisions(settings) -> list:
    """Directives waiting on a human move (decisions.pending), protected repos out."""
    from agentflow_loop import decisions as dec
    from agentflow_loop import deps as deps_mod
    directives = [d for d in deps_mod.default(settings, None).directives()
                  if getattr(d, "repo", None) not in settings.protected]
    return dec.pending(directives)


def _held(settings) -> list:
    """The flow level's last recorded holds - levels.json "held" is a list of
    {"key": "Repo/File.md", "reasons": [...]} written by every flow pass that ran
    queue maintenance. A held directive is retried on every pass; this is how the
    report names what waits and why between them. A missing file reads as no
    holds; a corrupt one raises - beat-digest must call that `unknown`, never
    treat it as an empty read (#523 review)."""
    import json
    try:
        text = (settings.state_dir / "levels.json").read_text(encoding="utf-8")
    except OSError:
        return []
    data = json.loads(text)
    if not isinstance(data, dict):
        raise ValueError("levels.json is not a JSON object")
    held = data.get("held")
    return held if isinstance(held, list) else []


def _conflicts_line(settings, git) -> str | None:
    """The open-PR conflict map as one `conflicts:` line, or None when it is
    not cheap: the open-PR list comes only from the board's own cache
    (<state_dir>/open-prs.json, written by agentflow_board.prs.collect) - a
    missing/unreadable cache, or no local checkout for a repo's PRs, omits the
    line rather than making a gh call inside a beat. The map itself is local
    git plumbing (merge-tree on last-fetched refs)."""
    import json
    from agentflow_loop import pr_conflicts
    try:
        data = json.loads((Path(settings.state_dir) / "open-prs.json")
                          .read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    by_repo: dict[str, list] = {}
    for e in data.get("prs") or []:
        if isinstance(e, dict) and e.get("branch"):
            name = str(e.get("repo") or "").split("/")[-1]
            if name:
                by_repo.setdefault(name, []).append(e)
    if not by_repo:
        return "conflicts: none"
    multi = len(by_repo) > 1
    parts, checked = [], False
    for name in sorted(by_repo):
        repo = Path(settings.workspace) / name
        if not (repo / ".git").exists():
            continue                              # no checkout here - not cheap
        refs = [((f"{name}#{e.get('number')}" if multi else f"#{e.get('number')}"),
                 f"origin/{e.get('branch')}") for e in by_repo[name]]
        if not refs:
            continue
        checked = True
        cmap = pr_conflicts.conflict_map(git, repo, refs)
        line = pr_conflicts.compact(cmap)
        if line != "none":
            parts.append(line)
    if not checked:
        return None
    return "conflicts: " + ("; ".join(parts) if parts else "none")


def _dispatch_skipped(settings) -> dict | None:
    """The flow level's last queue-step skip record - levels.json
    "dispatch_skipped" is {"at", "reason", "mode", "streak"}, written on every
    skipped queue step (pipeline-v2 D2 §3.E) and popped by a pass that reached
    queue_maintenance with dispatch_ok=True. None when the key is absent."""
    import json
    try:
        data = json.loads((settings.state_dir / "levels.json").read_text(encoding="utf-8"))
        rec = data.get("dispatch_skipped")
        return rec if isinstance(rec, dict) else None
    except (OSError, ValueError):
        return None


def _review_due(settings) -> list[str]:
    """The Review pile's drain lines (review_drain.due_lines) for this install's
    own actor - empty while every repo's pile is under its [wip] cap."""
    from agentflow_loop import review_drain
    from directive_queue_mcp import service
    return review_drain.due_lines(settings, actor=service.cli_actor())


def _cloud_line(settings):
    """The pilot cloud-spend line (pulse_line.acu_line, WP5) - None while the
    lane is off or unconfigured, so the report grows the line only when
    cloud spend exists to watch."""
    from agentflow_loop.cloud_agents import pulse_line
    return pulse_line.acu_line(settings)


def _opencode_line(settings):
    """The opencode lane's runs today per repo (off the ledger opencode_agent
    appends) and its weekly Go window - None while the lane is off."""
    from agentflow_loop import opencode_lane
    return opencode_lane.usage_line(settings)


def _dirt_line(settings) -> str | None:
    """The flow level's last repo-dirt scan (levels.json "dirt",
    Repo_Dirt_Classifier) as one line naming each dirty/blocked checkout's
    verdict - `dirt: N repos - <name> <verdict>(<type>); ... (scanned <age>
    ago)`. None when no record exists or nothing is dirty; a partial scan says
    so on the line."""
    import json
    try:
        data = json.loads((Path(settings.state_dir) / "levels.json")
                          .read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    rec = data.get("dirt")
    if not isinstance(rec, dict):
        return None
    repos = rec.get("repos")
    if not isinstance(repos, dict) or not repos:
        return None
    parts = []
    for name in sorted(repos)[:5]:
        row = repos.get(name)
        if isinstance(row, dict):
            parts.append(f"{name} {row.get('verdict', '?')}"
                         f"({row.get('type', '?')})")
    extra = f" +{len(repos) - 5}" if len(repos) > 5 else ""
    line = f"dirt: {len(repos)} repos - {'; '.join(parts)}{extra}"
    try:
        age = datetime.now() - datetime.fromisoformat(str(rec.get("at")))
        line += f" (scanned {int(age.total_seconds() // 60)}m ago"
    except (TypeError, ValueError):
        line += " (scanned ?"
    if rec.get("partial"):
        line += f", partial {rec.get('checked', '?')}/{rec.get('total', '?')}"
    return line + ")"


def _threads_line(settings):
    """The shared-threads unread count (threads.beat_line) - None while no
    thread has ever been posted, so the line appears only once threads exist.
    Its cursor is the beat's own, so 'unread' means since the last report."""
    from agentflow_loop import threads
    return threads.beat_line(settings.state_dir)


def _pickup_line(settings) -> str | None:
    """The queue-pickup report's one line (Queue_Pickup_Janitor WP6) - read
    from the saved report, never a live queue walk; no report prints nothing."""
    from agentflow_loop import janitor_queue_pickup
    return janitor_queue_pickup.pickup_line(janitor_queue_pickup.load_report(settings))


def _peers_line(settings) -> str | None:
    """The `peers:` line (Queue_Pickup_Janitor WP4) - each peer's freshness and
    its last-published pending counts, from the on-disk cache; never a probe."""
    from agentflow_loop import collective_peers
    return collective_peers.peers_line(settings)


def default_seams(settings) -> SimpleNamespace:
    """The real sources; a test passes its own namespace and never touches them."""
    from agentflow_loop import doctor, oversight, pulse
    return SimpleNamespace(
        swarm=lambda: oversight.swarm_status(settings),
        mail_new=lambda: _mail_new(settings),
        dead=lambda: _dead(settings),
        decisions=lambda: _decisions(settings),
        git=pulse._git,
        held=lambda: _held(settings),
        conflicts=lambda: _conflicts_line(settings, pulse._git),
        signing=lambda: doctor.commit_signing_check(),
        dispatch_skipped=lambda: _dispatch_skipped(settings),
        review_due=lambda: _review_due(settings),
        cloud=lambda: _cloud_line(settings),
        opencode=lambda: _opencode_line(settings),
        dirt=lambda: _dirt_line(settings),
        threads=lambda: _threads_line(settings),
        pickup=lambda: _pickup_line(settings),
        peers=lambda: _peers_line(settings),
    )


def _report(name: str, fn) -> str:
    """One line; a source that fails is `unknown`, never an exception."""
    try:
        return fn()
    except Exception as exc:                                             # noqa: BLE001
        return f"{name}: unknown ({type(exc).__name__}: {exc})"


def _mail_line(seams) -> str:
    msgs = seams.mail_new() or []
    if not msgs:
        return "mail: none"
    by_sender = {}
    for m in msgs:
        sender = str(m.get("from") or "?")
        by_sender[sender] = by_sender.get(sender, 0) + 1
    detail = ", ".join(f"{sender}: {n}" for sender, n in sorted(by_sender.items()))
    return f"mail: {len(msgs)} new ({detail})"


def _sync_line(settings, seams) -> str:
    """origin/main vs the publish remote's main (rfd62794's copy). (ahead/behind)
    counts are rev-list --left-right --count over the last-fetched refs - the
    pulse owns fetching, this report just reads."""
    from agentflow_loop import rfd_publish
    remote = str(rfd_publish.publish_cfg(settings).get("remote") or rfd_publish.DEFAULT_REMOTE)
    code, out = seams.git(REPO_ROOT, "remote")
    if code != 0:
        raise RuntimeError(out or f"git remote exited {code}")
    if remote not in out.split():
        return f"sync: origin/main only - no {remote} remote"
    code, counts = seams.git(REPO_ROOT, "rev-list", "--left-right", "--count",
                             f"origin/main...{remote}/main")
    parts = counts.split()
    if code != 0 or len(parts) != 2:
        raise RuntimeError(counts or f"git rev-list exited {code}")
    rel = "==" if parts == ["0", "0"] else "!="
    return f"sync: origin/main {rel} {remote}/main ({parts[0]}/{parts[1]})"


def _doc_runs(doc: dict) -> int:
    runs = doc.get("runs") if isinstance(doc.get("runs"), dict) else {}
    try:
        return len(runs.get("agentflow") or []) + int(runs.get("other_count") or 0)
    except (TypeError, ValueError):
        return len(runs.get("agentflow") or [])


def _runs_line(swarm: dict, seams) -> str:
    per_label = {}
    self_doc = swarm.get("self") if isinstance(swarm.get("self"), dict) else {}
    label = str(self_doc.get("label") or swarm.get("install") or "here")
    per_label[label] = _doc_runs(self_doc)
    for entry in (swarm.get("peers") or {}).get("items") or []:
        doc = entry.get("doc")
        if not isinstance(doc, dict):
            continue
        plabel = str(doc.get("label") or entry.get("install") or "peer")
        per_label[plabel] = per_label.get(plabel, 0) + _doc_runs(doc)
    total = sum(per_label.values())
    text = f"{total} live"
    if total:
        text += " (" + ", ".join(f"{k} {n}" for k, n in per_label.items() if n) + ")"
    dead = seams.dead() or []
    if dead:
        text += f"; {len(dead)} dead: " + ", ".join(f"{key} ({why})" for key, why in dead)
    return f"runs: {text}"


def _queue_line(swarm: dict, seams) -> str:
    """Queue standing across the swarm - the status document's own privacy split
    (AgentFlow by name, everything else by count) is preserved by summing.
    Held rows (admission/dependency holds, retried every flow pass) ride at the
    tail with their reasons."""
    from agentflow_loop import peers
    docs = [swarm.get("self")]
    docs += [e["doc"] for e in (swarm.get("peers") or {}).get("items") or []
             if isinstance(e.get("doc"), dict)]
    counts = {}
    for label in ("Review", "Approved", "Queued", "In progress", "Blocked"):
        counts[label] = sum(peers._queue_count(doc.get("queue"), label)
                            for doc in docs if isinstance(doc, dict))
    parts = [f"{counts[label]} {label}" + (" waiting" if label == "Approved" else "")
             for label in ("Review", "Approved", "Queued", "In progress", "Blocked")
             if counts[label]]
    text = "queue: " + (", ".join(parts) or "none")
    held_fn = getattr(seams, "held", None)
    held = []
    for item in (held_fn() if held_fn else []) or []:
        if isinstance(item, dict):
            key = str(item.get("key") or "?")
            reasons = "; ".join(str(r) for r in item.get("reasons") or [])
            held.append(f"{key} ({reasons})" if reasons else key)
        else:
            held.append(str(item))
    if held:
        text += "; held: " + ", ".join(held)
    return text


def _needs_robert_line(seams) -> str:
    rows = seams.decisions() or []
    if not rows:
        return "needs Robert: none"
    by_status = {}
    for row in rows:
        status = row.get("status") if isinstance(row, dict) else getattr(row, "status", "?")
        status = str(status or "?")
        by_status[status] = by_status.get(status, 0) + 1
    detail = ", ".join(f"{n} {status}" for status, n in
                       sorted(by_status.items(), key=lambda kv: (-kv[1], kv[0])))
    return f"needs Robert: {len(rows)} ({detail})"


def _signing_line(seams) -> str | None:
    """The doctor commit-signing row, surfaced only when it is not ok - the one
    extra line the report grows (Commit_Signing_Health_Directive: a broken
    code-sign helper must show between beats, an ok/off row stays silent)."""
    fn = getattr(seams, "signing", None)
    if fn is None:
        return None
    try:
        ok, msg = fn()
    except Exception as exc:                                             # noqa: BLE001
        return f"commit signing: unknown ({type(exc).__name__}: {exc})"
    return None if ok else str(msg)


def render(settings, seams=None) -> str:
    """At least six lines: mail, sync, runs, queue, needs Robert, and sweep.

    Optional conflict and commit-signing lines are added when relevant.
    """
    seams = seams or default_seams(settings)
    try:
        swarm = seams.swarm()
        swarm_err = None
    except Exception as exc:                                             # noqa: BLE001
        swarm, swarm_err = None, f"{type(exc).__name__}: {exc}"
    lines = [
        _report("mail", lambda: _mail_line(seams)),
        _report("sync", lambda: _sync_line(settings, seams)),
    ]
    if swarm_err is not None:
        lines += [f"runs: unknown ({swarm_err})", f"queue: unknown ({swarm_err})"]
    else:
        lines += [_report("runs", lambda: _runs_line(swarm, seams)),
                  _report("queue", lambda: _queue_line(swarm, seams))]
    lines.append(_report("needs Robert", lambda: _needs_robert_line(seams)))
    lines.append(_report("sweep", lambda: dead_agents_age.sweep_line(
        settings.state_dir, datetime.now())))
    conflicts_fn = getattr(seams, "conflicts", None)
    if conflicts_fn is not None:
        try:
            line = conflicts_fn()
        except Exception:                                            # noqa: BLE001
            line = None                   # a beat line that would block is omitted
        if line:
            lines.append(line)
    # The pilot's spend line rides the same optional-seam pattern: absent
    # seam, off lane or a failed read all print nothing - it never blocks.
    cloud_fn = getattr(seams, "cloud", None)
    if cloud_fn is not None:
        try:
            line = cloud_fn()
        except Exception:                                            # noqa: BLE001
            line = None
        if line:
            lines.append(line)
    # The opencode lane's line: same optional-seam pattern as the cloud line.
    opencode_fn = getattr(seams, "opencode", None)
    if opencode_fn is not None:
        try:
            line = opencode_fn()
        except Exception:                                            # noqa: BLE001
            line = None
        if line:
            lines.append(line)
    # Repo dirt (Repo_Dirt_Classifier): the flow level's last per-checkout
    # verdict record, same optional-seam pattern - a missing record or a
    # clean workspace prints nothing.
    dirt_fn = getattr(seams, "dirt", None)
    if dirt_fn is not None:
        try:
            line = dirt_fn()
        except Exception:                                            # noqa: BLE001
            line = None
        if line:
            lines.append(line)
    signing = _signing_line(seams)
    if signing is not None:
        lines.append(signing)
    # A skipped flow queue step is invisible without this line (D2 §3.E): the
    # record lives in levels.json, and a streak of N says the skip has held
    # for N consecutive passes.
    skip_fn = getattr(seams, "dispatch_skipped", None)
    try:
        rec = skip_fn() if skip_fn else None
    except Exception:                                                   # noqa: BLE001
        rec = None
    if isinstance(rec, dict) and rec.get("reason"):
        lines.append(f"flow dispatch skipped x{rec.get('streak', 1)} "
                     f"({rec.get('mode', '?')}): {rec['reason']}")
    # Review_Pile_Drain: `review-due:`/`propose-done:` lines ride under the
    # report, one per item, only while a pile is at/over its cap. An absent
    # seam or a failed source prints nothing - the lines are advisory.
    rd_fn = getattr(seams, "review_due", None)
    try:
        lines += [str(l) for l in (rd_fn() if rd_fn else []) or []]
    except Exception:                                                       # noqa: BLE001
        pass
    # Shared threads (Shared_Agent_Threads_Directive): the unread count rides
    # the same optional-seam pattern - a missing seam, no threads yet, or a
    # failed read all print nothing; threads are advisory, never a gate.
    th_fn = getattr(seams, "threads", None)
    if th_fn is not None:
        try:
            line = th_fn()
        except Exception:                                            # noqa: BLE001
            line = None
        if line:
            lines.append(line)
    # Queue pickup (Queue_Pickup_Janitor WP6): same optional-seam pattern -
    # no saved report, or a failed read, prints nothing.
    pk_fn = getattr(seams, "pickup", None)
    if pk_fn is not None:
        try:
            line = pk_fn()
        except Exception:                                            # noqa: BLE001
            line = None
        if line:
            lines.append(line)
    peers_fn = getattr(seams, "peers", None)
    if peers_fn is not None:
        try:
            line = peers_fn()
        except Exception:                                            # noqa: BLE001
            line = None
        if line:
            lines.append(line)
    return "\n".join(lines)


def main(settings) -> int:
    print(render(settings))
    return 0
