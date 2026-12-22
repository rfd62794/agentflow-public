"""`agentflow quiet [--known FILE] -- <command...>`: run a test or build command with
its output going to a log file, and print ONE summary line (plus at most a few
failing ids) for the agent to read (docs/plans/2026-12-06-agent-test-burn.md).

Why: a model agent pays for every line a suite prints that lands in its context, and
pays again on every later turn that re-reads that context. A 15k-test pytest run, a
vitest run or a cargo build streams thousands of lines whose whole value is one
summary line and the failing ids. The log keeps everything for whoever needs it;
the agent reads the line.

The summary is parsed from the tools' own summary lines (pytest, vitest/jest, node
--test TAP, cargo test, tsc). Nothing is parsed into a pass: the exit code decides
`ok` vs `fail`, and an unparsed run says `counts=?` rather than guess. With
`--known FILE` (one failing id per line, e.g. from `agentflow verify-lookup
--base-sha ... --write-failures FILE`) failures are split into known-red-on-base vs
new, so nobody re-runs the base just to compare.

When the parsed ids are fewer than the failed count (a runner whose failure lines
were not recognised), `new` prints as `new=?` or `new>=N`, never a reassuring 0.
On `--timeout` the whole process group is killed (a `uv run pytest` grandchild
included), so nothing keeps writing to the log after the line is printed.

Stdlib only: `uv run agentflow quiet` needs nothing beyond the repo.
"""

from __future__ import annotations

import argparse
import os
import re
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)  # no console window on Windows

MAX_IDS = 8
TAIL_ON_UNPARSED = 5

# pytest: "==== 3 failed, 15189 passed, 20 skipped in 812.3s ====" (also -q's bare form)
_PYTEST_SUMMARY = re.compile(
    r"^=*\s*((?:\d+ (?:passed|failed|errors?|skipped|xfailed|xpassed|deselected|"
    r"warnings?|rerun|subtests? passed|subtests? failed|subtests? skipped)(?:, )?)+)"
    r"\s+in\s+([\d.]+)s", re.MULTILINE)
# "FAILED tests/x.py::t[a b] - AssertionError": the id runs to " - " (params may hold spaces)
_PYTEST_FAILED = re.compile(r"^(?:FAILED|ERROR) (\S.*?)(?: - .*)?$", re.MULTILINE)
# the peer merge-evidence phrase (merge_peer_evidence): a RUN line gets pasted on PRs
_EVIDENCE = re.compile(r"safe\W{0,3}merge", re.IGNORECASE)


def _safe(text: str) -> str:
    return _EVIDENCE.sub("[evidence-phrase removed]", text)
# vitest: " Tests  3 failed | 2991 passed | 23 skipped (3017)"
_VITEST = re.compile(r"^\s*Tests\s+((?:\d+ \w+(?: \| )?)+)", re.MULTILINE)
_VITEST_FAILED = re.compile(r"^\s*(?:FAIL|×|✗)\s+(\S+.*?)(?:\s+\d+ms)?$", re.MULTILINE)
# jest: "Tests:       1 failed, 41 passed, 42 total"
_JEST = re.compile(r"^Tests:\s+(.+?), (\d+) total", re.MULTILINE)
# node --test (TAP): "# pass 41" / "# fail 1" / "# skipped 2"
_TAP = re.compile(r"^# (pass|fail|skipped|todo|cancelled) (\d+)$", re.MULTILINE)
_TAP_FAILED = re.compile(r"^not ok \d+ - (.+)$", re.MULTILINE)
# cargo: "test result: FAILED. 101 passed; 2 failed; 1 ignored; ..."
_CARGO = re.compile(r"^test result: \w+\. (\d+) passed; (\d+) failed; (\d+) ignored", re.MULTILINE)
_CARGO_FAILED = re.compile(r"^---- (\S+) stdout ----$", re.MULTILINE)
# tsc: "Found 3 errors in 2 files."
_TSC = re.compile(r"^Found (\d+) errors?", re.MULTILINE)

_WORDS = {"error": "errors", "warning": "warnings", "ignored": "skipped",
          "todo": "skipped", "cancelled": "failed", "pass": "passed",
          "fail": "failed"}


def _bump(counts: dict, word: str, n: int) -> None:
    word = _WORDS.get(word, word)
    counts[word] = counts.get(word, 0) + n


