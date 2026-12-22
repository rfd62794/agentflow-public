"""heavy_gate: the shared heavy-start admission - RAM floor + one-at-a-time
lease, one log line per state change, fail-closed on a blind probe, and it
never writes a queue row."""

from types import SimpleNamespace

from agentflow_loop import heavy_gate, heavy_lease


def _settings(tmp_path, harness=None, min_ram=1.5):
    return SimpleNamespace(state_dir=tmp_path, harness=harness,
                           limits=SimpleNamespace(min_free_ram_gb=min_ram))


def test_under_the_floor_denies_and_the_reason_names_both(tmp_path):
    logged = []
    dec = heavy_gate.admit(_settings(tmp_path), kind="verify", holder="lane-x",
                           log=logged.append, free_ram=lambda: 1.4)
    assert not dec.ok and "1.4" in dec.reason and "4.0" in dec.reason
    assert logged == ["heavy-gate:verify: waiting: 1.4 GB free, needs 4.0"]


def test_over_the_floor_admits_and_takes_the_lease(tmp_path):
    dec = heavy_gate.admit(_settings(tmp_path), kind="verify", holder="lane-x",
                           log=lambda line: None, free_ram=lambda: 5.0)
    assert dec.ok and heavy_lease.read(tmp_path)["holder"] == dec.lease
    assert dec.lease.startswith("verify:lane-x:")      # a per-start identity


def test_a_second_admit_while_the_lease_is_live_is_denied(tmp_path):
    s = _settings(tmp_path)
    assert heavy_gate.admit(s, kind="verify", holder="a", log=lambda line: None,
                            free_ram=lambda: 5.0).ok
    dec = heavy_gate.admit(s, kind="devin", holder="b", log=lambda line: None,
                           free_ram=lambda: 5.0, pid_alive=lambda p: True)
    assert not dec.ok and "a" in dec.reason


def test_an_unmeasurable_probe_fails_closed(tmp_path):
    def boom():
        raise OSError("no probe")
    dec = heavy_gate.admit(_settings(tmp_path), kind="verify", holder="x",
                           log=lambda line: None, free_ram=boom)
    assert not dec.ok and dec.reason == "free RAM unmeasurable"


def test_the_floor_is_the_max_of_heavy_and_mode(tmp_path):
    s = _settings(tmp_path, min_ram=6.0)            # mode floor above default 4.0
    assert heavy_gate.ram_floor(s) == 6.0
    s = _settings(tmp_path, harness={"heavy_min_free_ram_gb": 8.0}, min_ram=1.5)
    assert heavy_gate.ram_floor(s) == 8.0
    s = _settings(tmp_path, harness={"heavy_min_free_ram_gb": "junk"})
    assert heavy_gate.ram_floor(s) == 4.0           # malformed -> default


def test_ten_denied_calls_log_exactly_one_line(tmp_path):
    logged = []
    s = _settings(tmp_path)
    for _ in range(10):
        heavy_gate.admit(s, kind="verify", holder="x", log=logged.append,
                         free_ram=lambda: 1.4)
    assert logged == ["heavy-gate:verify: waiting: 1.4 GB free, needs 4.0"]


def test_a_lease_deny_and_release(tmp_path):
    s = _settings(tmp_path)
    dec = heavy_gate.admit(s, kind="verify", holder="a", log=lambda line: None,
                           free_ram=lambda: 5.0)
    heavy_gate.release(s, dec.lease)
    assert heavy_lease.read(tmp_path) is None


# The production holder strings: every caller passes the install NAME, the same
# string for every start - the distinct lease identity is what excludes them.
INSTALL = "personal-laptop"


def _admit(s, kind, *, pid=100, now=1000.0, alive=lambda p: True):
    return heavy_gate.admit(s, kind=kind, holder=INSTALL, log=lambda line: None,
                            free_ram=lambda: 9.0, now=now, pid=pid,
                            pid_alive=alive)


def test_two_devin_launches_under_one_install_name_are_not_both_admitted(tmp_path):
    s = _settings(tmp_path)
    first = _admit(s, "devin", pid=100)
    second = _admit(s, "devin", pid=200, now=1010.0)        # inside the settle
    assert first.ok and not second.ok and second.lease == ""
    assert heavy_lease.read_devin(tmp_path)["holder"] == first.lease


def test_devin_then_verify_under_the_same_name_is_held(tmp_path):
    s = _settings(tmp_path)
    assert _admit(s, "devin", pid=100).ok
    dec = _admit(s, "verify", pid=100, now=1010.0)          # same pid, same name
    assert not dec.ok and "devin" in dec.reason


def test_verify_then_devin_is_held_and_a_pass_that_never_admitted_frees_nothing(
        tmp_path):
    s = _settings(tmp_path)
    taken = _admit(s, "verify", pid=100)
    held = _admit(s, "devin", pid=200)
    assert taken.ok and not held.ok
    heavy_gate.release(s, held.lease)                       # "" -> a no-op
    heavy_gate.release(s, "verify:" + INSTALL + ":100:deadbeef")   # wrong token
    assert heavy_lease.read(tmp_path)["holder"] == taken.lease
    heavy_gate.release(s, taken.lease)
    assert heavy_lease.read(tmp_path) is None


