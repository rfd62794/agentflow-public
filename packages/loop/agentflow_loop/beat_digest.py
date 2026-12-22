"""`agentflow beat-digest`: a deterministic "what changed" read for the overseer beat.

The loop seed spends a model run every beat to learn "nothing changed". The gathering
is already deterministic code - beat_report's mail/dead/decisions seams, merge_ready's
`gh pr list`, a `git ls-remote` per checkout, swarm_status's run list. This command runs
all of them, diffs the result against `<state_dir>/beat-digest.json`, prints one line per
new or changed item, and prints exactly `NOTHING NEW` (exit 0) when every source was read
and nothing moved, so the loop prompt can skip the model on quiet beats.

Rules the directive pins down:

- every source is fail-soft exactly like beat_report._report: a source that raises yields
  `<source>: unknown (<error>)` AND counts as changed - a quiet beat means everything was
  read, not that nothing printed;
- the mail read starts at the shared cursor but never advances it and never marks mail
  read; the digest keeps its own `mail_last_id` in the state file;
- `--since <ts>` overrides the stored `at` for the timestamp filter (mail `at`; branch tips
  carry no cheap timestamp so their diff is the sha compare) and leaves the stored ids
  untouched - a peek, not a consume;
- the only write is `<state_dir>/beat-digest.json` itself (tmp + replace);
- the `doctor` source is the pulse's debounced findings file, never a
  doctor.checks run (beat_digest_doctor);
- protected-repo rows, PRs and checkouts are skipped entirely.
"""

from __future__ import annotations

import json
import os
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

from agentflow_loop import (beat_budget, beat_digest_doctor, beat_digest_scan,
                            beat_pool)

STATE_FILE = "beat-digest.json"
NOTHING_NEW = "NOTHING NEW"
CAP = 5                                     # items printed per source before "(+N more)"

#: The sources in bookkeeping and render order - an unknown or timed-out
#: source lands in `unknown` at its fixed slot, not at its finish order.
_SOURCE_ORDER = ("mail", "prs", "pushes", "repos", "review", "runs",
                 "hardware", "doctor", "hardstops")

NET_WORKERS = 8                             # the net phase's per-repo pool width
# ONE wall clock for slug reads + gh + ls-remote. Sized against observed serial
# digests of 1m50s-9m22s for ~57 repos x 2 calls (gh pr list up to 30 s/repo,
# ls-remote up to 120 s/repo): over 8 workers that is ~15 s-70 s for a healthy
# run, so 120 s lets one complete; 60 s read `unknown` systematically. A wake
# probe overrides it with `[wake] probe_budget_s` (default 25 s) via budget_s.
# beat_budget.Budget's own per_source_s default must stay strictly above
# this (130 s today) - it used to sit at 60 s and abandoned pushes/prs before
# this inner budget ever got to run out; test_beat_budget.py asserts the two
# stay consistent.
NET_BUDGET_S = 120.0

_REPO_KEY = "{repo}#{number}"
_PUSH_LINE = "pushes: {repo} {branch} {verb} -> {sha}"


def _state_path(settings) -> Path:
    return Path(settings.state_dir) / STATE_FILE


def _load_state(settings) -> dict | None:
    """None on a missing or corrupt file - a first run prints everything and writes."""
    try:
        data = json.loads(_state_path(settings).read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def _save_state(settings, state: dict) -> None:
    path = _state_path(settings)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=1, sort_keys=True), encoding="utf-8")
    os.replace(tmp, path)


def _cap_lines(items: list[str]) -> list[str]:
    """At most CAP lines from one source, then a single (+N more)."""
    if len(items) <= CAP:
        return items
    return items[:CAP] + [f"  (+{len(items) - CAP} more)"]


def _utc(value) -> datetime | None:
    """ISO -> aware datetime; a naive stamp is read as UTC (mailbox writes UTC)."""
    try:
        at = datetime.fromisoformat(str(value))
    except (ValueError, TypeError):
        return None
    return at if at.tzinfo else at.replace(tzinfo=timezone.utc)


# --- source gathers: each returns {"items": [...new/changed lines...], "state": fragment}
# or raises; digest() wraps them so a failure is `unknown` + counts as changed ----------


