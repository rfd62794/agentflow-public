"""The Review pile's drain surface: `agentflow review-drain`, and the
`review-due:` lines the beat report and the news hook carry while the pile
sits at or over its cap.

Review_Pile_Drain_Directive: the step is read-only except for the lease file.
It never merges, marks Done, approves, or writes a queue status - landed rows
surface as `propose-done:` suggestions for a reviewer to act on by hand.
"""
import time
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

# `n` defaults to [wip] review_due_n or 3; claim ttl fixed at 30 min.
DEFAULT_DUE_N = 3
REVIEW_TTL_S = 30 * 60
KIND = "review"
REVIEW_AGENT_TYPE = "reviewer"
REVIEW_PERSONA = "change-reviewer"

_EVIDENCE_MARKERS = ("verify:", "spent:")


def default_seams() -> SimpleNamespace:
    """Production seams: the workspace scanner for rows, the queue's own
    stale-branch merge-tree for mergeability, already_on_main.verdict for
    the landed proof, and the same-install claims file for review leases.
    `seams.now` is epoch seconds (one clock for rows, claims and ages)."""
    from agentflow_loop import leases, stale
    from directive_queue_mcp import already_on_main, config, scanner, store

    def _mergeable(repo_root: Path, branch: str, base: str) -> str:
        v = stale.behind_and_conflicts(Path(repo_root), branch, base)
        if v.ok:
            return "clean"
        if str(v.reason or "").startswith("stale check failed"):
            return "unknown"
        return "conflicts"

    # One remote fetch per (repo, canonical remote, target ref) per run: the
    # drain calls _landed once per Review row (~60 rows on one repo), and each
    # call re-fetched the same remote at up to FETCH_TIMEOUT 60s - a dead remote
    # turned the listing into a minutes-long stall (2026-11-06). The resolved
    # ref was already discarded; these calls exist only to warm the local refs.
    _fetched: set[tuple[str, str, str]] = set()

    def _landed(repo_root: Path, state, text: str, repo_name: str) -> str | None:
        """The same proof a Blocked-row probe asks (service's _blocked_landed_sha
        shape): resolve into/canon, then already_on_main.verdict. Any read or
        git failure answers None - a row that can't be proven isn't proposed."""
        canon = config.canonical_remote_name(Path(repo_root), repo_name)
        into = store.done_target(Path(repo_root), state.base_branch)
        key = (str(repo_root), canon or "", into)
        if key not in _fetched:
            _fetched.add(key)
            if canon:
                store.canonical_main_ref(Path(repo_root), canon, into)
            else:
                store.newest_main_ref(Path(repo_root),
                                      config.remotes_to_check(Path(repo_root)), into)
        out = already_on_main.verdict(Path(repo_root), state, into, canon, text)
        return out.sha if out.kind in already_on_main.PROVING else None

    return SimpleNamespace(
        scan=lambda root: scanner.scan_workspace(Path(root)),
        read_state=lambda path: store.read_state(Path(path)),
        read_text=lambda path: Path(path).read_text(encoding="utf-8"),
        mergeable=_mergeable,
        landed=_landed,
        leases_load=lambda state_dir: leases.load(Path(state_dir)),
        leases_save=lambda state_dir, claims: leases.save(Path(state_dir), claims),
        leases_locked=lambda state_dir: leases.locked(Path(state_dir)),
        now=time.time,
    )


# --- (1) the row scanner -----------------------------------------------------


def _review_at(log_lines, fallback_mtime: float) -> float:
    """Epoch the row entered Review - the last `-> Review` stamp in the log
    (the transition string is the queue's own ASCII render; scorecard._LINE_RE
    parses both it and the em-dash form), else the directive file's mtime."""
    from agentflow_loop import scorecard

    for line in reversed(log_lines):
        if "-> Review" not in line and "→ Review" not in line:
            continue
        m = scorecard._LINE_RE.match(line.strip())
        if m:
            when = scorecard._when(m.group(1))
            if when:
                return when.timestamp()
    return fallback_mtime


def _evidence(log_lines) -> str:
    """The last verify: or spent: status-log line, else 'none'."""
    for line in reversed(log_lines):
        if any(k in line for k in _EVIDENCE_MARKERS):
            return line.strip()
    return "none"


