#!/usr/bin/env python3
"""tools/shard/shard.py - the language-neutral shard runner (stdlib only, one file).

Any repo (bash gate, node tests, anything with one command per test file) can
copy or call this file. It splits a list of test FILES into N shards - by
recorded durations when a durations file covers them, else by hash - runs its
shard's files with a command per file, and writes the same shard result record
the pytest plugin writes (docs/standards/test-sharding.md, schema
agentflow-shard/1), so `uv run agentflow verify merge-shards` merges shards
from any runner and any machine into one verdict.

  python tools/shard/shard.py run --index 0 --count 3 --repo ElderIchor \\
      --files-from tests.txt --cmd "node --test {file}" --record out/shard-0.json
  python tools/shard/shard.py plan --count 3 --files-from tests.txt \\
      --durations .test_durations > plan.json

Output parsing: TAP (`ok` / `not ok`, `# SKIP`, the YAML `message:` block) and
node --test's spec reporter (`✔` / `✖` lines). A file whose output parses to no
test is one test named after the file: exit 0 passes, anything else fails with
the output tail as its text.

Accounting unit = one test FILE (the unit the split, `total` and `test_ids_count`
count): a file is `passed` when every test in it passed, `skipped` when every test
was skipped, else `failed`, so `counts` always sum to `test_ids_count`. The failing
and skipped test ids stay per test. Exit codes (shard.py's own, NOT a passthrough of
the child commands' codes - a child's nonzero exit is recorded as a failed test):
0 = every file in this shard passed or was skipped; 1 = at least one failed;
2 = usage error (no files, bad arguments).
"""

from __future__ import annotations

import argparse
import hashlib
import heapq
import json
import os
import re
import shlex
import socket
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

SCHEMA = "agentflow-shard/1"
TEXT_MAX = 600
_TAP_RE = re.compile(r"^(?P<ind>\s*)(?P<not>not )?ok\s+\d+\s*(?:-\s*)?(?P<rest>.*)$")
_SKIP_RE = re.compile(r"#\s*(?:skip|todo)\b", re.IGNORECASE)
_SPEC_RE = re.compile(r"^(?P<ind>\s*)(?P<sym>[✔✖﹣✓✗])\s+(?P<name>.+?)(?:\s+\([\d.]+m?s\))?\s*$")
_MSG_RE = re.compile(r"^\s*(?:message|error|failureType):\s*(?P<v>.*)$")


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def short(text, limit: int = TEXT_MAX) -> str:
    s = " ".join(str(text or "").split())
    return s if len(s) <= limit else s[: limit - 3] + "..."


# ---- splitting -------------------------------------------------------------

def hash_shard(unit: str, n: int) -> int:
    """sha256(unit) mod n - the same function as the pytest plugin's hash split."""
    return int.from_bytes(hashlib.sha256(unit.encode("utf-8")).digest()[:8], "big") % max(1, n)


def duration_assign(units, n: int, durations: dict) -> dict[str, int]:
    """pytest-split's least_duration: longest first to the lightest shard,
    ties by name; an unknown unit costs the mean of the known ones."""
    known = [durations[u] for u in units if u in durations]
    mean = sum(known) / len(known) if known else 0.0
    ordered = sorted(((u, float(durations.get(u, mean))) for u in sorted(set(units))),
                     key=lambda t: t[1], reverse=True)
    heap = [(0.0, k) for k in range(max(1, n))]
    heapq.heapify(heap)
    out: dict[str, int] = {}
    for u, d in ordered:
        load, k = heapq.heappop(heap)
        out[u] = k
        heapq.heappush(heap, (load + d, k))
    return out


def load_durations(path) -> dict:
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    out = {}
    for k, v in (data.items() if isinstance(data, dict) else ()):
        try:
            out[str(k)] = float(v)
        except (TypeError, ValueError):
            pass
    return out


def split(units, n: int, durations: dict) -> tuple[str, dict[str, int]]:
    """("duration" | "hash", unit -> shard). Durations win when they cover at
    least half the units; every shard computes the same from the same inputs."""
    units = list(units)
    if durations and units and sum(1 for u in units if u in durations) * 2 >= len(units):
        return "duration", duration_assign(units, n, durations)
    return "hash", {u: hash_shard(u, n) for u in units}


# ---- parsing ---------------------------------------------------------------

