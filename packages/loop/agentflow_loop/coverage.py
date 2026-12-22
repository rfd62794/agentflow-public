"""Which projects have nothing queued - the audit surface that keeps queues fed.

The machinery that fills a repo already exists: `docs/DIRECTION.md` states the
next step, the refill pass drafts a stub when the queue empties, the backlog
finders propose work, and roadmaps propel it. What nothing answered was "which
repos have no direction, no roadmap and no open directive right now" without a
human scanning every directive file by hand. This module is that answer: one
read-only model per repo - direction doc present + age, roadmap present + age,
open directives by status, last refill date, board tier - rendered as the
`agentflow coverage` table and folded into the decisions digest.

Coverage never promotes. This module writes nothing: not a directive file, not
a status row, not an approval. Draft -> Queued -> Approved stays exactly where
it is - a human or a delegate. The pass *reports* gaps; it does not close the
authority gate. It also distinguishes an empty queue by design (a parked, done
or archived board tier, or a folder the board ignores) from an empty queue by
neglect - only the latter is a finding. The generated artifact
`docs/coverage/latest.{json,md}` lives below as write_snapshot/commit_snapshot/
refresh - the helpers the CLI verb and the tick's daily pass share; `scan`
itself stays a pure read.

Doc freshness comes from `git log -1 --format=%ci -- <doc>` inside each repo -
the only git read the pass is allowed - with the file's mtime as the fallback
for a doc that was never committed. Protected repos appear as `protected` rows
and are never scanned for gaps at all.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

DIRECTION_DOC = "docs/DIRECTION.md"
ROADMAP_DOC = "docs/ROADMAP.md"

#: Board tiers where an empty queue is a decision, not a finding.
INACTIVE_TIERS = frozenset({"parked", "done", "archived"})

#: A DIRECTION.md older than this is stale for digest purposes.
DIRECTION_FRESH_DAYS = 30

_NO_WINDOW = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0

#: Compact status labels for the table's open column.
_SHORT = {"Draft": "D", "Queued": "Q", "Approved": "A", "In progress": "IP",
          "Review": "R", "Blocked": "B"}


@dataclass(frozen=True)
class RepoCoverage:
    """One repo's queue coverage. `open` maps queue status -> actionable count."""
    repo: str
    tier: str                            # board tier, or protected / ignored / unlisted
    direction: bool = False              # docs/DIRECTION.md exists
    direction_age: int | None = None     # days since the doc last changed; None = absent/unreadable
    roadmap: bool = False                # docs/ROADMAP.md exists
    roadmap_age: int | None = None
    open: dict = field(default_factory=dict)
    last_refill: str = ""                # YYYY-MM-DD the refill pass last drafted here, or ""

    @property
    def protected(self) -> bool:
        return self.tier == "protected"

    @property
    def open_count(self) -> int:
        return sum(self.open.values())

    @property
    def active(self) -> bool:
        """A tier where an empty queue is a finding, not a design."""
        return self.tier not in INACTIVE_TIERS and self.tier not in ("protected", "ignored")

    @property
    def direction_fresh(self) -> bool:
        return self.direction_age is not None and self.direction_age <= DIRECTION_FRESH_DAYS

    @property
    def neglected(self) -> bool:
        """Empty queue by neglect: active tier, nothing open, direction absent or stale."""
        return self.active and self.open_count == 0 and not self.direction_fresh

    @property
    def gaps(self) -> tuple[str, ...]:
        """The coverage holes on an active repo; () on inactive/protected rows."""
        if not self.active:
            return ()
        out = []
        if not self.direction:
            out.append("no direction")
        elif self.direction_age is None:
            out.append("direction undated")
        elif not self.direction_fresh:
            out.append(f"stale direction ({self.direction_age}d)")
        if not self.roadmap:
            out.append("no roadmap")
        if not self.open_count:
            out.append("queue empty")
        return tuple(out)


# ------------------------------------------------------------- seams (tests fake)

