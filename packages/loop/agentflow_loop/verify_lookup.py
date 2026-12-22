"""`agentflow verify lookup <repo> <sha>`: has a suite already run on this
head (as merged onto its base)? One line, read from the shared verify ledger, before anyone
spends a run (docs/plans/2026-12-06-agent-test-burn.md).

The ledger is `verify/requests.jsonl` on the mailbox relay branch (docs/VERIFY.md).
Every install's verify lane writes its `result` records there, so any checkout that
can fetch the relay can read them - no agentflow.toml, no state_dir, no uv sync.
That is the point: a cloud agent (Duet, a fresh Claude Code sandbox, Grok/Nova) asks
here first instead of running a 15k-test suite whose answer is already on the relay.

What a hit means - and does NOT mean:

- It tells an agent whether running the suite again would be a repeat. It is never
  merge evidence: the merge gate (`agentflow merge`, COLLABORATION.md 3a) keeps its
  own checks, and this module never writes anywhere.
- Ledger results are unsigned today, so the line names the install that ran it
  (`by=`) for the reader to weigh.
- Only runs where a test suite actually ran count: outcome `safe`, `not_safe` or
  `inconclusive` AND a tier that runs tests (`full`, `feature`, `patch`, `targeted`,
  `test-only`). `moved`, `died`, `expired`, `conflict`, `queue-timeout`,
  `already_merged`, and `skip`/`docs`/`scaffold` checks ran no tests and never answer
  "was it tested". The MISS line counts the skip/docs/scaffold checks and zero-test
  passes it saw (not the outcomes that ran nothing). An unknown tier counts as none.
- A ledger run tests the head merged onto the base of that moment (`merged_tree`),
  so the line carries `tree=` and `at=`; a base that moved since is a different tree.
- Failure id lists in the ledger are capped (20); whenever ids are fewer than the
  failed count, "new" is printed as `?` - never a falsely reassuring 0.

Stdlib only: `uv run agentflow verify-lookup` needs nothing beyond the repo.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from pathlib import Path

_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)  # no console window on Windows

REQUESTS_PATH = "verify/requests.jsonl"
DEFAULT_RELAY = "claude/mailbox-relay"
RAN = ("safe", "not_safe", "inconclusive")     # outcomes where a suite ran
TIER_RANK = {"full": 3, "feature": 3, "patch": 3, "targeted": 2, "test-only": 2,
             "docs": 1, "scaffold": 1, "skip": 0}
MIN_SUITE_RANK = 2                             # below this, no tests ran
EXIT_GREEN, EXIT_MISS, EXIT_RED = 0, 2, 3
MAX_IDS = 10
LANE_ID_CAP = 20                               # the lane caps new_failures at this
_CTRL = re.compile(r"[\x00-\x1f\x7f]+")
# the peer merge-evidence phrase (merge_peer_evidence); never let ledger text mint it
_EVIDENCE = re.compile(r"safe\W{0,3}merge", re.IGNORECASE)


def _clean(value, limit: int = 200) -> str:
    """A ledger field made safe to print on one line and to paste on a PR: the
    ledger is unsigned, so a newline or control character could forge a second
    line or a failure id, and the merge-evidence phrase could forge evidence."""
    text = _CTRL.sub(" ", str(value if value is not None else ""))
    return _EVIDENCE.sub("[evidence-phrase removed]", text)[:limit].strip()


def _num(value) -> float:
    """A ledger number, 0 when missing or malformed (one bad record never sinks
    a lookup)."""
    try:
        return float(value or 0)
    except (TypeError, ValueError):
        return 0.0


def parse(text: str) -> list[dict]:
    """JSONL -> records; a broken line is skipped, never fatal."""
    out = []
    for line in (text or "").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if isinstance(rec, dict):
            out.append(rec)
    return out


def read_ledger(repo_dir: str = ".", remote: str = "origin",
                branch: str = DEFAULT_RELAY, fetch: bool = True) -> str:
    """The ledger text at the relay tip. Raises RuntimeError with git's words."""
    if fetch:
        got = subprocess.run(["git", "-C", repo_dir, "fetch", "-q", remote, branch],
                             capture_output=True, text=True, encoding="utf-8",
                             errors="replace", check=False, creationflags=_NO_WINDOW)
        if got.returncode != 0:
            print(f"WARN could not fetch {remote} {branch}: reading the local copy",
                  file=sys.stderr)
    proc = subprocess.run(["git", "-C", repo_dir, "show",
                           f"{remote}/{branch}:{REQUESTS_PATH}"],
                          capture_output=True, text=True, encoding="utf-8",
                          errors="replace", check=False, creationflags=_NO_WINDOW)
    if proc.returncode != 0:
        raise RuntimeError((proc.stderr or proc.stdout).strip()
                           or f"cannot read {REQUESTS_PATH} on {remote}/{branch}")
    return proc.stdout


def _sha_of(rec: dict) -> str:
    return str(rec.get("requested_sha") or rec.get("sha") or "")


