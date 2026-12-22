"""The replicator's window guard (Mailbox_Relay_Churn_Directive): a hub that keeps only
its newest `keep` messages must never re-admit relay lines older than its oldest kept
`at` - each admit mints a fresh hub id, evicts a newer message, and repeats every round.
Fake hub (messages/admit/members) and fake branch ({path: [records]}), the shapes the
existing relay tests use."""

import json

from agentflow_loop import mailbox_replicate as mr
from agentflow_loop import mailbox_window as mw

AT_OLD = "2026-09-24T10:00:00+00:00"
AT_KEPT = "2026-10-09T10:00:00+00:00"
AT_NEW = "2026-10-10T10:00:00+00:00"


def _rec(mid, at):
    return {"mid": mid, "at": at, "from": "x", "to": "devin", "text": f"text {mid}"}


class FakeHub:
    """The minimum a replicator talks to; `admitted` records every call."""

    install = "fake-hub"

    def __init__(self, msgs=(), keep=2000):
        self._msgs = list(msgs)
        self.keep = keep          # a hub only has a window once the store filled it
        self.admitted = []

    def messages(self):
        return list(self._msgs)

    def members(self):
        return {}

    def admit(self, rec, repo=None):
        self.admitted.append(rec)
        self._msgs.append(dict(rec))
        return rec, True


class FakeBranch:
    """The relay branch in memory; appended writes land in the same map."""

    def __init__(self, files):
        self._files = {p: list(rs) for p, rs in files.items()}
        self.appended = []

    def fetch(self):
        return "tip"

    def files(self, tip=None):
        return sorted(self._files)

    def read(self, path, tip):
        return "".join(json.dumps(r, sort_keys=True) + "\n"
                       for r in self._files.get(path, []))

    def append_many(self, writes, message):
        self.appended.append((writes, message))
        for path, recs in writes.items():
            self._files.setdefault(path, []).extend(recs)


def test_window_floor_is_the_oldest_at_and_empty_means_no_floor():
    assert mw.window_floor([]) == ""
    assert mw.window_floor([{"at": ""}, {"text": "no at"}]) == ""
    assert mw.window_floor([{"at": AT_KEPT}, {"at": AT_NEW}, {"at": ""}]) == AT_KEPT


def test_in_window_only_excludes_records_older_than_the_floor():
    assert mw.in_window({"at": AT_OLD}, AT_KEPT) is False
    assert mw.in_window({"at": AT_KEPT}, AT_KEPT) is True      # the floor itself stays
    assert mw.in_window({"at": AT_NEW}, AT_KEPT) is True
    assert mw.in_window({"at": ""}, AT_KEPT) is True           # no at is never stale
    assert mw.in_window({"at": AT_OLD}, "") is True            # no floor keeps all


def test_an_old_relay_record_never_reaches_admit_and_is_remembered(tmp_path):
    """The churn itself: a line older than the hub's oldest kept `at` is skipped
    without calling admit, lands in the refused file, and is not counted `skipped`
    (that counter is the hub's own refusals)."""
    hub = FakeHub([_rec("mid-kept", AT_KEPT)], keep=1)     # full: the window exists
    branch = FakeBranch({"relay/x.outbox.jsonl": [
        _rec("mid-old", AT_OLD), _rec("mid-new", AT_NEW)]})
    refused_file = tmp_path / "refused.json"
    got = mr.replicate_once(hub, branch, refused_file=refused_file)
    assert [r["mid"] for r in hub.admitted] == ["mid-new"]
    assert (got["ingested"], got["skipped"]) == (1, 0)
    assert "mid-old" in json.loads(refused_file.read_text(encoding="utf-8"))


def test_a_new_record_is_admitted_once_and_a_second_round_nothing(tmp_path):
    hub = FakeHub([_rec("mid-kept", AT_KEPT)])
    branch = FakeBranch({"relay/x.outbox.jsonl": [_rec("mid-new", AT_NEW)]})
    refused_file = tmp_path / "refused.json"
    first = mr.replicate_once(hub, branch, refused_file=refused_file)
    assert first["ingested"] == 1
    again = mr.replicate_once(hub, branch, refused_file=refused_file)
    assert (again["ingested"], again["published"], again["skipped"]) == (0, 0, 0)
    assert len(hub.admitted) == 1                       # idempotent: nothing admitted twice


def _at(n):
    return f"2026-10-0{n}T10:00:00+00:00"


def test_relay_floor_is_the_keep_th_newest_at_and_empty_when_short():
    recs = [_rec(f"m{n}", _at(n)) for n in (3, 1, 5, 2, 4)]
    assert mw.relay_floor(recs, 3) == _at(3)               # newest three: 5, 4, 3
    assert mw.relay_floor(recs, 5) == _at(1)
    assert mw.relay_floor(recs, 6) == ""                   # fewer than keep: no floor
    assert mw.relay_floor([{"mid": "x"}, _rec("m1", _at(1))], 2) == ""  # no-at ignored


def test_the_floor_is_bounded_by_count_not_only_the_hubs_oldest_at(tmp_path):
    """The rotation: relay holds 5 records, keep is 3, the hub holds 1, 4, 5 so its
    oldest `at` (1) would excuse re-admitting 2 and 3 - and the trim would then evict
    other in-window mail forever. Only the newest `keep` relay records may be admitted."""
    hub = FakeHub([_rec("m1", _at(1)), _rec("m4", _at(4)), _rec("m5", _at(5))], keep=3)
    branch = FakeBranch({"relay/x.outbox.jsonl": [_rec(f"m{n}", _at(n)) for n in range(1, 6)]})
    refused_file = tmp_path / "refused.json"
    mr.replicate_once(hub, branch, refused_file=refused_file)
    assert [r["mid"] for r in hub.admitted] == ["m3"]       # m2 is below the 3rd newest
    assert "m2" in json.loads(refused_file.read_text(encoding="utf-8"))