def _mail_source(msgs, last_id: int, since: datetime | None):
    """New items: messages past the digest's own last-seen id, plus (when --since was
    passed) anything whose `at` is newer than the override regardless of the id. The
    shared cursor was already the read's floor - this is the digest's own filter."""
    new, max_id = [], last_id
    for m in sorted(msgs, key=lambda m: int(m.get("id") or 0)):
        mid = int(m.get("id") or 0)
        at = _utc(m.get("at"))
        fresh = mid > last_id or (since is not None and at is not None and at > since)
        if not fresh:
            continue
        max_id = max(max_id, mid)
        text = " ".join(str(m.get("text") or "").split())[:60]
        new.append(f"mail #{mid} {m.get('from') or '?'}: {text}")
    return {"items": new, "state": {"mail_last_id": max_id}}


def _pr_source(per_repo: dict[str, list[dict]], stored: dict, evidence) -> dict:
    """{repo#number: head} diff - a new PR, a moved head, or a closed/merged one is a
    change. Verification state is the sha-keyed Evidence record when one exists."""
    heads: dict[str, str] = {}
    items: list[str] = []
    for repo, prs in per_repo.items():
        for pr in prs:
            key = _REPO_KEY.format(repo=repo, number=pr.get("number"))
            head = str(pr.get("headRefOid") or "")
            heads[key] = head
            ev = evidence(repo, head) if head else None
            verify = "none"
            if ev is not None:
                suite = getattr(ev, "suite", None) or {}
                verify = "failed" if suite.get("failed") else (
                    "green" if suite.get("passed") else "none")
            if key not in stored:
                items.append(f"prs: {key} new (head {head[:7]}, verify {verify})")
            elif stored[key] != head:
                items.append(f"prs: {key} moved (head {head[:7]}, verify {verify})")
    gone = [k for k in stored if k not in heads]
    items += [f"prs: {k} no longer open" for k in sorted(gone)]
    return {"items": items, "state": {"pr_heads": heads}}


def _push_source(per_repo: dict[str, dict[str, str]], stored: dict) -> dict:
    """{repo: {branch: sha}} diff: new branch, moved tip, deleted ref."""
    tips: dict[str, dict[str, str]] = {}
    items: list[str] = []
    for repo, heads in per_repo.items():
        prior = stored.get(repo) or {}
        tips[repo] = dict(heads)
        for branch, sha in sorted(heads.items()):
            if branch not in prior:
                items.append(_PUSH_LINE.format(repo=repo, branch=branch,
                                               verb="new", sha=sha[:7]))
            elif prior[branch] != sha:
                items.append(_PUSH_LINE.format(repo=repo, branch=branch,
                                               verb="moved", sha=sha[:7]))
        for branch in sorted(set(prior) - set(heads)):
            items.append(f"pushes: {repo} {branch} deleted")
    return {"items": items, "state": {"branch_tips": tips}}


def _queue_source(review: set, blocked: set, held: set, stored: list) -> dict:
    """Review/Blocked/held rows the human or reviewer can act on, by repo/file key."""
    current = set(review) | set(blocked) | set(held)
    prior = set(stored or [])
    items = [f"review: {k}" for k in sorted(current - prior)]
    items += [f"review: {k} cleared" for k in sorted(prior - current)]
    return {"items": items, "state": {"review_rows": sorted(current)}}


def _runs_source(dead: list, stalled: list, live: list, stored: list) -> dict:
    """Dead/ghost dispatches, stalled run records and live runs, as key sets."""
    current = {f"{k} ({why})" for k, why in dead} | set(stalled) | set(live)
    prior = set(stored or [])
    items = [f"runs: {k} appeared" for k in sorted(current - prior)]
    items += [f"runs: {k} cleared" for k in sorted(prior - current)]
    return {"items": items, "state": {"dead_runs": sorted(current)}}


def _hardware_source(lines: list, stored: list) -> dict:
    """The hardware alert lines (held findings, an active rest or quiet
    window) as a key set: a line appearing is an item, one going away is its
    `cleared` - the same diff the review/runs sources use."""
    current = {str(x) for x in (lines or [])}
    prior = set(stored or [])
    items = [f"hardware: {k}" for k in sorted(current - prior)]
    items += [f"hardware: {k} cleared" for k in sorted(prior - current)]
    return {"items": items, "state": {"hardware_rows": sorted(current)}}


