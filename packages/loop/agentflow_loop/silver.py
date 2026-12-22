"""Silver rows: one enriched training/eval row per dispatch attempt.

Eval phase 1 (`agentflow_loop.scorecard`) already parses every directive's queue log
into Attempt records; the dispatch ledger and Devin's sessions.db hold what the log
cannot - the worktree a run was given, the first tool calls it made, the commands it
was refused, and the tokens it burned. Silver joins them: one row per attempt that
never invents a value it cannot read (missing = null, and a `gaps` list naming what
was missing).

Read-only everywhere except its own output file: the queue is parsed, never written;
protected repos are never read; sessions.db opens `file:...?mode=ro` the way
devin_cli_mcp.registry and agentflow_models.usage already do. Command strings are
truncated and secret-shaped values redacted before they leave the process.
"""

from __future__ import annotations

import csv
import json
import re
from datetime import datetime, timedelta
from pathlib import Path

from agentflow_loop import precheck, scorecard
from agentflow_loop import silver_seams


# The seam helpers live in silver_seams (600-line ratchet); these thin names stay
# on silver so `monkeypatch.setattr(silver, "_git", ...)` keeps intercepting.
def _git(repo_path: Path, *args: str) -> tuple[int, str]:
    return silver_seams._git(repo_path, *args)


def _sessions_db():
    return silver_seams._sessions_db()


def default_seams():
    """silver_seams' seams, with git resolved through silver._git at call time."""
    seams = silver_seams.default_seams()
    seams.git = lambda *a, **k: _git(*a, **k)
    return seams


MAX_COMMAND_CHARS = 300
REDACTED = "[redacted]"
#: A session belongs to an attempt when it was created in this window after dispatch.
SESSION_WINDOW = timedelta(minutes=10)

# Values matching these never leave the process: env assignments, "token", bearer
# headers and the GitHub/API key prefixes seen in real commands.
_SECRET_RE = re.compile(r"KEY=|token|Bearer\s|ghp_|gho_|sk-", re.IGNORECASE)

# "dispatched <agent> on <install> in <workdir>; ..." - the workdir is the
# path-looking text between " in " and the next ';' (the note may then append
# "; base ...", "; copied ...", "; lane=...").
_WORKTREE_RE = re.compile(r"\bin\s+([A-Za-z]:[\\/][^;]*?|\\\\[^;]+?|/[^;]+?)\s*(?:;|$)")

#: "; agent_id=<ulid>" on the dispatch note - the run's own id, minted by
#: service._dispatch before the -> In progress write. Notes from before the
#: exact-join-key change carry no such tail; they join by time as before.
#: The pattern itself lives on scorecard, which parses the note into Attempt.
_AGENT_ID_RE = scorecard._AGENT_ID_RE

#: Row field order - jsonl objects and the csv header share it.
FIELDS = (
    "attempt_id", "repo", "directive", "install", "data_class", "agent", "model", "agent_type",
    "lane",
    "started", "ended", "minutes", "outcome", "cause", "accepted",
    "directive_chars", "sandbox_needs", "check_command",
    "session_id", "first_tool_calls", "refused",
    "tool_calls", "tokens_in", "tokens_out", "merged", "gaps",
    "redaction",
)

# registry's per-call target keys, in preference order: an exec call's command,
# else the path a write/edit named.
_TARGET_KEYS = ("command", "file_path", "path", "filename", "workdir")


def _clean(value) -> str | None:
    """Truncate a command string and redact it outright when it carries a secret."""
    if value is None:
        return None
    text = str(value)
    if _SECRET_RE.search(text):
        return REDACTED
    return text[:MAX_COMMAND_CHARS]


def _worktree_of(note: str) -> str | None:
    match = _WORKTREE_RE.search(note or "")
    return match.group(1) if match else None


def _agent_id_of(note: str) -> str | None:
    """The dispatch's own ULID from its -> In progress note, or None on notes
    written before the key existed."""
    match = _AGENT_ID_RE.search(note or "")
    return match.group(1) if match else None


