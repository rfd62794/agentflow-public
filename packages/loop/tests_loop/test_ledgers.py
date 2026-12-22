"""The ledger registry (Ledger_Registry_And_Schema_Version_Directive): the
LEDGERS inventory covers every .jsonl writer under packages/, append() stamps
v + ts without overwriting a caller's ts, status() feeds doctor's `ledgers:`
block, and the five migrated writers keep their shapes plus `v`.
"""

import dataclasses
import json
import re
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from agentflow_loop import ledgers

NOW = datetime(2026, 10, 10, 12, 0, 0).astimezone()

PACKAGES = Path(__file__).resolve().parents[2]

_JSONL_LITERAL = re.compile(r"""['"]([A-Za-z0-9_*.<>/-]+\.jsonl)['"]""")

#: .jsonl files a writer produces that have no fixed relpath under state_dir -
#: the registry cannot name them, and each entry says why.
EXCLUDED = {
    "mailbox.jsonl": "[mailbox] store is a configured path, not a state_dir relpath",
    "events.jsonl": "entities/<entity>/events.jsonl - per-entity projection of "
                    "entities-audit.jsonl, no fixed relpath",
    "pending_signals.jsonl": "entities/<entity>/pending_signals.jsonl - "
                             "per-entity, no fixed relpath",
    "overseer-cycles.jsonl": "entities/<entity>/ legacy scratch file, "
                             "per-entity and pre-migration",
    "requests.jsonl": "verify/requests.jsonl lives on the mailbox relay branch, "
                      "not this machine's state_dir",
    "cloud-stop.jsonl": "verify/cloud-stop.jsonl lives on the mailbox relay "
                        "branch, not this machine's state_dir",
    ".inbox.jsonl": "mailbox relay branch suffix, not a state_dir file",
    ".outbox.jsonl": "mailbox relay branch suffix, not a state_dir file",
    "backfill.jsonl": "cloud_cost import-backfill output under ~/.agentflow/cloud-cost/ "
                      "(a detail store outside state_dir); its ledger rows go through "
                      "usage_ledger_io",
    "*.jsonl": "glob over Claude transcript files, not a ledger",
    "agent-*.jsonl": "glob over Claude subagent transcripts, not a ledger",
    "cases.jsonl": "docs/evals/role_cases fixture inside the repo, not state",
    "verdicts.template.jsonl": "blind_grade's grader worksheet artifact in the "
                              "report out dir, not a state ledger",
    "units.jsonl": "test_runs/<run_id>/units.jsonl - staged_runner's per-run unit "
                   "record, no fixed relpath",
}


def _source_jsonl_literals():
    """Every quoted *.jsonl filename literal in non-test package source -
    f-string templates (braces) skipped as dynamic names."""
    found = {}
    for path in PACKAGES.rglob("*.py"):
        parts = set(path.parts)
        if any(part.startswith("test") for part in parts):
            continue
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for literal in _JSONL_LITERAL.findall(text):
            if "{" in literal:
                continue                                    # a dynamic name
            found.setdefault(literal.rsplit("/", 1)[-1], path)
    return found


# --- the registry -------------------------------------------------------------


def test_registry_complete():
    """Every .jsonl file a packages/ writer names is either a registry entry or
    a justified exclusion; every registry entry names a real ledger file."""
    registered = {Path(entry.relpath).name for entry in ledgers.LEDGERS}
    literals = _source_jsonl_literals()
    unknown = sorted(name for name in literals
                     if name not in registered and name not in EXCLUDED)
    assert not unknown, \
        f"unregistered .jsonl writers: {[(n, str(literals[n])) for n in unknown]}"
    missing = [entry.relpath for entry in ledgers.LEDGERS
               if Path(entry.relpath).name not in literals]
    assert not missing, f"registry entries no writer produces: {missing}"
    names = [entry.name for entry in ledgers.LEDGERS]
    assert len(names) == len(set(names))
    assert all(entry.relpath.endswith(".jsonl")
               and entry.name == entry.relpath[:-len(".jsonl")]
               and isinstance(entry.schema_version, int) and entry.schema_version >= 1
               for entry in ledgers.LEDGERS)