def _remoteless_source(names: list, stored: list, findings=(), stored_findings=()) -> dict:
    """Checkouts with no git remote, which the prs/pushes pass skips (nothing on
    GitHub to vanish from). One line when the set changes, so the skip is
    visible without waking every beat."""
    current = sorted(str(n) for n in (names or []))
    items = []
    if current != sorted(stored or []):
        items.append(
            f"repos: skipped {len(current)} remote-less checkouts "
            f"({', '.join(current[:3])}{', ...' if len(current) > 3 else ''})"
            if current else "repos: no remote-less checkouts any more")
    # unregistered/unreadable checkouts: one line when the set changes, like
    # the remote-less note; never an unknown source.
    found = sorted(str(f) for f in (findings or []))
    if found != sorted(stored_findings or []):
        from directive_queue_mcp import scanner
        items.append(scanner.summarize_findings(found)
                     if found else "scan: no skipped or unreadable checkouts any more")
    return {"items": items, "state": {"remoteless": current, "repo_findings": found}}


#: The verify lane's throwaway clones (`agentflow-verify-*`, reaped by the janitor)
#: sit beside the real repos in the workspace; a beat must not read them as repos -
#: one fresh clone otherwise floods the digest with hundreds of "new" branches.
TEMP_CLONE_PREFIX = "agentflow-verify-"


def _hidden(repo, protected, registered=()) -> bool:
    """A repo the digest never reports: protected, or a verify lane temp clone.
    The temp-clone prefix is a naming convention, so a name the workspace
    index lists (`registered`, case-folded) is never hidden by it alone."""
    name = str(repo)
    return name in protected or (name.startswith(TEMP_CLONE_PREFIX)
                                 and name.casefold() not in registered)


_NO_REMOTE = "<no-remote>"                  # slug-pass marker: a checkout with no remote

_SLUGS: dict = {}                           # successes only: a failed read is retried


def _slug_of(repo_path) -> str | None:
    """merge_ready.slug_of, memoized for the process lifetime when it SUCCEEDS:
    it costs ~2 git spawns per call and a checkout's remote does not move
    between the beat's own reads. A None (a transient failed read) is never
    cached, so the next call retries instead of dropping the repo forever."""
    key = str(repo_path)
    got = _SLUGS.get(key)
    if got:
        return got
    from agentflow_loop import merge_ready
    got = merge_ready.slug_of(repo_path)
    if got:
        _SLUGS[key] = got
    return got