def summarize(text: str) -> tuple[dict, list[str], str]:
    """(counts, failing ids, tool) from a run's output; counts {} when unparsed."""
    counts: dict = {}
    failed: list[str] = []
    tool = ""
    summaries = list(_PYTEST_SUMMARY.finditer(text))
    for m in summaries[-1:]:            # the last summary is the run's; earlier ones are nested/echoed
        tool = "pytest"
        for part in m.group(1).split(","):
            bits = part.strip().split(" ", 1)
            if len(bits) == 2 and bits[0].isdigit():
                _bump(counts, bits[1].strip(), int(bits[0]))
    if tool:
        failed += _PYTEST_FAILED.findall(text)
    m = _VITEST.search(text)
    if m and not tool:
        tool = "vitest"
        for part in m.group(1).split("|"):
            bits = part.strip().split(" ", 1)
            if len(bits) == 2 and bits[0].isdigit():
                _bump(counts, bits[1].strip(), int(bits[0]))
        failed += [f.strip() for f in _VITEST_FAILED.findall(text)]
    m = _JEST.search(text)
    if m and not tool:
        tool = "jest"
        for part in m.group(1).split(","):
            bits = part.strip().split(" ", 1)
            if len(bits) == 2 and bits[0].isdigit():
                _bump(counts, bits[1].strip(), int(bits[0]))
    taps = _TAP.findall(text)
    if taps and not tool:
        tool = "tap"
        for word, n in taps:
            _bump(counts, word, int(n))
        failed += _TAP_FAILED.findall(text)
    cargo = _CARGO.findall(text)
    if cargo and not tool:
        tool = "cargo"
        for p, f, i in cargo:
            _bump(counts, "passed", int(p))
            _bump(counts, "failed", int(f))
            _bump(counts, "skipped", int(i))
        failed += _CARGO_FAILED.findall(text)
    m = _TSC.search(text)
    if m and not tool:
        tool = "tsc"
        _bump(counts, "errors", int(m.group(1)))
    seen, ids = set(), []
    for f in failed:
        if f not in seen:
            seen.add(f)
            ids.append(f)
    return counts, ids, tool


def _dur(seconds: float) -> str:
    seconds = round(seconds)
    return f"{seconds // 60}m{seconds % 60:02d}s" if seconds >= 60 else f"{seconds}s"


def read_known(path: str | None) -> set | None:
    """The known-red ids in `path`; None when the file cannot be read."""
    if not path:
        return set()
    try:
        return {ln.strip() for ln in Path(path).read_text(encoding="utf-8").splitlines()
                if ln.strip() and not ln.startswith("#")}
    except OSError:
        return None


def render(rc: int, seconds: float, text: str, log: str, known: set | None = None,
           label: str = "") -> list[str]:
    """The lines an agent reads: one summary line, then at most MAX_IDS ids."""
    counts, ids, tool = summarize(text)
    state = "ok" if rc == 0 else "fail"
    order = ("passed", "failed", "errors", "skipped", "xfailed", "xpassed", "deselected")
    shown = " ".join(f"{k}={counts[k]}" for k in order if k in counts) or "counts=?"
    head = f"RUN {state} exit={rc} {_dur(seconds)}"
    if label:
        head += f" {label}"
    if tool:
        head += f" {tool}"
    line = f"{head} {shown}"
    out_ids = ids
    if known is not None and known:
        new = [i for i in ids if i not in known]
        failed_n = counts.get("failed", 0) + counts.get("errors", 0)
        if len(ids) >= failed_n:
            shown_new = str(len(new))
        else:                       # ids missing: new can only be a lower bound
            shown_new = f">={len(new)}" if new else "?"
        line += f" known_red={len(ids) - len(new)} new={shown_new}"
        out_ids = new
    line += f" log={log}"
    lines = [line]
    for fid in out_ids[:MAX_IDS]:
        lines.append(f"- {fid}")
    if len(out_ids) > MAX_IDS:
        lines.append(f"- (+{len(out_ids) - MAX_IDS} more in log)")
    if rc != 0 and not counts:
        tail = [ln[:200] for ln in text.rstrip().splitlines()[-TAIL_ON_UNPARSED:]]
        lines += [f"| {ln}" for ln in tail]
    return lines


def default_log() -> str:
    """A new, unique log file (two runs in the same second never share one)."""
    root = Path(os.environ.get("AGENTFLOW_QUIET_DIR") or
                Path(tempfile.gettempdir()) / "agentflow-quiet")
    root.mkdir(parents=True, exist_ok=True)
    fd, path = tempfile.mkstemp(prefix=time.strftime("run-%Y%m%d-%H%M%S-"),
                                suffix=".log", dir=root)
    os.close(fd)
    return path


