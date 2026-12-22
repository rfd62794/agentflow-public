"""The verify lane's PR scan: verify open PRs that have no queue row.

The lane's candidates come from queue rows in Review with a pushed branch, so a
PR nobody filed a row for (the `claude/*` docs PRs, a hand-opened fix) was never
verified unless someone filed `agentflow verify request ... --pr N` by hand.
This pass closes that gap with the smallest bounded step: list the repo's open
PRs on its canonical remote, keep the ones the REAL tier gate
(verify_tier.classify, the call the lane already makes) puts at `docs` or
`targeted`, and file the same shared verify-request record the CLI files
(`verify_ledger.request` with `pr=N`); a `skip` verdict files too - merge and
integrity still run, only the suite is skipped. Everything after that is the existing
request machinery: claim CAS, the RAM fit, the heavy-start gate, the lane lock,
the pinned-sha check, the stored report and the PR comment with the tier
disclosed (docs/VERIFY.md).

Never auto-picked: a `full`-tier PR (full stays an explicit request), a draft,
a fork PR (no `<remote>/<branch>` to pin), a PR whose branch has any queue row
(the Review scan owns those), a head that already has a stored report or any
request on the ledger (idempotent per head sha). Fail closed: any gh, ledger,
scan or classification error files nothing. Cheap: at most CAP requests and
MAX_CLASSIFY classifications per pass, a pass at most every MIN_INTERVAL_S, and
a per-sha tier memo so a full-tier PR is classified once, not every pass.
A diff that touches a merge_ready HOLD path (AGENTS.md, CLAUDE.md, RULES.md,
docs/COLLABORATION.md, .github/*.md, dependency/CI/web-UI files) is never
auto-requested even when it classifies as `docs`: a human decides those.

Only the repos in `[verify_lane] pr_scan_repos` (default AgentFlow) are scanned;
that key is the scan's own and is deliberately NOT `[harness] harness_repos`,
which only ranks harness rows below external work in the queue ordering.
`[verify_lane] repos`, when set, is the lane's master allow-list: the scan set
is pr_scan_repos ∩ repos, or repos itself when pr_scan_repos is unset - a
single `repos = ["PokeAgent"]` line pins an install's lane to its own repos.
`[verify_lane] pr_scan = false` turns the pass off. All logic lives here;
verify_lane.run_one carries one hook line (the 600-line architecture ratchet).
"""

from __future__ import annotations

import json
import os
import subprocess
import time
from pathlib import Path

CAP = 3                       # requests filed per pass
MAX_CLASSIFY = 6              # new (sha) classifications per pass: each is a fetch + two diffs
MIN_INTERVAL_S = 300.0        # one gh listing per repo per this long
PR_LIMIT = 100                # open PRs read per listing
REQUESTER = "agentflow-lane-scan"   # a literal label, like beat_known's "agentflow-beat"
ELIGIBLE = ("skip", "docs", "targeted")   # the only tiers the scan may file
DEFAULT_SCAN_REPOS = ("AgentFlow",)
DEFAULT_URGENT_LABELS = ("gate-critical",)    # a PR label that files the request urgent
HELD = "held"                       # memo-only tier: the diff touches a merge_ready HOLD path
STATE_FILE = "pr-scan.json"

_NO_WINDOW = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0


def enabled(settings) -> bool:
    """`[verify_lane] pr_scan`, default ON; only a literal false turns it off."""
    cfg = getattr(settings, "verify_lane", None)
    return not (isinstance(cfg, dict) and cfg.get("pr_scan") is False)


def allowed_repos(settings) -> tuple | None:
    """`[verify_lane] repos`: this install's verify-lane allow-list, a tuple of
    repo folder names - the Review scan, the PR scan and shared-ledger request
    serving all honour it. None means ALL repos: an absent, empty or malformed
    value (not a list/tuple of non-empty strings) is zero behaviour change for
    every install that does not set it."""
    cfg = getattr(settings, "verify_lane", None)
    raw = cfg.get("repos") if isinstance(cfg, dict) else None
    if not isinstance(raw, (list, tuple)):
        return None
    repos = tuple(str(r).strip() for r in raw if isinstance(r, str) and r.strip())
    return repos or None


