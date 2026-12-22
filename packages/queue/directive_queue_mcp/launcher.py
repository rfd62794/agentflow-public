"""A stable stdio launcher for the replaceable directive-queue MCP server child.
Only newline-delimited JSON-RPC is proxied; the module deliberately stays thin."""

from __future__ import annotations

import json
import os
import sys
import threading
import time
from collections import deque
from datetime import datetime, timezone
from pathlib import Path

from directive_queue_mcp import code_drift, launcher_state
from directive_queue_mcp.launcher_config import load_mcp_config, refresh_reader
from directive_queue_mcp.launcher_recovery import LauncherRecovery
from directive_queue_mcp.launcher_spawn import (  # noqa: F401
    CREATE_NO_WINDOW,
    SpawnedChild,
    default_spawn,
)

PROBE_PREFIX = "agentflow-launcher-probe-"


def _message(line: bytes):
    try:
        obj = json.loads(line.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None
    return obj if isinstance(obj, dict) else None


def _wire(obj: dict) -> bytes:
    return (json.dumps(obj, separators=(",", ":")) + "\n").encode("utf-8")


def _id_key(value) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def _canonical(value) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)


class _Slot:
    def __init__(self, proc, sha, started, purpose="active"):
        self.proc = proc
        self.sha = sha
        self.started = started
        self.purpose = purpose
        self.caps = None
        self.tools_hash = None
        self.reader = None


