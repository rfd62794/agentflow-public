"""The parent-process driver for the test shard plugin: spawns one pytest per
shard, waits, merges the records into one verdict. Split from testing_shard
(the plugin hooks and pure helpers) so neither file outgrows the size limit.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from directive_queue_mcp import shard_record
from directive_queue_mcp.testing_shard import (
    _BASETEMP_ADDOPT_RE,
    _CLAIM_STALE_AFTER_S,
    _n,
    child_argv,
    child_env,
    claim,
    counts_consistent,
    exit_code,
    host_shards,
    summary_line,
)


def _probe_env() -> dict:
    """The collect-only probe's environment: the shard-0 env minus any
    --basetemp in PYTEST_ADDOPTS. Left in, the probe would rm -rf shard 0's
    live basetemp while that shard is running; collection needs none."""
    env = child_env(os.environ, 0)
    env["PYTEST_ADDOPTS"] = _BASETEMP_ADDOPT_RE.sub(
        lambda m: m.group(1), env.get("PYTEST_ADDOPTS", "")).strip()
    return env


def _worktree_tree(cwd: str) -> str:
    """The working tree's git tree oid, via a throwaway index (tracked and
    untracked-non-ignored files, so dirty state counts too); "" outside git."""
    with tempfile.TemporaryDirectory(prefix="shard-tree-") as td:
        env = {**os.environ, "GIT_INDEX_FILE": str(Path(td) / "index")}

        def git(*a):
            return subprocess.run(["git", *a], cwd=cwd, env=env,
                                  capture_output=True, text=True,
                                  timeout=120, creationflags=shard_record._NO_WINDOW)
        if git("read-tree", "HEAD").returncode != 0:
            return ""
        if git("add", "-A").returncode != 0:
            return ""
        out = git("write-tree")
    return out.stdout.strip() if out.returncode == 0 else ""


def _bind_claims(claims: Path, cwd: str) -> None:
    """A shared --shard-claims dir is only valid for the tree that filled it:
    a reused folder across commits would replay stale shard results. On a
    tree-key mismatch the old shard artifacts are dropped and re-derived."""
    key = _worktree_tree(cwd) or os.path.realpath(cwd)
    marker = claims / "tree"
    try:
        prev = marker.read_text(encoding="utf-8").strip()
    except OSError:
        prev = ""
    if prev == key:
        return
    for stale in claims.glob("shard-*"):
        try:
            stale.unlink()
        except OSError:
            pass
    try:
        marker.write_text(key, encoding="utf-8")
    except OSError:
        pass


def _touch_claims(claims: Path, indexes) -> None:
    """The driver's lease heartbeat for shards it owns. A live driver keeps
    long shards fresh; a killed one goes stale and can be replaced."""
    for i in indexes:
        try:
            os.utime(claims / f"shard-{i}.claim", None)
        except OSError:
            pass


def drive(config) -> int:
    n = _n(config)
    args = list(config.invocation_params.args)
    cwd = str(config.invocation_params.dir)
    own = config.getoption("shard_claims", "")
    claims = Path(own) if own else Path(tempfile.mkdtemp(prefix="pytest-shards-"))
    claims.mkdir(parents=True, exist_ok=True)
    _bind_claims(claims, cwd)
    t0 = time.monotonic()
    procs = {}
    try:
        mine = host_shards(config.getoption("shard_plan", ""), n)
    except (OSError, ValueError) as exc:
        print(f"shards: bad --shard-plan: {exc}", flush=True)
        return 4
    for i in range(n):
        if mine is not None and i not in mine:
            continue                         # another host's shard (the plan)
        if (claims / f"shard-{i}.json").exists():
            continue                         # an earlier finished shard is reusable
        if claim(claims, i):
            report = str(claims / f"shard-{i}.json")
            log = open(claims / f"shard-{i}.log", "w", encoding="utf-8")
            procs[i] = (subprocess.Popen(
                [sys.executable, "-m", "pytest",
                 *child_argv(args, i, report, rootdir=str(config.rootpath),
                             record=str(claims / f"shard-{i}.record.json"))],
                cwd=cwd, stdout=log, stderr=subprocess.STDOUT,
                env=child_env(os.environ, i), creationflags=shard_record._NO_WINDOW), log)
    print(f"shards: {n} (claimed {sorted(procs)} in {claims})", flush=True)
    pending = dict(procs)
    while pending:
        _touch_claims(claims, pending)
        for i, (proc, log) in sorted(list(pending.items())):
            code = proc.poll()
            if code is None:
                continue
            log.close()
            print(f"shards: shard {i}/{n} exited {code} "
                  f"after {time.monotonic() - t0:.1f}s", flush=True)
            del pending[i]
        if pending:
            time.sleep(0.5)
    records = []
    skipped_hosts = [] if mine is None else [i for i in range(n) if i not in mine]
    for i in range(n):
        res = claims / f"shard-{i}.json"
        if i in skipped_hosts and not res.exists():
            continue                                 # another host runs it
        while not res.exists():                      # a peer driver's shard
            if i in procs:                           # ours died before writing
                break
            try:
                quiet = time.time() - (claims / f"shard-{i}.claim").stat().st_mtime
            except OSError:
                break                                # no live claim and no result
            if quiet >= _CLAIM_STALE_AFTER_S:
                break                                # fail closed; a retry may reclaim it
            time.sleep(1.0)
        try:
            records.append(json.loads(res.read_text(encoding="utf-8")))
        except (OSError, ValueError):
            code = procs[i][0].returncode if i in procs else 3
            records.append({"exit": code or 3})
    for i in range(n):
        if i in skipped_hosts and i not in procs:
            continue
        try:
            text = (claims / f"shard-{i}.log").read_text(encoding="utf-8", errors="replace")
        except OSError:
            text = ""
        print(f"\n--- shard {i}/{n} ---\n{text}", flush=True)   # not a `== stage ==` marker
    code = exit_code(records)
    left = [i for i in skipped_hosts if not (claims / f"shard-{i}.json").exists()]
    if not left:
        code = _merge_and_store(config, claims, n, code,
                                expect_count=_expected_count(config, args, cwd))
    else:
        print(f"shards: shards {left} belong to other hosts; copy their "
              f"shard-*.record.json here and run `agentflow verify merge-shards "
              f"{claims}/shard-*.record.json --expect-tree <tree>`", flush=True)
    print(summary_line(records, n, time.monotonic() - t0), flush=True)
    if code == 0 and not left and not counts_consistent(records):
        print("shards: collected counts do not partition the suite "
              "(a shard saw a different set or a stale result was reused)",
              flush=True)
        code = 1
    return code


def _expected_count(config, args, cwd: str):
    """The independent expected test count: the plan's `expected_count`, else
    a collection-only pass of the same args (no split), else None - and a merge
    without a count is RED. The shards' own totals never count as proof."""
    plan_path = config.getoption("shard_plan", "")
    if plan_path:
        try:
            plan = json.loads(Path(plan_path).read_text(encoding="utf-8"))
            if plan.get("expected_count") is not None:
                return int(plan["expected_count"])
        except (OSError, ValueError, TypeError):
            pass
    with tempfile.TemporaryDirectory(prefix="shard-collect-") as td:
        report = str(Path(td) / "collect.json")
        argv = child_argv(args, 0, report, rootdir=str(config.rootpath))
        i = argv.index("--shard-index")
        del argv[i:i + 2]                   # no index: no split, every test
        keep, skip = [], False              # the probe is not a measured process
        for a in argv:
            if skip:
                skip = False
            elif a == "--metrics-json":
                skip = True
            elif a.startswith("--basetemp="):
                continue                    # shard 0's live dir: never the probe's
            elif not a.startswith("--metrics-json="):
                keep.append(a)
        argv = keep
        try:
            subprocess.run([sys.executable, "-m", "pytest", *argv, "--collect-only",
                            "-q", "-p", "no:cacheprovider"], cwd=cwd,
                           capture_output=True, text=True, timeout=1800,
                           env=_probe_env(), creationflags=shard_record._NO_WINDOW)
            return int(json.loads(Path(report).read_text(encoding="utf-8"))["total"])
        except (OSError, ValueError, KeyError, subprocess.SubprocessError):
            return None


