"""`wake_probe.probe` and the rewired `wake check` (Adaptive_Overseer_Beat_Cadence).

Every source is a fake seam and every file lives under tmp_path: no gh, no
git, no mailbox, no real clock. `main_check` is the level under test - it
runs the probe (network gathers in parallel under `[wake] probe_budget_s`),
feeds should_run_model and prints RUN (exit 0) or SKIP (exit 10).
"""

import concurrent.futures.thread
import hashlib
import json
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

from agentflow_loop import beat_digest, wake, wake_probe

T0 = datetime(2026, 10, 14, 12, 0, 0, tzinfo=timezone.utc)
RUN, SKIP = 0, 10


def _settings(tmp_path, wake_cfg=None):
    return SimpleNamespace(state_dir=tmp_path, wake=wake_cfg or {},
                           workspace=tmp_path / "ws", protected=frozenset())


def _seams(**kw):
    base = dict(
        mail_new=lambda: [],
        prs=lambda: {},
        heads=lambda: {},
        queue_rows=lambda: {"review": set(), "blocked": set(), "held": set()},
        runs=lambda: {"dead": [], "stalled": [], "live": []},
        hardware_lines=lambda: [],
        evidence=lambda repo, head: None,
        clock=lambda: T0,
    )
    base.update(kw)
    return SimpleNamespace(**base)


def _mail(id_):
    return {"id": id_, "from": "peer", "at": "2026-10-14T11:00:00",
            "text": "hello"}


def _fresh_check_stamp(tmp_path):
    (tmp_path / wake.CHECK_FILE).write_text(
        json.dumps({"last_run": T0.isoformat()}), encoding="utf-8")


def _quiet(tmp_path, st=None, sm=None):
    """A baseline + fresh force-floor stamp so a quiet probe can SKIP."""
    st = st or _settings(tmp_path)
    beat_digest.digest(st, sm or _seams())
    _fresh_check_stamp(tmp_path)
    return st


def _health(tmp_path, *, at=None, interval=5.0):
    wake._write_health(tmp_path, ok=True, mode="event", last_error="",
                       interval_s=interval, now=at or T0)


# --- the quiet path ----------------------------------------------------------


def test_skip_when_everything_is_quiet(tmp_path):
    st = _quiet(tmp_path)
    out = []
    code = wake.main_check(st, now=T0, seams=_seams(), out=out.append)
    assert code == SKIP and out == ["SKIP"]
    # the digest baseline survived the peek: a consuming digest is still quiet
    assert beat_digest.digest(st, _seams())["nothing_new"] is True


def test_probe_reports_fully_read_and_quiet(tmp_path):
    st = _quiet(tmp_path)
    result = wake_probe.probe(st, _seams(), budget_s=25, now=T0)
    assert result.changed is False and result.unknown == ()
    assert result.reasons == 0


def test_missing_wake_section_probes_not_defaults_to_run(tmp_path):
    # the default flip: no [wake] key at all -> probe mode, and quiet reads SKIP
    st = _quiet(tmp_path, st=SimpleNamespace(state_dir=tmp_path,
                                           workspace=tmp_path / "ws",
                                           protected=frozenset()))
    assert wake.main_check(st, now=T0, seams=_seams()) == SKIP


def test_enabled_false_runs_without_probing(tmp_path):
    st = _settings(tmp_path, {"enabled": False})
    out = []
    sm = _seams(**{k: (lambda: (_ for _ in ()).throw(RuntimeError("must not run")))
                   for k in ("mail_new", "prs", "heads", "queue_rows", "runs")})
    code = wake.main_check(st, now=T0, seams=sm, out=out.append)
    assert code == RUN and out == ["RUN"]


def test_force_floor_still_forces_run(tmp_path):
    st = _quiet(tmp_path)
    (tmp_path / wake.CHECK_FILE).write_text(json.dumps(
        {"last_run": (T0 - timedelta(minutes=31)).isoformat()}))
    assert wake.main_check(st, now=T0, seams=_seams()) == RUN


