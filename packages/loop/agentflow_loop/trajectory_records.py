"""Record assembly for the trajectory harvester (silver spec §3.9, rollout D0).

trajectory.py owns the staging dir, the manifest, the once-a-day gate and the
CLI/tick entry points; this module turns the sources into the records they
stage: the normalized step list (Claude transcript lines, Devin node trees or
free-lane runs.jsonl rows), the queue-log material per directive, the outcome
chain (directive text at base commit, final diff, review findings, merge sha),
the data_class stamp, the secret-pattern warning count (re-exported from
trajectory_secrets) and the rejected/chosen preference pairs. Split out under
the 600-line architecture ratchet; imports run one direction only -
trajectory -> trajectory_records -> trajectory_secrets.
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timedelta
from pathlib import Path

from agentflow_loop import scorecard, silver
from agentflow_loop.trajectory_secrets import _secret_hits  # noqa: F401 (re-export)

#: Claude Code names a projects dir after the cwd with every non-alphanumeric
#: turned to "-" (agentflow_budget.lineage's "leaves and agents" comment
#: documents the same rule).
_PROJECT_RE = re.compile(r"[^A-Za-z0-9]")

#: Anything outside this becomes "_" in a trajectory filename; the exact
#: attempt_id is stored inside the record, the filename is only a name.
_SAFE_NAME_RE = re.compile(r"[^A-Za-z0-9_.-]")

#: runs.jsonl's second-precision `started` vs the queue log's minute-precision
#: `started` - the same moment, written a breath apart.
_DISPATCH_MATCH_S = 120

#: A free-lane line attaches to the attempt it ran inside: the dispatch window
#: plus slack for the queue's minute precision and the post-run check.
_FREE_BEFORE_S = 120
_FREE_AFTER_S = 300
_FREE_OPEN_SPAN_S = 3 * 3600

#: A flat agent-*.jsonl subagent transcript belongs to the session active
#: around it (agentflow_budget.lineage's rule, simplified to a time window).
_SUBAGENT_SLACK_S = 60


# ---- small shared helpers ----------------------------------------------------


def _project_name(path) -> str:
    return _PROJECT_RE.sub("-", str(path))


def _safe_name(attempt_id: str) -> str:
    return _SAFE_NAME_RE.sub("_", str(attempt_id))


def _step(role, type_, tool, input_, output, ts) -> dict:
    return {"role": role, "type": type_, "tool": tool,
            "input": input_, "output": output, "ts": ts}


def _iso_local(value) -> datetime | None:
    """An ISO timestamp (offset or trailing "Z") -> naive local; naive stays."""
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt.astimezone().replace(tzinfo=None) if dt.tzinfo else dt


def _started_dt(started) -> datetime | None:
    """A queue-log stamp ("2026-09-24 10:00") or an ISO one -> naive local."""
    return scorecard._when(str(started or "")) or _iso_local(started)


def _project_dir(root: Path, name: str) -> Path | None:
    try:
        for d in root.iterdir():
            if d.is_dir() and d.name.lower() == name.lower():
                return d
    except OSError:
        pass
    return None


# ---- transcripts -> normalized steps ------------------------------------------


def _first_ts(path: Path, limit: int = 50) -> str | None:
    """The first timestamped line's stamp - session start, cheaply."""
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            for i, line in enumerate(fh):
                if i >= limit:
                    break
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except ValueError:
                    continue
                if isinstance(obj, dict) and obj.get("timestamp"):
                    return str(obj["timestamp"])
    except OSError:
        pass
    return None


def _text_step(role, text, ts, type_="text") -> dict:
    """Assistant-side content is output; user/tool-side content is input."""
    if role == "assistant":
        return _step(role, type_, None, None, text, ts)
    return _step(role, type_, None, text, None, ts)


def _content_step(role, item, ts) -> dict | None:
    if isinstance(item, str):
        return _text_step(role, item, ts)
    if not isinstance(item, dict):
        return None
    t = item.get("type") or "text"
    if t == "tool_use":
        return _step(role, t, item.get("name"), item.get("input"), None, ts)
    if t == "tool_result":
        return _step(role, t, None, None, item.get("content"), ts)
    return _text_step(role, item.get("text") or item.get("thinking") or "", ts, t)