def _row(repo: str, workspace_root, d, now_ts: float, seams) -> dict:
    log = tuple(getattr(d, "queue_log", ()) or ())
    reviewed_at = _review_at(log, float(getattr(d, "last_modified", now_ts)))
    state = seams.read_state(d.path)
    branch = getattr(d, "branch", None) or (state.branch if state else None) or ""
    base = ((state.base_branch if state else None)
            or getattr(d, "base_branch", None) or "main")
    repo_root = Path(workspace_root) / repo
    try:
        mergeable = seams.mergeable(repo_root, branch, base) if branch else "unknown"
    except Exception:                                                        # noqa: BLE001
        mergeable = "unknown"
    try:
        landed = (seams.landed(repo_root, state, seams.read_text(d.path), repo)
                  if state is not None and branch else None)
    except Exception:                                                        # noqa: BLE001
        landed = None
    return {
        "repo": repo, "file": Path(d.path).name,
        "age_hours": max(0.0, (now_ts - reviewed_at) / 3600.0),
        "reviewed_at": reviewed_at,
        "branch": branch, "mergeable": mergeable,
        "evidence": _evidence(log), "landed": landed,
        "claimed_by": None, "status": "review",
    }


def _all_review_rows(workspace_root, now_ts: float, seams,
                     skip_repos=frozenset()) -> list[dict]:
    """One workspace scan, every repo's Review rows in oldest-first order -
    the single-scan spine review_rows and the CLI share."""
    rows = []
    for d in seams.scan(workspace_root):
        repo = getattr(d, "repo", None)
        if (repo in skip_repos or getattr(d, "status", None) != "Review"
                or not getattr(d, "has_queue_block", False)):
            continue
        try:
            rows.append(_row(repo, workspace_root, d, now_ts, seams))
        except Exception:                                                    # noqa: BLE001
            rows.append({"repo": repo, "file": Path(getattr(d, "path", "?")).name,
                         "age_hours": None, "reviewed_at": 0.0, "branch": "",
                         "mergeable": "unreadable", "evidence": "unreadable",
                         "landed": None, "claimed_by": None,
                         "status": "unreadable"})
    rows.sort(key=lambda r: (r["status"] != "review", r["reviewed_at"]))
    return rows


def review_rows(repo: str, workspace_root, now: datetime, seams) -> list[dict]:
    """Every Review row for `repo`, oldest first. Each row: file, age_hours,
    branch, mergeable (clean|conflicts|unknown), evidence (last verify:/spent:
    log line or 'none'), landed (proving sha or None), claimed_by (None until
    annotate_claims). A row whose record can't be read is 'unreadable', never
    dropped - it still counts toward the pile."""
    return [r for r in _all_review_rows(workspace_root, now.timestamp(), seams)
            if r["repo"] == repo]


def annotate_claims(rows: list[dict], claims: dict) -> list[dict]:
    """Stamp each row's `claimed_by` from the live claims map (lease keys
    'review:<repo>/<file>'; leases.load has already dropped expired ones)."""
    for r in rows:
        entry = claims.get(f"{KIND}:{r['repo']}/{r['file']}")
        r["claimed_by"] = entry.get("holder") if entry else None
    return rows


# --- (2) due selection --------------------------------------------------------


def review_due(rows: list[dict], n: int = DEFAULT_DUE_N, actor: str = "") -> list[dict]:
    """The oldest n Review rows needing a reviewer. A row claimed by someone
    else is skipped (it still counts toward the pile elsewhere); a row I
    claimed stays due to me. Oldest first, capped at n."""
    out = []
    for r in rows:
        if r["status"] != "review":
            continue
        if r["claimed_by"] and r["claimed_by"] != actor:
            continue
        out.append(r)
        if len(out) >= n:
            break
    return out


def _due_line(r: dict) -> str:
    age = f"{r['age_hours'] / 24.0:.1f}d" if r["age_hours"] is not None else "?"
    tail = f"{age} old, {r['mergeable']}"
    if r["claimed_by"]:
        tail += f", claimed by {r['claimed_by']}"
    return f"review-due: {r['file']} ({tail})"


def _propose_line(r: dict) -> str:
    return f"propose-done: {r['file']} (landed at {r['landed'][:12]})"