def test_a_release_cannot_free_a_devin_lease_taken_after_the_verify_one(tmp_path):
    s = _settings(tmp_path)
    verify_dec = _admit(s, "verify", pid=100)
    heavy_gate.release(s, verify_dec.lease)
    devin_dec = _admit(s, "devin", pid=100, now=1005.0)
    assert devin_dec.ok
    heavy_gate.release(s, verify_dec.lease)                 # a late, stale release
    assert heavy_lease.read_devin(tmp_path)["holder"] == devin_dec.lease


def test_the_start_check_stays_4gb_and_suite_headroom_is_the_mode_floor(tmp_path):
    s = _settings(tmp_path, min_ram=2.0)
    assert heavy_gate.ram_floor(s) == 4.0                   # the START check
    assert heavy_gate.mode_floor(s) == 2.0                  # the suite-fit base


def test_waiting_never_raises_or_writes_a_queue_row(tmp_path):
    s = _settings(tmp_path)
    for _ in range(3):
        dec = heavy_gate.admit(s, kind="verify", holder="x",
                               log=lambda line: None, free_ram=lambda: 0.5)
        assert not dec.ok


def test_ram_ok_half_only(tmp_path):
    logged = []
    s = _settings(tmp_path)
    assert heavy_gate.ram_ok(s, log=logged.append, free_ram=lambda: 1.0) is False
    assert heavy_gate.ram_ok(s, log=logged.append, free_ram=lambda: 9.0) is True
    assert heavy_lease.read(tmp_path) is None       # no lease taken
    assert logged == ["heavy-gate:spawn: waiting: 1.0 GB free, needs 4.0",
                      "heavy-gate:spawn: ram ok"]


def test_missing_and_malformed_harness_keys_fall_back(tmp_path):
    s = SimpleNamespace(state_dir=tmp_path)         # no harness attr at all
    assert heavy_gate.ram_floor(s) >= 4.0
    s = _settings(tmp_path, harness="not-a-dict")
    dec = heavy_gate.admit(s, kind="devin", holder="x", log=lambda line: None,
                           free_ram=lambda: 5.0, pid_alive=lambda p: False)
    assert dec.ok


# --- the scoped hold: a Devin launch beside a running verify -----------------
# A verify lease blocks a Devin launch only inside heavy_verify_warm_s (the
# start window); past it the free-RAM floor alone decides, and the hold reason
# says how long the suite has been running.


def test_a_devin_launch_is_held_only_for_the_verify_start_window(tmp_path):
    s = _settings(tmp_path)
    verify_dec = _admit(s, "verify", pid=100)                       # t0 = 1000
    cold = _admit(s, "devin", pid=200, now=1030.0)
    assert verify_dec.ok and not cold.ok
    assert "verify start in progress" in cold.reason
    warm = _admit(s, "devin", pid=200, now=1200.0)
    assert warm.ok and warm.reason == ""
    assert heavy_lease.read(tmp_path)["holder"] == verify_dec.lease   # untouched
    assert heavy_lease.read_devin(tmp_path)["holder"] == warm.lease


def test_the_ram_floor_not_the_lease_protects_a_warm_verify(tmp_path):
    s = _settings(tmp_path)
    assert _admit(s, "verify", pid=100).ok
    dec = heavy_gate.admit(s, kind="devin", holder=INSTALL, log=lambda line: None,
                           free_ram=lambda: 1.4, now=1200.0, pid=200,
                           pid_alive=lambda p: True)
    assert not dec.ok and "1.4 GB free" in dec.reason


def test_a_zero_warm_window_restores_the_whole_run_block(tmp_path):
    s = _settings(tmp_path, harness={"heavy_verify_warm_s": 0})
    assert _admit(s, "verify", pid=100).ok
    dec = _admit(s, "devin", pid=200, now=1200.0)
    assert not dec.ok


def test_a_second_verify_is_denied_with_the_running_text_once_warm(tmp_path):
    s = _settings(tmp_path)
    assert _admit(s, "verify", pid=100).ok
    dec = _admit(s, "verify", pid=200, now=1200.0)
    assert not dec.ok and "verify running" in dec.reason


def test_a_devin_lease_denies_a_verify_start_for_its_settle(tmp_path):
    s = _settings(tmp_path)
    assert _admit(s, "devin", pid=100).ok
    held = _admit(s, "verify", pid=200, now=1030.0)
    assert not held.ok and "devin" in held.reason
    assert _admit(s, "verify", pid=200, now=1100.0).ok          # settle is 90 s


# --- the front-door knobs: a per-call need and an explicit no-reclaim poll ----


def test_need_gb_raises_this_calls_floor_above_the_mode_floor(tmp_path):
    dec = heavy_gate.admit(_settings(tmp_path, min_ram=1.5), kind="run", holder="x",
                           log=lambda line: None, free_ram=lambda: 5.0, need_gb=6.0)
    assert not dec.ok and "needs 6.0" in dec.reason


def test_need_gb_below_the_mode_floor_is_raised_to_it(tmp_path):
    dec = heavy_gate.admit(_settings(tmp_path, min_ram=6.0), kind="run", holder="x",
                           log=lambda line: None, free_ram=lambda: 5.0, need_gb=2.0)
    assert not dec.ok and "needs 6.0" in dec.reason


def test_reclaim_false_means_no_reclaim_and_no_second_probe(tmp_path):
    probes = []

    def probe():
        probes.append(1)
        return 2.0 if len(probes) == 1 else 9.0

    dec = heavy_gate.admit(_settings(tmp_path), kind="run", holder="x",
                           log=lambda line: None, free_ram=probe, reclaim=False)
    assert not dec.ok and "2.0 GB free" in dec.reason
    assert probes == [1]                         # no re-measure either