def _steps_of_line(obj: dict) -> list[dict]:
    ts = obj.get("timestamp")
    msg = obj.get("message")
    if isinstance(msg, dict):
        role = msg.get("role") or obj.get("type")
        content = msg.get("content")
        if isinstance(content, str):
            return [_text_step(role, content, ts)]
        if isinstance(content, list):
            return [s for s in (_content_step(role, item, ts)
                                for item in content) if s is not None]
        return [_step(role, obj.get("type"), None, None, None, ts)]
    for key in ("content", "attachment", "lastPrompt", "atis"):
        if obj.get(key) is not None:
            return [_step(obj.get("type"), obj.get("type"), None,
                          obj[key], None, ts)]
    return [_step(obj.get("type"), obj.get("type"), None, None, None, ts)]


def _claude_steps(path: Path) -> list[dict]:
    steps: list[dict] = []
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return steps
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        if isinstance(obj, dict):
            steps += _steps_of_line(obj)
    return steps


def _devin_steps(nodes) -> list[dict]:
    """sessions.db rows -> steps. A tool-role row's content is a tool_result;
    assistant/user text is a text step; tool_calls normalize to tool_use."""
    steps: list[dict] = []
    for node in nodes or []:
        if not isinstance(node, dict):
            continue
        role = node.get("role")
        ts = node.get("created_at") or node.get("timestamp")
        content = node.get("content")
        if role == "tool" or node.get("tool_call_id"):
            steps.append(_step(role or "tool", "tool_result", None, None,
                               content, ts))
        elif isinstance(content, list):
            for item in content:
                if isinstance(item, dict):
                    s = _content_step(role, item, ts)
                    if s is not None:
                        steps.append(s)
                elif isinstance(item, str):
                    steps.append(_text_step(role, item, ts))
        elif isinstance(content, str) and content:
            steps.append(_text_step(role, content, ts))
        for call in node.get("tool_calls") or []:
            if isinstance(call, dict):
                steps.append(_step(role or "assistant", "tool_use",
                                   call.get("name"), call.get("arguments"),
                                   None, ts))
    return steps


def _claude_session_file(projects_roots, workdir: str, started: str,
                         taken=None, ended: str = ""):
    """The transcript of a dispatched claude run: the projects dir is the
    workdir encoded; the file is the earliest unclaimed one whose first
    timestamp lands in [started, min(started + SESSION_WINDOW, ended)] -
    silver._match_session's join, claimed into `taken` the same way (Claude
    carries no agent id; `claude -p` has no verified --session-id flag)."""
    start = _started_dt(started)
    if start is None:
        return None
    taken = set() if taken is None else taken
    hi = start + silver.SESSION_WINDOW
    end = _started_dt(ended)
    # `ended` is minute-precision: its stamp covers the whole minute, so the
    # cap is the next minute's start, not the stamp's.
    end_hi = end + timedelta(minutes=1) if end is not None else None
    name = _project_name(workdir)
    for root in projects_roots:
        pdir = _project_dir(root, name)
        if pdir is None:
            continue
        best = best_ts = None
        for f in sorted(pdir.glob("*.jsonl")):
            if f.name.startswith("agent-") or f in taken:
                continue
            ts = _iso_local(_first_ts(f))
            if ts is None or not (start <= ts <= hi):
                continue
            if end_hi is not None and ts >= end_hi:
                continue
            if best_ts is None or ts < best_ts:
                best, best_ts = f, ts
        if best is not None:
            taken.add(best)
            return best
    return None


def _subagent_files(pdir: Path, session_file: Path, lo, hi) -> list[Path]:
    out = []
    nested = pdir / session_file.stem / "subagents"
    if nested.is_dir():
        out += sorted(nested.glob("*.jsonl"))
    for f in sorted(pdir.glob("agent-*.jsonl")):
        ts = _iso_local(_first_ts(f))
        if ts is None:
            continue
        slack = timedelta(seconds=_SUBAGENT_SLACK_S)
        if lo - slack <= ts <= hi + slack:
            out.append(f)
    return out