def due_lines(settings, actor: str = "", n: int | None = None,
              now: datetime | None = None, seams=None) -> list[str]:
    """The beat/news `review-due:` + `propose-done:` lines - one review-due
    line per due row, propose-done for each landed one, but only while a
    repo's Review pile is at or over its [wip] cap (wip.caps' own arithmetic;
    unreadable and other-claimed rows still count toward it). An under-cap
    pile, or any source failure, yields no lines.

    The cap gate runs on the scan's bare count first, so an under-cap pile
    costs one scan and no per-row git work - the news hook calls this every
    prompt."""
    from agentflow_loop import wip

    seams = seams or default_seams()
    now = now or datetime.now()
    if n is None:
        n = int((getattr(settings, "wip", None) or {}).get("review_due_n",
                                                          DEFAULT_DUE_N))
    try:
        scanned = [d for d in seams.scan(settings.workspace)
                   if getattr(d, "has_queue_block", False)
                   and getattr(d, "status", None) == "Review"
                   and getattr(d, "repo", None)
                   not in getattr(settings, "protected", ())]
    except Exception:                                                        # noqa: BLE001
        return []
    counts: dict[str, int] = {}
    for d in scanned:
        counts[d.repo] = counts.get(d.repo, 0) + 1
    over = {repo for repo, c in counts.items()
            if c >= wip.caps(repo, settings, now).review_cap}
    if not over:
        return []
    try:
        claims = seams.leases_load(settings.state_dir)
    except Exception:                                                        # noqa: BLE001
        claims = {}
    lines = []
    now_ts = now.timestamp()
    for repo in sorted(over):
        rows = []
        for d in scanned:
            if d.repo != repo:
                continue
            try:
                rows.append(_row(repo, settings.workspace, d, now_ts, seams))
            except Exception:                                                # noqa: BLE001
                rows.append({"repo": repo,
                             "file": Path(getattr(d, "path", "?")).name,
                             "age_hours": None, "reviewed_at": 0.0, "branch": "",
                             "mergeable": "unreadable", "evidence": "unreadable",
                             "landed": None, "claimed_by": None,
                             "status": "unreadable"})
        rows.sort(key=lambda r: (r["status"] != "review", r["reviewed_at"]))
        annotate_claims(rows, claims)
        lines += [_due_line(r) for r in review_due(rows, n, actor)]
        lines += [_propose_line(r) for r in rows
                  if r["status"] == "review" and r["landed"]]
    return lines


# --- (4) review claims ---------------------------------------------------------


def claim(state_dir, repo: str, file: str, actor: str, *,
          ttl_s: int = REVIEW_TTL_S, seams=None) -> dict:
    """Take a `review:<repo>/<file>` lease for `actor` - the one write the step
    is allowed; leases.locked wraps load->mutate->save like pr_review_claim."""
    seams = seams or default_seams()
    now_ts = seams.now()
    with seams.leases_locked(state_dir):
        claims = seams.leases_load(state_dir)
        entry = {"kind": KIND, "key": f"{repo}/{file}", "holder": actor,
                 "ttl_s": ttl_s, "claimed_at": now_ts,
                 "expires_at": now_ts + ttl_s}
        claims[f"{KIND}:{repo}/{file}"] = entry
        seams.leases_save(state_dir, claims)
    return entry


# --- the CLI body ---------------------------------------------------------------


def _fmt_listing(r: dict) -> str:
    if r["status"] == "unreadable":
        return f"{r['repo']}/{r['file']} - unreadable"
    age = f"{r['age_hours'] / 24.0:.1f}d" if r["age_hours"] is not None else "?"
    line = (f"{r['repo']}/{r['file']} - {age} old - {r['mergeable']}"
            f" - branch {r['branch'] or 'unknown'} - evidence: {r['evidence']}")
    if r["claimed_by"]:
        line += f" - claimed by {r['claimed_by']}"
    return line


def run(settings, *, claim_file: str | None = None, as_json: bool = False,
        actor: str = "", now: datetime | None = None, seams=None) -> int:
    """`agentflow review-drain [--claim <file>] [--json]`. No flag prints the
    listing (oldest first); --claim takes the review lease and prints that
    row's branch and verify evidence."""
    import json

    seams = seams or default_seams()
    now = now or datetime.now()
    try:
        rows = _all_review_rows(settings.workspace, now.timestamp(), seams,
                                skip_repos=frozenset(getattr(settings, "protected", ())))
    except Exception:                                                        # noqa: BLE001
        rows = []
    try:
        claims = seams.leases_load(settings.state_dir)
    except Exception:                                                        # noqa: BLE001
        claims = {}
    annotate_claims(rows, claims)
    if claim_file:
        row = next((r for r in rows
                    if r["file"] == claim_file
                    or f"{r['repo']}/{r['file']}" == claim_file), None)
        if row is None:
            print(f"no Review row named {claim_file}")
            return 1
        entry = claim(settings.state_dir, row["repo"], row["file"], actor,
                      seams=seams)
        out = dict(row, claimed_by=entry["holder"],
                   claim_expires_at=entry["expires_at"],
                   agent_type=REVIEW_AGENT_TYPE, persona=REVIEW_PERSONA)
        if as_json:
            print(json.dumps(out, indent=2, sort_keys=True))
        else:
            until = datetime.fromtimestamp(entry["expires_at"]).strftime("%H:%M")
            print(f"claimed: {row['repo']}/{row['file']} until {until}")
            print(f"  agent type: {REVIEW_AGENT_TYPE}")
            print(f"  persona: {REVIEW_PERSONA}")
            print(f"  branch: {row['branch'] or 'unknown'}")
            print(f"  evidence: {row['evidence']}")
        return 0
    if as_json:
        print(json.dumps(rows, indent=2, sort_keys=True))
        return 0
    if not rows:
        print("no Review rows")
        return 0
    for r in rows:
        print(_fmt_listing(r))
        if r["landed"]:
            print(f"  {_propose_line(r)}")
    return 0