def test_first_run_with_no_baseline_runs(tmp_path):
    st = _settings(tmp_path)
    _fresh_check_stamp(tmp_path)
    assert wake.main_check(st, now=T0, seams=_seams()) == RUN


# --- one source each -----------------------------------------------------------


def test_new_mail_runs(tmp_path):
    st = _quiet(tmp_path)
    sm = _seams(mail_new=lambda: [_mail(3)])
    assert wake.main_check(st, now=T0, seams=sm) == RUN


def test_a_moved_pr_head_runs(tmp_path):
    st = _quiet(tmp_path, sm=_seams(prs=lambda: {
        "AgentFlow": [{"number": 5, "headRefOid": "aaaaaa1"}]}))
    sm = _seams(prs=lambda: {
        "AgentFlow": [{"number": 5, "headRefOid": "bbbbbb2"}]})
    assert wake.main_check(st, now=T0, seams=sm) == RUN


def test_a_moved_watched_ref_runs(tmp_path):
    st = _quiet(tmp_path, sm=_seams(heads=lambda: {
        "AgentFlow": {"main": "a" * 40}}))
    sm = _seams(heads=lambda: {"AgentFlow": {"main": "b" * 40}})
    assert wake.main_check(st, now=T0, seams=sm) == RUN


def test_a_review_or_blocked_count_change_runs(tmp_path):
    st = _quiet(tmp_path)
    sm = _seams(queue_rows=lambda: {"review": {"AgentFlow/X.md"},
                                  "blocked": set(), "held": set()})
    assert wake.main_check(st, now=T0, seams=sm) == RUN
    sm = _seams(queue_rows=lambda: {"review": set(),
                                  "blocked": {"AgentFlow/Y.md"},
                                  "held": set()})
    assert wake.main_check(st, now=T0, seams=sm) == RUN


def test_a_dead_run_runs(tmp_path):
    st = _quiet(tmp_path)
    sm = _seams(runs=lambda: {"dead": [("AgentFlow/Z.md", "pid gone")],
                            "stalled": [], "live": []})
    assert wake.main_check(st, now=T0, seams=sm) == RUN


# --- unreadable means changed -----------------------------------------------------


def test_a_raising_source_is_unknown_and_runs(tmp_path):
    st = _quiet(tmp_path)
    sm = _seams(mail_new=lambda: (_ for _ in ()).throw(RuntimeError("hub down")))
    result = wake_probe.probe(st, sm, now=T0)
    assert "mail" in result.unknown and result.changed is True
    assert wake.main_check(st, now=T0, seams=sm) == RUN


def test_a_timed_out_source_is_unknown_and_runs(tmp_path):
    st = _quiet(tmp_path, st=_settings(tmp_path, {"probe_budget_s": 0.2}))
    def slow():
        time.sleep(0.5)
        return {}
    result = wake_probe.probe(st, _seams(prs=slow), budget_s=0.2, now=T0)
    assert "prs" in result.unknown and result.changed is True
    assert wake.main_check(st, now=T0, seams=_seams(prs=slow)) == RUN


def test_probe_threads_its_budget_into_the_seam_bundle(tmp_path, monkeypatch):
    """probe(budget_s) builds default_seams with the same budget, so the
    bundle's own net deadline is the wall clock _fetch_net also enforces -
    a slow per-repo call is abandoned once, not twice."""
    seen = {}
    def spy(settings, **kw):
        seen.update(kw)
        return _seams()
    monkeypatch.setattr(beat_digest, "default_seams", spy)
    wake_probe.probe(_settings(tmp_path), None, budget_s=7.5, now=T0)
    assert seen == {"budget_s": 7.5}


def test_a_none_source_is_nothing_readable_and_runs(tmp_path):
    st = _quiet(tmp_path)
    result = wake_probe.probe(st, _seams(heads=lambda: None), now=T0)
    assert "pushes" in result.unknown and result.changed is True
    assert wake.main_check(st, now=T0, seams=_seams(heads=lambda: None)) == RUN


# --- the watcher signal -------------------------------------------------------------


