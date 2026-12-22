"""Devin auto-recover: relaunch an interactive Devin session that stalled on a
provider error (free-model rate limit, capacity issue, internal error).

Why: a Devin TUI that exhausts its inference retries stops the turn and waits
for a human to type "retry" ("Reached free model rate limit ... Your limit will
reset in N seconds (at HH:MM UTC)"). Headless `-p` runs exit non-zero instead
and are already handled by the lane_limit death signature; only the
interactive overseer window sits idle forever.

How (no keystrokes into any window): the guard starts devin as ITS OWN child,
tails that child's own log (%APPDATA%/devin/cli/logs/devin_<ts>_<pid>.log, the
pid is the child's), and when the log ends on `Exhausted inference retries;
stopping turn` and nothing has happened for `--idle` seconds it ends only that
child's process tree, sleeps until the stated reset (plus jitter) or, when no
reset is stated, a bounded exponential backoff, then exits 75 so the caller's
relaunch loop starts a fresh session with the resume prompt.

    python -m agentflow_loop.devin_guard run [--idle 90] -- devin <args>
    python -m agentflow_loop.devin_guard plan [--message TEXT] [--stalls 6]
"""

from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from agentflow_budget.lane_limit import parse_reset

_NO_WINDOW = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
EXIT_RECOVERED = 75        # EX_TEMPFAIL: stalled, waited, caller should relaunch
EXIT_GAVE_UP = 76
JITTER_S = 15
MIN_WAIT_S = 30
BASE_S = 60                # backoff when no reset time is stated
CAP_S = 1800               # backoff cap
RESET_CAP_S = 6 * 3600     # never sleep longer than this on a stated reset
HEALTHY_S = 600            # a child that lived this long resets the stall count
MAX_STALLS = 12            # consecutive quick stalls before giving up

_LINE = re.compile(r"^(\S+Z)\s+(\w+)\s(.*)$")
_STALL_TEXT = "Exhausted inference retries; stopping turn"
_NOISE = ("skills_loading", "store_list_sessions", "session_db",   # chatter a stalled session still logs
          "GetUserStatus", "GetAccountManagedPlugins", "seat_management")  # ~20 min SeatManagementService cluster
_MESSAGE = re.compile(r"message=(.*?)\)\)")
GRACE_S = 5                # lines this close after the stall are part of the stall itself
NO_LOG_S = 30              # warn once if no log shows up for the child's pid
CHUNK = 1 << 20


@dataclass(frozen=True)
class Stall:
    at: datetime               # when the turn was stopped (UTC)
    message: str               # provider text, "" if unparsed
    reset_at: datetime | None  # parsed reset (UTC), None = use backoff


def log_dir() -> Path:
    return Path(os.environ.get("DEVIN_LOG_DIR") or
                Path(os.environ.get("APPDATA", "")) / "devin" / "cli" / "logs")


def find_log(pid: int, directory: Path | None = None, since: float = 0.0) -> Path | None:
    """Newest log for pid written at/after `since` (epoch s); pids get reused."""
    found = []
    for path in (directory or log_dir()).glob(f"devin_*_{pid}.log"):
        try:
            if path.stat().st_mtime >= since:
                found.append(path)
        except OSError:
            continue
    return sorted(found)[-1] if found else None


def _ts(text: str) -> datetime | None:
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00")).astimezone(timezone.utc)
    except ValueError:
        return None


class Scan:
    """Incremental log reader state: the last stall and whether any real (non-noise)
    line was stamped after it. Fed in order, so the log is never re-read or tail-bounded."""

    def __init__(self) -> None:
        self.offset = 0
        self.at: datetime | None = None
        self.message = ""
        self.active = False
        self.retried = False               # a non-noise line landed inside the stall's grace window
        self._carry = ""

    def feed(self, text: str) -> None:
        lines = (self._carry + text).split("\n")
        self._carry = lines.pop()          # partial last line waits for the next read
        for line in lines:
            found = _LINE.match(line)
            if not found:
                continue
            at = _ts(found.group(1))
            if at is None:
                continue
            if found.group(2) == "ERROR" and _STALL_TEXT in line:
                msg = _MESSAGE.search(line)
                self.at, self.message, self.active = at, (msg.group(1).strip() if msg else ""), False
                self.retried = False
            elif self.at is not None and not self.active and not any(n in line for n in _NOISE):
                if (at - self.at).total_seconds() > GRACE_S or (self.retried and "GetChatMessage" in line):
                    self.active = True     # a chat request after the stall's own retry lines is a real retry
                else:
                    self.retried = True

    def read(self, path: Path) -> None:
        size = path.stat().st_size
        if size < self.offset:             # log replaced/truncated: start over
            self.__init__()
        with open(path, "rb") as fh:
            fh.seek(self.offset)
            while self.offset < size:
                data = fh.read(min(CHUNK, size - self.offset))
                if not data:
                    break
                self.offset += len(data)
                self.feed(data.decode("utf-8", "replace"))

    def stall(self, now: datetime, idle_s: float = 90) -> Stall | None:
        if self.at is None or self.active or (now - self.at).total_seconds() < idle_s:
            return None
        reset_at, _source = parse_reset(self.message, self.at)
        return Stall(self.at, self.message, reset_at)