def default_seams(settings, *, budget_s: float = NET_BUDGET_S) -> SimpleNamespace:
    """The real reads; a test substitutes the namespace and never touches them.
    Mail/dead/decisions/held reuse beat_report's functions verbatim so the two
    commands can never disagree about what a line means.

    The spawn-heavy side - the workspace scan's slug resolution, `gh pr list`,
    `git ls-remote` - runs per-repo on a few DAEMON worker threads under ONE
    wall-clock budget (`budget_s`, anchored lazily on the first net call): on
    a loaded box every spawn costs ~1s and the old strictly-sequential sweep
    needed minutes for ~35 checkouts before the first remote call. A repo
    still running at the deadline raises TimeoutError -> the source is
    `unknown` and counts as changed, never quiet. The workers are daemon
    threads (never a ThreadPoolExecutor: its atexit hook joins workers AND
    runs every queued future), so an abandoned spawn cannot hold the process
    open; its own subprocess timeout finishes it off-thread."""
    from agentflow_loop import beat_report, merge_ready, oversight
    from directive_queue_mcp import runner

    state = {"repos": None}
    net = {"deadline": None}
    lock = threading.Lock()
    scan_lock = threading.Lock()

    def _deadline() -> float:
        # The ONE wall clock the slug pass and both net sources share;
        # anchored on first use so a seams bundle whose net side never
        # runs spends nothing.
        with lock:
            if net["deadline"] is None:
                net["deadline"] = time.monotonic() + max(0.0, float(budget_s))
            return net["deadline"]

    def _pooled(rows: list[dict], fn, phase: str, retry: bool = False) -> dict:
        return beat_pool.pooled(rows, fn, phase, end=_deadline(), retry=retry,
                                workers=NET_WORKERS, budget_s=budget_s)

    def _scan() -> dict:
        # ONE workspace scan + slug pass per seam bundle - every net source
        # used to redo it, and each slug_of is ~2 git spawns per repo. The
        # slugs themselves resolve through the pool under the same budget.
        # The sources run in parallel now, so the first caller computes
        # under a lock and the rest either reuse the memo or retry after it.
        with scan_lock:
            if state["repos"] is not None:
                return state["repos"]
            scan = beat_digest_scan.scan_repos(
                settings, _pooled, _slug_of, _hidden, _NO_REMOTE)
            if all(r["slug"] for r in scan["rows"]):
                state["repos"] = scan   # a scan with a failed slug is retried
            return scan

    def _repos() -> list[dict]:
        scan = _scan()
        missing = [r["name"] for r in scan["rows"] if not r["slug"]]
        if missing:
            # a repo must not silently vanish from prs/pushes: fail the
            # sources (unknown, baseline kept); the scan is not memoized, so
            # the next call retries the read.
            raise RuntimeError(
                f"repos: no slug for {len(missing)} of {len(scan['rows'])} "
                f"checkouts ({', '.join(missing[:3])})")
        return scan["rows"]

    def _prs() -> dict[str, list[dict]]:
        def one(repo) -> list[dict]:
            prs = merge_ready.list_prs(merge_ready.default_seams(repo["path"]),
                                       repo["slug"])
            if prs is None:
                raise RuntimeError(f"gh pr list failed for {repo['slug']}")
            return prs
        return _pooled(_repos(), one, "prs", retry=True)     # one flaky call

    def _heads() -> dict[str, dict[str, str]]:
        from agentflow_loop import pulse

        def one(repo) -> dict[str, str]:
            code, text = pulse._git(repo["path"], "ls-remote", "--heads", "origin")
            if code != 0:
                raise RuntimeError(f"git ls-remote exited {code} for {repo['name']}")
            tips = {}
            for line in text.splitlines():
                sha, _, ref = line.partition("\t")
                if ref.startswith("refs/heads/") and sha.strip():
                    tips[ref[len("refs/heads/"):]] = sha.strip()
            return tips
        return _pooled(_repos(), one, "pushes", retry=True)  # is retried once

    def _queue_rows() -> dict:
        review, blocked, held = set(), set(), set()
        for row in beat_report._decisions(settings):
            key = f"{row.get('repo')}/{row.get('file')}"
            (review if row.get("status") == "Review" else blocked).add(key)
        for item in beat_report._held(settings):
            if isinstance(item, dict) and item.get("key"):
                repo = str(item["key"]).split("/", 1)[0]
                if repo not in (settings.protected or ()):
                    held.add(str(item["key"]))
        return {"review": review, "blocked": blocked, "held": held}

    def _runs() -> dict:
        dead = beat_report._dead(settings)
        stalled = []
        for (repo, name), rec in (runner.last_runs() or {}).items():
            if str(rec.get("state")) == "stalled":
                stalled.append(f"{repo}/{name} (stalled)")
        swarm = oversight.swarm_status(settings)
        live = []
        self_doc = swarm.get("self") if isinstance(swarm, dict) else {}
        for run in (self_doc.get("runs") or {}).get("agentflow") or []:
            live.append(f"{run.get('repo')}/{run.get('file')} (live)")
        return {"dead": dead, "stalled": stalled, "live": live}

    return SimpleNamespace(
        mail_new=lambda: beat_report._mail_new(settings),
        prs=_prs,
        heads=_heads,
        remoteless=lambda: list(_scan()["remoteless"]),
        repo_findings=lambda: list(_scan().get("findings") or []),
        queue_rows=_queue_rows,
        runs=_runs,
        hardware_lines=lambda: _hardware_lines(settings),
        doctor_findings=lambda: beat_digest_doctor.findings_lines(settings),
        hard_stops=lambda: _hard_stops_lines(settings),
        evidence=lambda repo, head: _evidence(repo, head, settings),
        clock=lambda: datetime.now(timezone.utc),
    )


def _hard_stops_lines(settings) -> list:
    from agentflow_loop import hard_stop
    return hard_stop.digest_lines(settings)


def _hardware_lines(settings) -> list:
    from agentflow_loop import hardware_alerts
    return list(hardware_alerts.hardware_lines(settings))


def _evidence(repo: str, head: str, settings):
    from agentflow_loop import evidence
    return evidence.read(repo, head, state_dir=Path(settings.state_dir))