def _session_steps(projects_roots, workdir: str, started: str, gaps, mtimes,
                   taken=None, ended: str = ""):
    """Main session transcript plus the run's subagent transcripts."""
    f = _claude_session_file(projects_roots, workdir, started,
                             taken=taken, ended=ended)
    if f is None:
        gaps.append("no transcript")
        return []
    try:
        mtimes.append(f.stat().st_mtime)
    except OSError:
        pass
    steps = _claude_steps(f)
    ts_values = [t for t in (_iso_local(s.get("ts")) for s in steps)
                 if t is not None]
    if not ts_values:
        return steps
    lo, hi = min(ts_values), max(ts_values)
    for sub in _subagent_files(f.parent, f, lo, hi):
        try:
            mtimes.append(sub.stat().st_mtime)
        except OSError:
            pass
        for s in _claude_steps(sub):
            s["agent"] = sub.stem
            steps.append(s)
    return steps


# ---- queue-log material per directive ------------------------------------------


def _marks(log) -> list[dict]:
    """Per dispatch, in log order: (at, note, workdir, outcome_note). `at` is
    the same stamp scorecard stores as attempt.started, so a row pairs with
    its mark by equality, not position - --since filtering can hide earlier
    attempts without breaking the join."""
    marks: list[dict] = []
    for raw in log or []:
        m = scorecard._LINE_RE.match(str(raw).strip().lstrip("- ").strip())
        if not m:
            continue
        old, new = m.group("old").strip(), m.group("new").strip()
        note = (m.group("note") or "").strip()
        if new == "In progress":
            marks.append({"at": m.group("at"), "note": note,
                          "workdir": silver._worktree_of(note),
                          "outcome_note": None})
        elif old == "In progress" and marks:
            marks[-1]["outcome_note"] = note[:300]
    return marks


def _materials(workspace_root, row, cache) -> dict:
    """Read once per (repo, directive): the queue state (branch, base_commit,
    dispatch marks) and the current directive file."""
    key = (row.get("repo"), row.get("directive"))
    if key in cache:
        return cache[key]
    mat = {"repo_path": Path(workspace_root) / (row.get("repo") or ""),
           "name": row.get("directive"), "branch": None, "base_commit": None,
           "marks": [], "current_text": None}
    path = mat["repo_path"] / "docs" / "directives" / (row.get("directive") or "")
    try:
        mat["current_text"] = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        pass
    try:
        from directive_queue_mcp import store
        st = store.read_state(path)
    except OSError:
        st = None
    if st is not None:
        mat["base_commit"] = getattr(st, "base_commit", None)
        try:
            from directive_queue_mcp import scanner, worktree
            mat["branch"] = st.branch or worktree.branch_name(
                row.get("repo"), scanner.queue_name(path))
        except Exception:
            mat["branch"] = st.branch
        mat["marks"] = _marks(st.log)
    cache[key] = mat
    return mat


def _claim_mark(mat, row):
    """Pop the dispatch mark for this row (started stamps match exactly)."""
    pending = mat.get("marks") or []
    for i, m in enumerate(pending):
        if m["at"] == row.get("started"):
            return pending.pop(i)
    return None


# ---- outcome chain --------------------------------------------------------------


def _directive_text(mat, seams, gaps):
    """The directive text at the dispatch's base commit; the current file is
    the fallback when base text is unreadable, and the gap says so."""
    base = mat.get("base_commit")
    if base:
        code, out = seams.git(mat["repo_path"], "show",
                              f"{base}:docs/directives/{mat['name']}")
        if code == 0 and out:
            return out
        if mat.get("current_text") is not None:
            gaps.append("no directive text at base commit")
            return mat["current_text"]
    if mat.get("current_text") is None:
        gaps.append("no directive text")
    return mat.get("current_text")


def _branch_head(mat, seams):
    code, out = seams.git(mat["repo_path"], "rev-parse",
                          f"origin/{mat['branch']}")
    if code == 0 and out.split():
        return out.split()[0]
    code, out = seams.git(mat["repo_path"], "rev-parse", mat["branch"])
    if code == 0 and out.split():
        return out.split()[0]
    return None


