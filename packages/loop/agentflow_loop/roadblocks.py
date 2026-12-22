"""Roadblock-first priority (pipeline-v2 spec section 4.C). Pure/read-only except
run_cause_fix_sweep (3.4), which reuses the EXISTING once-only auto-retry edge - no new
transition. band is ALWAYS 0/"not computed" here - see this directive's section 1."""
from __future__ import annotations
import re
import tomllib
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path

BAND_NOT_COMPUTED = ("not computed (Priority_Bands_Core not merged / scanner.DirectiveInfo "
                     "has no priority/policy/parent/tier/family fields yet)")
Node = tuple[str, str]   # (repo, filename)

def dep_node(repo: str, token: str) -> Node:
    """Token -> (repo, filename). COLON not slash: `Other:file.md` (gates.py:71-72/:111-113's
    `dep.partition(":")`); bare `file.md` = same repo."""
    dep_repo, sep, dep_file = token.partition(":")
    return (dep_repo, dep_file) if sep else (repo, dep_repo)

@dataclass(frozen=True)
class Graph:
    dependents: dict   # Node -> frozenset[Node]: who depends ON this node
    info: dict         # Node -> scanner.DirectiveInfo, or None if never scanned

def build_graph(directives) -> Graph:
    """directives: scan_workspace()'s list, workspace-wide. A dep naming a never-scanned
    file still gets a node (info=None) - gates.unmet()'s "not found", as a graph fact."""
    info, dependents = {}, {}
    for d in directives:
        node = (d.repo, getattr(d, "queue_name", "") or d.path.name)
        info[node] = d
        dependents.setdefault(node, set())
    for d in directives:
        node = (d.repo, getattr(d, "queue_name", "") or d.path.name)
        for token in d.depends_on:
            target = dep_node(d.repo, token)
            dependents.setdefault(target, set()).add(node)
            info.setdefault(target, None)
    return Graph(dependents={k: frozenset(v) for k, v in dependents.items()}, info=info)

def _reachable(graph: Graph, start: Node) -> set:
    """Every node transitively depending on `start`; a seen node is never re-expanded (a
    Depends-on cycle terminates instead of looping)."""
    seen, stack = set(), list(graph.dependents.get(start, ()))
    while stack:
        n = stack.pop()
        if n in seen:
            continue
        seen.add(n)
        stack.extend(graph.dependents.get(n, ()))
    return seen

def blocks_n(graph: Graph, node: Node) -> int:
    return len(_reachable(graph, node))

def critical_path(graph: Graph, node: Node) -> int:
    """Longest dependent chain (edges) from `node`; on_path guard (gates._dep_cycle's own,
    `:78-79`) makes it cycle-safe."""
    def longest(n: Node, on_path: frozenset) -> int:
        kids = [k for k in graph.dependents.get(n, ()) if k not in on_path]
        return 1 + max((longest(k, on_path | {n}) for k in kids), default=-1) if kids else 0
    return longest(node, frozenset())

_LOG_STAMP_RE = re.compile(r"(\d{4}-\d{2}-\d{2} \d{2}:\d{2}) · ")

def age_days(d, now: datetime) -> float:
    """Days since the LAST status-log stamp - "how long has THIS roadblock been open," NOT
    priority.age_seconds's "how old overall" (that reads the FIRST log line,
    Priority_Bands_Core_Directive.md 3.2). Falls back to file mtime when the log is empty."""
    log = getattr(d, "queue_log", ()) or ()
    if log:
        m = _LOG_STAMP_RE.search(log[-1])
        if m:
            try:
                when = datetime.strptime(m.group(1), "%Y-%m-%d %H:%M")
                return max(0.0, (now - when).total_seconds() / 86400.0)
            except ValueError:
                pass
    try:
        return max(0.0, (now - datetime.fromtimestamp(d.path.stat().st_mtime)).total_seconds() / 86400.0)
    except OSError:
        return 0.0

def _status_of(graph: Graph, n: Node) -> str | None:
    d = graph.info.get(n)
    return getattr(d, "queue_label", None) if d is not None else None