def _gather(settings, seams, prior: dict, since,
            budget: beat_budget.Budget) -> tuple[dict, list, dict, list]:
    """Every source's gather + diff against `prior` state: (sources, unknown,
    fragments, timed_out). The sources run all at once through
    `beat_budget.run_sources` under `budget`; a source that raises is
    `unknown` AND counts as changed - the digest and the peek read the same
    signals the same way so a quiet verdict means the same thing to both - and
    a source still running at its deadline is `unknown (timed out after Ns)`,
    the same fail-soft verdict the net phase's own TimeoutError reports."""
    protected = frozenset(getattr(settings, "protected", None) or ())
    try:        # the same index exemption the scan applies, so they agree
        from directive_queue_mcp import scanner
        registered = scanner.registered_repo_names(Path(settings.workspace))
    except Exception:                                                    # noqa: BLE001
        registered = frozenset()

    def _no_protected(mapping: dict) -> dict:
        return {repo: v for repo, v in (mapping or {}).items()
                if not _hidden(repo, protected, registered)}

    def _no_protected_rows(rows: dict) -> dict:
        return {k: {key for key in v
                    if not _hidden(key.split("/", 1)[0], protected, registered)}
                for k, v in (rows or {}).items()}

    def _review() -> dict:
        rows = _no_protected_rows(seams.queue_rows() or {})
        return _queue_source(rows.get("review", set()), rows.get("blocked", set()),
                             rows.get("held", set()),
                             prior.get("review_rows") or [])

    def _run_rows() -> dict:
        got = seams.runs() or {}
        keep = lambda entries: [e for e in entries          # noqa: E731
                                if not _hidden(str(e).split("/", 1)[0], protected, registered)]
        return _runs_source(
            [(k, w) for k, w in got.get("dead", [])
             if not _hidden(str(k).split("/", 1)[0], protected, registered)],
            keep(got.get("stalled", [])), keep(got.get("live", [])),
            prior.get("dead_runs") or [])

    def _hardware() -> dict:
        fn = getattr(seams, "hardware_lines", None)
        if fn is None:                 # a seams namespace without it: no source
            return {"items": [], "state": {}}
        return _hardware_source(fn() or [], prior.get("hardware_rows") or [])

    def _remoteless() -> dict:
        fn = getattr(seams, "remoteless", None)
        if fn is None:                 # a seams namespace without it: no source
            return {"items": [], "state": {}}
        stored = prior.get("remoteless") or []
        stored_found = prior.get("repo_findings") or []
        try:
            names = fn() or []
            found = (getattr(seams, "repo_findings", None) or (lambda: []))() or []
        except Exception:                                                # noqa: BLE001
            # the same scan failing already makes prs/pushes unknown; do not
            # report a second unknown for it, and keep the stored baseline.
            return {"items": [], "state": {"remoteless": stored,
                                           "repo_findings": stored_found}}
        return _remoteless_source(names, stored, found, stored_found)

    sources: dict[str, list[str]] = {}
    unknown: list[str] = []
    fragments: dict = {}
    gathered = {
        "mail": lambda: _mail_source(seams.mail_new() or [],
                                     int(prior.get("mail_last_id") or 0), since),
        "prs": lambda: _pr_source(_no_protected(seams.prs() or {}),
                                  prior.get("pr_heads") or {}, seams.evidence),
        "pushes": lambda: _push_source(_no_protected(seams.heads() or {}),
                                       prior.get("branch_tips") or {}),
        "repos": _remoteless,
        "review": _review,
        "runs": _run_rows,
        "hardware": _hardware,
        "doctor": lambda: beat_digest_doctor.source(seams, prior),
        # WP3: not diffed - a streak at/over DIGEST_STREAK prints every beat
        # while it persists; a repeat hang is loud, never quiet state.
        "hardstops": lambda: {"items": (getattr(seams, "hard_stops", None) or
                                       (lambda: []))(),
                              "state": {}},
    }

    # Every source at once on its own daemon thread under the budget: the
    # beat can never hang on a slow seam, and the bookkeeping below still
    # happens in the fixed _SOURCE_ORDER regardless of finish order.
    outcomes = beat_budget.run_sources(gathered, budget)
    timed_out: list[str] = []
    for name in _SOURCE_ORDER:
        out = outcomes[name]
        if out.timed_out:
            unknown.append(name)
            timed_out.append(name)
            sources[name] = [f"{name}: unknown (timed out after "
                             f"{out.limit_s:.0f}s)"]
            continue
        if not out.ok:
            exc = out.error
            unknown.append(name)
            sources[name] = [f"{name}: unknown ({type(exc).__name__}: {exc})"]
            continue
        fragments.update(out.value["state"])
        sources[name] = list(out.value["items"])
    return sources, unknown, fragments, timed_out


