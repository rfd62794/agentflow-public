"""`testing_shard`: the full suite as N deterministic shards run side by side.

Loaded with `-p directive_queue_mcp.testing_shard`; inert unless `--shards N`
(N > 1) is given, so the plugin can ride any command line.

- `--shards N` alone: this pytest becomes the driver. It runs N child
  pytests (the same argv plus `--shard-index i`) concurrently, each child
  claiming its shard through an O_EXCL claim file - the verify lane's
  request-claim shape, so a second driver pointed at the same
  `--shard-claims DIR` joins the same run instead of repeating it. When every
  shard has a result the driver prints each shard's output, then one
  pytest-style summary line that sums them (every count spelled out, so a
  last-match parser reads the total), and exits with the worst child code.
- `--shards N --shard-index i`: a child. After collection (trylast, so
  marker deselection has already run) it keeps the items whose test id
  hashes to i: `sha256(nodeid) mod N`. Stable across runs, machines and
  processes; the N shards partition the collected set exactly - no test is
  dropped or run twice, and every item still runs under the suite's own
  options and assertions.

Splitter: with `--shard-durations FILE` (pytest-split's `.test_durations` JSON,
`{nodeid: seconds}`, refreshed by full runs via `--shard-store-durations` or
`pytest --store-durations`) the partition is pytest-split's `least_duration`
algorithm (longest test to the lightest shard, ties by id, unknown tests at the
mean) instead of the hash; every shard computes it from the same collected ids
and file, so it stays an exact partition. No file, or no overlap with the
collected ids: the hash split below, unchanged.

`--shard-record FILE` (child) writes the shard result record
(shard_record.py, docs/standards/test-sharding.md) so shards run on different
machines can be merged by `agentflow verify merge-shards`.
`--shard-plan FILE` assigns shards to hosts across machines.

Hash shards rather than more xdist workers: each shard is a plain
serial pytest whose peak memory is one process, measurable and bounded by
N; the partition is a pure function of the collected ids (provable, see
tests_queue/test_testing_shard.py); and a shard is a unit another worker can
claim - xdist's scheduling is private to one process tree.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import time
from pathlib import Path

from directive_queue_mcp import shard_record

_KEYS = ("failed", "passed", "skipped", "error", "xfailed", "xpassed")
_CLAIM_STALE_AFTER_S = 60.0
_PARENT_ONLY = ("--shard-claims", "--shard-plan", "--shard-merged")
_PARENT_FLAGS = ("--shard-store-durations",)
_PARALLEL_OPTS = ("-n", "--numprocesses", "--dist")
_N_ATTACHED_RE = re.compile(r"-n=?\S+")
_PARALLEL_ADDOPT_RE = re.compile(
    r"(^|\s)(?:-n(?:\s+\S+|\S+)|--numprocesses(?:\s+\S+|=\S+)|--dist(?:\s+\S+|=\S+))")
_BASETEMP_ADDOPT_RE = re.compile(
    r"(^|\s)--basetemp(?:=|\s+)(\"[^\"]*\"|'[^']*'|\S+)")


def shard_of(nodeid: str, n: int) -> int:
    """The shard a test id belongs to: sha256(nodeid) mod n."""
    digest = hashlib.sha256(nodeid.encode("utf-8")).digest()
    return int.from_bytes(digest[:8], "big") % max(1, int(n))


def partition(nodeids, n: int) -> list[list[str]]:
    """The ids split into n shards, each in its original order."""
    out: list[list[str]] = [[] for _ in range(max(1, int(n)))]
    for nid in nodeids:
        out[shard_of(nid, n)].append(nid)
    return out


def load_durations(path) -> dict[str, float]:
    """A pytest-split durations file as {nodeid: seconds}; {} when missing or
    unreadable (the hash split is the fallback)."""
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    out = {}
    for k, v in data.items():
        try:
            out[str(k)] = float(v)
        except (TypeError, ValueError):
            pass
    return out


def duration_assign(nodeids, n: int, durations) -> dict[str, int]:
    """nodeid -> shard by pytest-split's `least_duration` algorithm: ids sorted
    by name (a stable base order), then by duration descending, each to the
    shard with the smallest summed duration (ties: lowest index). An id with no
    recorded duration costs the mean of the known ones (pytest-split's rule)."""
    import heapq
    n = max(1, int(n))
    known = [durations[i] for i in nodeids if i in durations]
    mean = (sum(known) / len(known)) if known else 0.0
    weighted = sorted(((i, durations.get(i, mean)) for i in sorted(set(nodeids))),
                      key=lambda t: t[1], reverse=True)
    heap = [(0.0, k) for k in range(n)]
    heapq.heapify(heap)
    out: dict[str, int] = {}
    for nid, d in weighted:
        total, k = heapq.heappop(heap)
        out[nid] = k
        heapq.heappush(heap, (total + d, k))
    return out


def choose_splitter(nodeids, n: int, durations) -> tuple[str, dict[str, int] | None]:
    """("duration", assignment) when the durations file covers at least half
    the collected ids, else ("hash", None). Pure in (ids, n, durations), so
    every shard on every machine picks the same."""
    ids = list(nodeids)
    if durations and ids and sum(1 for i in ids if i in durations) * 2 >= len(ids):
        return "duration", duration_assign(ids, n, durations)
    return "hash", None


def pytest_addoption(parser):
    g = parser.getgroup("shard", "deterministic full-suite shards")
    g.addoption("--shards", type=int, default=0,
                help="split the run into N hash shards run in parallel")
    g.addoption("--shard-index", type=int, default=None,
                help="(child) run only shard I of --shards")
    g.addoption("--shard-claims", default="",
                help="claim/result dir shared by drivers joining one run")
    g.addoption("--shard-report", default="", help="(child) write counts JSON here")
    g.addoption("--shard-durations", default="",
                help="pytest-split durations JSON: split by duration, not hash")
    g.addoption("--shard-store-durations", action="store_true", default=False,
                help="(driver) after an all-green sharded run write the measured "
                     "durations back to --shard-durations")
    g.addoption("--shard-record", default="",
                help="(child) write the shard result record JSON here")
    g.addoption("--shard-plan", default="",
                help="plan JSON {\"shards\": N, \"assign\": {host: [i, ...]}}: this "
                     "driver runs only the shards assigned to its host")
    g.addoption("--shard-merged", default="",
                help="(driver) write the merged record here (default: DIR/merged.json)")


def _n(config) -> int:
    return int(config.getoption("shards", 0) or 0)


def pytest_collection_modifyitems(session, config, items):
    n, i = _n(config), config.getoption("shard_index", None)
    if n <= 1 or i is None:
        return
    dpath = config.getoption("shard_durations", "")
    if dpath and not Path(dpath).is_absolute():
        dpath = str(Path(config.rootpath) / dpath)
    durations = load_durations(dpath) if dpath else {}
    splitter, assign = choose_splitter([it.nodeid for it in items], n, durations)
    config._shard_splitter = splitter
    config._shard_durations_sha = shard_record.file_sha(dpath) if splitter == "duration" else ""
    keep, drop = [], []
    for item in items:
        mine = (assign[item.nodeid] if assign is not None
                else shard_of(item.nodeid, n)) == i
        (keep if mine else drop).append(item)
    config._shard_dropped = len(drop)
    config._shard_selected = len(keep)
    if drop:
        config.hook.pytest_deselected(items=drop)
    items[:] = keep


pytest_collection_modifyitems.trylast = True


def pytest_sessionstart(session):
    session.config._shard_t0 = shard_record.now()
    session.config._shard_acc = {"dur": {}, "fail": {}, "skip": set()}


def _short_failure(rep) -> str:
    crash = getattr(getattr(rep, "longrepr", None), "reprcrash", None)
    if crash is not None and getattr(crash, "message", ""):
        return crash.message
    text = str(getattr(rep, "longreprtext", "") or getattr(rep, "longrepr", "") or "")
    lines = [ln for ln in text.splitlines() if ln.strip()]
    return lines[-1] if lines else ""


def pytest_runtest_logreport(report):
    """Per-test facts for the shard record: summed phase durations, the first
    failing phase's short text, skip ids."""
    acc = getattr(_CURRENT.get("config"), "_shard_acc", None)
    if acc is None:
        return
    acc["dur"][report.nodeid] = acc["dur"].get(report.nodeid, 0.0) + float(
        getattr(report, "duration", 0.0) or 0.0)
    if report.failed and report.nodeid not in acc["fail"]:
        acc["fail"][report.nodeid] = _short_failure(report)
    elif report.skipped and not hasattr(report, "wasxfail"):
        acc["skip"].add(report.nodeid)


_CURRENT: dict = {}


def pytest_configure(config):
    _CURRENT["config"] = config


def _write_record(session, exitstatus, rec, config):
    path = config.getoption("shard_record", "")
    if not path:
        return
    acc = getattr(config, "_shard_acc", {"dur": {}, "fail": {}, "skip": set()})
    commit, tree = shard_record.git_ids(config.rootpath)
    dpath = config.getoption("shard_durations", "")
    rec_out = shard_record.build_record(
        repo=Path(config.rootpath).name, commit=commit, tree=tree,
        index=int(config.getoption("shard_index")), count=_n(config),
        splitter=getattr(config, "_shard_splitter", "hash"),
        total=rec["total"], ids_count=int(getattr(config, "_shard_selected", rec["collected"])),
        counts={"passed": rec["passed"], "failed": rec["failed"],
                "skipped": rec["skipped"], "errors": rec["error"],
                "xfailed": rec["xfailed"], "xpassed": rec["xpassed"]},
        failures=[{"id": k, "text": v} for k, v in sorted(acc["fail"].items())],
        skipped_ids=acc["skip"], durations=acc["dur"],
        durations_sha=getattr(config, "_shard_durations_sha", ""),
        exit_code=int(exitstatus), started=getattr(config, "_shard_t0", ""),
        runner="pytest")
    shard_record.write_json(path, rec_out)


def pytest_sessionfinish(session, exitstatus):
    config = session.config
    path = config.getoption("shard_report", "")
    if getattr(config, "workerinput", None) is not None or not (
            path or config.getoption("shard_record", "")):
        return
    tr = config.pluginmanager.get_plugin("terminalreporter")
    stats = getattr(tr, "stats", {}) if tr else {}
    rec = {k: len(stats.get(k, ())) for k in _KEYS}
    rec["deselected"] = max(0, len(stats.get("deselected", ()))
                            - int(getattr(config, "_shard_dropped", 0)))
    rec["exit"] = int(exitstatus)
    rec["collected"] = int(getattr(session, "testscollected", 0) or 0)
    # testscollected is post-split; adding back what this shard dropped gives
    # the pre-split total every shard must agree on (counts_consistent).
    rec["total"] = rec["collected"] + int(getattr(config, "_shard_dropped", 0) or 0)
    if path:
        tmp = Path(path).with_suffix(".tmp")
        tmp.write_text(json.dumps(rec), encoding="utf-8")
        os.replace(tmp, path)
    _write_record(session, exitstatus, rec, config)


def claim(claims_dir, index: int, stale_after: float = _CLAIM_STALE_AFTER_S) -> bool:
    """True for the one caller that creates shard `index`'s claim file. A
    claim whose heartbeat has stopped (a killed verify cannot write results)
    becomes reclaimable instead of wedging that tree's next verify."""
    path = Path(claims_dir) / f"shard-{index}.claim"
    for _ in range(2):
        try:
            fd = os.open(str(path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            try:
                quiet = time.time() - path.stat().st_mtime
            except OSError:
                continue
            if quiet < stale_after:
                return False
            try:
                path.unlink()
            except FileNotFoundError:
                continue
            except OSError:
                return False
            continue
        with os.fdopen(fd, "w") as fh:
            fh.write(f"{os.getpid()}\n")
        return True
    return False


def _shard_path(value: str, index: int) -> str:
    quote = value[0] if len(value) > 1 and value[0] in "'\"" and value[-1] == value[0] else ""
    inner = value[1:-1] if quote else value
    inner = inner.rstrip("/\\") + f"-shard-{index}"
    return f"{quote}{inner}{quote}" if quote else inner


def scrub_parallel_addopts(text: str, index: int) -> str:
    """PYTEST_ADDOPTS for one shard child: the parent's xdist options removed
    (a shard is a serial pytest) and any basetemp made shard-private."""
    text = _PARALLEL_ADDOPT_RE.sub(lambda m: m.group(1), text or "")

    def basetemp(m):
        return f"{m.group(1)}--basetemp={_shard_path(m.group(2), index)}"

    return _BASETEMP_ADDOPT_RE.sub(basetemp, text).strip()


def child_env(environ, index: int) -> dict:
    """The child's process environment; PYTEST_ADDOPTS is as much a part of
    the pytest invocation as argv, so it gets the same de-parallelizing."""
    env = dict(environ)
    env["PYTEST_ADDOPTS"] = scrub_parallel_addopts(env.get("PYTEST_ADDOPTS", ""), index)
    return env


def child_argv(args, index: int, report: str, rootdir: str = "",
               record: str = "") -> list[str]:
    """argv for shard `index`: the driver's own args minus the driver-only
    and fan-out options, plus the child's index and report path. The driver's
    rootdir is pinned explicitly: pytest's rootdir probe mistakes existing
    option values (a metrics file one fast shard has just created) for path
    arguments, which gave sibling shards different nodeids and broke the
    partition."""
    out, skip = [], ""
    for a in args:
        if skip:
            if skip == "--basetemp":
                out.append(f"--basetemp={_shard_path(a, index)}")
            skip = ""
            continue
        if a in _PARENT_FLAGS:
            continue
        if a in _PARENT_ONLY or a in _PARALLEL_OPTS or a in ("--basetemp", "--rootdir"):
            skip = a
            continue
        if any(a.startswith(p + "=") for p in (*_PARENT_ONLY, *_PARALLEL_OPTS, "--rootdir")):
            continue
        if _N_ATTACHED_RE.fullmatch(a):
            continue
        if a.startswith("--basetemp="):
            out.append(f"--basetemp={_shard_path(a.split('=', 1)[1], index)}")
            continue
        out.append(a)
    if rootdir:
        out.append(f"--rootdir={rootdir}")
    out += ["--shard-index", str(index), "--shard-report", report]
    return out + (["--shard-record", record] if record else [])


def host_shards(plan_path, n: int, host_name: str = "") -> list[int] | None:
    """The shard indexes a plan file assigns to this host (`assign` maps a
    hostname - case-insensitive, or "*" - to indexes); None when there is no
    plan (this driver runs every shard). A plan naming a different shard
    count is an error the caller reports: the partition would not be exact."""
    if not plan_path:
        return None
    plan = json.loads(Path(plan_path).read_text(encoding="utf-8"))
    if int(plan.get("shards", n)) != int(n):
        raise ValueError(f"plan says {plan.get('shards')} shards, run says {n}")
    me = (host_name or shard_record.host()).lower()
    out: set[int] = set()
    for h, idx in (plan.get("assign") or {}).items():
        if h == "*" or h.lower() == me:
            out.update(int(i) for i in idx)
    return sorted(i for i in out if 0 <= i < n)


def summary_line(records, n: int, seconds: float) -> str:
    """One pytest-style summary over every shard's counts, each key spelled
    out (a zero too) so a last-match parser reads the total."""
    total = {k: sum(int(r.get(k, 0) or 0) for r in records) for k in _KEYS}
    desel = max((int(r.get("deselected", 0) or 0) for r in records), default=0)
    body = ", ".join(f"{total[k]} {k}" for k in _KEYS)
    return (f"==== {body}, {desel} deselected in {seconds:.2f}s "
            f"({n} shards) ====")


def exit_code(records) -> int:
    """The worst shard's exit: a real failure (1-4) wins; an empty shard (5)
    is fine when another collected tests; all empty stays 5."""
    codes = [int(r.get("exit", 3)) for r in records]
    bad = [c for c in codes if c not in (0, 5)]
    if bad:
        return max(bad)
    return 0 if any(c == 0 for c in codes) else 5


def counts_consistent(records) -> bool:
    """The exact-partition proof: every shard reports the same pre-split
    collected `total` and the per-shard `collected` counts sum to it. A shard
    that collected a different set (rootdir drift, a stale reused result)
    breaks one of the two and fails the driver."""
    totals, collected = [], 0
    for r in records:
        try:
            totals.append(int(r["total"]))
            collected += int(r.get("collected", 0))
        except (KeyError, TypeError, ValueError):
            return False
    return bool(totals) and len(set(totals)) == 1 and collected == totals[0]


def pytest_cmdline_main(config):
    if _n(config) > 1 and config.getoption("shard_index", None) is None \
            and getattr(config, "workerinput", None) is None \
            and not config.getoption("collectonly", False):
        from directive_queue_mcp import shard_drive
        return shard_drive.drive(config)
    return None


pytest_cmdline_main.tryfirst = True