def detect(text: str, now: datetime, idle_s: float = 90) -> Stall | None:
    """The stall `text` ends on, or None: the LAST stop-turn error with no later
    real activity (any line but noise), at least `idle_s` old."""
    scan = Scan()
    scan.feed(text if text.endswith("\n") else text + "\n")
    return scan.stall(now, idle_s)


def wait_seconds(stall: Stall, n: int, now: datetime) -> float:
    """Sleep before the relaunch. n = consecutive quick stalls so far (0 first).
    A stated reset wins (plus jitter, capped); else bounded exponential."""
    if stall.reset_at is not None:
        left = (stall.reset_at - now).total_seconds() + JITTER_S + 15 * n
        return max(MIN_WAIT_S, min(RESET_CAP_S, left))
    return min(CAP_S, BASE_S * 2 ** n)


def _kill_tree(pid: int) -> None:
    subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True, check=False,
                   creationflags=_NO_WINDOW)


def _count_path() -> Path:
    return Path(os.environ.get("LOCALAPPDATA", ".")) / "AgentFlow" / "devin-guard.count"


def _read_count() -> int:
    """Quick stalls in a row, carried across the relaunch in a small file."""
    try:
        n, at = _count_path().read_text(encoding="ascii").split()
        return int(n) if time.time() - float(at) < HEALTHY_S + CAP_S else 0
    except (OSError, ValueError):
        return 0


def _write_count(n: int) -> None:
    try:
        _count_path().parent.mkdir(parents=True, exist_ok=True)
        _count_path().write_text(f"{n} {time.time():.0f}", encoding="ascii")
    except OSError:
        pass


def run(argv: list[str], idle_s: float = 90, poll_s: float = 5, sleep=time.sleep,
        popen=subprocess.Popen) -> int:
    started = time.monotonic()
    spawned = time.time() - 5
    stalls = _read_count()
    child = popen(argv)
    scan, path, warned = Scan(), None, False
    try:
        while child.poll() is None:
            sleep(poll_s)
            try:
                if path is None:
                    path = find_log(child.pid, since=spawned)
                    if path is None:
                        if not warned and time.monotonic() - started >= NO_LOG_S:
                            warned = True
                            print(f"devin-guard: no log for pid {child.pid}", flush=True)
                        continue
                if path.stat().st_size < scan.offset:     # log replaced: look the file up again
                    path, scan = None, Scan()
                    continue
                newer = find_log(child.pid, since=spawned)
                if newer is not None and newer != path:
                    path, scan = newer, Scan()
                scan.read(path)
            except OSError:
                continue
            now = datetime.now(timezone.utc)
            stall = scan.stall(now, idle_s)
            if stall is None:
                continue
            if time.monotonic() - started >= HEALTHY_S:
                stalls = 0
            if stalls >= MAX_STALLS:
                print(f"devin-guard: {stalls} quick stalls in a row, giving up", flush=True)
                _kill_tree(child.pid)
                _write_count(stalls)
                sleep(CAP_S)
                return EXIT_GAVE_UP
            wait = wait_seconds(stall, stalls, now)
            print(f"devin-guard: stalled ({stall.message[:120] or 'inference error'}); "
                  f"ending pid {child.pid}, relaunch in {wait:.0f}s "
                  f"(stall #{stalls + 1})", flush=True)
            _kill_tree(child.pid)
            _write_count(stalls + 1)
            sleep(wait)
            return EXIT_RECOVERED
        if time.monotonic() - started >= HEALTHY_S:
            _write_count(0)
        return child.returncode
    except KeyboardInterrupt:
        child.wait()
        return 130
    finally:
        if child.poll() is None:
            _kill_tree(child.pid)


SAMPLE = ("Reached free model rate limit. Upgrade to Max for higher limits, or switch "
          "to a different model. Your limit will reset in 1 minute (at 15:24 UTC).")


def plan(message: str, stalls: int, now: datetime) -> list[str]:
    """Dry run: what the message parses to and the wait for each consecutive stall."""
    reset_at, source = parse_reset(message, now)
    shown = reset_at.strftime("%H:%M:%SZ") if reset_at else None
    out = [f"now={now:%H:%M:%S}Z reset_at={shown} source={source}"]
    for n in range(stalls):
        out.append(f"stall #{n + 1}: wait {wait_seconds(Stall(now, message, reset_at), n, now):.0f}s")
    out.append("no reset stated: " + ", ".join(
        f"{wait_seconds(Stall(now, '', None), n, now):.0f}s" for n in range(stalls)))
    return out


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="devin_guard")
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run")
    r.add_argument("--idle", type=float, default=90)
    r.add_argument("argv", nargs=argparse.REMAINDER)
    p = sub.add_parser("plan")
    p.add_argument("--message", default=SAMPLE)
    p.add_argument("--stalls", type=int, default=6)
    args = ap.parse_args(argv)
    if args.cmd == "plan":
        print("\n".join(plan(args.message, args.stalls, datetime.now(timezone.utc))))
        return 0
    cmd = args.argv[1:] if args.argv[:1] == ["--"] else args.argv
    if not cmd:
        ap.error("run needs a command after --")
    return run(cmd, idle_s=args.idle)


if __name__ == "__main__":
    sys.exit(main())
