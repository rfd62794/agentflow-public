"""Per-peer fastpath probe backoff (Pulse_Level_Hard_Stop 2.1).

A peer whose collective-serve is down costs a full probe timeout on every beat
that asks - and the pulse's doctor pass asks twice (collective_serve's probe
plus the peer rows' /status fetch). `state_dir/peer_health.json` remembers the
last probe result per peer URL:

    {"peers": {"http://100.x.y.z:8788": {"ok": false, "at": "<iso>",
                                         "since": "<iso>", "failures": 2,
                                         "reported": {"<site>": "<iso>"}}}}

`at` is the last probe; `since` is when the outage began (the first failure of
the streak, so the skip line can say "unreachable since ..." honestly). While
the last probe failed less than the peer's current backoff ago,
should_probe(url, now) is False and the caller prints the skip line instead of
paying another timeout. The window is [collective] peer_backoff_s (default
DEFAULT_BACKOFF_S), doubled per consecutive failure up to MAX_BACKOFF_S; a
successful probe resets the streak. peer_backoff_s <= 0 turns backoff off.

`reported` records, per emit path (`site`), when the skip line last went out:
the standing "unreachable since" row is a once-per-window doctor finding, not
one per beat. `report_backoff(url, now, site=...)` is the check-and-mark - one
load, one atomic write. A fresh `record` rewrites the entry, so the row re-arms
after every re-probe that fails again, and clears entirely on a recovery.

Only the pulse's checks consult this file - a hand-run `agentflow doctor` (or
the doctor MCP tool) probes for real, so the backoff file never hides a
recovery from a human who asked.

Writes go through mkstemp + os.replace like levels._save, so a killed pulse
never leaves a half-written file.
"""

from __future__ import annotations

import json
import os
import tempfile
from datetime import datetime, timedelta
from pathlib import Path

STATE_FILE = "peer_health.json"
DEFAULT_BACKOFF_S = 600.0      # [collective] peer_backoff_s when unset
MAX_BACKOFF_S = 3600.0         # the doubling cap


def _parse(value) -> datetime | None:
    try:
        return datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None


class PeerHealth:
    """The backoff ledger for one install's configured peers."""

    def __init__(self, settings, *, backoff_s: float | None = None):
        self.state_dir = getattr(settings, "state_dir", None)
        if backoff_s is None:
            conf = getattr(settings, "collective", None) or {}
            raw = conf.get("peer_backoff_s")
            try:
                # `raw or default` would be a bug here: 0 is the documented off
                backoff_s = DEFAULT_BACKOFF_S if raw is None else float(raw)
            except (TypeError, ValueError):
                backoff_s = DEFAULT_BACKOFF_S
        self._base = float(backoff_s)

    def _path(self) -> Path | None:
        if not self.state_dir:
            return None
        return Path(self.state_dir) / STATE_FILE

    def _load(self) -> dict:
        path = self._path()
        if path is None:
            return {}
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        peers = data.get("peers") if isinstance(data, dict) else None
        return dict(peers) if isinstance(peers, dict) else {}

    def _save(self, peers: dict) -> None:
        path = self._path()
        if path is None:
            return
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp = tempfile.mkstemp(dir=path.parent, suffix=".tmp")
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(json.dumps({"peers": peers}, indent=2,
                                        sort_keys=True) + "\n")
            os.replace(tmp, path)
        except OSError:
            pass          # the ledger is advisory; a failed write probes next time

    def _window_s(self, entry: dict) -> float:
        """The backoff this entry's streak earned: base, doubling per failure,
        capped at MAX_BACKOFF_S (600 -> 1200 -> 2400 -> 3600 at the default)."""
        try:
            failures = int(entry.get("failures") or 1)
        except (TypeError, ValueError):
            failures = 1
        return min(self._base * (2 ** max(0, failures - 1)), MAX_BACKOFF_S)

    def should_probe(self, url, now) -> bool:
        """False while the peer's last probe failed less than its backoff ago."""
        if self._base <= 0:
            return True                                   # backoff switched off
        entry = self._load().get(str(url).rstrip("/"))
        if not isinstance(entry, dict) or entry.get("ok", True):
            return True
        at = _parse(entry.get("at"))
        if at is None:
            return True
        try:
            age = (now - at).total_seconds()
        except TypeError:                                  # tz mix on an edited file
            return True
        return age >= self._window_s(entry)

    def record(self, url, ok: bool, now) -> None:
        """Note the probe result that just ran; callers never call this on a skip."""
        url = str(url).rstrip("/")
        peers = self._load()
        if ok:
            peers[url] = {"ok": True, "at": now.isoformat(timespec="seconds"),
                          "failures": 0}
        else:
            prev = peers.get(url) if isinstance(peers.get(url), dict) else {}
            try:
                failures = int(prev.get("failures") or 0) + 1
            except (TypeError, ValueError):
                failures = 1
            peers[url] = {"ok": False,
                          "at": now.isoformat(timespec="seconds"),
                          "since": str(prev.get("since")
                                       or now.isoformat(timespec="seconds")),
                          "failures": failures}
        self._save(peers)

    def report_backoff(self, url, now, *, site: str) -> bool:
        """Emit permit for the "unreachable since" row: True - and the emit is
        recorded - the first time `site` reports this peer inside the current
        window; False while that site's row for this window is already out.

        The mark is per site: doctor.checks drops fastpath_checks' copy of the
        peer row, so one shared mark would let that dropped copy silence the
        peer_status_checks row that actually surfaces in the findings."""
        url = str(url).rstrip("/")
        peers = self._load()
        entry = peers.get(url)
        if not isinstance(entry, dict) or entry.get("ok", True):
            return True                                # not backed off: nothing to dedup
        reported = entry.get("reported")
        reported = dict(reported) if isinstance(reported, dict) else {}
        at = _parse(entry.get("at"))
        last = _parse(reported.get(str(site)))
        if last is not None and at is not None:
            try:
                if last >= at:
                    return False
            except TypeError:                          # tz mix on an edited file
                pass
        reported[str(site)] = now.isoformat(timespec="seconds")
        entry["reported"] = reported
        self._save(peers)
        return True

    def next_probe(self, url) -> datetime | None:
        """When this peer's window re-opens; None when it is not backed off."""
        entry = self._load().get(str(url).rstrip("/"))
        at = _parse((entry or {}).get("at")) if isinstance(entry, dict) else None
        if at is None:
            return None
        return at + timedelta(seconds=self._window_s(entry))

    def backoff_note(self, url) -> str:
        """"unreachable since <iso> (next probe <iso>)" - the skip line's tail."""
        entry = self._load().get(str(url).rstrip("/"))
        entry = entry if isinstance(entry, dict) else {}
        since = str(entry.get("since") or entry.get("at") or "?")
        nxt = self.next_probe(url)
        stamp = nxt.isoformat(timespec="seconds") if nxt is not None else "?"
        return f"unreachable since {since} (next probe {stamp})"