def test_overseer_events_is_registered_with_retention_and_a_cap():
    """The registry's one rotating-big ledger: a 7-day retention plus a byte
    cap under doctor's 50 MB warn, so a janitor rotation clears the row."""
    entry = ledgers.ledger("overseer_events")
    assert entry.retention_days == 7
    assert 0 < entry.max_bytes < ledgers.SIZE_WARN


# --- append -------------------------------------------------------------------


def test_append_contract(tmp_path):
    row = ledgers.append(tmp_path, "sessions",
                         {"event": "begin", "at": "x"}, now=NOW)
    assert row["v"] == 1
    assert row["ts"] == NOW.isoformat(timespec="seconds")
    rec, = (tmp_path / "sessions.jsonl").read_text(encoding="utf-8").splitlines()
    assert json.loads(rec) == row
    # a caller-stamped ts (and a caller-stamped v) wins the merge
    row = ledgers.append(tmp_path, "sessions",
                         {"event": "beat", "ts": "2001-01-01T00:00:00",
                          "v": 9}, now=NOW)
    assert row["ts"] == "2001-01-01T00:00:00" and row["v"] == 9
    # never raises: a file where the dir must be, an unserializable record
    blocker = tmp_path / "blocker"
    blocker.write_text("x")
    assert ledgers.append(blocker / "inside", "sessions", {"a": 1}) is None
    assert ledgers.append(tmp_path, "sessions", {"bad": object()}) is None
    # an unknown name is a caller bug - loud, not a silent write
    with pytest.raises(KeyError):
        ledgers.append(tmp_path, "no-such-ledger", {"a": 1})


def test_append_path_uses_the_sidecar_lock_and_the_lock_excludes_a_second_writer(tmp_path):
    """The rotation contract's primitive: append_path funnels through
    locked(path), and a second lock acquisition times out while the first is held."""
    path = tmp_path / "sessions.jsonl"
    row = ledgers.append_path(path, "sessions", {"event": "beat"}, now=NOW)
    assert row is not None and path.with_name("sessions.jsonl.lock").exists()
    with ledgers.locked(path, timeout=0.2):
        with pytest.raises(TimeoutError):
            with ledgers.locked(path, timeout=0.2):
                pass


def test_read_skips_malformed_then_raises_at_the_cap(tmp_path):
    path = tmp_path / "sessions.jsonl"
    path.write_text('{"a": 1}\nnot json\n{"b": 2}\n', encoding="utf-8")
    recs, bad = ledgers.read(tmp_path, "sessions")
    assert recs == [{"a": 1}, {"b": 2}] and bad == 1
    assert ledgers.read(tmp_path / "gone", "sessions") == ([], 0)
    assert ledgers.MALFORMED_MAX == __import__(
        "agentflow_loop.eval_run", fromlist=["x"]).LEDGER_MALFORMED_MAX
    path.write_text("\n".join(["{}"] + ["bad"] * (ledgers.MALFORMED_MAX + 1)))
    with pytest.raises(ledgers.LedgerError):
        ledgers.read(tmp_path, "sessions")


# --- status -------------------------------------------------------------------


def _write(path, *lines):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def test_status(tmp_path):
    old = (NOW - timedelta(days=40)).isoformat(timespec="seconds")
    recent = (NOW - timedelta(days=1)).isoformat(timespec="seconds")
    _write(tmp_path / "beat-ledger.jsonl",
           json.dumps({"v": 1, "ts": old, "kind": "other"}),
           json.dumps({"ts": recent, "kind": "mail"}),        # no v
           "not json")
    rows = {r["name"]: r for r in ledgers.status(tmp_path, NOW)}
    assert len(rows) == len(ledgers.LEDGERS)
    row = rows["beat-ledger"]
    assert row["exists"] and row["bytes"] > 0 and row["lines"] == 3
    assert row["oldest_ts"].startswith(old[:10])
    assert row["newest_ts"].startswith(recent[:10])
    assert row["unversioned"] == 2 and row["unversioned_share"] == pytest.approx(2 / 3)
    assert row["retention_days"] == 30 and row["overdue"] is True
    empty = rows["sessions"]
    assert empty["exists"] is False and empty["lines"] == 0
    assert empty["unversioned_share"] == 0.0 and empty["overdue"] is False