def _final_diff(mat, seams, gaps):
    if not mat.get("base_commit"):
        gaps.append("no base commit")
        return None
    if not mat.get("branch"):
        gaps.append("no branch head")
        return None
    head = _branch_head(mat, seams)
    if head is None:
        gaps.append("no branch head")
        return None
    code, out = seams.git(mat["repo_path"], "diff",
                          f"{mat['base_commit']}..{head}")
    if code != 0:
        gaps.append("diff unreadable")
        return None
    return out


def _merge_sha(row, mat, seams):
    if row.get("merged") is not True or not mat.get("branch"):
        return None
    code, out = seams.git(mat["repo_path"], "merge-base",
                          mat["branch"], "origin/main")
    return out.split()[0] if code == 0 and out.split() else None


def _review_text(state_dir, row, gaps):
    reviews = Path(state_dir) / "reviews"
    name = (f"{_safe_name(row.get('repo'))}--"
            f"{_safe_name(Path(row.get('directive') or '').stem)}.md")
    path = reviews / name
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        pass
    try:
        for f in reviews.glob(f"*{_safe_name(row.get('directive') or '')}*"):
            return f.read_text(encoding="utf-8", errors="replace")
    except OSError:
        pass
    return None


def _dispatch_record(row, dispatch_runs, taken=None, agent_id=None):
    """The ledger line for this dispatch: the line whose `agent_id` equals the
    note's when it carries one, else the nearest unclaimed line within
    _DISPATCH_MATCH_S of the stamp. `taken` keeps one line to one attempt."""
    taken = set() if taken is None else taken
    if agent_id:
        for i, rec in enumerate(dispatch_runs):
            if i not in taken and rec.get("agent_id") == agent_id:
                taken.add(i)
                return rec
    start = _started_dt(row.get("started"))
    if start is None:
        return None
    best = best_d = None
    for i, rec in enumerate(dispatch_runs):
        if i in taken or str(rec.get("repo")) != row.get("repo") or \
                str(rec.get("file")) != row.get("directive"):
            continue
        ts = _iso_local(rec.get("started"))
        if ts is None:
            continue
        d = abs((ts - start).total_seconds())
        if d <= _DISPATCH_MATCH_S and (best_d is None or d < best_d):
            best, best_d = i, d
    if best is None:
        return None
    taken.add(best)
    return dispatch_runs[best]


def _free_attempts(row, free_runs):
    """Free-lane lines for this attempt: repo/file equal, `ts` inside the
    dispatch window (plus slack for minute precision and the post-run check)."""
    start = _started_dt(row.get("started"))
    if start is None:
        return []
    end = _started_dt(row.get("ended"))
    lo = start - timedelta(seconds=_FREE_BEFORE_S)
    hi = (end + timedelta(seconds=_FREE_AFTER_S)) if end else \
        (start + timedelta(seconds=_FREE_OPEN_SPAN_S))
    out = []
    for rec in free_runs:
        if str(rec.get("repo")) != row.get("repo") or \
                str(rec.get("file")) != row.get("directive"):
            continue
        ts = _iso_local(rec.get("ts"))
        if ts is not None and lo <= ts <= hi:
            out.append(rec)
    return out


def _free_steps(lines) -> list[dict]:
    return [_step("free", "attempt", rec.get("model"), None, rec,
                  rec.get("ts")) for rec in lines]


# ---- data class -------------------------------------------------------------------


def _data_class(repo: str) -> str:
    """"personal" or "team", from the canonical account the publish tool
    uses - ACCOUNT_LABELS in eval_cost.py is the same mapping. Unknown/failed
    lookups fail closed to "team" so mislabelled content never leaks the
    wrong way."""
    try:
        from directive_queue_mcp import config as qconfig
        account = qconfig.canonical_account(str(repo))
    except Exception:
        return "team"
    return "personal" if str(account) == "rfd62794" else "team"


PERSONAL_INSTALLS = ("personal-laptop", "cleanroom")


