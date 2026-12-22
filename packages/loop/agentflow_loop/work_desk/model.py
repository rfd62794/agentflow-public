"""The work desk's data model. Plain dataclasses; `to_dict()` is the `--json` shape and the
only thing the renderers read, so a renderer never reaches back into git or the queue."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field

SCHEMA = 1
SEVERITY_ORDER = {"crit": 0, "warn": 1, "info": 2}
URGENCY_ORDER = {"critical": 0, "high": 1, "normal": 2, "low": 3}
#: queue label -> the short code the terminal and the page print
QUEUE_CODES = (("Draft", "D"), ("Queued", "Q"), ("Approved", "A"), ("In progress", "IP"),
               ("Review", "R"), ("Blocked", "B"), ("Done", "Dn"))


@dataclass
class Flag:
    code: str                  # stale-prs | no-upstream | very-dirty | blocked | old-review | ...
    severity: str              # crit | warn | info
    text: str


@dataclass
class Finding:
    where: str                 # a repo name, "decisions", "harness", ...
    severity: str              # warn | info
    text: str


@dataclass
class QueueFacts:
    counts: dict[str, int] = field(default_factory=dict)   # queue label -> rows
    blocked: list[dict] = field(default_factory=list)      # {row, days}
    oldest_review: list[dict] = field(default_factory=list)  # {row, days}, oldest first (3)
    old_review: int = 0        # Review rows older than the configured days
    base_branch: str | None = None

    def code_line(self) -> str:
        parts = [f"{code}{self.counts[label]}" for label, code in QUEUE_CODES
                 if self.counts.get(label)]
        other = sum(n for label, n in self.counts.items()
                    if label not in dict(QUEUE_CODES))
        if other:
            parts.append(f"L{other}")
        return " ".join(parts) or "none"


@dataclass
class RepoEntry:
    name: str
    theme: str = "Other"
    purpose: str = ""
    hands_off: bool = False
    hands_off_reason: str = ""
    branch: str | None = None          # None on a detached HEAD
    base_branch: str | None = None
    upstream: str | None = None
    dirty: int | None = None
    ahead: int | None = None           # vs upstream, as of the last fetch
    behind: int | None = None
    ahead_of_base: int | None = None   # commits not on origin/<base> (only when no upstream)
    last_commit_at: str | None = None
    last_commit_days: int | None = None
    last_commit_subject: str = ""
    pr_slug: str | None = None
    prs: list[dict] | None = None      # None = not looked up (no network / hands off / failed)
    prs_note: str = ""
    queue: QueueFacts | None = None    # None for a hands-off repo
    flags: list[Flag] = field(default_factory=list)

    @property
    def risk(self) -> str:
        sevs = [f.severity for f in self.flags]
        return min(sevs, key=lambda s: SEVERITY_ORDER.get(s, 9)) if sevs else "ok"

    def sort_key(self):
        blocked = len(self.queue.blocked) if self.queue else 0
        return (SEVERITY_ORDER.get(self.risk, 3), -blocked, self.name.lower())

    def to_dict(self) -> dict:
        d = asdict(self)
        d["risk"] = self.risk
        d["open_prs"] = None if self.prs is None else len(self.prs)
        return d


@dataclass
class Decision:
    id: str
    title: str
    detail: str = ""
    urgency: str = "normal"            # critical | high | normal | low
    status: str = "open"               # open | decided | done
    decided_on: str = ""
    links: list[str] = field(default_factory=list)


@dataclass
class Harness:
    review_pile: dict = field(default_factory=dict)
    live_runs: dict = field(default_factory=dict)
    budget_lines: list[str] = field(default_factory=list)
    autopilot: str = ""
    findings: list[Finding] = field(default_factory=list)


@dataclass
class Desk:
    generated_at: str
    workspace: str
    network: bool
    repos: list[RepoEntry]
    decisions: list[Decision]
    harness: Harness
    findings: list[Finding] = field(default_factory=list)
    skipped: list[dict] = field(default_factory=list)      # {name, reason}

    def themes(self) -> list[tuple[str, list[RepoEntry]]]:
        """Theme -> its repos (worst first). Themes are ordered by how many repos they hold,
        then name; "Other" always last."""
        groups: dict[str, list[RepoEntry]] = {}
        for repo in self.repos:
            groups.setdefault(repo.theme, []).append(repo)
        for rows in groups.values():
            rows.sort(key=RepoEntry.sort_key)
        return sorted(groups.items(),
                      key=lambda kv: (kv[0] == "Other", -len(kv[1]), kv[0].lower()))

    def attention(self, limit: int = 8) -> list[RepoEntry]:
        return [r for r in sorted(self.repos, key=RepoEntry.sort_key)
                if r.risk in ("crit", "warn")][:limit]

    def decisions_by_status(self) -> dict[str, list[Decision]]:
        out: dict[str, list[Decision]] = {"open": [], "decided": [], "done": []}
        for d in self.decisions:
            out.setdefault(d.status, []).append(d)
        out["open"].sort(key=lambda d: (URGENCY_ORDER.get(d.urgency, 9), d.id))
        return out

    def summary(self) -> dict:
        prs = [r.prs for r in self.repos if r.prs is not None]
        counts = lambda label: sum((r.queue.counts.get(label, 0) if r.queue else 0)   # noqa: E731
                                   for r in self.repos)
        by = self.decisions_by_status()
        return {
            "repos": len(self.repos), "themes": len(self.themes()),
            "hands_off": sum(1 for r in self.repos if r.hands_off),
            "open_prs": sum(len(p) for p in prs) if prs else None,
            "repos_with_pr_data": len(prs),
            "review_rows": counts("Review"), "blocked_rows": counts("Blocked"),
            "decisions_open": len(by["open"]),
            "decisions_total": len(self.decisions),
            "attention": len(self.attention(limit=10_000)),
        }

    def to_dict(self) -> dict:
        by = self.decisions_by_status()
        return {
            "schema": SCHEMA, "generated_at": self.generated_at,
            "workspace": self.workspace, "network": self.network,
            "summary": self.summary(),
            "themes": [{"name": name, "repos": [r.name for r in rows]}
                       for name, rows in self.themes()],
            "attention": [r.name for r in self.attention()],
            "repos": [r.to_dict() for r in sorted(self.repos, key=lambda r: r.name.lower())],
            "decisions": {k: [asdict(d) for d in v] for k, v in by.items()},
            "harness": asdict(self.harness),
            "findings": [asdict(f) for f in self.findings],
            "skipped": self.skipped,
        }