class Launcher(LauncherRecovery):
    """The proxy core. Every external effect is injectable for fakes-only tests."""

    def __init__(self, repo_dir, *, state_path=None, self_refresh=False,
                 check_interval_s=60, drain_timeout_s=30, quiet_s=2,
                 stable_s=30, fast_exit_s=10, max_fast_exits=3,
                 handshake_timeout_s=15, git=None, spawn=None, clock=None,
                 sleep=None, reread_refresh=None,
                 client_write=None, error_write=None, threaded=False):
        self.repo_dir = Path(repo_dir)
        self.state_path = Path(state_path) if state_path else None
        self.self_refresh = bool(self_refresh)
        self.refresh_at_start = self.self_refresh     # gates the drift clock
        self.reread_refresh = reread_refresh          # re-read at every drift check
        self.check_interval_s = float(check_interval_s)
        self.drain_timeout_s = float(drain_timeout_s)
        self.quiet_s = float(quiet_s)
        self.stable_s = float(stable_s)
        self.fast_exit_s = float(fast_exit_s)
        self.max_fast_exits = int(max_fast_exits)
        self.handshake_timeout_s = float(handshake_timeout_s)
        self.git = git or code_drift._git
        self.spawn = spawn or default_spawn
        self.clock = clock or time.monotonic
        self.sleep = sleep or time.sleep
        self.client_write = client_write or self._stdout_write
        self.error_write = error_write or (lambda text: sys.stderr.write(text + "\n"))
        self.threaded = threaded

        self.lock = threading.RLock()
        self.active: _Slot | None = None
        self.candidate: _Slot | None = None
        self.initialize_line = None
        self.initialize_id = None
        self.initialized_line = None
        self.inflight = {}
        self.buffered = deque()
        self.probes = {}
        self.probe_n = 0
        self.active_tools_hash = None
        self.swapping = False
        self.swap_target_sha = None
        self.drain_started = 0.0
        self.last_child_output_at = self.clock()
        self.closing = False
        self.stopping = False
        self.retry_respawn_after = None
        self.last_error = ""

        stored = launcher_state.read(self.state_path) if self.state_path else {}
        self.good_sha = stored.get("good_sha")
        self.pinned = bool(stored.get("pinned"))
        self.pinned_sha = stored.get("pinned_sha")
        self.fast_exits = int(stored.get("fast_exits") or 0)
        self.streak_sha = stored.get("streak_sha")    # the sha fast_exits counts
        self.swaps = int(stored.get("swaps") or 0)
        self.last_swap_at = stored.get("last_swap_at")
        self.launcher_sha = None

    @staticmethod
    def _stdout_write(line: bytes) -> None:
        sys.stdout.buffer.write(line)
        sys.stdout.buffer.flush()

    def argv(self) -> list[str]:
        return [sys.executable, "-m", "directive_queue_mcp.server"]

    def _disk_sha(self) -> str | None:
        code, out = self.git(self.repo_dir, "rev-parse", "HEAD")
        text = (out or "").strip()
        return text if code == 0 and text else None

    def _spawn_slot(self, sha, purpose) -> _Slot:
        return _Slot(self.spawn(self.argv()), sha, self.clock(), purpose)

    def _start_reader(self, slot: _Slot) -> None:
        if self.threaded and slot.reader is None:
            slot.reader = threading.Thread(target=self._reader, args=(slot,), daemon=True)
            slot.reader.start()

    def start(self):
        """Start the initial child at the checkout's current HEAD."""
        with self.lock:
            sha = self._disk_sha()
            self.launcher_sha = sha
            self.active = self._spawn_slot(sha, "active")
            self._start_reader(self.active)       # registered first: no EOF race
            self.last_child_output_at = self.clock()
            self._write_state()
            return self.active.proc

    def _reader(self, slot: _Slot) -> None:
        try:
            while True:
                line = slot.proc.stdout.readline()
                if not line:
                    break
                self.child_line(slot.proc, line)
        except (OSError, ValueError):
            pass
        self.child_eof(slot.proc)

    def run(self, client_in=None) -> None:
        """Proxy stdio until client EOF. The drift clock is the only extra thread."""
        client_in = client_in or sys.stdin.buffer
        self.start()
        watcher = None
        if self.threaded:
            watcher = threading.Thread(target=self._watch_loop, daemon=True)
            watcher.start()
        try:
            while True:
                line = client_in.readline()
                if not line:
                    break
                self.client_line(line)
        finally:
            self.client_eof()
            self.stopping = True
            if watcher is not None:
                watcher.join(timeout=1)

    def _watch_loop(self) -> None:
        next_check = 0.0
        while not self.stopping:
            now = self.clock()
            if self.refresh_at_start and now >= next_check:
                self.check_drift()
                next_check = now + self.check_interval_s
            self.tick()
            self.sleep(min(0.2, max(0.05, self.check_interval_s)))

    def _write_state(self) -> None:
        if not self.state_path:
            return
        child = self.active.proc if self.active is not None else None
        fields = {"pid": os.getpid(), "child_pid": getattr(child, "pid", None),
                  "child_sha": self.active.sha if self.active is not None else None,
                  "good_sha": self.good_sha, "pinned": self.pinned,
                  "pinned_sha": self.pinned_sha, "fast_exits": self.fast_exits,
                  "streak_sha": self.streak_sha,
                  "swaps": self.swaps, "last_swap_at": self.last_swap_at,
                  "launcher_sha": self.launcher_sha, "last_error": self.last_error}
        launcher_state.update(self.state_path, **fields)

    def _report(self, text: str) -> None:
        self.last_error = text
        try:
            self.error_write("queue MCP launcher: " + text)
        except Exception:                                                # noqa: BLE001
            pass
        self._write_state()

    @staticmethod
    def _write_child(slot: _Slot, line: bytes) -> None:
        slot.proc.stdin.write(line)
        slot.proc.stdin.flush()

    def _send_child(self, slot: _Slot, line: bytes) -> bool:
        try:
            self._write_child(slot, line)
            return True
        except (OSError, ValueError, BrokenPipeError):
            self.child_eof(slot.proc)
            return False

    def _send_client(self, line: bytes) -> None:
        try:
            self.client_write(line)
        except (OSError, ValueError, BrokenPipeError):
            self.closing = True

    def _send_probe(self, slot: _Slot, purpose: str) -> None:
        self.probe_n += 1
        probe_id = f"{PROBE_PREFIX}{self.probe_n}"
        self.probes[probe_id] = (purpose, slot)
        self._send_child(slot, _wire({"jsonrpc": "2.0", "id": probe_id,
                                      "method": "tools/list", "params": {}}))

    def _track_client_request(self, msg) -> None:
        if msg and msg.get("method") and "id" in msg:
            self.inflight[_id_key(msg.get("id"))] = msg.get("id")

    def _forward_client_line(self, line: bytes) -> None:
        if self.active is None:
            self.buffered.append(line)
            return
        self._track_client_request(_message(line))
        self._send_child(self.active, line)

    def client_line(self, line: bytes) -> None:
        """One newline-delimited client message; invalid JSON still proxies verbatim."""
        if not line.endswith(b"\n"):
            line += b"\n"
        with self.lock:
            if self.closing:
                return
            msg = _message(line)
            if msg and msg.get("method") == "initialize" and "id" in msg:
                self.initialize_line = line
                self.initialize_id = msg.get("id")
                self.initialized_line = None
            elif msg and msg.get("method") == "notifications/initialized":
                self.initialized_line = line
            if self.swapping or self.candidate is not None or self.active is None:
                self.buffered.append(line)
                return
            self._forward_client_line(line)
            if msg and msg.get("method") == "notifications/initialized" \
                    and self.self_refresh and self.active_tools_hash is None \
                    and self.active is not None:
                self._send_probe(self.active, "initial")

    def child_line(self, proc, line: bytes) -> None:
        """One child stdout line. Probe and replay traffic is consumed; the rest proxies."""
        if not line.endswith(b"\n"):
            line += b"\n"
        with self.lock:
            if self.active is not None and proc is self.active.proc:
                slot, candidate = self.active, False
            elif self.candidate is not None and proc is self.candidate.proc:
                slot, candidate = self.candidate, True
            else:
                return
            self.last_child_output_at = self.clock() if not candidate else self.last_child_output_at
            msg = _message(line)
            if msg and "id" in msg and isinstance(msg.get("id"), str) \
                    and msg["id"] in self.probes:
                purpose, probe_slot = self.probes.pop(msg["id"])
                if probe_slot is not slot:
                    return
                result = msg.get("result") if "result" in msg else None
                slot.tools_hash = _canonical(result)
                self._mark_good(slot)
                if purpose == "initial":
                    self.active_tools_hash = slot.tools_hash
                elif purpose == "candidate":
                    self._finalize_candidate()
                return
            if candidate:
                self._candidate_line(slot, msg)
                return
            if msg and self.initialize_id is not None and msg.get("id") == self.initialize_id \
                    and isinstance(msg.get("result"), dict):
                slot.caps = msg["result"].get("capabilities")
            if msg and "id" in msg and "method" not in msg:   # responses only
                key = _id_key(msg.get("id"))
                if key in self.inflight:
                    self.inflight.pop(key, None)
                    self._mark_good(slot)
            self._send_client(line)
            self._progress_swap()

    def _candidate_line(self, slot: _Slot, msg) -> None:
        """Consume the replacement child's replayed handshake, never forwarding it."""
        if not msg or self.initialize_id is None or msg.get("id") != self.initialize_id:
            return
        if "error" in msg or not isinstance(msg.get("result"), dict):
            self._abort_swap("the replayed initialize was rejected")
            return
        caps = msg["result"].get("capabilities")
        if self.active is not None and self.active.caps is not None and caps != self.active.caps:
            self._abort_swap("the new server's capabilities differ; keeping the old child")
            return
        slot.caps = caps
        if self.initialized_line is not None:
            self._send_child(slot, self.initialized_line)
        self._send_probe(slot, "candidate")

    def _mark_good(self, slot: _Slot) -> None:
        if slot.sha and self.good_sha != slot.sha:
            self.good_sha = slot.sha
            self._write_state()

    def check_drift(self) -> bool:
        """One drift check; True only when a swap is now in progress.

        [mcp].self_refresh is re-read first, so turning it off stops swaps on
        the next check (directive section 6); an unreadable value reads as off.
        """
        if self.reread_refresh is not None:
            try:
                refresh = bool(self.reread_refresh())
            except Exception:                                            # noqa: BLE001
                refresh = False
            with self.lock:
                self.self_refresh = refresh
        with self.lock:
            if not self.self_refresh or self.swapping or self.candidate is not None \
                    or self.retry_respawn_after is not None or self.active is None \
                    or not self.active.sha or not self._alive(self.active.proc):
                return False
            disk = self._disk_sha()
            if self.pinned:
                if disk and disk != self.pinned_sha:
                    self.pinned = False
                    self.pinned_sha = None
                    self.fast_exits = 0
                    self._write_state()
                else:
                    return False
            answer = code_drift.drift(self.repo_dir, self.active.sha, disk, git=self.git)
            if not answer or answer.get("reconnect") != "advised":
                return False
            self.swapping = True
            self.swap_target_sha = disk
            self.drain_started = self.clock()
            self._progress_swap()
            return True

    def tick(self) -> None:
        """Advance time-based work: drain timeouts, quiet periods and stable-child marks."""
        with self.lock:
            if self.active is not None and self.active.sha \
                    and self.clock() - self.active.started >= self.stable_s:
                self._mark_good(self.active)
            if self.retry_respawn_after is not None \
                    and self.clock() >= self.retry_respawn_after \
                    and self.candidate is None and self.active is not None:
                if self._alive(self.active.proc):
                    self.retry_respawn_after = None   # a live child settles the retry
                else:
                    sha = self._disk_sha() or self.active.sha
                    self.retry_respawn_after = None
                    self._start_candidate(sha, "respawn")
            if self.candidate is not None \
                    and self.clock() - self.candidate.started >= self.handshake_timeout_s:
                self._candidate_timed_out()
            self._progress_swap()

    def _progress_swap(self) -> None:
        if not self.swapping or self.candidate is not None or self.active is None:
            return
        now = self.clock()
        if self.inflight:
            if now - self.drain_started < self.drain_timeout_s:
                return
            self._error_inflight()
        if now - self.last_child_output_at < self.quiet_s:
            return
        if self.initialize_line is None or self.active.caps is None:
            self._abort_swap("the client handshake is incomplete; a replacement cannot be replayed")
            return
        self._start_candidate(self.swap_target_sha, "swap")

    def _error_inflight(self) -> None:
        for key in list(self.inflight):
            original = self.inflight.pop(key)
            self._send_client(_wire({"jsonrpc": "2.0", "id": original,
                                     "error": {"code": -32603,
                                               "message": "server restarted"}}))

    def _start_candidate(self, sha, purpose: str) -> None:
        if self.initialize_line is None:
            self._report("cannot start a replacement before initialize was seen")
            if purpose == "respawn":
                self._arm_respawn_retry()
            return
        if sha != self.streak_sha:          # a crash streak belongs to one sha
            self.fast_exits = 0
            self.streak_sha = sha
        try:
            slot = self._spawn_slot(sha, purpose)
        except Exception as exc:                                         # noqa: BLE001
            self._report(f"replacement server did not start: {exc}")
            if purpose == "swap":
                self._abort_swap(f"replacement server did not start: {exc}")
            elif purpose == "respawn":
                self._arm_respawn_retry()
            return
        self.candidate = slot
        self._start_reader(slot)                       # registered first: no EOF race
        if not self._send_child(slot, self.initialize_line):
            return

    def _finalize_candidate(self) -> None:
        slot = self.candidate
        if slot is None or self.active is None:
            return
        old = self.active
        changed = self.active_tools_hash is not None and slot.tools_hash is not None \
            and slot.tools_hash != self.active_tools_hash
        self.active = slot
        self.candidate = None
        reason = slot.purpose
        slot.purpose = "active"
        if slot.tools_hash is not None:
            self.active_tools_hash = slot.tools_hash
        try:
            old.proc.terminate()
        except Exception:                                                # noqa: BLE001
            pass
        self.swapping = False
        self.swap_target_sha = None
        self.retry_respawn_after = None            # a finished handshake settles the retry
        self.fast_exits = 0                          # a successful handshake breaks the streak
        if self.pinned_sha and slot.sha == self.pinned_sha:
            self.pinned = False
            self.pinned_sha = None
        if reason == "swap":
            self.swaps += 1
            self.last_swap_at = datetime.now(timezone.utc).isoformat()
            caps = slot.caps if isinstance(slot.caps, dict) else {}
            if changed and isinstance(caps.get("tools"), dict) \
                    and caps["tools"].get("listChanged"):
                self._send_client(_wire({"jsonrpc": "2.0",
                                         "method": "notifications/tools/list_changed"}))
            if isinstance(caps.get("resources"), dict) and caps["resources"].get("listChanged"):
                self._send_client(_wire({"jsonrpc": "2.0",
                                         "method": "notifications/resources/list_changed"}))
        self._write_state()
        while self.buffered:
            self._forward_client_line(self.buffered.popleft())

    def client_eof(self) -> None:
        """Client stdin closed: the proxy and every owned child end with it."""
        with self.lock:
            if self.closing:
                return
            self.closing = True
            for slot in (self.active, self.candidate):
                if slot is None:
                    continue
                try:
                    slot.proc.terminate()
                except Exception:                                        # noqa: BLE001
                    pass
            self._write_state()


def main() -> None:
    repo = Path(__file__).resolve().parents[3]
    conf = load_mcp_config()
    state_path = launcher_state.path(conf["state_dir"]) if conf["state_dir"] else None
    proxy = Launcher(repo, state_path=state_path,
                     self_refresh=conf["self_refresh"],
                     check_interval_s=conf["check_interval_s"],
                     drain_timeout_s=conf["drain_timeout_s"],
                     handshake_timeout_s=conf["handshake_timeout_s"],
                     reread_refresh=refresh_reader(conf["config_path"]), threaded=True)
    for warning in conf["warnings"]:
        proxy._report(warning)                       # recorded in state, never an exit
    proxy.run()


if __name__ == "__main__":
    main()