def peek(settings, seams=None, budget: beat_budget.Budget | None = None) -> dict:
    """The digest's gather + diff against the stored baseline WITHOUT consuming
    it (`wake check`'s quiet question): never writes beat-digest.json, never
    touches beat-fingerprint.json or any pending store, and never moves the
    shared mail cursor - the mail seam is the same non-advancing read.

    `changed` is True when any source printed, any source was unreadable, or
    there is no baseline yet - a first run counts as changed."""
    seams = seams or default_seams(settings)
    budget = budget if budget is not None else \
        beat_budget.Budget.from_env(os.environ)
    state = _load_state(settings)
    sources, unknown, _fragments, timed_out = _gather(
        settings, seams, state or {}, None, budget)
    changed = state is None or bool(unknown) or any(sources[n] for n in sources)
    return {"changed": changed, "sources": sources, "unknown": unknown,
            "timed_out": timed_out}


def digest(settings, seams=None, since: datetime | None = None,
           budget: beat_budget.Budget | None = None) -> dict:
    """Gather + diff + (unless `since`) write state. Returns the rendered lines,
    the nothing_new flag, per-source lines, the unknown-source list and the
    timed-out-source list. `budget` (flag > env > default 180 s total / 130 s
    per source) bounds the gather - a source that outlives it is `unknown`, keeps
    its baseline and counts as changed, and the call returns within about the
    total budget plus a second even when a source never finishes."""
    seams = seams or default_seams(settings)
    budget = budget if budget is not None else \
        beat_budget.Budget.from_env(os.environ)
    if since is not None and since.tzinfo is None:
        since = since.replace(tzinfo=timezone.utc)
    state = _load_state(settings)
    first_run = state is None
    prior = state or {}
    clock = getattr(seams, "clock", None) or (lambda: datetime.now(timezone.utc))

    sources, unknown, fragments, timed_out = _gather(
        settings, seams, prior, since, budget)

    changed = bool(unknown) or any(sources[n] for n in sources)
    nothing_new = (not first_run) and not changed

    # --since is a peek: it never rewrites the stored ids. A first run writes
    # the baseline regardless.
    if since is None or first_run:
        new_state = {"at": clock().isoformat(timespec="seconds"),
                     "nothing_new": nothing_new, **fragments}
        _SOURCE_KEYS = {"mail": ("mail_last_id", 0), "prs": ("pr_heads", {}),
                        "pushes": ("branch_tips", {}), "repos": ("remoteless", []),
                        "review": ("review_rows", []),
                        "runs": ("dead_runs", []),
                        "hardware": ("hardware_rows", []),
                        "doctor": ("doctor_rows", [])}
        for name, (key, default) in _SOURCE_KEYS.items():
            # a failed source must not reset its baseline (#523 review #1585):
            # carry last good forward so the next beat diffs against it, not
            # against an empty map that re-reports everything.
            if name in unknown:
                new_state[key] = prior.get(key, default)
            else:
                new_state.setdefault(key, default)
        _save_state(settings, new_state)

    if nothing_new:
        lines = [NOTHING_NEW]
    else:
        lines = []
        for name in _SOURCE_ORDER:
            lines += _cap_lines(sources.get(name) or [])
        if first_run:
            lines.append("(first run - baseline recorded)")
    return {"lines": lines, "nothing_new": nothing_new, "sources": sources,
            "unknown": unknown, "timed_out": timed_out, "first_run": first_run}


def main(settings, since: str | None = None, json_output: bool = False, seams=None,
         budget: beat_budget.Budget | None = None, ntfy: bool = False, opener=None) -> int:
    override = None
    if since:
        try:
            override = datetime.fromisoformat(since)
        except ValueError:
            print(f"beat-digest: --since {since!r} is not an ISO timestamp")
            return 2
    result = digest(settings, seams=seams, since=override, budget=budget)
    if json_output:
        print(json.dumps({"nothing_new": result["nothing_new"],
                          "sources": result["sources"],
                          "unknown": result["unknown"],
                          "timed_out": result["timed_out"]}, indent=1))
    else:
        print("\n".join(result["lines"]))
    if ntfy and not result["nothing_new"]:        # [notify.ntfy]: the changed lines
        from agentflow_loop import notify_ntfy
        notify_ntfy.report_digest(settings, "beat-digest", result["lines"], opener)
    return 0