def surfaces(graph: Graph, node: Node) -> tuple:
    """Downstream surface this row gates, off dependents' RAW status (queue_block.STATUSES,
    `:25`) - never a derived stage: "board" = row ITSELF Blocked with >=1 dependent, any
    status (4.C: "surfaced at the top"); "dispatch" = a dependent sits Approved/Queued;
    "merge" = a dependent sits Review. May gate more than one; order (board, dispatch,
    merge); () for no dependents."""
    kids = graph.dependents.get(node, ())
    dep_statuses = {_status_of(graph, k) for k in kids}
    out = []
    if _status_of(graph, node) == "Blocked" and kids:
        out.append("board")
    if dep_statuses & {"Approved", "Queued"}:
        out.append("dispatch")
    if "Review" in dep_statuses:
        out.append("merge")
    return tuple(out)


@dataclass(frozen=True)
class RoadblockRow:
    repo: str
    file: str
    status: str | None
    blocks_n: int
    critical_path: int
    age_days: float
    band: int = 0
    band_reason: str = BAND_NOT_COMPUTED
    surfaces: tuple = ()
    cause_class: str | None = None
    next_action: str | None = None

    @property
    def gates_multiple(self) -> bool:
        return self.status == "Blocked" and len(self.surfaces) > 1


def dispatch_key(row: RoadblockRow) -> tuple:
    """4.C's "band + critical-path weight + age" as an ORDERING tuple, not a sum (different
    units; work-prioritization.md 5's own tuple too). critical_path stands in for
    unblocks_count deliberately: blocks_n is the surface-gating signal (3.1), critical_path
    is 4.C's ordering signal - kept distinct. ONE prefix ahead of the three: a Blocked row
    gating >1 surface sorts first regardless of band. Ties: oldest (largest age_days) first
    - NOTE Priority_Bands_Core's own dispatch_key leaves age_seconds un-negated, breaking
    ties YOUNGEST-first, backwards from its own "then oldest" prose; this module negates
    deliberately. Not this file's bug to fix."""
    return (0 if row.gates_multiple else 1, row.band, -row.critical_path, -row.age_days)

def _last_blocked_note(d) -> str | None:
    """Note off the most recent `-> Blocked` log line, or None if never Blocked - split on
    the em-dash like tick._auto_retry_cause (tick.py:147-150)."""
    log = getattr(d, "queue_log", ()) or ()
    for entry in reversed(log):
        if "→ Blocked" in entry:
            return entry.rsplit("—", 1)[-1].strip() if "—" in entry else ""
    return None

def cause_and_next_action(d) -> tuple:
    """(cause_class, next_action) for a Blocked directive (4.C): a log-only death-classifier
    signature (section 1 names the three that never match here), else scorecard's coarser
    name, else the raw note ("not every Block traces to a dead run", 4.C)."""
    from agentflow_loop import death_classifier, scorecard
    note = _last_blocked_note(d)
    if note is None:
        return None, None
    for sig in death_classifier.SIGNATURES:
        if sig.facts:
            continue
        if sig.pattern.search(note):
            policy = death_classifier.POLICIES.get(sig.name)
            action = death_classifier._RESUME.get(policy.action, (None, None))[1] if policy else None
            return sig.name, action
    coarse = scorecard.cause_of(note)
    return (coarse, None) if coarse != scorecard.OTHER else (None, note or None)

def roadblock_report(workspace_root, *, now: datetime | None = None, scan=None) -> list:
    """Scan, build the graph, score every Blocked/Queued/Review row, sort by dispatch_key,
    return plain dicts (decisions.pending()'s own shape). `scan` defaults to
    scanner.scan_workspace, injectable like gates.default_seams()'s read_state."""
    from directive_queue_mcp import scanner
    now = now or datetime.now()
    scan = scan or scanner.scan_workspace
    directives = scan(Path(workspace_root))
    graph = build_graph(directives)
    rows = []
    for d in directives:
        status = d.queue_label
        if status not in ("Blocked", "Queued", "Review"):
            continue
        node = (d.repo, getattr(d, "queue_name", "") or d.path.name)
        cause, action = cause_and_next_action(d) if status == "Blocked" else (None, None)
        rows.append(RoadblockRow(
            repo=d.repo, file=node[1], status=status,
            blocks_n=blocks_n(graph, node), critical_path=critical_path(graph, node),
            age_days=age_days(d, now), surfaces=surfaces(graph, node),
            cause_class=cause, next_action=action))
    rows.sort(key=dispatch_key)
    return [dict(asdict(r), gates_multiple=r.gates_multiple) for r in rows]