def test_a_healthy_watchers_pending_reasons_run(tmp_path):
    st = _quiet(tmp_path)
    _health(tmp_path)
    wake.write_wake(tmp_path, [{"kind": "mail", "who": "x", "id": 4}], now=T0)
    result = wake_probe.probe(st, _seams(), now=T0)
    assert result.reasons == 1 and result.changed is True
    assert wake.main_check(st, now=T0, seams=_seams()) == RUN


def test_a_corrupt_health_file_is_unknown_and_runs(tmp_path):
    st = _quiet(tmp_path)
    (tmp_path / wake.HEALTH_FILE).write_text("[bad", encoding="utf-8")
    result = wake_probe.probe(st, _seams(), now=T0)
    assert "wake" in result.unknown and result.changed is True
    assert wake.main_check(st, now=T0, seams=_seams()) == RUN


def test_no_watcher_is_no_signal_not_a_failure(tmp_path):
    # probe mode needs no watcher: missing or stale health leaves quiet quiet -
    # and the stale watcher's leftover wake file is not a live signal either
    st = _quiet(tmp_path)
    _health(tmp_path, at=T0 - timedelta(minutes=5), interval=5.0)
    result = wake_probe.probe(st, _seams(), now=T0)
    assert result.changed is False and result.reasons == 0
    assert wake.main_check(st, now=T0, seams=_seams()) == SKIP


# --- the baseline is never consumed ----------------------------------------------------


def test_peek_leaves_the_baseline_byte_identical(tmp_path):
    st = _quiet(tmp_path)
    state_path = Path(st.state_dir) / "beat-digest.json"
    before = state_path.read_bytes()
    sm = _seams(mail_new=lambda: [_mail(9)])
    out = beat_digest.peek(st, sm)
    assert out["changed"] is True
    assert state_path.read_bytes() == before
    assert not (Path(st.state_dir) / "beat-fingerprint.json").exists()
    # ...and the consuming digest still reports what the peek saw
    assert any("mail #9" in line
               for line in beat_digest.digest(st, sm)["lines"])


def test_wake_check_runs_twice_skip_then_run_tails(tmp_path):
    # the verification's fixture: `wake check` twice on one quiet state dir -
    # the SKIP tail, then the RUN tail once a source moves
    st = _quiet(tmp_path)
    out = []
    assert wake.main_check(st, now=T0, seams=_seams(), out=out.append) == SKIP
    sm = _seams(mail_new=lambda: [_mail(21)])
    assert wake.main_check(st, now=T0, seams=sm, out=out.append) == RUN
    assert out == ["SKIP", "RUN"]


def test_a_skip_then_the_next_digest_still_reports(tmp_path):
    # a SKIP consumes nothing: mail landing between the check and the digest
    # still surfaces on the RUN beat's beat-digest
    st = _quiet(tmp_path)
    assert wake.main_check(st, now=T0, seams=_seams()) == SKIP
    sm = _seams(mail_new=lambda: [_mail(12)])
    out = beat_digest.digest(st, sm)
    assert any("mail #12" in line for line in out["lines"])


# --- more RUN triggers: hardware, stalled, live ---------------------------------------


def test_a_new_hardware_alert_runs(tmp_path):
    st = _quiet(tmp_path)
    sm = _seams(hardware_lines=lambda: ["disk C: 3% free"])
    result = wake_probe.probe(st, sm, now=T0)
    assert result.changed is True and result.sources.get("hardware")
    assert wake.main_check(st, now=T0, seams=sm) == RUN


def test_a_cleared_hardware_alert_runs(tmp_path):
    st = _quiet(tmp_path, sm=_seams(hardware_lines=lambda: ["disk C: 3% free"]))
    assert wake.main_check(st, now=T0, seams=_seams()) == RUN


def test_a_stalled_run_runs(tmp_path):
    st = _quiet(tmp_path)
    sm = _seams(runs=lambda: {"dead": [], "stalled": ["AgentFlow/S (stalled)"],
                              "live": []})
    assert wake.main_check(st, now=T0, seams=sm) == RUN


def test_a_new_live_run_runs(tmp_path):
    st = _quiet(tmp_path)
    sm = _seams(runs=lambda: {"dead": [], "stalled": [],
                              "live": ["AgentFlow/L.md (live)"]})
    assert wake.main_check(st, now=T0, seams=sm) == RUN