def _merge_and_store(config, claims: Path, n: int, code: int,
                     expect_count=None) -> int:
    """Merge the N shard records into merged.json and print the one verdict
    line; an all-green run refreshes the durations file when asked. A merge
    that is RED while the pytest exits were green (a missing record, a
    different tree) turns the run red - fail closed."""
    recs, problems = shard_record.load_records(
        sorted(claims.glob("shard-*.record.json")))
    expect_tree = shard_record.git_ids(config.rootpath)[1]
    merged = shard_record.merge(recs, expect_tree=expect_tree, problems=problems,
                                require_tree=bool(expect_tree),
                                expect_count=expect_count, expect_shards=n)
    out = config.getoption("shard_merged", "") or str(claims / "merged.json")
    try:
        shard_record.write_json(out, merged)
    except OSError:
        pass
    print(f"shards: merged record {merged['verdict']} -> {out}", flush=True)
    for r in merged["reasons"]:
        print(f"shards:   reason: {r}", flush=True)
    for f in merged["failures"]:
        print(f"shards:   FAILED {f['id']} - {f.get('text', '')}", flush=True)
    if merged["verdict"] != "GREEN" and code == 0:
        code = 1
    dpath = config.getoption("shard_durations", "")
    if code == 0 and dpath and config.getoption("shard_store_durations", False):
        _store_durations(config, dpath, merged["durations"])
    return code


def _store_durations(config, dpath: str, fresh: dict) -> None:
    """Refresh the durations file from a green full run: measured ids replace
    old values, ids no longer collected drop out (a stale entry would skew the
    split). pytest-split's own file format, sorted for a stable diff."""
    path = Path(dpath)
    if not path.is_absolute():
        path = Path(config.rootpath) / path
    try:
        shard_record.write_json(path, {k: round(v, 4) for k, v in sorted(fresh.items())})
        print(f"shards: durations refreshed ({len(fresh)} tests) -> {path}", flush=True)
    except OSError as exc:
        print(f"shards: could not refresh durations: {exc}", flush=True)