def _patched_cap(monkeypatch, cap: int) -> None:
    """overseer_events' real registry entry with a shrunken max_bytes, so a
    test can cross the cap with a small file."""
    monkeypatch.setattr(ledgers, "LEDGERS", tuple(
        dataclasses.replace(entry, max_bytes=cap)
        if entry.name == "overseer_events" else entry
        for entry in ledgers.LEDGERS))


def test_status_flags_a_ledger_over_its_byte_cap(tmp_path, monkeypatch):
    """Fresh lines cannot hide an over-cap file: the byte rule alone flips
    over_cap and overdue while the age rule stays silent - over_cap keeps
    the two causes distinguishable."""
    _patched_cap(monkeypatch, 100)
    recent = (NOW - timedelta(days=1)).isoformat(timespec="seconds")
    _write(tmp_path / "overseer_events.jsonl",
           json.dumps({"v": 1, "ts": recent, "kind": "event"}),
           json.dumps({"v": 1, "ts": recent, "kind": "event", "pad": "x" * 200}))
    row = {r["name"]: r
           for r in ledgers.status(tmp_path, NOW)}["overseer_events"]
    assert row["bytes"] > 100 and row["max_bytes"] == 100
    assert row["over_cap"] is True and row["overdue"] is True
    assert row["age_overdue"] is False


def test_status_age_overdue_does_not_set_over_cap(tmp_path):
    """An old file under the byte cap is overdue by age alone - over_cap
    stays false, so doctor and the janitor name the real cause."""
    old = (NOW - timedelta(days=10)).isoformat(timespec="seconds")
    _write(tmp_path / "overseer_events.jsonl",
           json.dumps({"v": 1, "ts": old, "kind": "event"}))
    row = {r["name"]: r
           for r in ledgers.status(tmp_path, NOW)}["overseer_events"]
    assert row["bytes"] < ledgers.ledger("overseer_events").max_bytes
    assert row["age_overdue"] is True and row["overdue"] is True
    assert row["over_cap"] is False


def test_a_ledger_without_max_bytes_never_reports_over_cap(tmp_path):
    """sessions registers no cap: the file can grow large without over_cap
    ever firing, and no retention_days means no age rule either."""
    recent = (NOW - timedelta(days=1)).isoformat(timespec="seconds")
    _write(tmp_path / "sessions.jsonl",
           *[json.dumps({"v": 1, "ts": recent, "event": "beat",
                         "pad": "x" * 1000})] * 300)
    row = {r["name"]: r for r in ledgers.status(tmp_path, NOW)}["sessions"]
    assert row["bytes"] > 300_000 and row["max_bytes"] is None
    assert row["over_cap"] is False and row["overdue"] is False


# --- the migrated writers -----------------------------------------------------


