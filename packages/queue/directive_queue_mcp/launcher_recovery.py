"""The queue-MCP launcher's failure policy: back-off, crash streaks and the pin.

Split out of launcher.py so the proxy core stays under the size ratchet.
LauncherRecovery is a mixin for Launcher and runs only inside it: it relies on
the Launcher's lock, slots (active, candidate), swap fields, the fast-exit
streak (fast_exits, streak_sha) and its _report, _start_candidate,
_forward_client_line, _error_inflight, _disk_sha and _write_state helpers.
"""

from __future__ import annotations


class LauncherRecovery:
    """Child-death handling. Every method runs under Launcher.lock."""

    def _arm_respawn_retry(self) -> None:
        """Bounded back-off for a dead child; the tick fires one retry."""
        delay = min(30.0, 2.0 ** max(1, self.fast_exits))
        self.retry_respawn_after = self.clock() + delay

    def _schedule_candidate_retry(self, reason: str) -> None:
        """Nothing live to fall back to: retry the disk sha on bounded
        back-off, with the failure recorded for doctor through last_error and
        fast_exits - never a hot respawn on the next tick."""
        self.swapping = False
        self.swap_target_sha = None
        self._arm_respawn_retry()
        self._report(reason)

    def _candidate_timed_out(self) -> None:
        """The replacement never finished its handshake. Counted like a fast
        exit - killed and recorded - then the same convergence: pin when a
        live old child remains, bounded back-off when it does not."""
        slot = self.candidate
        if slot is None:
            return
        self.candidate = None
        self.fast_exits += 1
        try:
            slot.proc.terminate()
        except Exception:                                                # noqa: BLE001
            pass
        if slot.purpose == "swap" and self.active is not None \
                and self._alive(self.active.proc):
            if self.fast_exits >= self.max_fast_exits:
                self._pin_current_target()
            else:
                self._abort_swap("the replacement child did not answer the "
                                 "handshake in time")
            return
        self._schedule_candidate_retry(
            "the replacement child did not answer the handshake in time; "
            "retrying the disk sha with back-off")

    def _abort_swap(self, reason: str) -> None:
        candidate = self.candidate
        respawn = candidate is not None and candidate.purpose == "respawn"
        self.candidate = None
        self.swapping = False
        self.swap_target_sha = None
        if candidate is not None:
            try:
                candidate.proc.terminate()
            except Exception:                                            # noqa: BLE001
                pass
        self._report(reason)
        if respawn:
            self._arm_respawn_retry()
        while self.buffered and self.active is not None and not respawn:
            self._forward_client_line(self.buffered.popleft())

    def _pin_current_target(self) -> None:
        self.pinned = True
        self.pinned_sha = self.swap_target_sha
        self.candidate = None
        self.swapping = False
        self.swap_target_sha = None
        self._report(f"the new code at {str(self.pinned_sha)[:7]} crashed "
                     f"{self.fast_exits} times on start; keeping the old child")
        while self.buffered and self.active is not None:
            self._forward_client_line(self.buffered.popleft())
        self._write_state()

    @staticmethod
    def _alive(proc) -> bool:
        try:
            return proc.poll() is None
        except Exception:                                                # noqa: BLE001
            return True

    def child_eof(self, proc) -> None:
        """A child stdout EOF. Old-child deaths respawn; candidate deaths enforce the pin."""
        with self.lock:
            if self.candidate is not None and proc is self.candidate.proc:
                slot = self.candidate
                self.candidate = None
                fast = self.clock() - slot.started < self.fast_exit_s
                # Any pre-handshake exit counts toward the pin streak, not just
                # fast ones: a sha that dies mid-handshake every time still
                # converges on pin instead of aborting a swap per drift check.
                self.fast_exits += 1
                if slot.purpose == "swap" and self.active is not None and self._alive(self.active.proc):
                    if self.fast_exits >= self.max_fast_exits:
                        self._pin_current_target()
                    elif fast:
                        self._start_candidate(self.swap_target_sha, "swap")
                    else:
                        self._abort_swap("the replacement child exited during the handshake")
                elif slot.purpose == "swap":
                    # The old child is already dead: nothing to pin to, and a
                    # `swapping` left set would respawn the crash-looping target
                    # every tick. Back off like a respawn instead (spec 2:
                    # "the launcher retries the disk sha with back-off").
                    self._schedule_candidate_retry(
                        "the swap target exited with the old child already dead; "
                        "retrying the disk sha with back-off")
                elif slot.purpose == "respawn" and self.active is not None:
                    self._schedule_candidate_retry(
                        "the replacement child exited; retrying with back-off")
                return
            if self.active is None or proc is not self.active.proc or self.closing:
                return
            self._error_inflight()
            if self.candidate is not None:
                return
            # An armed back-off owns the next respawn; a repeat EOF (e.g. a
            # broken-pipe client send) must not bypass it.
            if self.initialize_line is not None and self.retry_respawn_after is None:
                self._start_candidate(self._disk_sha() or self.active.sha, "respawn")