def parse_output(text: str) -> list[dict]:
    """[{name, status: pass|fail|skip, text}] from TAP or node's spec output.
    Only top-level (shallowest) test points count: a suite's own `ok` line
    would double-count its subtests."""
    lines = (text or "").splitlines()
    tests: list[dict] = []
    tap = [(i, m) for i, ln in enumerate(lines) if (m := _TAP_RE.match(ln))]
    if tap:
        depth = min(len(m.group("ind")) for _, m in tap)
        for i, m in tap:
            if len(m.group("ind")) != depth:
                continue
            rest = m.group("rest")
            name = _SKIP_RE.split(rest)[0].strip() or rest.strip() or "(unnamed)"
            if _SKIP_RE.search(rest):
                tests.append({"name": name, "status": "skip", "text": ""})
            elif m.group("not"):
                tests.append({"name": name, "status": "fail",
                              "text": _tap_failure(lines, i, depth)})
            else:
                tests.append({"name": name, "status": "pass", "text": ""})
        return tests
    cut = next((i for i, ln in enumerate(lines)
                if re.match(r"^\s*✖\s+failing tests:", ln)), len(lines))
    spec = [(i, m) for i, ln in enumerate(lines[:cut]) if (m := _SPEC_RE.match(ln))]
    if spec:
        depth = min(len(m.group("ind")) for _, m in spec)
        for i, m in spec:
            if len(m.group("ind")) != depth:
                continue
            sym = m.group("sym")
            status = "fail" if sym in "✖✗" else "skip" if sym == "﹣" else "pass"
            text = ""
            if status == "fail":
                text = _spec_failure(lines, cut, m.group("name"))
            tests.append({"name": m.group("name"), "status": status, "text": text})
    return tests


def _tap_failure(lines, i: int, depth: int) -> str:
    """The failure's short text from the YAML block under a `not ok` line:
    `error:` / `message:` (a `|-` block scalar reads its indented lines), then
    `failureType:`, else the first plain lines below the point."""
    block = []
    for ln in lines[i + 1: i + 60]:
        m = _TAP_RE.match(ln)
        if m and len(m.group("ind")) <= depth:
            break
        block.append(ln)
    for key in ("error", "message", "failureType"):
        for k, ln in enumerate(block):
            m = re.match(rf"^(\s*){key}:\s*(.*)$", ln)
            if not m:
                continue
            v = m.group(2).strip()
            if v in ("|", "|-", ">", ">-", "|+", ">+", ""):
                ind = len(m.group(1))
                got = []
                for nxt in block[k + 1:]:
                    if nxt.strip() and len(nxt) - len(nxt.lstrip()) <= ind:
                        break
                    if nxt.strip():
                        got.append(nxt.strip())
                v = " ".join(got[:4])
            if v:
                return short(v.strip("'\" "))
    plain = [ln.strip().lstrip("# ") for ln in block
             if ln.strip() and not ln.strip().startswith(("---", "..."))]
    return short(" ".join(plain[:3]))


def _spec_failure(lines, cut: int, name: str) -> str:
    """node's spec reporter repeats each failure under `✖ failing tests:`;
    take the first error line under the test's own name there."""
    for j in range(cut, len(lines)):
        if name in lines[j]:
            for ln in lines[j + 1: j + 8]:
                if ln.strip() and not ln.strip().startswith(("at ", "test at", "✖")):
                    return short(ln)
    return ""


# ---- running ---------------------------------------------------------------

def split_cmd(cmd: str, windows: bool = os.name == "nt") -> list[str]:
    """`cmd` as argv. On Windows a backslash is a path separator, not an escape,
    so C:\\x\\python.exe survives; quotes group a path with spaces on both."""
    lex = shlex.shlex(cmd, posix=True, punctuation_chars=False)
    lex.whitespace_split, lex.commenters = True, ""
    if windows:
        lex.escape = ""
    return list(lex)


def run_file(cmd_template: str, unit: str, cwd: str, timeout: float):
    words = split_cmd(cmd_template)
    argv = [a.replace("{file}", unit) for a in words]
    if not any("{file}" in a for a in words):
        argv.append(unit)
    t0 = time.monotonic()
    try:
        p = subprocess.run(argv, cwd=cwd, capture_output=True, text=True,
                           timeout=timeout, errors="replace")
        code, out = p.returncode, (p.stdout or "") + ("\n" + p.stderr if p.stderr else "")
    except subprocess.TimeoutExpired as exc:
        code, out = 124, f"timed out after {timeout:.0f}s\n{exc.stdout or ''}"
    except OSError as exc:
        code, out = 127, f"could not run {argv[0]}: {exc}"
    return code, out, time.monotonic() - t0


def git_id(cwd, *args) -> str:
    try:
        p = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True,
                           timeout=60)
        return p.stdout.strip() if p.returncode == 0 else ""
    except (OSError, subprocess.SubprocessError):
        return ""


def read_files(args) -> list[str]:
    files = list(args.files or [])
    if args.files_from:
        files += [ln.strip() for ln in Path(args.files_from).read_text(
            encoding="utf-8").splitlines() if ln.strip() and not ln.startswith("#")]
    seen, out = set(), []
    for f in files:
        f = f.replace("\\", "/")
        if f not in seen:
            seen.add(f)
            out.append(f)
    return sorted(out)