def test_migrated_writers(tmp_path):
    from agentflow_loop import (beat_ledger, death_classifier, ledger,
                                session_ledger)
    # beat-ledger: record() appends through the registry and still rotates
    old = (NOW - timedelta(days=40)).isoformat(timespec="seconds")
    _write(tmp_path / "beat-ledger.jsonl",
           json.dumps({"ts": old, "kind": "other"}))
    beat_ledger.record(tmp_path, "action", source="beat", model_turn=False,
                       now=NOW)
    recs = [json.loads(l) for l in
            (tmp_path / "beat-ledger.jsonl").read_text().splitlines()]
    assert [r["kind"] for r in recs] == ["action"]           # rotated, stamped
    assert recs[0]["v"] == 1 and recs[0]["ts"].startswith(NOW.date().isoformat())
    # sessions: _append gains v (and the envelope ts), callers' fields intact
    rec = session_ledger._append(tmp_path, {"event": "beat", "session_id": "S",
                                            "at": NOW.isoformat()})
    assert rec["v"] == 1 and rec["event"] == "beat"
    on_disk = json.loads((tmp_path / "sessions.jsonl").read_text().splitlines()[0])
    assert on_disk == rec
    # LocalLedger: empty entry still returns False, a write returns True + v
    ll = ledger.LocalLedger(SimpleNamespace(ledger_file=tmp_path / "ledger.jsonl"))
    assert ll.record(None) is False
    assert ll.record({"model": "m", "task": "t"}) is True
    written = json.loads((tmp_path / "ledger.jsonl").read_text().splitlines()[0])
    assert written["v"] == 1 and written["model"] == "m" and "ts" in written
    # the deaths writer: both files get v, keyed fields unchanged
    sig = death_classifier.SIGNATURES[0]
    pol = death_classifier.action_for(sig)
    logdir = tmp_path / "dispatch_logs"
    rec = death_classifier.record_death(logdir / "death_events.jsonl",
                                        repo="R", directive="D.md",
                                        signature=sig, policy=pol,
                                        at=NOW)
    assert rec["v"] == 1 and rec["signature"] == sig.name
    written = json.loads(
        (logdir / "death_events.jsonl").read_text().splitlines()[0])
    assert written == rec
    rec = death_classifier.record_unknown(logdir / "unknown_signatures.jsonl",
                                          repo="R", directive="D.md",
                                          diagnosis="wedged", log_tail="t",
                                          facts={}, at=NOW)
    assert rec["v"] == 1 and rec["diagnosis"] == "wedged"
    # propel._outcome: one v-stamped line on propel_outcomes.jsonl
    from agentflow_loop import propel
    srec = {"agent": "devin", "queued_at": (NOW - timedelta(minutes=5)).isoformat()}
    propel._outcome(SimpleNamespace(state_dir=tmp_path), "R",
                    SimpleNamespace(id="M1.1", kind="fix", size="S"),
                    srec, "merged", NOW)
    written = json.loads(
        (tmp_path / "propel_outcomes.jsonl").read_text().splitlines()[0])
    assert written["v"] == 1 and written["result"] == "merged"
    assert written["step"] == "M1.1" and written["minutes"] == 5


# --- doctor -------------------------------------------------------------------


def test_doctor_block(tmp_path):
    old = (NOW - timedelta(days=40)).isoformat(timespec="seconds")
    _write(tmp_path / "beat-ledger.jsonl",
           json.dumps({"v": 1, "ts": old, "kind": "other"}))       # overdue
    _write(tmp_path / "sessions.jsonl",
           *([json.dumps({"event": "beat"})] +                  # 5% unv: ok
             [json.dumps({"v": 1, "event": "end"})] * 19))
    _write(tmp_path / "propel_outcomes.jsonl",
           *([json.dumps({"at": NOW.isoformat()})] * 8 +         # 89% unv
             [json.dumps({"v": 1, "at": NOW.isoformat()})]))
    big = tmp_path / "timings.jsonl"                                  # >50 MB
    big.write_bytes(b'{"v":1,"ts":"x"}\n' * 10)
    with big.open("ab") as fh:
        fh.write(b"x" * (ledgers.SIZE_WARN + 1))
    rows = ledgers.doctor_checks(SimpleNamespace(state_dir=tmp_path), now=NOW)
    assert len(rows) == len(ledgers.LEDGERS)
    by_name = {m.split(":", 2)[1].strip(): (ok, m) for ok, m in rows}
    assert all(m.startswith("ledgers: ") for _, m in rows)
    assert by_name["beat-ledger"][0] is False
    assert "retention" in by_name["beat-ledger"][1]
    assert by_name["timings"][0] is False
    assert "50 MB" in by_name["timings"][1]
    assert by_name["propel_outcomes"][0] is False
    assert "schema v" in by_name["propel_outcomes"][1]
    assert by_name["sessions"][0] is True                    # 5% unversioned: ok
    clean = [m for ok, m in by_name.values() if ok and "unversioned" in m]
    assert clean                                            # healthy rows render


