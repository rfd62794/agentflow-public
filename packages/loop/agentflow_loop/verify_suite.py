"""Suite selection: which command verify() runs, and at what -n.

Split out of verify.py (the fifth size-ratchet split, after verify_recipe,
verify_setup_env, verify_basetemp and verify_workers) - a pure move, no
behaviour change. verify.py re-imports the names so verify.suite_decision/
suite_for/suite_priority/_suite/_suite_workers keep working for callers and
for tests that monkeypatch them; the patchable names this code needs
(verify._git, verify._load_settings, verify.worker_decision,
verify._workers_why, verify.DEFAULT_SUITE, verify.suite_decision) are
resolved through the verify module at call time so a monkeypatch on verify
still lands.
"""

from __future__ import annotations

import re
from pathlib import Path

from agentflow_loop import verify_deps, verify_xdist
from agentflow_loop.verify_recipe import counts_of, failures_of


def declared_suite(repo_root) -> str:
    """The repo's AGENTS.md `Verify command:` line - the first matching
    line, so a repo declares its own test command in the doc it already
    carries. "" when nothing declares one."""
    try:
        text = (Path(repo_root) / "AGENTS.md").read_text(encoding="utf-8")
    except OSError:
        return ""
    for line in text.splitlines():
        s = line.strip().lstrip("-*").strip()
        if s.lower().startswith("verify command:"):
            return s.split(":", 1)[1].strip().strip("`")
    return ""


def suite_decision(repo_root, git=None) -> tuple[str, str]:
    """(command, workers-why) - suite_for plus the reason the `-n` was chosen;
    "" for a repo's own check or an explicit --suite (we picked no workers).
    The AGENTS.md `Verify command:` line sits between agentflow.check and the
    default pytest suite; the default only exists on a repo carrying
    pyproject.toml or pytest.ini - a repo with no declared test command
    produces no evidence, so ("", "") means nothing declared a suite."""
    from agentflow_loop import verify
    code, out = (git or verify._git)(Path(repo_root), "config", "--get",
                                     "agentflow.check")
    if code == 0 and out.strip():
        return out.strip(), ""
    suite = declared_suite(repo_root)
    if not suite and not ((Path(repo_root) / "pyproject.toml").exists()
                          or (Path(repo_root) / "pytest.ini").exists()):
        return "", ""
    if suite:
        return suite, ""
    settings = verify._load_settings()
    d = verify.worker_decision(settings)
    n = int(d["workers"])
    shards, shard_why = shards_decision(settings, repo_root, n)
    if shards > 1 and has_shard_plugin(repo_root):
        cmd = verify.DEFAULT_SUITE + SHARD_FLAGS.format(n=shards)
        cmd += durations_flags(repo_root, settings)
        reason = f"{shards} shards ({shard_why}; serial each)"
        return verify_deps.suite_with_prefix(cmd, verify_deps.repo_prefix(repo_root)), \
            reason
    flags, why = verify_xdist.parallel_flags(repo_root, n)
    cmd = verify.DEFAULT_SUITE + flags
    reason = verify._workers_why(d)
    if why:
        reason = f"{reason}; {why}" if reason else why
    return verify_deps.suite_with_prefix(cmd, verify_deps.repo_prefix(repo_root)), \
        reason


SHARD_PLUGIN = Path("packages") / "queue" / "directive_queue_mcp" / "testing_shard.py"
SHARD_FLAGS = " -p directive_queue_mcp.testing_shard --shards {n}"
DURATIONS_FILE = ".test_durations"


def shard_setting(settings):
    """`[verify] shards` as written: "auto" (the default, also for an absent or
    unreadable value), or an explicit int >= 1 (1 = sharding off). An explicit
    integer always wins over the calibration."""
    cfg = getattr(settings, "verify", None) or {}
    raw = cfg.get("shards", "auto")
    if raw is None or (isinstance(raw, str) and raw.strip().lower() in ("", "auto")):
        return "auto"
    try:
        return max(1, int(raw))
    except (TypeError, ValueError):
        return "auto"