def _git(repo: Path, *args: str) -> tuple[int, str]:
    """One read-only git call in `repo`; (-1, "") when git cannot run."""
    try:
        r = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=30,
                           stdin=subprocess.DEVNULL, creationflags=_NO_WINDOW)
    except (OSError, subprocess.TimeoutExpired):
        return -1, ""
    return r.returncode, (r.stdout or "").strip()


def _directives(workspace: Path) -> list:
    """The workspace scan, imported late: the queue reads its config from the
    environment at import time and cli._export_for_queue sets it first."""
    from directive_queue_mcp import scanner
    return scanner.scan_workspace(workspace)


def _discover(workspace: Path) -> list[Path]:
    from directive_queue_mcp import scanner
    return scanner.discover_repos(workspace)


def _tiers(settings) -> tuple[dict, frozenset]:
    """repo folder -> board tier, plus the board's ignore_folders set (empty without a board)."""
    try:
        board_file = getattr(settings, "board_file", None)
        if not board_file or not Path(board_file).is_file():
            return {}, frozenset()
        from agentflow_board.model import Board
        b = Board.load(Path(board_file))
        tiers: dict[str, str] = {}
        for project in b.projects():
            for folder in project.folders():
                # A folder can sit in two projects (a portfolio group plus its own
                # row). Same rule as refill._inactive_repos: an inactive tier on ANY
                # covering project marks the folder inactive - empty by design.
                if folder not in tiers or project.tier in INACTIVE_TIERS:
                    tiers[folder] = project.tier
        return tiers, frozenset(str(k) for k in (b.setting("ignore_folders") or {}))
    except Exception:                                # noqa: BLE001 - an unreadable board is no tiers
        return {}, frozenset()