def _bound_session(run_records, agent_id: str, taken: set) -> str | None:
    """The real sessions.db id bound to `agent_id`'s Devin run record - the
    exact agent_id -> RunRecord -> session_id path. A record still under its
    provisional slug (session_id == slug) has bound nothing yet, and an id
    already claimed cannot serve a second attempt. Dict-shaped seam rows and
    devin_cli_mcp.runs.RunRecord objects both answer."""
    for rec in run_records or ():
        rid = rec.get("agent_id") if isinstance(rec, dict) \
            else getattr(rec, "agent_id", None)
        if rid != agent_id:
            continue
        sid = rec.get("session_id") if isinstance(rec, dict) \
            else getattr(rec, "session_id", None)
        slug = rec.get("slug") if isinstance(rec, dict) \
            else getattr(rec, "slug", "")
        if sid and sid != slug and sid not in taken:
            return sid
        return None
    return None


def _dispatch_notes(log) -> list[str]:
    """The note of each `-> In progress` log line, in order - index i is the
    dispatch that opened attempts()[i]."""
    notes = []
    for raw in log:
        m = scorecard._LINE_RE.match(str(raw).strip().lstrip("- ").strip())
        if m and m.group("new").strip() == "In progress":
            notes.append((m.group("note") or "").strip())
    return notes


def _epoch(value) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    return None


def _match_session(sessions: list[dict], started: str,
                   taken: set | None = None, ended: str = "") -> dict | None:
    """The earliest unclaimed session created within SESSION_WINDOW after the
    dispatch started; the match is added to `taken`.

    `started` is the queue log's minute-precision local stamp; `created_at` is an
    epoch second. A stamp with no time-of-day cannot bound a window - no match.
    Sessions.db shares no key with old queue notes, so for them time is all
    there is: callers walk a directive's attempts in log order with one `taken`
    set, the n-th attempt gets the n-th session, and no session serves two
    attempts. Equal `created_at` breaks on session id, so the pairing never
    depends on the order sessions are listed. `ended` caps the window's upper
    bound when known - a session created after its attempt ended cannot belong
    to it.
    """
    if not started or len(started) <= 10:
        return None
    start = scorecard._when(started)
    if start is None:
        return None
    taken = set() if taken is None else taken
    lo = start.timestamp()
    hi = (start + SESSION_WINDOW).timestamp()
    end = scorecard._when(str(ended or ""))
    # `ended` is minute-precision like `started`: the stamp covers its whole
    # minute, so "created after ended" means a later minute - the cap is the
    # next minute's start, not the stamp's.
    end_hi = (end + timedelta(minutes=1)).timestamp() if end is not None else None
    best, best_key = None, None
    for s in sessions:
        created = _epoch(s.get("created_at"))
        if created is None or not (lo <= created <= hi) or s.get("id") in taken:
            continue
        if end_hi is not None and created >= end_hi:
            continue
        key = (created, str(s.get("id")))
        if best is None or key < best_key:
            best, best_key = s, key
    if best is not None:
        taken.add(best.get("id"))
    return best


def _call_of(call: dict) -> dict:
    args = call.get("arguments") or {}
    target = None
    for key in _TARGET_KEYS:
        if args.get(key):
            target = str(args[key])
            break
    return {"tool": call.get("name"), "command_or_target": _clean(target)}


def _rollup_tokens(metadata) -> tuple[int | None, int | None] | None:
    """sessions.metadata.response_dimensions -> (input, output), the rollup
    `/session-stats` prints (devin_track._rollup_metrics' shape)."""
    dims = (metadata or {}).get("response_dimensions") if isinstance(metadata, dict) else None
    if not isinstance(dims, list):
        return None
    found: dict[str, int] = {}
    for dim in dims:
        if not isinstance(dim, dict):
            continue
        kind = dim.get("kind") or {}
        metric = kind.get("CumulativeMetric") if isinstance(kind, dict) else None
        value = metric.get("value") if isinstance(metric, dict) else None
        if dim.get("uid") in ("input_tokens", "output_tokens") \
                and isinstance(value, (int, float)) and not isinstance(value, bool):
            found[dim["uid"]] = int(value)
    return (found.get("input_tokens"), found.get("output_tokens")) if found else None