def _kill_tree(proc: subprocess.Popen) -> None:
    """End the child and everything it started."""
    try:
        if os.name == "posix":
            os.killpg(proc.pid, signal.SIGKILL)
        else:
            subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)],
                           capture_output=True, check=False, creationflags=_NO_WINDOW)
    except (OSError, ProcessLookupError):
        pass
    try:
        proc.kill()
    except OSError:
        pass


_STOP_SIGNALS = tuple(getattr(signal, n) for n in ("SIGTERM", "SIGINT", "SIGHUP")
                      if hasattr(signal, n))


def _on_stop(proc: subprocess.Popen) -> dict:
    """While the child runs, a TERM/INT/HUP to quiet ends the child's whole tree
    too: the child is in its own session, so without this it would outlive us.
    Returns the handlers to restore; {} off the main thread (signals can't be set)."""
    def handler(signum, _frame):
        _kill_tree(proc)
        raise SystemExit(128 + signum)
    old = {}
    try:
        for sig in _STOP_SIGNALS:
            old[sig] = signal.signal(sig, handler)
    except ValueError:                  # not the main thread
        pass
    return old


def execute(cmd: list[str], log: str, timeout: float | None = None) -> tuple[int, float, str]:
    """Run `cmd`, all output to `log`; (exit code, seconds, output text).
    However quiet ends (timeout, signal, exception), the child's tree ends with it."""
    start = time.monotonic()
    Path(log).parent.mkdir(parents=True, exist_ok=True)
    with open(log, "w", encoding="utf-8", errors="replace") as fh:
        try:
            proc = subprocess.Popen(cmd, stdout=fh, stderr=subprocess.STDOUT,
                                    start_new_session=(os.name == "posix"),
                                    creationflags=_NO_WINDOW)
        except OSError as exc:
            proc = None
            rc = 127
            fh.write(f"\nquiet: cannot start {cmd[0]!r}: {exc}\n")
        if proc is not None:
            old = _on_stop(proc)
            try:
                rc = proc.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                _kill_tree(proc)
                proc.wait()
                rc = 124
                fh.flush()
                fh.write(f"\nquiet: timed out after {timeout}s\n")
            finally:
                if os.name == "posix":
                    # the child's session may hold background jobs after it exits:
                    # end the whole group either way (ESRCH when it is empty)
                    try:
                        os.killpg(proc.pid, signal.SIGKILL)
                    except OSError:
                        pass
                elif proc.poll() is None:   # Windows: never taskkill a reusable pid
                    _kill_tree(proc)
                for sig, h in old.items():
                    signal.signal(sig, h)
    seconds = time.monotonic() - start
    return rc, seconds, Path(log).read_text(encoding="utf-8", errors="replace")


def add_arguments(p: argparse.ArgumentParser) -> None:
    p.add_argument("--log", default=None, help="log file (default: a new file under "
                                               "$AGENTFLOW_QUIET_DIR or the temp dir)")
    p.add_argument("--known", default=None, metavar="FILE",
                   help="failing ids known red on the base, one per line")
    p.add_argument("--label", default="", help="a short tag for the line, e.g. tier=fast")
    p.add_argument("--timeout", type=float, default=None, help="seconds; exit 124 on expiry")
    p.add_argument("command", nargs=argparse.REMAINDER,
                   help="the command to run, after --")


def run(args) -> int:
    cmd = list(args.command or [])
    if cmd and cmd[0] == "--":
        cmd = cmd[1:]
    if not cmd:
        print("usage: agentflow quiet [--known FILE] [--log FILE] -- <command...>")
        return 2
    log = args.log or default_log()
    rc, seconds, text = execute(cmd, log, args.timeout)
    known = read_known(args.known) if args.known else None
    for line in render(rc, seconds, text, log, known, args.label):
        print(_safe(line))
    if args.known and known is None:
        print(f"WARN quiet: cannot read --known {args.known}; no known_red/new split")
    return rc


def main(argv=None) -> int:
    p = argparse.ArgumentParser(prog="quiet_run", description=__doc__.splitlines()[0])
    add_arguments(p)
    return run(p.parse_args(argv))


if __name__ == "__main__":
    sys.exit(main())