def test_doctor_checks_names_the_rotation_cap(tmp_path, monkeypatch):
    """An over-cap row's doctor note names the cap in MB - a cause distinct
    from 'over 50 MB' and from the retention note - and names the janitor
    gate that would keep it from ever rotating on an unconfigured install."""
    _patched_cap(monkeypatch, 1024 * 1024)
    recent = (NOW - timedelta(days=1)).isoformat(timespec="seconds")
    _write(tmp_path / "overseer_events.jsonl",
           *[json.dumps({"v": 1, "ts": recent, "kind": "event",
                         "pad": "x" * 1000})] * 1200)
    rows = ledgers.doctor_checks(SimpleNamespace(state_dir=tmp_path), now=NOW)
    by_name = {m.split(":", 2)[1].strip(): (ok, m) for ok, m in rows}
    ok, note = by_name["overseer_events"]
    assert ok is False
    assert "lines older" not in note and "50 MB" not in note
    assert "over the 1 MB rotation cap" in note
    # no [janitor] config on this settings: the disabled gate is named, not silent
    assert note.endswith("[janitor] enabled = false")


def test_doctor_row_names_the_disabled_ledgers_kind(tmp_path, monkeypatch):
    """[janitor] enabled with the kind flag off still can never rotate: the
    overdue row says which knob is closed (WP5 - the flag-off cause)."""
    _patched_cap(monkeypatch, 1)
    _write(tmp_path / "overseer_events.jsonl",
           json.dumps({"v": 1, "ts": NOW.isoformat(timespec="seconds"),
                       "kind": "e", "pad": "x" * 50}))
    st = SimpleNamespace(state_dir=tmp_path,
                         janitor={"enabled": True, "dry_run": False,
                                  "kinds": {"ledgers": False}})
    rows = ledgers.doctor_checks(st, now=NOW)
    by_name = {m.split(":", 2)[1].strip(): (ok, m) for ok, m in rows}
    ok, note = by_name["overseer_events"]
    assert ok is False and note.endswith("[janitor.kinds] ledgers = false")
    # the kind enabled again: no gate note on the same overdue row
    st.janitor["kinds"]["ledgers"] = True
    by_name = {m.split(":", 2)[1].strip(): (ok, m)
               for ok, m in ledgers.doctor_checks(st, now=NOW)}
    assert "never rotates" not in by_name["overseer_events"][1]


# --- WP5: bounded reads -----------------------------------------------------------


def test_status_reads_only_the_tail_of_a_big_ledger(tmp_path):
    """A ledger past the window: oldest_ts from the first line, newest from the
    tail, line/unversioned counts from the window - never a whole-file scan."""
    old = (NOW - timedelta(days=40)).isoformat(timespec="seconds")
    recent = (NOW - timedelta(days=1)).isoformat(timespec="seconds")
    pad = "x" * 300
    _write(tmp_path / "overseer_events.jsonl",
           json.dumps({"v": 1, "ts": old, "pad": pad}),
           *[json.dumps({"v": 1, "ts": recent, "kind": "e", "pad": pad})] * 400)
    row = {r["name"]: r for r in ledgers.status(
        tmp_path, NOW, tail_bytes=4096)}["overseer_events"]
    assert row["sampled"] is True
    assert row["oldest_ts"].startswith(old[:10])
    assert row["newest_ts"].startswith(recent[:10])
    assert 0 < row["lines"] < 400                      # the window, not the file
    # under the window the exact read is unchanged
    row = {r["name"]: r for r in ledgers.status(tmp_path, NOW)}["overseer_events"]
    assert row["sampled"] is False and row["lines"] == 401


def test_an_over_cap_ledger_still_reports_overdue_under_the_tail_read(
        tmp_path, monkeypatch):
    """The janitor's ledgers kind reads status() tail-bounded: over_cap and
    overdue must fire from the sampled window exactly like the full read, or
    the kind would never see the file it exists to rotate."""
    _patched_cap(monkeypatch, 100)
    recent = (NOW - timedelta(days=1)).isoformat(timespec="seconds")
    pad = "x" * 300
    _write(tmp_path / "overseer_events.jsonl",
           json.dumps({"v": 1, "ts": recent, "kind": "e"}),
           *[json.dumps({"v": 1, "ts": recent, "kind": "e", "pad": pad})] * 400)
    row = {r["name"]: r for r in ledgers.status(
        tmp_path, NOW, tail_bytes=4096)}["overseer_events"]
    assert row["sampled"] is True
    assert row["over_cap"] is True and row["overdue"] is True
