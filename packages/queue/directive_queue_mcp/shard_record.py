"""`shard_record`: the one shard-result record and the merge that makes N of them
ONE verdict - docs/standards/test-sharding.md is the contract.

Stdlib only, so the pytest plugin (testing_shard), the verify CLI
(`agentflow verify merge-shards`) and the language-neutral runner
(tools/shard/shard.py, which carries a small copy of the writer) all speak the
same JSON. A record is written by whichever machine ran the shard; the merge
needs nothing but the files, so shards may run on a laptop, the Tower A and
a GCP VM and be combined anywhere.

Shard record (schema `agentflow-shard/1`):
  repo, commit, tree          what was tested (tree = git tree oid of the checkout)
  shard {index, count}        0-based; every index 0..count-1 exactly once
  splitter                    "hash" | "duration" | "files" | ...
  durations_sha               sha256 of the durations file the split used ("" = none)
  total                       tests collected BEFORE the split (every shard agrees)
  test_ids_count              tests this shard selected
  counts {passed, failed, skipped, errors, xfailed, xpassed}
  failures [{id, text}]       failing node ids WITH their short failure text
  skipped_ids [id]            skipped tests (for the "no new skips" rule)
  durations {id: seconds}     per test, feeds the next duration split
  host, started, ended, exit, runner
"""

from __future__ import annotations

import hashlib
import json
import os
import socket
import subprocess
from datetime import datetime, timezone
from pathlib import Path

SCHEMA = "agentflow-shard/1"
MERGED_SCHEMA = "agentflow-shard-merged/1"
COUNT_KEYS = ("passed", "failed", "skipped", "errors", "xfailed", "xpassed")
FAIL_TEXT_MAX = 600


_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def host() -> str:
    return socket.gethostname()


def short_text(text, limit: int = FAIL_TEXT_MAX) -> str:
    """A failure's short text: trimmed, one blob, bounded."""
    s = " ".join(str(text or "").split())
    return s if len(s) <= limit else s[: limit - 3] + "..."


def file_sha(path) -> str:
    try:
        return hashlib.sha256(Path(path).read_bytes()).hexdigest()
    except OSError:
        return ""


def git_ids(cwd) -> tuple[str, str]:
    """(commit, tree) of the checkout's HEAD; ("", "") outside git. The tree
    comes from `rev-parse HEAD^{tree}` unless TEST_SHARD_TREE overrides it."""
    def one(*a):
        try:
            p = subprocess.run(["git", *a], cwd=str(cwd), capture_output=True,
                               text=True, timeout=60,
                               creationflags=_NO_WINDOW)
            return p.stdout.strip() if p.returncode == 0 else ""
        except (OSError, subprocess.SubprocessError):
            return ""
    return one("rev-parse", "HEAD"), os.environ.get("TEST_SHARD_TREE") or one(
        "rev-parse", "HEAD^{tree}")


def build_record(*, repo, commit, tree, index, count, splitter, total, ids_count,
                 counts, failures=(), skipped_ids=(), durations=None,
                 durations_sha="", exit_code=0, started="", ended="",
                 runner="pytest", host_name="") -> dict:
    c = {k: int(counts.get(k, 0) or 0) for k in COUNT_KEYS}
    return {
        "schema": SCHEMA, "repo": repo, "commit": commit, "tree": tree,
        "shard": {"index": int(index), "count": int(count)},
        "splitter": splitter, "durations_sha": durations_sha,
        "total": int(total), "test_ids_count": int(ids_count), "counts": c,
        "failures": [{"id": str(f["id"]), "text": short_text(f.get("text", ""))}
                     for f in failures],
        "skipped_ids": sorted(set(skipped_ids)),
        "durations": {k: round(float(v), 4) for k, v in (durations or {}).items()},
        "host": host_name or host(), "started": started, "ended": ended or now(),
        "exit": int(exit_code), "runner": runner,
    }


def write_json(path, data) -> None:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(p.name + ".tmp")
    tmp.write_text(json.dumps(data, indent=1), encoding="utf-8")
    os.replace(tmp, p)