def _node_tokens(nodes: list[dict]) -> tuple[int | None, int | None]:
    """Sum assistant turns' metadata.metrics, each request_id once - the
    per-node fallback devin_track._node_totals uses for sessions with no rollup."""
    seen: set[str] = set()
    tin = tout = 0
    found = False
    for node in nodes:
        if node.get("role") != "assistant":
            continue
        meta = node.get("metadata")
        if not isinstance(meta, dict):
            meta = {}
        rid = meta.get("request_id")
        if rid is not None:
            if rid in seen:
                continue
            seen.add(rid)
        metrics = meta.get("metrics")
        if not isinstance(metrics, dict):
            continue
        for uid in ("input_tokens", "output_tokens"):
            value = metrics.get(uid)
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                found = True
                if uid == "input_tokens":
                    tin += int(value)
                else:
                    tout += int(value)
    return (tin, tout) if found else (None, None)


def _merged(repo_path: Path, branch: str, seams) -> bool | None:
    """True/False from `merge-base --is-ancestor <branch> origin/main`; None when
    git could not answer (exit codes other than 0/1 mean error, not ancestry)."""
    code, _ = seams.git(repo_path, "merge-base", "--is-ancestor", branch, "origin/main")
    if code == 0:
        return True
    if code == 1:
        return False
    return None


def _directive_chars(repo_path: Path, name: str, base_commit: str | None,
                     text: str | None, seams) -> int | None:
    """Length of the directive at the dispatch's base commit, else of the file now."""
    if base_commit:
        code, out = seams.git(repo_path, "show", f"{base_commit}:docs/directives/{name}")
        if code == 0:
            return len(out or "")
    return len(text) if text is not None else None


def _data_class(repo: str) -> str:
    """personal | team (spec §3.1). Personal only when the repo's canonical GitHub account
    is Robert's own; anything else - a team override, an unknown account, an empty repo
    name - is team, which fails closed."""
    from directive_queue_mcp import config as qconfig
    if not repo:
        return "team"
    try:
        account = qconfig.canonical_account(repo)
    except Exception:                                                    # noqa: BLE001
        return "team"
    return "personal" if str(account or "").lower() == qconfig._CANONICAL_DEFAULT.lower() \
        else "team"


def _attempt_ids(repo: str, directive: str, attempts) -> list[str]:
    """`<repo>/<directive>@<started>` per attempt, `#<n>` on the n-th (n >= 2) that
    shares a start minute with an earlier one.

    The queue log is minute-precision and is the only per-dispatch record every
    install shares (runs.jsonl's pid and second stamp live on the dispatching
    machine alone), so a re-dispatch in the same minute is told apart by its
    place in the append-only log: the first keeps the plain id, the rest number on.
    """
    seen: dict[str, int] = {}
    out = []
    for a in attempts:
        n = seen[a.started] = seen.get(a.started, 0) + 1
        base = f"{repo}/{directive}@{a.started}"
        out.append(base if n == 1 else f"{base}#{n}")
    return out