def _refill_seen(settings) -> dict:
    """state_dir's refill-seen.json: repo -> YYYY-MM-DD the pass last drafted a stub."""
    try:
        from agentflow_loop.refill import SEEN_FILE
        data = json.loads((Path(settings.state_dir) / SEEN_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError, AttributeError):
        return {}
    return data if isinstance(data, dict) else {}


def _seams(seams: dict | None) -> dict:
    merged = {"git": _git, "directives": _directives, "discover": _discover,
              "tiers": _tiers, "refill_seen": _refill_seen}
    merged.update(seams or {})
    return merged


# ------------------------------------------------------------------ internals

def _naive(now: datetime) -> datetime:
    """All stamps this reads (git %ci, file mtimes) compare against naive local time."""
    return now.astimezone().replace(tzinfo=None) if now.tzinfo is not None else now


def _parse_ci(text: str) -> datetime | None:
    """Parse `git log --format=%ci` output ("2026-09-24 20:38:01 -0500")."""
    try:
        return datetime.strptime(text, "%Y-%m-%d %H:%M:%S %z")
    except ValueError:
        try:
            return datetime.fromisoformat(text)
        except ValueError:
            return None


def _doc_age(repo: Path, rel: str, now: datetime, git) -> int | None:
    """Days since the doc last changed in git; the file's mtime when never committed."""
    path = repo / rel
    if not path.is_file():
        return None
    stamp = None
    code, out = git(repo, "log", "-1", "--format=%ci", "--", rel)
    if code == 0 and out:
        stamp = _parse_ci(out.splitlines()[-1].strip())
    if stamp is None:
        try:
            stamp = datetime.fromtimestamp(path.stat().st_mtime)
        except OSError:
            return None
    if stamp.tzinfo is not None:
        stamp = stamp.astimezone().replace(tzinfo=None)
    return max(0, (now - stamp).days)


def _open_map(directives) -> dict[str, dict[str, int]]:
    """repo -> {queue status: count}, open items only - the scanner's is_actionable."""
    out: dict[str, dict[str, int]] = {}
    for d in directives or []:
        repo = getattr(d, "repo", "")
        if not repo:
            continue
        try:
            if not getattr(d, "is_actionable", False):
                continue
        except Exception:                            # noqa: BLE001 - one bad row never stops a pass
            continue
        label = getattr(d, "queue_label", None) or getattr(d, "explicit_status", None) or "open"
        counts = out.setdefault(repo, {})
        counts[label] = counts.get(label, 0) + 1
    return out


def _rank(row: RepoCoverage) -> tuple:
    """Worst first: neglected repos, then flagged gaps, then covered, idle, protected."""
    if row.protected:
        group = 4
    elif not row.active:
        group = 3
    elif row.neglected:
        group = 0
    elif row.gaps:
        group = 1
    else:
        group = 2
    return (group, -len(row.gaps), row.repo.lower())


# --------------------------------------------------------------------- the pass

def scan(settings, *, now: datetime | None = None, seams: dict | None = None) -> list[RepoCoverage]:
    """The coverage model for every git repo under the workspace, worst gaps first."""
    now = _naive(now or datetime.now())
    seams = _seams(seams)
    workspace = Path(settings.workspace)
    protected = set(getattr(settings, "protected", ()) or ())
    tiers, ignored = seams["tiers"](settings)
    refills = seams["refill_seen"](settings)
    open_by = _open_map(seams["directives"](workspace))

    rows = []
    for repo_path in seams["discover"](workspace):
        name = repo_path.name
        if name in protected:
            rows.append(RepoCoverage(repo=name, tier="protected"))
            continue
        tier = tiers.get(name) or ("ignored" if name in ignored else "unlisted")
        rows.append(RepoCoverage(
            repo=name, tier=tier,
            direction=(repo_path / DIRECTION_DOC).is_file(),
            direction_age=_doc_age(repo_path, DIRECTION_DOC, now, seams["git"]),
            roadmap=(repo_path / ROADMAP_DOC).is_file(),
            roadmap_age=_doc_age(repo_path, ROADMAP_DOC, now, seams["git"]),
            open=open_by.get(name, {}),
            last_refill=str(refills.get(name, ""))))
    return sorted(rows, key=_rank)


def digest_gaps(settings, *, directives=None, now: datetime | None = None,
                seams: dict | None = None) -> list[str]:
    """Names of active repos with zero open directives and no fresh DIRECTION.md.

    The decisions digest's read. Only queue-empty repos pay the git freshness
    call - a repo with open work is covered no matter how old its direction is.
    """
    now = _naive(now or datetime.now())
    seams = _seams(seams)
    workspace = Path(settings.workspace)
    protected = set(getattr(settings, "protected", ()) or ())
    tiers, ignored = seams["tiers"](settings)
    if directives is None:
        directives = seams["directives"](workspace)
    open_map = _open_map(directives)

    out = []
    for repo_path in seams["discover"](workspace):
        name = repo_path.name
        if name in protected or sum(open_map.get(name, {}).values()):
            continue
        tier = tiers.get(name) or ("ignored" if name in ignored else "unlisted")
        direction = (repo_path / DIRECTION_DOC).is_file()
        row = RepoCoverage(repo=name, tier=tier, direction=direction,
                           direction_age=(_doc_age(repo_path, DIRECTION_DOC, now, seams["git"])
                                          if direction else None))
        if row.neglected:
            out.append(name)
    return sorted(out, key=str.lower)


# ------------------------------------------------------------------- rendering

def _fmt_doc(present: bool, age: int | None) -> str:
    if not present:
        return "-"
    return f"{age}d" if age is not None else "?"


def _short_status(label: str) -> str:
    """Queue-block statuses are free text - real ones run to full sentences, so
    anything without a short form is truncated for the table."""
    if label in _SHORT:
        return _SHORT[label]
    return label if len(label) <= 16 else label[:13] + "..."


def _fmt_open(open_map: dict) -> str:
    if not open_map:
        return "-"
    parts = [f"{_short_status(k)}:{n}" for k, n in sorted(open_map.items())]
    return f"{sum(open_map.values())} ({', '.join(parts)})"


def render_table(rows: list[RepoCoverage]) -> str:
    """The per-repo table `agentflow coverage` prints; rows arrive worst-first."""
    if not rows:
        return "no repos in the workspace"
    header = ("repo", "tier", "direction", "roadmap", "open", "refill", "gaps")
    body = [
        (r.repo, r.tier, _fmt_doc(r.direction, r.direction_age),
         _fmt_doc(r.roadmap, r.roadmap_age), _fmt_open(r.open),
         r.last_refill or "-", ", ".join(r.gaps) or ("protected" if r.protected else "-"))
        for r in rows]
    widths = [max(len(header[i]), max(len(r[i]) for r in body)) for i in range(len(header))]
    out = ["  ".join(h.ljust(widths[i]) for i, h in enumerate(header)),
           "  ".join("-" * w for w in widths)]
    out += ["  ".join(cell.ljust(widths[i]) for i, cell in enumerate(r)) for r in body]

    neglected = [r for r in rows if r.neglected]
    flagged = [r for r in rows if r.active and r.gaps and not r.neglected]
    idle = [r for r in rows if not r.active and not r.protected]
    protected = [r for r in rows if r.protected]
    covered = len(rows) - len(neglected) - len(flagged) - len(idle) - len(protected)
    out += ["",
            f"{len(rows)} repos: {len(neglected)} neglected (empty queue, no fresh "
            f"direction), {len(flagged)} flagged, {covered} covered, "
            f"{len(idle)} idle-by-design, {len(protected)} protected"]
    return "\n".join(out)


def snapshot(rows: list[RepoCoverage], *, install: str, now: datetime) -> dict:
    """The docs/coverage/latest.json payload - the same map every install sees."""
    return {
        "install": install,
        "generated_at": _naive(now).isoformat(timespec="seconds"),
        "repos": [
            {"repo": r.repo, "tier": r.tier,
             "direction": r.direction, "direction_age": r.direction_age,
             "roadmap": r.roadmap, "roadmap_age": r.roadmap_age,
             "open": r.open, "last_refill": r.last_refill,
             "gaps": list(r.gaps)}
            for r in rows],
        "neglected": [r.repo for r in rows if r.neglected],
        "flagged": [r.repo for r in rows if r.gaps],
    }


def render_markdown(rows: list[RepoCoverage], *, install: str, now: datetime) -> str:
    """The docs/coverage/latest.md sibling - the table, committed for peers to read."""
    lines = [f"# Queue coverage - {install} - {_naive(now):%Y-%m-%d %H:%M}", "",
             "Generated by `agentflow coverage`. Read-only audit: nothing here promotes work.", "",
             "| Repo | Tier | Direction | Roadmap | Open | Last refill | Gaps |",
             "|---|---|---|---|---|---|---|"]
    for r in rows:
        lines.append(
            f"| {r.repo} | {r.tier} | {_fmt_doc(r.direction, r.direction_age)} "
            f"| {_fmt_doc(r.roadmap, r.roadmap_age)} | {_fmt_open(r.open)} "
            f"| {r.last_refill or '-'} "
            f"| {', '.join(r.gaps) or ('protected' if r.protected else '-')} |")
    return "\n".join(lines) + "\n"


# ------------------------------------------------------------- the snapshot --

#: The two files `agentflow coverage` and the daily pass rewrite together.
SNAPSHOT_FILES = ("docs/coverage/latest.json", "docs/coverage/latest.md")

#: A snapshot another install refreshed less than this long ago is still that
#: install's to maintain. The map is per-install (its `install` field, its
#: workspace scan) but the file is shared, so two installs writing it on the
#: same day would trade the whole doc back and forth forever; deferral keeps
#: one publisher at a time, and a publisher gone silent is taken over.
FOREIGN_FRESH_HOURS = 24


def _repo_root() -> Path:
    """The AgentFlow checkout root; imported late like the queue seams above."""
    from agentflow_loop import config
    return config.REPO_ROOT


#: Doc fields that move with the clock alone, not with the map: the stamp, the
#: per-repo doc ages, and the ages inside gap strings ("stale direction (45d)").
#: A pass that only aged the docs is not a change worth a commit.
_VOLATILE_REPO_KEYS = ("direction_age", "roadmap_age")
_AGE_IN_GAP = re.compile(r" \(\d+d\)$")


def _change_key(doc: dict) -> dict:
    """The snapshot minus its clock-driven fields: two runs on an unchanged map
    produce the same key even days apart, so only a real coverage change writes."""
    out = {k: v for k, v in doc.items() if k != "generated_at"}
    out["repos"] = [{**{k: v for k, v in r.items() if k not in _VOLATILE_REPO_KEYS},
                     "gaps": [_AGE_IN_GAP.sub("", str(g)) for g in r.get("gaps") or []]}
                    for r in out.get("repos") or []]
    return out


def write_snapshot(rows: list[RepoCoverage], settings, *, now: datetime,
                   out_dir: Path | None = None) -> bool:
    """docs/coverage/latest.{json,md} - the generated map the collective/board publishes
    so every install sees the same picture. Rewritten only on a real change, so a
    repeated pass leaves the checkout clean; `generated_at`, doc ages and the ages
    inside gap strings are excluded from the diff (_change_key), or the file would
    churn daily on nothing but the calendar.
    Returns True when the files were (re)written."""
    out_dir = Path(out_dir) if out_dir is not None else _repo_root() / "docs" / "coverage"
    doc = snapshot(rows, install=settings.name, now=now)
    try:
        existing = json.loads((out_dir / "latest.json").read_text(encoding="utf-8"))
        if isinstance(existing, dict) and _change_key(existing) == _change_key(doc):
            return False
    except (OSError, ValueError):
        pass
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "latest.json").write_text(json.dumps(doc, indent=1, sort_keys=True) + "\n",
                                         encoding="utf-8")
    (out_dir / "latest.md").write_text(render_markdown(rows, install=settings.name,
                                                      now=now), encoding="utf-8")
    return True