def load_records(paths) -> tuple[list[dict], list[str]]:
    """(records, problems): unreadable / wrong-schema files are problems, so a
    bad file makes the merge RED instead of silently shrinking the set."""
    out, bad = [], []
    for p in paths:
        try:
            r = json.loads(Path(p).read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            bad.append(f"{p}: unreadable ({exc.__class__.__name__})")
            continue
        if not isinstance(r, dict) or r.get("schema") != SCHEMA:
            bad.append(f"{p}: not an {SCHEMA} record")
            continue
        r["_path"] = str(p)
        out.append(r)
    return out, bad


def _sum(records, key) -> int:
    return sum(int(r.get("counts", {}).get(key, 0) or 0) for r in records)


def _idx(r) -> int:
    """A record's shard index; -1 when the `shard` field is malformed."""
    try:
        return int(r["shard"]["index"])
    except (KeyError, TypeError, ValueError):
        return -1


def _int(v, default=0) -> int:
    try:
        return int(v or 0)
    except (TypeError, ValueError):
        return default


def merge(records, *, expect_tree="", expect_count=None, base=None,
          problems=(), require_tree=True, expect_shards=None) -> dict:
    """ONE merged record; `verdict` is GREEN only when every rule holds:
    all N shards present exactly once (N == expect_shards when given), one tree
    (== expect_tree), same splitter and durations file, an expected count that
    is known and > 0, collected total == that count, every shard's outcome
    counts adding up to the tests it selected, no failed or errored tests, and
    no skip the base record does not already have. Shards agreeing with each
    other is never proof of the expected count."""
    reasons: list[str] = list(problems)
    recs = [r for r in records if isinstance(r, dict)]
    for r in recs:
        if not isinstance(r.get("shard"), dict):
            reasons.append(f"{r.get('_path', 'a record')}: malformed shard field")
            r["shard"] = {}
        if not isinstance(r.get("counts"), dict):
            r["counts"] = {}
    counts_n = {_int(r["shard"].get("count")) for r in recs}
    n = max(counts_n) if counts_n else 0
    if expect_shards is not None and counts_n and counts_n != {int(expect_shards)}:
        reasons.append(f"shard count {sorted(counts_n)} is not the planned "
                       f"{int(expect_shards)}")
    if expect_shards is not None:
        n = int(expect_shards)
    if len(counts_n) > 1:
        reasons.append(f"shards disagree on the shard count: {sorted(counts_n)}")
    if not recs:
        reasons.append("no shard records")
    seen: dict[int, list[dict]] = {}
    for r in recs:
        seen.setdefault(_idx(r), []).append(r)
    for i in range(n):
        got = seen.get(i, [])
        if not got:
            reasons.append(f"shard {i}/{n} missing")
        elif len(got) > 1:
            reasons.append(f"shard {i}/{n} present {len(got)} times")
    for i in sorted(k for k in seen if not 0 <= k < n):
        reasons.append(f"shard index {i} outside 0..{n - 1}")
    trees = {r.get("tree", "") for r in recs}
    if len(trees) > 1:
        reasons.append("shards ran different trees: "
                       + ", ".join(sorted(t[:12] or "?" for t in trees)))
    tree = next(iter(trees)) if len(trees) == 1 else ""
    if expect_tree and trees and trees != {expect_tree}:
        reasons.append(f"tree {', '.join(sorted(t[:12] or '?' for t in trees))} "
                       f"is not the expected {expect_tree[:12]}")
    if require_tree and not tree and not expect_tree:
        reasons.append("no tree sha on the records and no --expect-tree")
    if len({r.get("splitter") for r in recs}) > 1 or \
            len({r.get("durations_sha", "") for r in recs}) > 1:
        reasons.append("shards used different splitters or durations files "
                       "(the partition is not exact)")
    totals = {_int(r.get("total"), -1) for r in recs}
    if expect_count is None:
        expected, source = None, "none"
        reasons.append("no expected test count (--expect-count or --plan): "
                       "shards agreeing with each other is not proof")
    else:
        expected, source = int(expect_count), "expected"
        if expected <= 0:
            reasons.append(f"expected count is {expected}: a run of 0 tests is not green")
    collected = sum(_int(r.get("test_ids_count")) for r in recs)
    if expected is not None and collected != expected:
        reasons.append(f"collected {collected} tests, expected {expected}")
    if collected == 0 and not any("0 tests" in x for x in reasons):
        reasons.append("0 tests collected: a run of 0 tests is not green")
    if expected is not None and totals - {expected}:
        reasons.append(f"a shard saw a pre-split total other than {expected}: "
                       f"{sorted(totals)}")
    for r in recs:
        for k in COUNT_KEYS:
            v = (r.get("counts") or {}).get(k, 0)
            if isinstance(v, bool) or not isinstance(v, int) or v < 0:
                reasons.append(f"shard {_idx(r)}: outcome count {k}={v!r} is "
                               f"not a non-negative integer")
    for r in recs:
        ids = _int(r.get("test_ids_count"))
        got = sum(_int(r["counts"].get(k)) for k in COUNT_KEYS)
        if got != ids:
            reasons.append(f"shard {_idx(r)}: outcomes add up to {got} but it "
                           f"selected {ids} tests (some tests never reported)")
        if _int(r.get("exit")) == 5 and ids != 0:
            reasons.append(f"shard {_idx(r)}: pytest exit 5 (no tests collected) "
                           f"but it selected {ids}")
    seen_ids: dict[str, int] = {}
    dupes = []
    for r in recs:
        for tid in r.get("durations", {}):
            if tid in seen_ids and seen_ids[tid] != _idx(r):
                dupes.append(tid)
            seen_ids[tid] = _idx(r)
    if dupes:
        reasons.append(f"{len(dupes)} test(s) ran on more than one shard, "
                       f"e.g. {dupes[0]}")
    failures = [{**f, "shard": _idx(r)} for r in recs
                for f in r.get("failures", [])]
    counts = {k: _sum(recs, k) for k in COUNT_KEYS}
    bad_exit = [_idx(r) for r in recs if _int(r.get("exit")) not in (0, 5)]
    if counts["failed"] or counts["errors"] or failures:
        reasons.append(f"{counts['failed']} failed, {counts['errors']} errors")
    if bad_exit and not failures:
        reasons.append(f"shard(s) {bad_exit} exited non-zero with no failing test "
                       f"recorded (crash or collection error)")
    skipped_ids = sorted({s for r in recs for s in r.get("skipped_ids", [])})
    skips = "unchecked (no base record)"
    if base is not None:
        base_ids = set(base.get("skipped_ids", []))
        base_n = int(base.get("counts", {}).get("skipped", 0) or 0)
        new = [s for s in skipped_ids if s not in base_ids]
        if base_ids or not base_n:
            over = new
        else:                                   # a base with a count but no ids
            over = new[: max(0, counts["skipped"] - base_n)]
        skips = f"{len(over)} new"
        if over or (not skipped_ids and counts["skipped"] > base_n):
            reasons.append(f"new skips vs the base record: "
                           f"{(over or ['(count rose)'])[0]}"
                           f"{' ...' if len(over) > 1 else ''} "
                           f"({counts['skipped']} skipped, base {base_n})")
    verdict = "GREEN" if not reasons else "RED"
    starts = sorted(r.get("started", "") for r in recs if r.get("started"))
    ends = sorted(r.get("ended", "") for r in recs if r.get("ended"))
    commits = sorted({r.get("commit", "") for r in recs if r.get("commit")})
    return {
        "schema": MERGED_SCHEMA, "verdict": verdict, "reasons": reasons,
        "repo": next((r.get("repo") for r in recs if r.get("repo")), ""),
        "commit": commits[0] if len(commits) == 1 else "", "commits": commits,
        "tree": tree, "expect_tree": expect_tree,
        "shards": n, "shards_present": sorted(seen), "shards_complete": verdict == "GREEN",
        "splitter": next((r.get("splitter") for r in recs), ""),
        "expected_count": expected, "expected_source": source, "collected": collected,
        "counts": counts, "skips": skips, "failures": failures,
        "skipped_ids": skipped_ids,
        "durations": {k: v for r in recs for k, v in r.get("durations", {}).items()},
        "hosts": sorted({r.get("host", "") for r in recs}),
        "started": starts[0] if starts else "", "ended": ends[-1] if ends else "",
        # the verify payload names, so record consumers read it unchanged:
        # sha/safe/outcome/counts(`error` spelled like pytest's summary)/tier.
        "sha": commits[0] if len(commits) == 1 else "",
        "safe": verdict == "GREEN", "outcome": "safe" if verdict == "GREEN" else "not_safe",
        "new_failures": [f["id"] for f in failures], "tier": "full",
        "suite_cmd": f"sharded:{n}",
        "verify_counts": {"passed": counts["passed"], "failed": counts["failed"],
                          "skipped": counts["skipped"], "error": counts["errors"]},
    }


def render(m: dict) -> str:
    """The human lines `merge-shards` prints."""
    c = m["counts"]
    lines = [f"{m['verdict']}: {m['shards']} shards on tree {m['tree'][:12] or '?'} "
             f"({m['splitter'] or '?'} split, {', '.join(m['hosts']) or '?'}): "
             f"{c['passed']} passed, {c['failed']} failed, {c['errors']} errors, "
             f"{c['skipped']} skipped; collected {m['collected']} / "
             f"expected {m['expected_count']} ({m['expected_source']}); skips {m['skips']}"]
    lines += [f"  reason: {r}" for r in m["reasons"]]
    lines += [f"  FAILED {f['id']}" + (f" - {f['text']}" if f.get("text") else "")
              for f in m["failures"]]
    return "\n".join(lines)