def cmd_run(args) -> int:
    files = read_files(args)
    if not files:
        print("shard: no test files given")
        return 2
    durations = load_durations(args.durations) if args.durations else {}
    splitter, assign = split(files, args.count, durations)
    mine = [f for f in files if assign[f] == args.index]
    cwd = args.cwd
    started = now()
    counts = {"passed": 0, "failed": 0, "skipped": 0, "errors": 0,
              "xfailed": 0, "xpassed": 0}
    failures, skipped, spent = [], [], {}
    for f in mine:
        code, out, secs = run_file(args.cmd, f, cwd, args.timeout)
        spent[f] = secs
        tests = parse_output(out)
        if not tests:
            tests = [{"name": f, "status": "pass" if code == 0 else "fail",
                      "text": "" if code == 0 else short(
                          " ".join(out.strip().splitlines()[-3:]) or f"exit {code}")}]
        elif code != 0 and not any(t["status"] == "fail" for t in tests):
            tests.append({"name": f"{f} (exit {code})", "status": "fail",
                          "text": short(" ".join(out.strip().splitlines()[-3:]))})
        states = {t["status"] for t in tests}
        if states - {"pass", "skip"}:
            counts["failed"] += 1
        elif "pass" in states:
            counts["passed"] += 1
        else:
            counts["skipped"] += 1
        for t in tests:
            tid = f"{f}::{t['name']}"
            if t["status"] == "skip":
                skipped.append(tid)
            elif t["status"] != "pass":
                failures.append({"id": tid, "text": t["text"]})
        if args.verbose:
            print(f"shard {args.index}/{args.count}: {f} exit {code} "
                  f"{sum(1 for t in tests if t['status'] == 'fail')} failed", flush=True)
    sha = ""
    if args.durations_sha is not None:
        sha = args.durations_sha
    elif durations and splitter == "duration":
        sha = hashlib.sha256(Path(args.durations).read_bytes()).hexdigest()
    rec = {
        "schema": SCHEMA, "repo": args.repo or Path(cwd).resolve().name,
        "commit": args.commit or git_id(cwd, "rev-parse", "HEAD"),
        "tree": args.tree or os.environ.get("TEST_SHARD_TREE")
        or git_id(cwd, "rev-parse", "HEAD^{tree}"),
        "shard": {"index": args.index, "count": args.count}, "splitter": splitter,
        "durations_sha": sha, "total": len(files), "test_ids_count": len(mine),
        "counts": counts,
        "failures": [{"id": f["id"], "text": short(f["text"])} for f in failures],
        "skipped_ids": sorted(set(skipped)),
        "durations": {k: round(v, 4) for k, v in spent.items()},
        "host": socket.gethostname(), "started": started, "ended": now(),
        "exit": 1 if counts["failed"] or counts["errors"] else 0, "runner": "tools/shard",
    }
    out = Path(args.record)
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.with_name(out.name + ".tmp")
    tmp.write_text(json.dumps(rec, indent=1), encoding="utf-8")
    os.replace(tmp, out)
    print(f"shard {args.index}/{args.count} ({splitter}, {len(mine)}/{len(files)} files): "
          f"{counts['passed']} passed, {counts['failed']} failed, "
          f"{counts['skipped']} skipped -> {out}")
    for f in failures:
        print(f"  FAILED {f['id']} - {f['text']}")
    return rec["exit"]


def cmd_plan(args) -> int:
    files = read_files(args)
    durations = load_durations(args.durations) if args.durations else {}
    splitter, assign = split(files, args.count, durations)
    plan = {"shards": args.count, "splitter": splitter, "expected_count": len(files),
            "tree": args.tree or git_id(args.cwd, "rev-parse", "HEAD^{tree}"),
            "files": {str(i): [f for f in files if assign[f] == i]
                      for i in range(args.count)},
            "assign": json.loads(args.assign) if args.assign else {}}
    print(json.dumps(plan, indent=1))
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="verb", required=True)
    for name in ("run", "plan"):
        p = sub.add_parser(name)
        p.add_argument("files", nargs="*", help="test files (or use --files-from)")
        p.add_argument("--files-from", default="", help="a file listing one test file per line")
        p.add_argument("--count", type=int, required=True, help="N shards")
        p.add_argument("--durations", default="", help="durations JSON {file: seconds}")
        p.add_argument("--tree", default="", help="git tree oid (default: HEAD^{tree})")
        p.add_argument("--cwd", default=".")
    r = sub.choices["run"]
    r.add_argument("--index", type=int, required=True, help="this shard, 0-based")
    r.add_argument("--cmd", default="node --test --test-reporter=tap {file}",
                   help="command per file; {file} is replaced (appended if absent)")
    r.add_argument("--record", required=True, help="write the shard record here")
    r.add_argument("--repo", default="")
    r.add_argument("--commit", default="")
    r.add_argument("--durations-sha", default=None)
    r.add_argument("--timeout", type=float, default=900.0, help="seconds per file")
    r.add_argument("--verbose", action="store_true")
    sub.choices["plan"].add_argument("--assign", default="",
                                     help='JSON {"host": [shard,...]} to embed')
    args = ap.parse_args(argv)
    if args.verb == "run" and not 0 <= args.index < args.count:
        print("shard: --index must be in 0..count-1")
        return 2
    return cmd_run(args) if args.verb == "run" else cmd_plan(args)


if __name__ == "__main__":
    sys.exit(main())