def _tier(rec: dict) -> str:
    return str(rec.get("effective_tier") or rec.get("tier") or "full")


def _rank(rec: dict) -> int:
    return TIER_RANK.get(_tier(rec), 0)


def _count(rec: dict | None, key: str) -> int:
    c = (rec or {}).get("counts")
    return int(_num(c.get(key))) if isinstance(c, dict) else 0


def ran_tests(rec: dict) -> bool:
    """False for a pass that executed no tests: a lint-only or skip recipe records
    outcome safe with zero passed, failed and errors, and must not read as GREEN."""
    if rec.get("outcome") != "safe":
        return True
    return any(_count(rec, k) for k in ("passed", "failed", "error"))


def results_for(records, repo: str, sha: str, *, suites_only: bool = True) -> list[dict]:
    """Result records for `repo` (case-insensitive) whose commit starts with `sha`
    (>= 7 chars) and whose outcome means something ran; with `suites_only`, only
    tiers that run tests. Oldest first."""
    sha = (sha or "").strip().lower()
    if len(sha) < 7:
        raise ValueError("give at least 7 characters of the sha")
    if not re.fullmatch(r"[0-9a-f]{7,64}", sha):
        raise ValueError("the sha must be hex digits only")
    repo_l = (repo or "").strip().lower()
    hits = []
    for rec in records:
        if rec.get("type") != "result" or rec.get("outcome") not in RAN:
            continue
        if str(rec.get("repo", "")).lower() != repo_l:
            continue
        if suites_only and (_rank(rec) < MIN_SUITE_RANK or not ran_tests(rec)):
            continue
        for cand in (_sha_of(rec), str(rec.get("sha") or "")):
            cand = cand.strip().lower()
            if not re.fullmatch(r"[0-9a-f]{7,64}", cand):
                continue
            if cand.startswith(sha) or sha.startswith(cand):
                hits.append(rec)
                break
    hits.sort(key=lambda r: str(r.get("at", "")))
    return hits


def best(hits: list[dict]) -> dict | None:
    """The result that answers the question: the newest decided run (green or
    red) of the highest tier, else the newest inconclusive one. A red at any
    suite tier newer than that green answers instead, so a later failure is
    never hidden behind an older green."""
    if not hits:
        return None
    top = max(_rank(r) for r in hits)
    level = [r for r in hits if _rank(r) == top]
    decided = [r for r in level if r.get("outcome") in ("safe", "not_safe")]
    pick = (decided or level)[-1]
    if pick.get("outcome") == "safe":
        # a red at any suite tier that is newer than the green is the newer evidence
        newer = [r for r in hits if r.get("outcome") == "not_safe"
                 and str(r.get("at", "")) > str(pick.get("at", ""))]
        if newer:
            return newer[-1]
    return pick


def _counts(rec: dict) -> str:
    return (f"{_count(rec, 'passed')}p/{_count(rec, 'failed')}f/"
            f"{_count(rec, 'error')}e/{_count(rec, 'skipped')}s")


def _failed_n(rec: dict | None) -> int:
    return _count(rec, "failed") + _count(rec, "error")


def ids_complete(rec: dict | None) -> bool:
    """True when the record lists an id for every failure and error it counted."""
    return len(failure_ids(rec)) >= _failed_n(rec)


def failure_ids(rec: dict | None) -> list[str]:
    """The failing test ids a result recorded (strings only, order kept)."""
    if not rec:
        return []
    out = []
    for item in rec.get("failures") or []:
        if isinstance(item, dict):
            item = item.get("nodeid") or item.get("test") or item.get("name")
        if isinstance(item, str) and _clean(item, 500):
            out.append(_clean(item, 500))
    return out


def line_for(repo: str, sha: str, rec: dict | None, runs: int,
             level_reds: int = 0, nosuite: int = 0) -> str:
    """The one line an agent reads."""
    if rec is None:
        tail = f" ({nosuite} skip/docs check(s) ran no tests)" if nosuite else ""
        return f"MISS {repo}@{sha[:12]} no test suite has run on this commit{tail}"
    tag = {"safe": "GREEN", "not_safe": "RED"}.get(rec.get("outcome"), "INCONCLUSIVE")
    mins = round(_num(rec.get("duration_s")) / 60)
    parts = [f"{tag} {_clean(rec.get('repo', repo), 60)}@{_clean(_sha_of(rec), 12)}",
             f"tier={_clean(_tier(rec), 20)}", _counts(rec), f"{mins}m",
             f"tree={_clean(rec.get('merged_tree') or '?', 12)}",
             f"by={_clean(rec.get('install', '?'), 40)}",
             f"at={_clean(rec.get('at', ''), 16)}",
             f"ref={_clean(rec.get('id', '?'), 60)}"]
    if runs > 1:
        parts.append(f"runs={runs}")
    if tag == "GREEN" and level_reds:
        parts.append(f"red_runs={level_reds}")      # same-tier runs that were not green
    if tag != "GREEN":
        new = rec.get("new_failures")
        if not isinstance(new, list) or not ids_complete(rec):
            parts.append("new=?")                   # the lane derives it from capped ids
        elif len(new) >= LANE_ID_CAP:
            parts.append(f"new>={LANE_ID_CAP}")
        else:
            parts.append(f"new={len(new)}")
        reasons = rec.get("reasons")
        if isinstance(reasons, list) and reasons:
            parts.append("why=" + _clean(reasons[0], 120))
    return " ".join(parts)