def _row(repo_path: Path, directive_path: Path, state, a: scorecard.Attempt,
         dispatch_note: str, text: str | None, seams, devin_agents, branch,
         attempt_id: str, antigravity_agents=(), state_dir=None,
         taken_sessions: set | None = None, run_records=()) -> dict:
    from directive_queue_mcp import sandbox, scanner

    gaps: list[str] = []
    needs = sandbox.parse_needs(text) if text is not None else None
    if needs and needs.malformed:
        gaps.append("malformed sandbox needs")
    if text is None:
        gaps.append("no directive text")

    merged = _merged(repo_path, branch, seams)
    if merged is None:
        gaps.append("merged unknown")

    session_id, first_tool_calls, refused = None, [], []
    tool_calls = tokens_in = tokens_out = None
    if a.agent in antigravity_agents:
        # The antigravity lane's token metrics come from the wrapper's own ledger
        # (<state_dir>/antigravity/runs.jsonl), which records agy's usage object
        # verbatim - no sessions.db exists for it.
        from agentflow_loop import antigravity_run
        record = antigravity_run.ledger_record(state_dir, a.repo, a.directive, a.started)
        if record is None:
            gaps.append("no antigravity ledger row")
        else:
            usage = record.get("usage") or {}
            tokens_in = usage.get("input_tokens")
            out = usage.get("output_tokens")
            think = usage.get("thinking_tokens")
            tokens_out = (out or 0) + (think or 0) if (out is not None or think is not None) else None
            if tokens_in is None and tokens_out is None:
                gaps.append("no token metrics")
    elif a.agent not in devin_agents:
        gaps.append("not a devin dispatch")
    else:
        workdir = _worktree_of(dispatch_note)
        if workdir is None:
            gaps.append("no worktree in dispatch note")
        else:
            taken = taken_sessions if taken_sessions is not None else set()
            agent_id = _agent_id_of(dispatch_note)
            sessions = seams.sessions_for(workdir)
            session = None
            if agent_id:
                # Exact join first: the queue-dispatched run's own id names its
                # Devin run record, whose late-bound session_id is the session.
                bound = _bound_session(run_records, agent_id, taken)
                if bound is not None:
                    taken.add(bound)
                    session = next(
                        (s for s in sessions if s.get("id") == bound),
                        {"id": bound})
            if session is None:
                session = _match_session(sessions, a.started, taken=taken,
                                         ended=a.ended)
                if session is not None and agent_id:
                    gaps.append("session by time")
            if session is None:
                gaps.append("no session")
            else:
                session_id = session.get("id")
                nodes = seams.nodes(session_id)
                calls = [c for n in nodes for c in (n.get("tool_calls") or [])]
                first_tool_calls = [_call_of(c) for c in calls[:2]]
                tool_calls = len(calls)
                refused = [
                    {"tool": getattr(f, "tool", None),
                     "command": _clean(getattr(f, "command", None)
                                       or getattr(f, "target", None)),
                     "reason": _clean(getattr(f, "reason", None))}
                    for f in seams.refusals(session_id)
                ]
                tokens = _rollup_tokens(session.get("metadata")) or _node_tokens(nodes)
                if tokens == (None, None):
                    gaps.append("no token metrics")
                else:
                    tokens_in, tokens_out = tokens

    return {
        "attempt_id": attempt_id,
        "repo": a.repo,
        "directive": a.directive,
        "install": a.install,
        "data_class": _data_class(a.repo),
        "agent": a.agent,
        "model": a.model,
        "agent_type": a.agent_type,
        "lane": a.lane,
        "started": a.started,
        "ended": a.ended or None,
        "minutes": a.minutes,
        "outcome": a.outcome,
        "cause": a.cause or None,
        "accepted": a.accepted,
        "directive_chars": _directive_chars(
            repo_path, scanner.queue_name(directive_path),
            getattr(state, "base_commit", None), text, seams),
        "sandbox_needs": list(needs.rules) if needs else [],
        "check_command": _clean(precheck.check_command(text)) if text is not None else None,
        "session_id": session_id,
        "first_tool_calls": first_tool_calls,
        "refused": refused,
        "tool_calls": tool_calls,
        "tokens_in": tokens_in,
        "tokens_out": tokens_out,
        "merged": merged,
        "gaps": gaps,
        "redaction": None,          # the gate's rule version, set on export (silver_gate.gate)
    }


def rows(workspace_root, seams, since=None, antigravity_agents=None,
         state_dir=None) -> list[dict]:
    """One enriched row per dispatch Attempt under workspace_root, oldest first.

    `seams` carries the outside world: `git(repo_path, *args) -> (code, out)`,
    `sessions_for(workdir) -> [{id, created_at, metadata}]`, `nodes(session_id)`,
    `refusals(session_id)` - tests inject fakes, the CLI uses default_seams().
    `seams.run_records` (callable or list) feeds the exact agent_id -> run
    record -> session_id join; a seam without it leaves the time fallback.
    `antigravity_agents` names the wrapper-driven antigravity assignees (default
    runner.ANTIGRAVITY_AGENTS); `state_dir` is where their runs.jsonl ledger lives
    (default: the install's, resolved the way eval_run's output dir is).
    """
    from agentflow_loop import eval_run
    from directive_queue_mcp import config as qconfig, runner, scanner, store, worktree

    if antigravity_agents is None:
        antigravity_agents = runner.ANTIGRAVITY_AGENTS
    if state_dir is None:
        state_dir = eval_run._state_dir()
    rr = getattr(seams, "run_records", None)
    run_records = rr() if callable(rr) else list(rr or ())
    protected = frozenset(qconfig.PROTECTED_REPOS)
    out = []
    for repo in scanner.discover_repos(Path(workspace_root)):
        if repo.name in protected:
            continue
        for path in scanner.discover_directive_files(repo):
            try:
                text = path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                text = None
            try:
                st = store.read_state(path)
            except OSError:
                continue
            if st is None:
                continue
            notes = _dispatch_notes(st.log)
            qname = scanner.queue_name(path)
            branch = st.branch or worktree.branch_name(repo.name, qname)
            attempts = scorecard.attempts(
                repo.name, qname, st.log,
                model=st.model, agent_type=st.agent_type, assigned_to=st.assigned_to)
            ids = _attempt_ids(repo.name, qname, attempts)
            taken: set = set()      # one session per attempt, claimed in log order
            for i, a in enumerate(attempts):
                if since and a.started[:10] < since:
                    continue
                out.append(_row(repo, path, st, a,
                                notes[i] if i < len(notes) else "",
                                text, seams, runner.DEVIN_AGENTS, branch, ids[i],
                                antigravity_agents=antigravity_agents,
                                state_dir=state_dir,
                                taken_sessions=taken, run_records=run_records))
    return out


