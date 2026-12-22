"""mailbox_replog: the replicator's on-disk round log (Mailbox_Lag_And_Health_Directive).

The hub runs under pythonw (no stdout) and replicate_loop's only output was a
print(), so what a round did was recorded nowhere. make_sink writes each line,
timestamped, into <state_dir>/mailbox-replicate.log through a rotating handler,
and replicate_loop uses it as its default sink.
"""

import json
import re
from types import SimpleNamespace

import pytest

from agentflow_loop import mailbox_replicate as mrep
from agentflow_loop import mailbox_replog


def test_replog_rotates_and_prefixes_time(tmp_path):
    """Past maxBytes the log rotates into at most 4 files (live + 3 backups),
    every line carrying its timestamp."""
    sink = mailbox_replog.make_sink(tmp_path)
    line = "replicate: " + "x" * 400
    for _ in range(4200):                                    # ~1.8 MB: all 3 backups fill
        sink(line)
    files = sorted(tmp_path.glob("mailbox-replicate.log*"))
    assert len(files) == 4
    body = (tmp_path / "mailbox-replicate.log").read_text(encoding="utf-8")
    assert body and all(re.match(r"\d{4}-\d{2}-\d{2} ", ln) for ln in body.splitlines())


class _Hub:
    """The minimum a replicator talks to (test_mailbox_window's shape)."""

    install = "fake-hub"
    keep = 5

    def __init__(self):
        self._msgs = []

    def messages(self):
        return list(self._msgs)

    def members(self):
        return {}

    def admit(self, rec, repo=None):
        self._msgs.append(dict(rec))
        return rec, True


class _Branch:
    def __init__(self, files):
        self._files = {p: list(rs) for p, rs in files.items()}

    def fetch(self):
        return "tip"

    def files(self, tip=None):
        return sorted(self._files)

    def read(self, path, tip):
        return "".join(json.dumps(r, sort_keys=True) + "\n"
                       for r in self._files.get(path, []))

    def append_many(self, writes, message):
        for path, recs in writes.items():
            self._files.setdefault(path, []).extend(recs)


def test_replicate_loop_uses_file_sink_by_default(tmp_path, monkeypatch):
    """One iteration: the round line lands in the rotating log - and an
    old-dated admission is counted in the line's admitted_old field."""
    rec = {"mid": "m-old", "from": "x", "to": "devin", "text": "hi",
           "at": "2026-10-01T10:00:00+00:00"}                  # mid-less: minted at admit
    branch = _Branch({"relay/x.outbox.jsonl": [rec]})
    # Patch mrep.time (the module's own handle) - patching time.sleep itself is
    # process-global: under xdist an unrelated thread's sleep would eat the
    # StopIteration, and the KeyboardInterrupt variant below killed worker gw10.
    monkeypatch.setattr(
        mrep, "time",
        SimpleNamespace(
            sleep=lambda s: (_ for _ in ()).throw(StopIteration())))
    with pytest.raises(StopIteration):
        mrep.replicate_loop(_Hub(), branch, tmp_path / "state", every=1)
    body = (tmp_path / "state" / "mailbox-replicate.log").read_text(encoding="utf-8")
    assert "replicate: 1 in, 0 out, 0 skipped, admitted_old=1" in body


def test_replicate_loop_logs_a_heartbeat_on_the_tenth_quiet_round(tmp_path, monkeypatch):
    """A quiet hub still shows a heartbeat: all-zero rounds log every 10th."""
    branch = _Branch({})
    calls = {"n": 0}

    def sleepy(_):
        calls["n"] += 1
        if calls["n"] >= 10:
            raise KeyboardInterrupt                          # out of the loop cleanly

    monkeypatch.setattr(mrep, "time", SimpleNamespace(sleep=sleepy))
    with pytest.raises(KeyboardInterrupt):
        mrep.replicate_loop(_Hub(), branch, tmp_path / "state", every=1)
    body = (tmp_path / "state" / "mailbox-replicate.log").read_text(encoding="utf-8")
    assert "replicate: 0 in, 0 out, 0 skipped, admitted_old=0" in body
    assert body.count("replicate: 0 in") == 1                 # rounds 1-9 stayed quiet