def scan_repos(settings) -> tuple:
    """The effective scan set. `[verify_lane] pr_scan_repos`, default
    ("AgentFlow",); a malformed or empty value (not a non-empty list/tuple of
    names) falls back to the default. When `[verify_lane] repos` is set it is
    the master allow-list: an explicit pr_scan_repos is intersected with it,
    and an unset (or unparsable) one leaves the scan set at repos itself - the
    ("AgentFlow",) default must not silently empty the lane's own repos."""
    cfg = getattr(settings, "verify_lane", None)
    raw = cfg.get("pr_scan_repos") if isinstance(cfg, dict) else None
    explicit = None
    if isinstance(raw, (list, tuple)):
        parsed = tuple(str(r).strip() for r in raw
                       if isinstance(r, str) and r.strip())
        explicit = parsed or None
    allowed = allowed_repos(settings)
    if allowed is None:
        return explicit or DEFAULT_SCAN_REPOS
    if explicit is None:
        return allowed
    return tuple(r for r in explicit if r in allowed)


def urgent_labels(settings) -> tuple:
    """`[verify_lane] urgent_labels`: the PR labels that file a request at
    urgent priority (default `gate-critical`)."""
    cfg = getattr(settings, "verify_lane", None)
    raw = cfg.get("urgent_labels") if isinstance(cfg, dict) else None
    if not isinstance(raw, (list, tuple)):
        return DEFAULT_URGENT_LABELS
    labels = tuple(str(x).strip() for x in raw if isinstance(x, str) and x.strip())
    return labels or DEFAULT_URGENT_LABELS


def _labels_of(row: dict) -> set:
    """The PR's label names; `gh pr list --json labels` returns [{name: ...}]."""
    out = set()
    for item in row.get("labels") or []:
        if isinstance(item, dict):
            out.add(str(item.get("name") or ""))
        elif item:
            out.add(str(item))
    return out


def _gh_pr_list(repo_root: Path, slug: str) -> list[dict]:
    """Open PRs as `gh pr list --json` rows; raises on any failure."""
    proc = subprocess.run(
        ["gh", "pr", "list", "--repo", slug, "--state", "open",
         "--limit", str(PR_LIMIT), "--json",
         "number,headRefName,headRefOid,baseRefName,isDraft,isCrossRepository,labels"],
        cwd=str(repo_root), capture_output=True, text=True, timeout=60,
        stdin=subprocess.DEVNULL, creationflags=_NO_WINDOW)
    if proc.returncode != 0:
        raise RuntimeError(f"gh pr list failed: {(proc.stderr or proc.stdout).strip()[:200]}")
    rows = json.loads(proc.stdout or "[]")
    if not isinstance(rows, list):
        raise RuntimeError("gh pr list: unexpected output")
    return rows


def _state_path(state_dir, repo: str) -> Path:
    from agentflow_loop.verify_reports import DIR_NAME
    return Path(state_dir) / DIR_NAME / repo / STATE_FILE


def _load(state_dir, repo: str) -> dict:
    try:
        data = json.loads(_state_path(state_dir, repo).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _save(state_dir, repo: str, state: dict) -> None:
    try:
        path = _state_path(state_dir, repo)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(state), encoding="utf-8")
    except OSError:
        pass                                  # a lost memo only re-classifies


def _ledger_shas(records, repo: str) -> set:
    """Every head sha this repo already has a request for, whatever its state."""
    return {str(r.get("sha")) for r in records
            if r.get("type") == "request" and r.get("repo") == repo}


def _eligible_prs(rows, claimed: set, shas: set, state_dir, repo: str) -> list[dict]:
    """The listed PRs the scan may consider, oldest number first: open, non-
    draft, same-repo, with a head sha, no queue row on the branch, no request
    on the ledger for the sha, and no standing stored report."""
    from agentflow_loop import verify_adaptive, verify_reports, \
        verify_runner_probe
    out = []
    for row in sorted((r for r in rows if isinstance(r, dict)),
                      key=lambda r: int(r.get("number") or 0)):
        branch, sha = str(row.get("headRefName") or ""), str(row.get("headRefOid") or "")
        if (not row.get("number") or not branch or not sha or row.get("isDraft")
                or row.get("isCrossRepository") or (repo, branch) in claimed
                or sha in shas):
            continue
        rep = verify_reports.stored_report(state_dir, repo, branch, sha)
        # A standing report blocks a re-file - except a retry-due verify-error
        # and an aged-out inconclusive (the suite never judged the head; after
        # its park window a faster install may serve it).
        if rep is not None and not verify_runner_probe.retry_due(rep) \
                and not verify_adaptive.inconclusive_retry_due(rep):
            continue
        out.append(row)
    return out