# --- nothing is ever written by peek/probe ---------------------------------------------


def _tree(root: Path) -> dict:
    return {str(p.relative_to(root)): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in sorted(root.rglob("*")) if p.is_file()}


def test_peek_and_probe_leave_every_state_file_byte_identical(tmp_path):
    st = _quiet(tmp_path)
    _health(tmp_path)
    wake.write_wake(tmp_path, [{"kind": "mail", "who": "x", "id": 4}], now=T0)
    state = Path(st.state_dir)
    (state / "beat-fingerprint.json").write_text(
        json.dumps({"pending": ["mail #1"]}), encoding="utf-8")
    (state / "mail-cursor.json").write_text('{"seq": 7}', encoding="utf-8")
    before = _tree(state)
    assert {"beat-digest.json", "beat-fingerprint.json", "mail-cursor.json",
            "wake.json"} <= set(before)
    sm = _seams(mail_new=lambda: [_mail(9)])
    assert beat_digest.peek(st, sm)["changed"] is True
    assert _tree(state) == before
    assert wake_probe.probe(st, sm, now=T0).changed is True
    assert _tree(state) == before


# --- the exit bound ---------------------------------------------------------------------


def test_probe_raising_inside_main_check_is_run_never_an_exception(
        tmp_path, monkeypatch):
    st = _quiet(tmp_path)
    def boom(*a, **k):
        raise RuntimeError("probe blew up")
    monkeypatch.setattr(wake_probe, "probe", boom)
    out = []
    assert wake.main_check(st, now=T0, seams=_seams(), out=out.append) == RUN
    assert out == ["RUN"]


_STUCK_SCRIPT = """
import sys, threading, time
from types import SimpleNamespace
from agentflow_loop import wake_probe
never = threading.Event()
def stuck():
    never.wait()          # a gather that never returns (hung gh / ls-remote)
    return {}
seams = SimpleNamespace(
    mail_new=lambda: [], prs=stuck, heads=stuck,
    queue_rows=lambda: {"review": set(), "blocked": set(), "held": set()},
    runs=lambda: {"dead": [], "stalled": [], "live": []},
    hardware_lines=lambda: [], evidence=lambda repo, head: None)
st = SimpleNamespace(state_dir=sys.argv[1], wake={}, workspace=sys.argv[1],
                     protected=frozenset())
t = time.monotonic()
r = wake_probe.probe(st, seams, budget_s=0.5)
print(r.changed, sorted(r.unknown), round(time.monotonic() - t, 2))
"""


def test_a_stuck_gather_cannot_keep_the_process_alive(tmp_path):
    # The probe returns at its budget AND the interpreter exits: the stuck
    # gathers are daemon threads, so concurrent.futures' atexit join (which
    # held `wake check` open for the slowest gather) is not involved.
    script = tmp_path / "stuck_probe.py"
    script.write_text(_STUCK_SCRIPT, encoding="utf-8")
    started = time.monotonic()
    done = subprocess.run([sys.executable, str(script), str(tmp_path)],
                          capture_output=True, text=True, timeout=30)
    wall = time.monotonic() - started
    assert done.returncode == 0, done.stderr
    changed, rest = done.stdout.split(" ", 1)
    assert changed == "True" and "prs" in rest and "pushes" in rest
    # an un-set Event would block forever were the threads joined at exit
    assert wall < 20


def test_the_net_gathers_are_daemon_threads(tmp_path):
    started = threading.Event()
    never = threading.Event()
    def stuck():
        started.set()
        never.wait()
    t0 = time.monotonic()
    fetched = wake_probe._fetch_net(_seams(prs=stuck, heads=stuck), 0.3)
    assert time.monotonic() - t0 < 2
    assert all(isinstance(fetched[k], TimeoutError) for k in ("prs", "pushes"))
    workers = [t for t in threading.enumerate()
               if t.name.startswith("wake-probe-")]
    assert workers and all(t.daemon for t in workers)
    assert not any(t in concurrent.futures.thread._threads_queues
                   for t in workers)
    never.set()
