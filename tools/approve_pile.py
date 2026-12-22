#!/usr/bin/env python3
"""approve_pile.py - paced delegated-approval drain for Queued directive rows.

Scans <workspace>/*/docs/directives/**/*.md for queue blocks whose Status is
exactly `Queued`, skips protected repos, and runs
`uv run agentflow approve <repo> <docs/directives-rel-path>` one row at a time,
paced under the install's [delegate] approvals_per_hour envelope (default
~40/hr -> one attempt per --interval seconds, default 100).

Every attempt appends one JSONL record to
%LOCALAPPDATA%/AgentFlow/<install>/approve_pile.jsonl so the run is auditable
and resumable: rows that already left Queued are skipped on the next scan.

Usage:
  uv run python tools/approve_pile.py [--workspace C:/Github] [--dry-run]
      [--max N] [--repos A,B] [--interval S]

Stop conditions: --max reached, or --max-consecutive-errors consecutive
non-refusal errors (transport/CLI failures, not lint/dependency refusals).
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

AGENTFLOW = Path(r"C:/Github/AgentFlow")
CONFIG = AGENTFLOW / "agentflow.toml"


def _state_dir() -> Path:
    """state_dir from [install] in agentflow.toml, %VARS% expanded."""
    try:
        text = CONFIG.read_text(encoding="utf-8", errors="replace")
    except OSError:
        text = ""
    m = re.search(r'^state_dir\s*=\s*"([^"]+)"', text, re.M)
    raw = m.group(1) if m else r"%LOCALAPPDATA%/AgentFlow/personal-laptop"
    return Path(os.path.expandvars(raw))


STATE_DIR = _state_dir()
LEDGER = STATE_DIR / "approve_pile.jsonl"

PROTECTED = {"ProtectedApp", "ProtectedLists"}
# Ephemeral checkouts (verify/lint/precheck/review clones) are full repo copies
# whose docs/directives rows must never be approved from the clone's name.
SCRATCH_REPO_RE = re.compile(r"-(verify|lint|precheck|review|wt|tmp)-", re.I)
STATUS_RE = re.compile(r"\|\s*Status\s*\|\s*([^|]+?)\s*\|")
BLOCK_RE = re.compile(r"<!--\s*queue:start\s*-->(.*?)<!--\s*queue:end\s*-->", re.S)


def queued_rows(workspace: Path, repos: set[str] | None):
    """(repo, rel_path_from_repo_root, file) for every Queued row found."""
    for repo_dir in sorted(workspace.iterdir()):
        if not repo_dir.is_dir():
            continue
        repo = repo_dir.name
        if repo in PROTECTED or repo.startswith(("_", "agentflow-eval")):
            continue
        if SCRATCH_REPO_RE.search(repo):
            continue
        if repos and repo not in repos:
            continue
        directives = repo_dir / "docs" / "directives"
        if not directives.is_dir():
            continue
        for path in sorted(directives.rglob("*.md")):
            try:
                text = path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            m = BLOCK_RE.search(text)
            if not m:
                continue
            sm = STATUS_RE.search(m.group(1))
            if not sm or sm.group(1).strip() != "Queued":
                continue
            rel = path.relative_to(repo_dir).as_posix()
            yield repo, rel, path


def approve(repo: str, rel: str) -> dict:
    env = dict(os.environ)
    env.update({
        "AGENTFLOW_CONFIG": str(CONFIG),
        "AGENTFLOW_AGENT": "devin-laptop-overseer",
        "DQ_ACTOR": "devin-laptop-overseer",
    })
    cmd = ["uv", "run", "agentflow", "approve", repo, rel]
    try:
        proc = subprocess.run(
            cmd, cwd=str(AGENTFLOW), env=env, capture_output=True, text=True,
            timeout=300)
    except subprocess.TimeoutExpired:
        return {"ok": False, "kind": "error", "detail": "timeout 300s"}
    out = (proc.stdout or "") + (proc.stderr or "")
    tail = " | ".join(out.strip().splitlines()[-3:])[:400]
    low = out.lower()
    # `held:` / status:Approved means the approve landed but dispatch was
    # capacity-deferred - the CLI exits nonzero for it. Not an error.
    if proc.returncode == 0 \
            or re.search(r'"status"\s*:\s*"approved"', low) \
            or "held: no free slots" in low:
        kind = "approved" if proc.returncode == 0 else "approved-held"
        return {"ok": True, "kind": kind, "detail": tail}
    if "lint failed" in low or "depends" in low or "protected" in low \
            or "review" in low or "cap" in low:
        return {"ok": False, "kind": "refused", "detail": tail}
    if "no directive found" in low or "no repo" in low:
        return {"ok": True, "kind": "skip", "detail": tail}
    return {"ok": False, "kind": "error", "detail": tail}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--workspace", default=r"C:/Github")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--max", type=int, default=0, help="0 = no cap")
    ap.add_argument("--repos", default="")
    ap.add_argument("--interval", type=float, default=100.0)
    ap.add_argument("--max-consecutive-errors", type=int, default=8)
    args = ap.parse_args()

    repos = {r.strip() for r in args.repos.split(",") if r.strip()} or None
    rows = list(queued_rows(Path(args.workspace), repos))
    print(f"[approve_pile] {len(rows)} Queued rows found", flush=True)
    if args.dry_run:
        for repo, rel, _ in rows:
            print(f"  {repo}/{rel}", flush=True)
        return 0

    STATE_DIR.mkdir(parents=True, exist_ok=True)
    done = attempted = errors = consec_errors = 0
    for repo, rel, _ in rows:
        if args.max and attempted >= args.max:
            break
        rec = {"ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
               "repo": repo, "file": rel}
        if consec_errors >= args.max_consecutive_errors:
            rec.update(ok=False, kind="stopped",
                       detail="max consecutive errors reached")
            with LEDGER.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(rec) + "\n")
            print("[approve_pile] stopping: too many consecutive errors", flush=True)
            break
        res = approve(repo, rel)
        attempted += 1
        rec.update(res)
        if res["ok"]:
            if res["kind"] != "skip":
                done += 1
            consec_errors = 0
        elif res["kind"] == "error":
            errors += 1
            consec_errors += 1
        else:
            consec_errors = 0
        with LEDGER.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec) + "\n")
        print(f"[approve_pile] {repo}/{rel}: {res['kind']} "
              f"({res.get('detail', '')[:120]})", flush=True)
        time.sleep(args.interval)
    print(f"[approve_pile] done: {done} approved, {attempted} attempted, "
          f"{errors} errors", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