def commit_snapshot(repo: Path, *, install: str, git) -> bool:
    """Commit the snapshot pair alone, under the sweep's `coverage:` subject, when
    they differ - the same shape as store.commit_status / board's commit_edit."""
    code, out = git(repo, "status", "--porcelain", "--", *SNAPSHOT_FILES)
    if code != 0 or not out.strip():
        return False
    if git(repo, "add", "--", *SNAPSHOT_FILES)[0] != 0:
        return False
    return git(repo, "commit", "-q", "-m", f"coverage: snapshot refresh ({install})",
               "--", *SNAPSHOT_FILES)[0] == 0


def _read_snapshot(out_dir: Path) -> dict:
    try:
        doc = json.loads((out_dir / "latest.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return doc if isinstance(doc, dict) else {}


def _foreign_fresh(doc: dict, install: str, now: datetime) -> bool:
    """True while another install's snapshot is younger than FOREIGN_FRESH_HOURS."""
    owner = str(doc.get("install") or "")
    if not owner or owner == install:
        return False
    try:
        stamp = datetime.fromisoformat(str(doc.get("generated_at")))
    except (TypeError, ValueError):
        return False
    if stamp.tzinfo is not None:
        stamp = stamp.astimezone().replace(tzinfo=None)
    return (now - stamp).total_seconds() < FOREIGN_FRESH_HOURS * 3600


def refresh(settings, *, now: datetime | None = None, seams: dict | None = None,
            repo: Path | None = None) -> dict:
    """The scheduled snapshot refresh; the tick calls this beside the daily board pass.

    Rebuilds the map and rewrites docs/coverage/latest.{json,md}, committing the
    pair as queue bookkeeping (`coverage: ...`) so the bookkeeping sweep and
    auto-update carry it to the remotes. Nothing is written - or committed - when
    the map is unchanged, and a snapshot another install published within the
    last day is left alone (see FOREIGN_FRESH_HOURS).
    """
    now = _naive(now or datetime.now())
    seams = _seams(seams)
    repo = Path(repo) if repo is not None else _repo_root()
    out_dir = repo / "docs" / "coverage"
    existing = _read_snapshot(out_dir)
    if _foreign_fresh(existing, str(getattr(settings, "name", "")), now):
        return {"changed": False, "skipped": f"snapshot is {existing['install']}'s and fresh"}
    rows = scan(settings, now=now, seams=seams)
    if not write_snapshot(rows, settings, now=now, out_dir=out_dir):
        return {"changed": False}
    committed = commit_snapshot(repo, install=str(getattr(settings, "name", "")),
                                git=seams["git"])
    return {"changed": True, "committed": committed}