def lookup(records, repo: str, sha: str, base_sha: str | None = None) -> dict:
    hits = results_for(records, repo, sha)
    rec = best(hits)
    reds = 0
    if rec is not None and rec.get("outcome") == "safe":
        reds = sum(1 for r in hits
                   if _rank(r) == _rank(rec) and r.get("outcome") != "safe")
    nosuite = 0 if hits else len(results_for(records, repo, sha, suites_only=False))
    out = {"repo": repo, "sha": sha, "result": rec, "runs": len(hits),
           "red_runs": reds,
           "line": line_for(repo, sha, rec, len(hits), reds, nosuite),
           "failures": failure_ids(rec)}
    if base_sha:
        base = best(results_for(records, repo, base_sha))
        out["base"] = base
        out["base_failures"] = failure_ids(base)
        if base is None:
            out["base_line"] = f"BASE MISS {_clean(repo, 60)}@{_clean(base_sha, 12)}"
        else:
            known = set(out["base_failures"])
            new = [f for f in out["failures"] if f not in known]
            out["new_vs_base"] = new
            exact = rec is not None and ids_complete(rec) and ids_complete(base)
            count = str(len(new)) if exact else "?"
            out["base_line"] = (f"BASE {line_for(repo, base_sha, base, 1)} "
                                f"known_red={len(known)} new_vs_base={count}"
                                + ("" if exact else " (ledger ids partial; read the logs)"))
    return out


def exit_code(res: dict) -> int:
    rec = res.get("result")
    if rec is None:
        return EXIT_MISS
    return EXIT_GREEN if rec.get("outcome") == "safe" else EXIT_RED


def add_arguments(p: argparse.ArgumentParser) -> None:
    p.add_argument("repo", help="repo name as the ledger records it (case-insensitive)")
    p.add_argument("sha", help="the PR head commit (results are for that head merged onto its base), >= 7 chars")
    p.add_argument("--base-sha", default=None,
                   help="also read the base commit's result and split failures "
                        "into known-red-on-base vs new, instead of re-running base "
                        "(prints new_vs_base=? when the ledger's id lists are partial)")
    p.add_argument("--failures", action="store_true",
                   help=f"print up to {MAX_IDS} failing test ids under the line")
    p.add_argument("--write-failures", default=None, metavar="FILE",
                   help="write the base's (else this commit's) failing ids to FILE, "
                        "one per line - feed it to `agentflow quiet --known FILE`")
    p.add_argument("--relay-repo", default=".", help="checkout to fetch the relay "
                                                     "from (default: here)")
    p.add_argument("--remote", default="origin")
    p.add_argument("--relay-branch", default=DEFAULT_RELAY)
    p.add_argument("--no-fetch", action="store_true")
    p.add_argument("--json", action="store_true")


def run(args, *, text: str | None = None) -> int:
    try:
        if text is None:
            text = read_ledger(args.relay_repo, args.remote, args.relay_branch,
                               fetch=not args.no_fetch)
        res = lookup(parse(text), args.repo, args.sha, args.base_sha)
    except (RuntimeError, ValueError) as exc:
        print(f"ERROR verify lookup: {exc}")
        return 1
    if args.write_failures:
        ids = res.get("base_failures") if args.base_sha else res["failures"]
        Path(args.write_failures).parent.mkdir(parents=True, exist_ok=True)
        with open(args.write_failures, "w", encoding="utf-8") as fh:
            fh.write("".join(f"{i}\n" for i in ids or []))
    if args.json:
        print(json.dumps({k: v for k, v in res.items()
                          if k not in ("result", "base")} |
                         {"outcome": (res["result"] or {}).get("outcome")},
                         sort_keys=True))
        return exit_code(res)
    print(res["line"])
    if args.base_sha:
        print(res["base_line"])
    if args.failures:
        ids = res.get("new_vs_base") if args.base_sha and "new_vs_base" in res \
            else res["failures"]
        for fid in (ids or [])[:MAX_IDS]:
            print(f"- {fid}")
        if len(ids or []) > MAX_IDS:
            print(f"- (+{len(ids) - MAX_IDS} more)")
    return exit_code(res)


def main(argv=None) -> int:
    p = argparse.ArgumentParser(prog="verify_lookup", description=__doc__.splitlines()[0])
    add_arguments(p)
    return run(p.parse_args(argv))


if __name__ == "__main__":
    sys.exit(main())