def _install_data_class(install) -> str:
    """Coordinator sessions have no repo, so their stamp comes from the install
    that ran them: personal-laptop/cleanroom are "personal"; anything else -
    tower-b, an unknown name, an unreadable or unset config - fails closed
    to "team", the same rule _data_class applies to attempt rows."""
    return "personal" if str(install or "") in PERSONAL_INSTALLS else "team"


# ---- pairs -------------------------------------------------------------------------


def _pairs(rows) -> list[dict]:
    """Rejected/chosen preference pairs (silver spec §3.9): within one
    (repo, directive) an attempt closed by a later accepted one is the
    rejected arm - prefer_done pairs A-won-over-B."""
    groups: dict[tuple, list] = {}
    for row in rows:
        groups.setdefault((row.get("repo"), row.get("directive")), []).append(row)
    out = []
    for key in sorted(groups, key=lambda k: (str(k[0]), str(k[1]))):
        attempts = groups[key]
        for i, early in enumerate(attempts):
            rejected = early.get("outcome") in ("blocked", "killed") or \
                early.get("accepted") is False
            if not rejected:
                continue
            chosen = next((later for later in attempts[i + 1:]
                           if later.get("accepted") is True), None)
            if chosen is not None:
                out.append({"directive": early.get("directive"),
                            "repo": early.get("repo"),
                            "rejected": early.get("attempt_id"),
                            "chosen": chosen.get("attempt_id")})
    return out


# ---- the per-source records ---------------------------------------------------------


def _attempt_record(row, mat, mark, *, seams, state_dir, projects_roots,
                    dispatch_runs, free_runs, mtimes) -> dict:
    from directive_queue_mcp import runner as qrunner
    gaps = list(row.get("gaps") or [])
    record = dict(row)
    record.update({"kind": "attempt",
                   "data_class": _data_class(row.get("repo") or ""),
                   "branch": mat.get("branch"),
                   "outcome_note": mark.get("outcome_note") if mark else None,
                   "gaps": gaps})
    record["directive_text"] = _directive_text(mat, seams, gaps)
    agent = str(row.get("agent") or "")
    if agent in qrunner.DEVIN_AGENTS:
        sid = row.get("session_id")
        record["steps"] = _devin_steps(seams.nodes(sid)) if sid else []
        if sid and not record["steps"]:
            gaps.append("empty node tree")
    elif agent in qrunner.FREE_AGENTS:
        attempts = _free_attempts(row, free_runs)
        record["free_attempts"] = attempts
        record["steps"] = _free_steps(attempts)
        if not attempts:
            gaps.append("no free-lane records")
    else:
        workdir = mark.get("workdir") if mark else None
        if not workdir:
            gaps.append("no worktree in dispatch note")
            record["steps"] = []
        else:
            record["steps"] = _session_steps(
                projects_roots, workdir, row.get("started"), gaps, mtimes,
                taken=mat.setdefault("taken_transcripts", set()),
                ended=row.get("ended") or "")
    record["dispatch"] = _dispatch_record(
        row, dispatch_runs, mat.setdefault("taken_runs", set()),
        agent_id=silver._agent_id_of(mark.get("note")) if mark else None)
    record["final_diff"] = _final_diff(mat, seams, gaps)
    record["verify_report"] = None
    gaps.append("no verify report")     # nothing persists verify output today
    record["review_findings"] = _review_text(state_dir, row, gaps)
    record["merge_sha"] = _merge_sha(row, mat, seams)
    log_path = (record["dispatch"] or {}).get("log")
    if log_path and (not record["steps"] or
                     agent in qrunner.FREE_AGENTS):
        try:
            record["log_text"] = Path(log_path).read_text(
                encoding="utf-8", errors="replace")
        except OSError:
            pass
    return record


def _coordinator_files(projects_roots, workspace_root):
    """Interactive overseer sessions: every *.jsonl under the plain workspace
    project dir (C:\\GitHub -> C--GitHub), subagent dirs included."""
    name = _project_name(workspace_root)
    for root in projects_roots:
        pdir = _project_dir(root, name)
        if pdir is None:
            continue
        yield pdir, sorted(pdir.rglob("*.jsonl"))