def scan(workspace_root, state_dir, settings, seams) -> list[dict]:
    """One bounded pass over every `pr_scan_repos` repo; the request records filed.
    Never raises: any failure files nothing for that repo."""
    from agentflow_loop.verify_lane import _lane_log
    def log(line):
        _lane_log(seams, settings, line)
    filed: list[dict] = []
    if not enabled(settings):
        return filed
    for repo in scan_repos(settings):
        if len(filed) >= CAP:
            break
        try:
            filed += _scan_repo(Path(workspace_root) / repo, repo, state_dir,
                                settings, seams, CAP - len(filed))
        except Exception as exc:                                    # noqa: BLE001
            log(f"pr-scan {repo}: {type(exc).__name__}: {exc}")
    for rec in filed:
        log(f"pr-scan {rec['repo']}: filed {rec['id']} for PR #{rec['pr']} "
            f"{rec['branch']}@{rec['sha'][:7]} (tier {rec['tier']})")
    return filed


def _scan_repo(repo_root: Path, repo: str, state_dir, settings, seams,
               room: int) -> list[dict]:
    from agentflow_loop import merge_ready, verify_ledger, verify_router, verify_tier
    from agentflow_loop.verify_lane_requests import _seam, default_ledger
    from agentflow_loop.verify_reports import _remote
    if not (repo_root / ".git").exists():
        return []
    memo = _load(state_dir, repo)
    now = time.time()
    last = memo.get("scanned_at")
    if not isinstance(last, (int, float)) or isinstance(last, bool):
        last = 0.0                            # a corrupted memo value is stale, never an error
    if now - last < MIN_INTERVAL_S:
        return []
    memo["scanned_at"] = now                  # stamped on failure too: a cheap retry cadence
    tiers = memo.get("tiers") if isinstance(memo.get("tiers"), dict) else {}
    memo["tiers"] = tiers
    try:
        slug = merge_ready.slug_of(repo_root)
        if not slug:
            return []
        rows = _seam(seams, "pr_list", _gh_pr_list)(repo_root, slug)
        ledger = getattr(seams, "ledger", None) or default_ledger(settings)
        if ledger is None:
            return []
        shas = _ledger_shas(ledger.read(), repo)
        claimed = {(d.repo, d.branch) for d in seams.scan(repo_root.parent)
                   if getattr(d, "branch", None)}
        todo = _eligible_prs(rows, claimed, shas, state_dir, repo)
        remote = _remote(repo_root, repo)
        filed, classified = [], 0
        for row in todo:
            if len(filed) >= room:
                break
            sha, branch = str(row["headRefOid"]), str(row["headRefName"])
            base = str(row.get("baseRefName") or "main")
            tier = tiers.get(sha)
            if tier is None:
                if classified >= MAX_CLASSIFY:
                    continue
                classified += 1
                try:
                    tier, _cmd, files = verify_tier.classify(
                        seams.git, repo_root, repo, f"{remote}/{base}", sha,
                        remote=remote,
                        docs_globs=verify_router.docs_globs(settings),
                        settings=settings)
                    if merge_ready.hold_reason(list(files)):
                        tier = HELD       # docs-shaped HOLD paths (AGENTS.md, ...) are never auto-requested
                except Exception:                                   # noqa: BLE001
                    continue                  # an unclassifiable PR is never filed
                tiers[sha] = tier
            if tier not in ELIGIBLE:
                continue                      # full stays an explicit request
            # A gate-critical PR jumps the queue: the request goes in urgent
            # ahead of older normal work (RAM fit and the heavy gate still apply).
            priority = "urgent" if _labels_of(row) & set(urgent_labels(settings)) \
                else None
            filed.append(verify_ledger.request(
                ledger, repo, f"{branch}@{sha}", requester=REQUESTER,
                pr=int(row["number"]), base=base, tier=tier,
                priority=priority))
        live = {str(r.get("headRefOid")) for r in rows if isinstance(r, dict)}
        memo["tiers"] = {s: t for s, t in tiers.items() if s in live}
        return filed
    finally:
        _save(state_dir, repo, memo)