# ---- output -----------------------------------------------------------------


def _flat(value) -> str:
    """One csv cell: lists join on ';', structured items go as compact JSON."""
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (list, tuple)):
        return ";".join(json.dumps(v, sort_keys=True)
                        if isinstance(v, (dict, list)) else str(v) for v in value)
    if isinstance(value, dict):
        return json.dumps(value, sort_keys=True)
    return str(value)


def write_jsonl(path: Path, rows_out: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        for row in rows_out:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")


def write_csv(path: Path, rows_out: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=list(FIELDS))
        writer.writeheader()
        for row in rows_out:
            writer.writerow({k: _flat(row.get(k)) for k in FIELDS})


def main(args) -> int:
    from agentflow_loop import eval_run, silver_gate, tick

    fmt = getattr(args, "format", None) or "jsonl"
    state_dir = eval_run._state_dir()
    out = Path(args.out) if getattr(args, "out", None) else state_dir / "evals" / f"silver.{fmt}"
    result = rows(scorecard.workspace(getattr(args, "workspace", None)),
                  default_seams(), since=getattr(args, "since", None))

    settings = eval_run._settings()
    fingerprints = silver_gate.secret_fingerprints(getattr(settings, "secrets_file", None))
    denylist = silver_gate.load_denylist(state_dir)
    kept, quarantined = [], []
    for row in result:
        clean, reasons = silver_gate.gate(row, fingerprints, denylist)
        if clean is None:
            quarantined.append({"row": row, "reasons": reasons, "rules": silver_gate.RULES_VERSION})
        else:
            kept.append(clean)

    (write_csv if fmt == "csv" else write_jsonl)(out, kept)
    q_path = None
    if quarantined:
        q_path = state_dir / "evals" / "quarantine" / f"{datetime.now():%Y%m%d-%H%M%S}.jsonl"
        write_jsonl(q_path, quarantined)
    reasons_count: dict[str, int] = {}
    for q in quarantined:
        for r in q["reasons"]:
            key = r.split(" in ", 1)[0]
            reasons_count[key] = reasons_count.get(key, 0) + 1
    summary = {"at": datetime.now().isoformat(timespec="seconds"), "rules": silver_gate.RULES_VERSION,
               "exported": len(kept), "quarantined": len(quarantined), "reasons": reasons_count,
               "fingerprints": len(fingerprints), "denylist_terms": len(denylist),
               "quarantine_file": str(q_path) if q_path else None}
    gate_path = state_dir / "evals" / "gate-last.json"
    gate_path.parent.mkdir(parents=True, exist_ok=True)
    gate_path.write_text(json.dumps(summary, indent=1) + "\n", encoding="utf-8")
    if quarantined and settings is not None:
        top = max(reasons_count, key=reasons_count.get) if reasons_count else "unknown"
        try:
            tick._log(settings, f"silver: {len(quarantined)} rows quarantined ({top}) -> {q_path}")
        except OSError:
            pass                                    # the pulse line is best-effort
    print(f"wrote {len(kept)} row(s) -> {out}"
          + (f"; quarantined {len(quarantined)} -> {q_path}" if quarantined else ""))
    return 0