# ------------------------------------------------------------------ auto-sweep on fix landing
# (4.C / spec 6 item 7): a Blocked row whose last Blocked note's cause class is marked fixed
# on main requeues through the EXISTING once-only auto-retry edge - no new transition.

def load_cause_fixes(path) -> list:
    """The hand-maintained docs/roadblocks/cause_fixes.toml [[fix]] rows. A missing or
    malformed file is not an error - just "nothing fixed yet" ([])."""
    try:
        data = tomllib.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError):
        return []
    fixes = data.get("fix")
    if not isinstance(fixes, list):
        return []
    return [f for f in fixes if isinstance(f, dict) and f.get("cause") and f.get("merged")]


def _blocked_at(d) -> datetime | None:
    """The TIMESTAMP of the most recent `-> Blocked` log line (same walk as
    _last_blocked_note, same stamp format tick._auto_retry_cause parses, tick.py:147-150).
    None if never Blocked or the stamp is unparseable."""
    log = getattr(d, "queue_log", ()) or ()
    for entry in reversed(log):
        if "→ Blocked" in entry:
            m = _LOG_STAMP_RE.search(entry)
            if m:
                try:
                    return datetime.strptime(m.group(1), "%Y-%m-%d %H:%M")
                except ValueError:
                    pass
            return None
    return None


def run_cause_fix_sweep(settings, deps, *, now: datetime | None = None,
                        cause_fixes_path: Path | None = None, scan=None) -> dict:
    """4.C's one new piece (6 item 7): a Blocked row whose LAST Blocked note's cause is
    fixed, predating the fix's merge time, requeues through the EXISTING auto-retry edge -
    never a new transition. Already-retried rows go to a human. Gate lives at the CALL SITE
    (tick.py, 3.5). cause_fixes.toml lives in AgentFlow's own repo, not per-repo."""
    from directive_queue_mcp import queue_block as qb, scanner
    now = now or datetime.now()
    scan = scan or scanner.scan_workspace
    cause_fixes_path = cause_fixes_path or (
        Path(settings.workspace) / "AgentFlow" / "docs" / "roadblocks" / "cause_fixes.toml")
    fixes = load_cause_fixes(cause_fixes_path)
    result = {"requeued": [], "needs_human": [], "errors": []}
    if not fixes:
        return result
    commit_time = getattr(deps, "commit_time", None)
    for d in scan(Path(settings.workspace)):
        if d.queue_label != "Blocked":
            continue
        cause, _ = cause_and_next_action(d)
        fix = next((f for f in fixes if f["cause"] == cause), None) if cause else None
        if fix is None:
            continue
        blocked_at = _blocked_at(d)
        if blocked_at is None or commit_time is None:
            continue
        merged_at = commit_time("AgentFlow", fix["merged"])
        if merged_at is None or blocked_at >= merged_at:
            continue
        qname = getattr(d, "queue_name", "") or d.path.name
        label = f"{d.repo}/{qname}"
        if any(qb.AUTO_RETRY_MARKER in entry for entry in (d.queue_log or ())):
            result["needs_human"].append(f"{label}: already used its auto-retry for {cause}")
            continue
        note = f"{qb.AUTO_RETRY_MARKER} {cause} fixed on main by {fix['merged'][:7]}"
        r1 = deps.set_status(d.repo, qname, "Queued", "Blocked", note=note)
        if "error" in r1:
            result["errors"].append(f"{label}: {r1['error']}")
            continue
        r2 = deps.set_status(d.repo, qname, "Approved", "Queued", note=note)
        if "error" in r2:
            result["errors"].append(f"{label}: {r2['error']}")
            continue
        result["requeued"].append(label)
    return result