def shard_count(settings) -> int:
    """The configured shard count: the explicit integer, or 1 for "auto"
    (auto is decided per repo by `shards_decision`, which needs a repo)."""
    v = shard_setting(settings)
    return 1 if v == "auto" else v


def shards_decision(settings, repo_root, workers: int) -> tuple[int, str]:
    """(shards, why) for the default suite.

    Explicit `shards = N` wins: min(N, workers) - the RAM/CPU worker decision
    already holds the free-RAM floor and core reserve, so it caps both modes.
    "auto" (default) reads the repo's saved calibration (xdist_calibration):
    a record that proved no gain (enabled false) or n < 2 gives 1; a proved
    record gives min(workers, its n); no record yet queues a calibration and
    runs as an unproven repo at `workers`, like the xdist path always did."""
    setting = shard_setting(settings)
    workers = max(1, int(workers))
    if setting != "auto":
        return min(setting, workers), (
            f"[verify] shards = {setting}, capped at the {workers} workers "
            f"RAM/CPU allow")
    if workers < 2:
        return 1, "auto: no room for a second shard"
    from agentflow_loop import verify_xdist
    rec = verify_xdist._calibration(repo_root)
    if rec is None or "enabled" not in rec:
        verify_xdist._request_pending(repo_root, replace=False)
        return workers, f"auto: unproven, {workers} workers; calibration queued"
    if not rec.get("enabled"):
        return 1, f"auto: calibration shows no gain ({rec.get('reason') or 'no reason'})"
    n = min(workers, int(rec.get("n") or 0))
    if n < 2:
        return 1, f"auto: calibration n={n} too small"
    return n, (f"auto: calibrated n={rec.get('n')}, "
               f"{rec.get('serial_s')}s serial -> {rec.get('parallel_s')}s")


def durations_flags(repo_root, settings=None) -> str:
    """` --shard-durations <file>` when the repo has a durations file the
    duration splitter can read (committed `.test_durations`, pytest-split's
    format), else "" (the hash split stays the fallback)."""
    p = Path(repo_root) / DURATIONS_FILE
    return f" --shard-durations {DURATIONS_FILE}" if p.is_file() else ""


def has_shard_plugin(repo_root) -> bool:
    """The repo under test ships the shard plugin (`-p` would fail without)."""
    return (Path(repo_root) / SHARD_PLUGIN).is_file()


def suite_priority(settings) -> str:
    """The [verify] priority class the suite's process tree launches at:
    "below_normal" (the default once an install's settings resolve) or
    "normal". The same fail-soft rule worker_count documents applies: no
    settings at all (a bare clone, no agentflow.toml) is "normal" - the launch
    stays exactly what it was before this key existed. An unrecognised value is
    "below_normal"; verify never raises a class, it only ever lowers or leaves."""
    if settings is None:
        return "normal"
    cfg = getattr(settings, "verify", None) or {}
    raw = str(cfg.get("priority") or "below_normal").strip().lower()
    return raw if raw in ("below_normal", "normal") else "below_normal"


def suite_for(repo_root, git=None) -> str:
    """The repo's own check (`git config agentflow.check`), else the full pytest suite,
    widened by [verify] workers (worker_count()) when an install's config resolves.
    A bare clone with no agentflow.toml (verify runs from any clone) keeps looking
    exactly like DEFAULT_SUITE, with no `-n` flag - see worker_count()."""
    from agentflow_loop import verify
    return verify.suite_decision(repo_root, git)[0]


_N_FLAG_RE = re.compile(r"(?:^|\s)(?:-n|--shards)\s+(\d+)")


def _suite_workers(suite) -> int:
    """The `-n` (or `--shards`) a suite command ran with, for the Evidence record; 1 when no flag
    went out - a resolved-1 and a serial custom check are both "serial"."""
    m = _N_FLAG_RE.search(suite or "")
    return int(m.group(1)) if m else 1


def _suite(seams, command, cwd, timeout):
    code, out = seams.run(command, cwd, timeout)
    return code, counts_of(out), failures_of(out)
